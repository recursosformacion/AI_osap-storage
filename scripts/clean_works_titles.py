"""Limpieza determinista de títulos en `osap_storage.works`.

Conserva siempre el título original en `works_song_name` (si estaba vacío) y limpia
`works_title` para quitar:
  1. Puntuación bibliográfica MARC21/ISBD (`::`, `: :`, corchetes exteriores `[...]`,
     barras finales `/`, punto final sobrante).
  2. Cláusulas de subtítulo e instrumentación tras `::` o `: para ...` (moviendo la
     instrumentación a `works_instrumentation` si está vacía y el subtítulo a `works_subtitle`).
  3. Nombre del compositor enlazado (rol 1) pegado al principio o final del título
     (`"Bach - Prelude..."`, `"... - W. A. Mozart"`).
  4. Tonalidad explícita en el título (`in C major`, `en re menor`, etc.): se extrae a
     `works_musical_key` si estaba vacío (solo se elimina del título si queda como coletilla
     separada por guion/paréntesis, sin mutilar títulos genéricos como "Sonata en re mayor").

Por defecto corre en `--dry-run` (solo lectura). Para aplicar requiere `--apply --allow-prod`.

Uso:
    .venv/bin/python scripts/clean_works_titles.py --dry-run
    .venv/bin/python scripts/clean_works_titles.py --apply --allow-prod
"""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
import re
import sys
from typing import Any

import pymysql
import yaml

ROOT = Path(__file__).resolve().parent.parent

_NOTE_MAP = {
    "c": "C", "d": "D", "e": "E", "f": "F", "g": "G", "a": "A", "b": "B", "h": "B",
    "do": "C", "re": "D", "ré": "D", "mi": "E", "fa": "F", "sol": "G", "la": "A", "si": "B",
}
_ACC_MAP = {
    "": "", "#": "♯", "♯": "♯", "sharp": "♯", "sostenido": "♯", "dièse": "♯", "diese": "♯",
    "b": "♭", "♭": "♭", "flat": "♭", "bemol": "♭", "bémol": "♭",
}
_MODE_MAP = {
    "major": "major", "mayor": "major", "majeur": "major", "dur": "major",
    "minor": "minor", "menor": "minor", "mineur": "minor", "moll": "minor",
}

_KEY_RE = re.compile(
    r"\b(?:in|en)\s+(do|re|r[eé]|mi|fa|sol|la|si|[A-Ga-g])"
    r"(?:\s*[-]?\s*(flat|sharp|bemol|b[eé]mol|sostenido|di[eè]se|♭|♯|#))?"
    r"\s+(major|minor|mayor|menor|majeur|mineur)\b",
    re.IGNORECASE,
)

# Coletilla de tonalidad al final separada por guion o entre paréntesis: "Prelude (in C major)"
_KEY_TAIL_RE = re.compile(
    r"(?:\s*[-–—]\s*|\s*\(\s*)(?:in|en)\s+(?:do|re|r[eé]|mi|fa|sol|la|si|[A-Ga-g])"
    r"(?:\s*[-]?\s*(?:flat|sharp|bemol|b[eé]mol|sostenido|di[eè]se|♭|♯|#))?"
    r"\s+(?:major|minor|mayor|menor|majeur|mineur)\s*\)?\s*$",
    re.IGNORECASE,
)

_INST_TAIL_RE = re.compile(
    r"\s*[:;]\s*(?:para|per\s+a|for|pour)\s+([^:;.\[\]]{3,80})\.?\s*$",
    re.IGNORECASE,
)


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


def extract_key(text: str) -> str | None:
    m = _KEY_RE.search(text or "")
    if not m:
        return None
    note = _NOTE_MAP.get(m.group(1).lower())
    acc = _ACC_MAP.get((m.group(2) or "").lower(), "")
    mode = _MODE_MAP.get(m.group(3).lower())
    if note and mode:
        return f"{note}{acc} {mode}"
    return None


def strip_composer_from_title(title: str, composer: str | None) -> str:
    name = (composer or "").strip()
    if not name or len(name) < 4:
        return title
    low_title = title.lower()
    candidates = [name]
    parts = name.split()
    if len(parts) >= 2 and len(parts[-1]) >= 4:
        candidates.append(parts[-1])  # apellido (solo si está claramente separado por ' - ')
    out = title
    for idx, cand in enumerate(candidates):
        if cand.lower() not in low_title:
            continue
        esc = re.escape(cand)
        # Sufijo: "Título - Compositor" o "Título — Compositor"
        out2 = re.sub(rf"\s+[-–—|]\s+{esc}\s*$", "", out, flags=re.IGNORECASE).strip()
        if len(out2) >= 3:
            out = out2
        # Prefijo solo para nombre completo (evitar borrar títulos que empiezan por apellido)
        if idx == 0:
            out2 = re.sub(rf"^{esc}\s*[-–—:|]\s+", "", out, flags=re.IGNORECASE).strip()
            if len(out2) >= 3:
                out = out2
    return out


def clean_record(row: dict[str, Any]) -> dict[str, Any] | None:
    orig_title = str(row["works_title"] or "").strip()
    if not orig_title:
        return None
    title = orig_title
    subtitle = (row["works_subtitle"] or "").strip() or None
    inst = (row["works_instrumentation"] or "").strip() or None
    mkey = (row["works_musical_key"] or "").strip() or None

    # 1. Extraer tonalidad si falta works_musical_key
    if not mkey:
        k = extract_key(title)
        if k:
            mkey = k

    # 2. Separar bloques MARC21 "::" o ": :" (BNE / BNE_BDH)
    if "::" in title or ": :" in title:
        parts = [p.strip(" []") for p in re.split(r"\s*:\s*:\s*", title, maxsplit=1)]
        main = parts[0].strip(" ,;:/.-")
        rest = parts[1].strip(" .") if len(parts) > 1 else ""
        if main:
            title = main
        if rest:
            # Si rest trae ": para ...", separar subtítulo e instrumentación
            m_inst = _INST_TAIL_RE.search(rest)
            if m_inst:
                if not inst:
                    inst = m_inst.group(1).strip(" .")[:120]
                rest = rest[: m_inst.start()].strip(" :;.,")
            elif re.match(r"^(?:para|per\s+a|for|pour)\s+", rest, re.IGNORECASE):
                if not inst:
                    inst = re.sub(r"^(?:para|per\s+a|for|pour)\s+", "", rest, flags=re.IGNORECASE).strip(" .")[:120]
                rest = ""
            if rest and not subtitle:
                subtitle = rest[:255]

    # 3. Quitar corchetes exteriores si envuelven todo el título: "[Estudio]" -> "Estudio"
    if title.startswith("[") and title.endswith("]") and "[" not in title[1:-1]:
        title = title[1:-1].strip()

    # 4. Quitar coletilla de instrumentación ": para ..." al final del título si el núcleo queda >= 4 chars
    m_inst2 = _INST_TAIL_RE.search(title)
    if m_inst2:
        cand_title = title[: m_inst2.start()].strip(" :;.-")
        if len(cand_title) >= 4:
            if not inst:
                inst = m_inst2.group(1).strip(" .")[:120]
            title = cand_title

    # 5. Quitar autor pegado al título (si tiene compositor enlazado)
    title = strip_composer_from_title(title, row.get("composer_name"))

    # 6. Quitar coletilla de tonalidad entre paréntesis o tras guion al final
    m_kt = _KEY_TAIL_RE.search(title)
    if m_kt:
        cand_title = title[: m_kt.start()].strip(" :;.-")
        if len(cand_title) >= 4:
            title = cand_title

    # 7. Limpiar espacios múltiples, barra final `/` y punto final suelto (solo en orígenes MARC21, evitando abreviaturas)
    title = re.sub(r"\s+", " ", title).strip()
    title = re.sub(r"\s*/\s*$", "", title).strip()
    origin_up = str(row.get("works_origin") or "").upper()
    if (
        origin_up in {"BNE", "BNE_BDH", "MDC_CAT"}
        and title.endswith(".")
        and not re.search(r"\b(?:op|no|nr|vol|bwv|kv|hob|st|jr|sr|bros|coll|clav|regt|ed|arr|trans|trad|[A-Z])\.$", title, re.IGNORECASE)
    ):
        if len(title) >= 5 and not title.endswith("..."):
            title = title[:-1].strip()

    if not title:
        return None

    title_changed = title != orig_title
    sub_changed = subtitle != ((row["works_subtitle"] or "").strip() or None)
    inst_changed = inst != ((row["works_instrumentation"] or "").strip() or None)
    key_changed = mkey != ((row["works_musical_key"] or "").strip() or None)

    if not (title_changed or sub_changed or inst_changed or key_changed):
        return None

    return {
        "id": int(row["id"]),
        "origin": row["works_origin"],
        "orig_title": orig_title,
        "new_title": title[:512],
        "preserve_song_name": orig_title[:512] if not (row["works_song_name"] or "").strip() else None,
        "new_subtitle": subtitle,
        "new_inst": inst,
        "new_key": mkey,
        "title_changed": title_changed,
        "sub_changed": sub_changed,
        "inst_changed": inst_changed,
        "key_changed": key_changed,
    }


def run(args: argparse.Namespace) -> int:
    db_cfg = load_db_config(args.db)
    if args.apply and db_cfg["database"] == "osap_storage" and not args.allow_prod:
        print("ERROR: --apply sobre osap_storage requiere --allow-prod", file=sys.stderr)
        return 2

    conn = pymysql.connect(**db_cfg)
    cur = conn.cursor()
    print(f"Conectado a {db_cfg['database']} ({'APPLY' if args.apply else 'DRY-RUN'})", flush=True)

    cur.execute(
        "SELECT r.works_person_roles_work_id AS wid, p.persons_name AS cname "
        "FROM works_person_roles r "
        "JOIN persons p ON p.persons_id = r.works_person_roles_person_id "
        "WHERE r.works_person_roles_role_id = 1"
    )
    composer_by_work: dict[int, str] = {}
    for r in cur.fetchall():
        wid = int(r["wid"])
        if wid not in composer_by_work and r["cname"]:
            composer_by_work[wid] = str(r["cname"])
    print(f"Compositores cargados: {len(composer_by_work):,}", flush=True)

    changes: list[dict[str, Any]] = []
    by_origin: Counter[str] = Counter()
    c_title = c_sub = c_inst = c_key = 0
    samples: list[dict[str, Any]] = []

    last_id = 0
    scanned = 0
    while True:
        cur.execute(
            "SELECT id, works_origin, works_title, works_song_name, "
            "works_subtitle, works_instrumentation, works_musical_key "
            "FROM works WHERE id > %s ORDER BY id LIMIT 50000",
            (last_id,),
        )
        rows = cur.fetchall()
        if not rows:
            break
        for row in rows:
            wid = int(row["id"])
            last_id = wid
            scanned += 1
            row["composer_name"] = composer_by_work.get(wid)
            res = clean_record(row)
            if not res:
                continue
            changes.append(res)
            by_origin[str(res["origin"] or "NULL")] += 1
            if res["title_changed"]:
                c_title += 1
            if res["sub_changed"]:
                c_sub += 1
            if res["inst_changed"]:
                c_inst += 1
            if res["key_changed"]:
                c_key += 1
            if len(samples) < 20 and res["title_changed"]:
                samples.append(res)
    print(f"Obras escaneadas: {scanned:,}", flush=True)

    print("\n================ RESUMEN LIMPIEZA TÍTULOS OBRAS ================")
    print(f"Total obras a actualizar : {len(changes):,}")
    print(f"  - works_title limpio   : {c_title:,}")
    print(f"  - works_subtitle nuevo : {c_sub:,}")
    print(f"  - works_instrumentation: {c_inst:,}")
    print(f"  - works_musical_key    : {c_key:,}")
    print("Por origen:", dict(by_origin.most_common()))
    print("\n--- Muestra (20 ejemplos antes -> después) ---")
    for s in samples:
        print(
            f"  [{s['origin']}] {s['orig_title']!r}  -->  {s['new_title']!r}"
            + (f"  | sub={s['new_subtitle']!r}" if s["sub_changed"] else "")
            + (f"  | inst={s['new_inst']!r}" if s["inst_changed"] else "")
            + (f"  | key={s['new_key']!r}" if s["key_changed"] else "")
        )

    if not args.apply:
        conn.close()
        return 0

    print("\nAplicando cambios en osap_storage.works...", flush=True)
    batch = []
    for ch in changes:
        batch.append(
            (
                ch["new_title"],
                ch["preserve_song_name"],
                ch["new_subtitle"],
                ch["new_inst"],
                ch["new_key"],
                ch["id"],
            )
        )
        if len(batch) >= 2000:
            cur.executemany(
                "UPDATE works SET "
                "works_title = %s, "
                "works_song_name = COALESCE(NULLIF(works_song_name, ''), %s), "
                "works_subtitle = COALESCE(NULLIF(works_subtitle, ''), %s), "
                "works_instrumentation = COALESCE(NULLIF(works_instrumentation, ''), %s), "
                "works_musical_key = COALESCE(NULLIF(works_musical_key, ''), %s) "
                "WHERE id = %s",
                batch,
            )
            conn.commit()
            batch = []
    if batch:
        cur.executemany(
            "UPDATE works SET "
            "works_title = %s, "
            "works_song_name = COALESCE(NULLIF(works_song_name, ''), %s), "
            "works_subtitle = COALESCE(NULLIF(works_subtitle, ''), %s), "
            "works_instrumentation = COALESCE(NULLIF(works_instrumentation, ''), %s), "
            "works_musical_key = COALESCE(NULLIF(works_musical_key, ''), %s) "
            "WHERE id = %s",
            batch,
        )
        conn.commit()
    print(f"OK: {len(changes):,} obras actualizadas en osap_storage.works.")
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
