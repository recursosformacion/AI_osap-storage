"""Recupera compositores (e instrumentación) desde ficheros MEI/LilyPond en R2.

Lee los primeros 4 KB de los ficheros almacenados en CDN (`works_resources_url`) para
obras de `CRIM_CHORAL` (MEI `<composer>`) y `MUTOPIA_LY` (`.ly` `composer = "..."`,
`mutopiainstrument = "..."`) que aún no tienen compositor en `works_person_roles`.

Resuelve cada nombre contra `persons` y `persons_aliases` (incluyendo inversión
`Apellido, Nombre` <-> `Nombre Apellido`). Si encuentra la persona, la enlaza en
`works_person_roles` (rol 1); si detecta Anónimo/Tradicional ajusta `works_attr_type`.

Por defecto corre en `--dry-run`. Para aplicar: `--apply --allow-prod`.

Uso:
    .venv/bin/python scripts/recover_open_works_composers.py --dry-run
    .venv/bin/python scripts/recover_open_works_composers.py --apply --allow-prod
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import html
from pathlib import Path
import re
import sys
from typing import Any
import unicodedata
import urllib.request

import pymysql
import yaml

ROOT = Path(__file__).resolve().parent.parent

_MEI_COMPOSER_RE = re.compile(
    r"<composer\b[^>]*>(.*?)</composer>|<persName\b[^>]*role=[\"']composer[\"'][^>]*>(.*?)</persName>",
    re.IGNORECASE | re.DOTALL,
)
_LY_COMPOSER_RE = re.compile(r'^\s*composer\s*=\s*"([^"]+)"', re.MULTILINE | re.IGNORECASE)
_LY_INST_RE = re.compile(r'^\s*mutopiainstrument\s*=\s*"([^"]+)"', re.MULTILINE | re.IGNORECASE)
_DATES_RE = re.compile(r"\s*\([^)]*\d{3,4}[^)]*\)\s*$")
_ANON_RE = re.compile(r"^(?:anon(?:\.|ymous|imo|yme)?|unknown|desconocido)$", re.IGNORECASE)
_TRAD_RE = re.compile(r"^(?:trad(?:\.|itional|icional)?|folk|popular)$", re.IGNORECASE)


def load_db_config(db_override: str | None) -> dict[str, Any]:
    with open(ROOT / "config.yaml", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)["db"]
    return {
        "host": cfg["host"],
        "port": int(cfg.get("port", 3306)),
        "user": cfg["user"],
        "password": cfg["password"],
        "database": db_override or cfg["name"],
        "charset": "utf8mb4",
        "cursorclass": pymysql.cursors.DictCursor,
        "autocommit": False,
    }


def norm_name(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^a-z0-9\s]", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def clean_extracted_composer(raw: str) -> str:
    s = html.unescape(raw or "")
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = _DATES_RE.sub("", s).strip(" ,;:-")
    # Quitar arreglistas tras " / " o " arr. "
    s = re.split(r"\s+(?:arr\.|arranged by|ed\.|edited by|trans\.|\/)\s+", s, maxsplit=1, flags=re.I)[0].strip()
    return s


def fetch_header(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={"Range": "bytes=0-6143", "User-Agent": "OSAP-Metadata-Recovery/1.0"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read(6144)
    return raw.decode("utf-8", errors="replace")


def parse_file(item: dict[str, Any]) -> dict[str, Any]:
    origin = str(item["works_origin"])
    url = str(item["url"])
    out: dict[str, Any] = {"work_id": int(item["id"]), "origin": origin, "composer": None, "inst": None, "error": None}
    try:
        text = fetch_header(url)
    except Exception as exc:
        out["error"] = str(exc)[:120]
        return out

    if origin == "CRIM_CHORAL":
        m = _MEI_COMPOSER_RE.search(text)
        if m:
            raw = m.group(1) or m.group(2) or ""
            comp = clean_extracted_composer(raw)
            if comp:
                out["composer"] = comp
    elif origin == "MUTOPIA_LY":
        m = _LY_COMPOSER_RE.search(text)
        if m:
            comp = clean_extracted_composer(m.group(1))
            if comp:
                out["composer"] = comp
        mi = _LY_INST_RE.search(text)
        if mi:
            inst = re.sub(r"\s+", " ", mi.group(1)).strip()[:120]
            if inst:
                out["inst"] = inst
    return out


def build_person_index(cur: Any) -> dict[str, str]:
    idx: dict[str, str] = {}
    # Priorizar visibles primero
    cur.execute(
        "SELECT persons_id, persons_name, persons_visible "
        "FROM persons WHERE persons_merged_into IS NULL "
        "ORDER BY persons_visible DESC"
    )
    for row in cur.fetchall():
        pid = str(row["persons_id"])
        name = str(row["persons_name"] or "").strip()
        if not name:
            continue
        k = norm_name(name)
        if k and k not in idx:
            idx[k] = pid
        if "," in name:
            parts = [p.strip() for p in name.split(",", 1)]
            if parts[0] and parts[1]:
                k2 = norm_name(f"{parts[1]} {parts[0]}")
                if k2 and k2 not in idx:
                    idx[k2] = pid

    cur.execute(
        "SELECT pa.person_id AS pid, pa.person_aliases_alias AS alias "
        "FROM persons_aliases pa "
        "JOIN persons p ON p.persons_id = pa.person_id "
        "WHERE p.persons_merged_into IS NULL "
        "ORDER BY p.persons_visible DESC"
    )
    for row in cur.fetchall():
        pid = str(row["pid"])
        alias = str(row["alias"] or "").strip()
        k = norm_name(alias)
        if k and k not in idx:
            idx[k] = pid
    return idx


def resolve_person(name: str, person_idx: dict[str, str]) -> str | None:
    k = norm_name(name)
    if k in person_idx:
        return person_idx[k]
    if "," in name:
        parts = [p.strip() for p in name.split(",", 1)]
        if parts[0] and parts[1]:
            k2 = norm_name(f"{parts[1]} {parts[0]}")
            if k2 in person_idx:
                return person_idx[k2]
    # Intentar "Nombre Apellido" -> "Apellido, Nombre" ya está cubierto por el índice,
    # pero probamos quitando iniciales intermedias ("Johann S. Bach" -> "Johann Bach" no, solo puntos)
    tokens = k.split()
    if len(tokens) >= 2:
        k_rev = f"{tokens[-1]} {' '.join(tokens[:-1])}"
        if k_rev in person_idx:
            return person_idx[k_rev]
    return None


def run(args: argparse.Namespace) -> int:
    db_cfg = load_db_config(args.db)
    if args.apply and db_cfg["database"] == "osap_storage" and not args.allow_prod:
        print("ERROR: --apply sobre osap_storage requiere --allow-prod", file=sys.stderr)
        return 2

    conn = pymysql.connect(**db_cfg)
    cur = conn.cursor()
    print(f"Conectado a {db_cfg['database']} ({'APPLY' if args.apply else 'DRY-RUN'})", flush=True)

    person_idx = build_person_index(cur)
    print(f"Índice de personas/alias cargado: {len(person_idx):,} claves", flush=True)

    cur.execute(
        "SELECT w.id, w.works_origin, w.works_instrumentation, MIN(wr.works_resources_url) AS url "
        "FROM works w "
        "JOIN works_resources wr ON wr.works_resources_work_id = w.id "
        "WHERE w.works_origin IN ('CRIM_CHORAL', 'MUTOPIA_LY') "
        "  AND wr.works_resources_url IS NOT NULL AND wr.works_resources_url != '' "
        "  AND (wr.works_resources_url LIKE '%.mei' OR wr.works_resources_url LIKE '%.ly') "
        "  AND NOT EXISTS ( "
        "    SELECT 1 FROM works_person_roles r "
        "    WHERE r.works_person_roles_work_id = w.id AND r.works_person_roles_role_id = 1 "
        "  ) "
        "GROUP BY w.id"
    )
    items = cur.fetchall()
    print(f"Obras sin compositor con fichero MEI/LY en CDN: {len(items):,}", flush=True)

    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=16) as pool:
        futs = [pool.submit(parse_file, item) for item in items]
        for fut in as_completed(futs):
            results.append(fut.result())

    by_origin_matched: Counter[str] = Counter()
    by_origin_unmatched: Counter[str] = Counter()
    unmatched_names: Counter[str] = Counter()
    errors = 0
    to_link: list[tuple[int, str]] = []
    to_attr: list[tuple[str, int]] = []
    to_inst: list[tuple[str, int]] = []

    item_map = {int(i["id"]): i for i in items}
    for res in results:
        if res["error"]:
            errors += 1
            continue
        wid = res["work_id"]
        origin = res["origin"]
        if res["inst"] and not (item_map[wid]["works_instrumentation"] or "").strip():
            to_inst.append((res["inst"], wid))
        comp = res["composer"]
        if not comp:
            continue
        if _ANON_RE.match(comp):
            to_attr.append(("ANONIMA", wid))
            continue
        if _TRAD_RE.match(comp):
            to_attr.append(("TRADICIONAL", wid))
            continue
        pid = resolve_person(comp, person_idx)
        if pid:
            to_link.append((wid, pid))
            by_origin_matched[origin] += 1
        else:
            by_origin_unmatched[origin] += 1
            unmatched_names[comp] += 1

    print("\n================ RESUMEN RECUPERACIÓN COMPOSITORES ================")
    print(f"Obras analizadas        : {len(results):,} (errores HTTP: {errors})")
    print(f"Compositores enlazables : {len(to_link):,}  {dict(by_origin_matched)}")
    print(f"Anónimas / Tradicionales: {len(to_attr):,}")
    print(f"Instrumentación nueva   : {len(to_inst):,}")
    print(f"Sin match en persons    : {sum(by_origin_unmatched.values()):,}  {dict(by_origin_unmatched)}")
    if unmatched_names:
        print("Top 15 sin match:", unmatched_names.most_common(15))

    if not args.apply:
        conn.close()
        return 0

    if to_link:
        cur.executemany(
            "INSERT IGNORE INTO works_person_roles "
            "(works_person_roles_work_id, works_person_roles_person_id, works_person_roles_role_id) "
            "VALUES (%s, %s, 1)",
            to_link,
        )
        cur.executemany(
            "UPDATE works SET works_attr_type = 'ATRIBUIDA' WHERE id = %s AND (works_attr_type IS NULL OR works_attr_type = '')",
            [(wid,) for wid, _ in to_link],
        )
    if to_attr:
        cur.executemany(
            "UPDATE works SET works_attr_type = %s WHERE id = %s",
            to_attr,
        )
    if to_inst:
        cur.executemany(
            "UPDATE works SET works_instrumentation = %s WHERE id = %s AND (works_instrumentation IS NULL OR works_instrumentation = '')",
            to_inst,
        )
    conn.commit()
    print(f"OK: {len(to_link):,} enlaces creador-obra, {len(to_attr):,} atribuciones, {len(to_inst):,} instrumentaciones.")
    conn.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--allow-prod", action="store_true")
    args = ap.parse_args()
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
