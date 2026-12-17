"""Pipeline diario unificado de enriquecimiento determinista de OBRAS (sin IA).

Pasos:
  1. `works_epoch_id`: delega en `backfill_works_epoch.py` (año obra / época o vida del compositor).
  2. `works_instrumentation`: sintetiza texto legible desde `work_instruments` + `work_ensembles`
     para todas las obras que ya tienen instrumentos/conjuntos enlazados pero `works_instrumentation` vacío.

Uso:
    python scripts/enrich_works_pipeline.py --dry-run
    python scripts/enrich_works_pipeline.py --apply
    python scripts/enrich_works_pipeline.py --apply --allow-prod
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any
from urllib.parse import quote

import httpx
import pymysql
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
LOG = ROOT / "data" / "enrich_works_pipeline.log"
CHECKED_WORKS_FILE = ROOT / "data" / "enrich_works_wikidata_checked.txt"
WD_API = "https://www.wikidata.org/w/api.php"
USER_AGENT = "OSAP-Music-Catalogue/1.0 (https://openmusicrepository.com; contact@openmusicrepository.com)"

_NOTE_MAP_EN = {
    "c": "C", "d": "D", "e": "E", "f": "F", "g": "G", "a": "A", "b": "B", "h": "B",
    "do": "C", "re": "D", "ré": "D", "mi": "E", "fa": "F", "sol": "G", "la": "A", "si": "B",
}
_ACC_MAP = {
    "": "",
    "#": "♯", "♯": "♯", "sharp": "♯", "-sharp": "♯", " sharp": "♯",
    "sostenido": "♯", "dièse": "♯", "is": "♯",
    "b": "♭", "♭": "♭", "flat": "♭", "-flat": "♭", " flat": "♭",
    "bemol": "♭", "bémol": "♭", "es": "♭",
}
_KEY_EN_RE = re.compile(
    r"\b(?:in|en)\s+([A-Ga-g])(?:\s*[-]?\s*(flat|sharp|♭|♯|#))?\s+(major|minor)\b",
    re.IGNORECASE,
)
_KEY_ES_FR_RE = re.compile(
    r"\b(?:en|in)\s+(do|re|r[eé]|mi|fa|sol|la|si)(?:\s+(bemol|b[eé]mol|sostenido|di[eè]se))?\s+(mayor|menor|majeur|mineur)\b",
    re.IGNORECASE,
)


def _extract_musical_key(title: str | None) -> str | None:
    if not title:
        return None
    m = _KEY_EN_RE.search(title)
    if m:
        note = _NOTE_MAP_EN.get(m.group(1).lower())
        acc = _ACC_MAP.get((m.group(2) or "").strip().lower(), "")
        mode = m.group(3).lower()
        if note:
            return f"{note}{acc} {mode}"
    m2 = _KEY_ES_FR_RE.search(title)
    if m2:
        note = _NOTE_MAP_EN.get(m2.group(1).lower())
        acc = _ACC_MAP.get((m2.group(2) or "").strip().lower(), "")
        raw_mode = m2.group(3).lower()
        mode = "major" if raw_mode in ("mayor", "majeur") else "minor"
        if note:
            return f"{note}{acc} {mode}"
    return None


def _backfill_musical_key(
    conn: pymysql.Connection, *, do_apply: bool, batch_size: int
) -> tuple[int, int]:
    """Extrae `works_musical_key` desde el título cuando está vacío (sin modificar el título)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, COALESCE(NULLIF(TRIM(works_title), ''), works_song_name) AS title
            FROM works
            WHERE (works_musical_key IS NULL OR TRIM(works_musical_key) = '')
              AND (works_title IS NOT NULL OR works_song_name IS NOT NULL)
            """
        )
        updates: list[tuple[str, str]] = []
        for row in cur.fetchall():
            extracted = _extract_musical_key(row["title"])
            if extracted:
                updates.append((extracted, str(row["id"])))
        applied = 0
        if do_apply and updates:
            step = max(100, int(batch_size))
            for start in range(0, len(updates), step):
                chunk = updates[start : start + step]
                cur.executemany(
                    "UPDATE works SET works_musical_key = %s "
                    "WHERE id = %s AND (works_musical_key IS NULL OR TRIM(works_musical_key) = '')",
                    chunk,
                )
                conn.commit()
                applied += len(chunk)
        return len(updates), applied


def _log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _is_production_host() -> bool:
    return Path("/home/ocw/openmusicrepository.com/osap-storage").exists()


def _backfill_instrumentation(
    conn: pymysql.Connection, *, do_apply: bool, batch_size: int
) -> tuple[int, int, int, int]:
    """Rellena `works.works_instrumentation` desde `work_instruments` y `work_ensembles`."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) AS tot, "
            "SUM(works_instrumentation IS NOT NULL AND TRIM(works_instrumentation) <> '') AS filled "
            "FROM works"
        )
        stats = cur.fetchone()
        total_works = int(stats["tot"] or 0)
        before_filled = int(stats["filled"] or 0)

        # Instrumentos por obra (solo obras con works_instrumentation vacío)
        cur.execute(
            """
            SELECT wi.works_id AS wid,
                   COALESCE(NULLIF(TRIM(i.name_es), ''), NULLIF(TRIM(i.name_en), ''), i.code) AS label,
                   COALESCE(wi.work_instruments_quantity, 1) AS qty,
                   COALESCE(i.sort, 9999) AS ord
            FROM work_instruments wi
            JOIN works w ON w.id = wi.works_id
            JOIN instruments i ON i.id = wi.instruments_id
            WHERE w.works_instrumentation IS NULL OR TRIM(w.works_instrumentation) = ''
            ORDER BY wi.works_id, ord, label
            """
        )
        by_work: dict[str, list[str]] = {}
        for row in cur.fetchall():
            wid = str(row["wid"])
            label = str(row["label"] or "").strip()
            if not label:
                continue
            qty = int(row["qty"] or 1)
            piece = f"{qty} {label}" if qty > 1 else label
            lst = by_work.setdefault(wid, [])
            if piece not in lst:
                lst.append(piece)

        # Conjuntos/ensembles por obra
        cur.execute(
            """
            SELECT we.works_id AS wid,
                   COALESCE(NULLIF(TRIM(e.ensembles_name), ''), e.ensembles_code) AS label
            FROM work_ensembles we
            JOIN works w ON w.id = we.works_id
            JOIN ensembles e ON e.id = we.ensembles_id
            WHERE w.works_instrumentation IS NULL OR TRIM(w.works_instrumentation) = ''
            ORDER BY we.works_id, label
            """
        )
        for row in cur.fetchall():
            wid = str(row["wid"])
            label = str(row["label"] or "").strip()
            if not label:
                continue
            lst = by_work.setdefault(wid, [])
            if label not in lst:
                lst.insert(0, label)

        updates = [(", ".join(parts)[:500], wid) for wid, parts in by_work.items() if parts]
        applied = 0
        if do_apply and updates:
            step = max(100, int(batch_size))
            for start in range(0, len(updates), step):
                chunk = updates[start : start + step]
                cur.executemany(
                    "UPDATE works SET works_instrumentation = %s "
                    "WHERE id = %s AND (works_instrumentation IS NULL OR TRIM(works_instrumentation) = '')",
                    chunk,
                )
                conn.commit()
                applied += len(chunk)

        return len(updates), applied, before_filled + (applied if do_apply else len(updates)), total_works


def _wd_entity_ids(claims: dict[str, Any], prop: str) -> list[str]:
    out: list[str] = []
    for item in claims.get(prop) or []:
        qid = (
            item.get("mainsnak", {})
            .get("datavalue", {})
            .get("value", {})
            .get("id")
        )
        if isinstance(qid, str) and qid.startswith("Q"):
            out.append(qid)
    return out


def _wd_year(claims: dict[str, Any], prop: str) -> int | None:
    for item in claims.get(prop) or []:
        time_val = (
            item.get("mainsnak", {})
            .get("datavalue", {})
            .get("value", {})
            .get("time")
        )
        if isinstance(time_val, str):
            m = re.match(r"^[+-]?0*(\d{3,4})-", time_val)
            if m:
                y = int(m.group(1))
                if 800 <= y <= 2100:
                    return y
    return None


def _wd_string(claims: dict[str, Any], prop: str) -> str | None:
    for item in claims.get(prop) or []:
        val = item.get("mainsnak", {}).get("datavalue", {}).get("value")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _fetch_work_wikipedia_summary(
    client: httpx.Client,
    *,
    es_title: str | None,
    en_title: str | None,
    fallback_desc: str | None,
) -> str | None:
    for lang, title in (("es", es_title), ("en", en_title)):
        if not title:
            continue
        url = f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{quote(title.replace(' ', '_'), safe='')}"
        try:
            r = client.get(url)
            if r.status_code == 200:
                data = r.json()
                if data.get("type") == "disambiguation":
                    continue
                extract = str(data.get("extract") or "").strip()
                if len(extract) >= 40:
                    return extract[:1500]
        except Exception:
            continue
    if fallback_desc and len(fallback_desc) >= 12:
        return fallback_desc[:500]
    return None


def _lookup_wikidata_work(
    client: httpx.Client, title: str, composer_name: str, composer_qid: str
) -> dict[str, Any] | None:
    for query in (f"{title} {composer_name}", title):
        r = client.get(
            WD_API,
            params={
                "action": "wbsearchentities",
                "search": query[:140],
                "language": "en",
                "type": "item",
                "limit": 5,
                "format": "json",
            },
        )
        if r.status_code != 200:
            continue
        hits = r.json().get("search") or []
        qids = [h["id"] for h in hits if isinstance(h, dict) and h.get("id")]
        if not qids:
            continue
        r2 = client.get(
            WD_API,
            params={
                "action": "wbgetentities",
                "ids": "|".join(qids),
                "props": "claims|descriptions|sitelinks",
                "languages": "es|en",
                "sitefilter": "eswiki|enwiki",
                "format": "json",
            },
        )
        if r2.status_code != 200:
            continue
        entities = r2.json().get("entities") or {}
        for qid in qids:
            ent = entities.get(qid) or {}
            claims = ent.get("claims") or {}
            # Validación estricta: P86 (compositor) debe coincidir exactamente con el QID del compositor
            if composer_qid not in _wd_entity_ids(claims, "P86"):
                continue
            year = _wd_year(claims, "P571") or _wd_year(claims, "P1191")
            catalogue = _wd_string(claims, "P528")
            sitelinks = ent.get("sitelinks") or {}
            es_title = (sitelinks.get("eswiki") or {}).get("title")
            en_title = (sitelinks.get("enwiki") or {}).get("title")
            descriptions = ent.get("descriptions") or {}
            wd_desc = (
                str((descriptions.get("es") or {}).get("value") or "").strip()
                or str((descriptions.get("en") or {}).get("value") or "").strip()
                or None
            )
            return {
                "qid": qid,
                "year": year,
                "catalogue": catalogue,
                "es_title": es_title,
                "en_title": en_title,
                "wd_desc": wd_desc,
            }
    return None


def _enrich_works_wikidata(
    conn: pymysql.Connection, *, do_apply: bool, limit: int, sleep_s: float
) -> tuple[int, int, int, int, int]:
    """Enriquece `works_year`, `works_catalogue` y `works_description` desde Wikidata/Wikipedia."""
    if limit <= 0:
        return 0, 0, 0, 0, 0
    checked: set[str] = set()
    if CHECKED_WORKS_FILE.exists():
        checked = {
            line.strip()
            for line in CHECKED_WORKS_FILE.read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT w.id,
                   COALESCE(NULLIF(TRIM(w.works_title), ''), w.works_song_name) AS title,
                   w.works_year, w.works_catalogue, w.works_description,
                   MIN(p.persons_name) AS composer_name,
                   MIN(pi.identity_value) AS composer_qid
            FROM works w
            JOIN works_person_roles wpr
              ON wpr.works_person_roles_work_id = w.id AND wpr.works_person_roles_role_id = 1
            JOIN persons p ON p.persons_id = wpr.works_person_roles_person_id
            JOIN persons_identity pi
              ON pi.persons_id = p.persons_id AND pi.identity_type = 'wikidata_qid'
            WHERE pi.identity_value LIKE 'Q%%'
              AND w.works_title IS NOT NULL AND TRIM(w.works_title) <> ''
              AND (
                w.works_description IS NULL OR TRIM(w.works_description) = ''
                OR w.works_year IS NULL OR TRIM(CAST(w.works_year AS CHAR)) = ''
                OR w.works_catalogue IS NULL OR TRIM(w.works_catalogue) = ''
              )
            GROUP BY w.id, title, w.works_year, w.works_catalogue, w.works_description
            ORDER BY (w.works_catalogue IS NOT NULL AND TRIM(w.works_catalogue) <> '') DESC,
                     w.id ASC
            LIMIT %s
            """,
            (max(5000, limit + len(checked) + 1000),),
        )
        candidates = [r for r in cur.fetchall() if str(r["id"]) not in checked][:limit]

        consulted = 0
        matched = 0
        upd_year = 0
        upd_cat = 0
        upd_desc = 0
        newly_checked: list[str] = []
        with httpx.Client(timeout=15.0, headers={"User-Agent": USER_AGENT}) as client:
            for row in candidates:
                wid = str(row["id"])
                title = str(row["title"] or "").strip()
                composer_name = str(row["composer_name"] or "").strip()
                composer_qid = str(row["composer_qid"] or "").strip()
                if not title or not composer_qid:
                    continue
                consulted += 1
                newly_checked.append(wid)
                info = _lookup_wikidata_work(client, title, composer_name, composer_qid)
                if info:
                    matched += 1
                    sets: list[str] = []
                    vals: list[Any] = []
                    if not str(row.get("works_year") or "").strip() and info.get("year") is not None:
                        sets.append("works_year = %s")
                        vals.append(str(info["year"]))
                        upd_year += 1
                    if not str(row.get("works_catalogue") or "").strip() and info.get("catalogue"):
                        sets.append("works_catalogue = %s")
                        vals.append(str(info["catalogue"])[:120])
                        upd_cat += 1
                    if not str(row.get("works_description") or "").strip():
                        desc = _fetch_work_wikipedia_summary(
                            client,
                            es_title=info.get("es_title"),
                            en_title=info.get("en_title"),
                            fallback_desc=info.get("wd_desc"),
                        )
                        if desc:
                            sets.append("works_description = %s")
                            vals.append(desc)
                            upd_desc += 1
                    if do_apply and sets:
                        vals.append(wid)
                        cur.execute(
                            f"UPDATE works SET {', '.join(sets)} WHERE id = %s",
                            tuple(vals),
                        )
                        conn.commit()
                if sleep_s > 0:
                    time.sleep(sleep_s)

        if do_apply and newly_checked:
            CHECKED_WORKS_FILE.parent.mkdir(parents=True, exist_ok=True)
            with CHECKED_WORKS_FILE.open("a", encoding="utf-8") as fh:
                for wid in newly_checked:
                    fh.write(wid + "\n")
        return consulted, matched, upd_year, upd_cat, upd_desc


def main() -> int:
    parser = argparse.ArgumentParser(description="Pipeline unificado de enriquecimiento de obras")
    parser.add_argument("--config", default=str(ROOT / "config.yaml"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-prod", action="store_true")
    parser.add_argument("--batch-size", type=int, default=5000)
    parser.add_argument("--wikidata-limit", type=int, default=200)
    parser.add_argument("--sleep", type=float, default=0.15)
    args = parser.parse_args()

    do_apply = bool(args.apply and not args.dry_run)
    if do_apply and _is_production_host() and not args.allow_prod:
        _log("error: entorno de producción detectado; usa --allow-prod")
        return 2

    # 0. Paso de limpieza determinista de títulos (MARC21, autor pegado, subtítulo, tonalidad)
    clean_titles_script = SCRIPTS / "clean_works_titles.py"
    if clean_titles_script.exists():
        clean_cmd = [sys.executable, str(clean_titles_script)]
        if do_apply:
            clean_cmd.append("--apply")
            if args.allow_prod:
                clean_cmd.append("--allow-prod")
        else:
            clean_cmd.append("--dry-run")
        clean_res = subprocess.run(clean_cmd, cwd=ROOT, text=True)
        if clean_res.returncode != 0:
            _log(f"warn: clean_works_titles.py devolvió {clean_res.returncode}")

    # 1. Paso de épocas
    epoch_cmd = [sys.executable, str(SCRIPTS / "backfill_works_epoch.py"), "--config", args.config]
    if do_apply:
        epoch_cmd.append("--apply")
        if args.allow_prod:
            epoch_cmd.append("--allow-prod")
    else:
        epoch_cmd.append("--dry-run")
    res = subprocess.run(epoch_cmd, cwd=ROOT, text=True)
    if res.returncode != 0:
        _log(f"error: backfill_works_epoch.py devolvió {res.returncode}")
        return res.returncode

    # 2. Paso de instrumentación desde tablas enlazadas
    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))["db"]
    conn = pymysql.connect(
        host=cfg["host"],
        port=int(cfg.get("port", 3306)),
        user=cfg["user"],
        password=cfg["password"],
        database=cfg["name"],
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )
    try:
        resolved, applied, after_filled, total_works = _backfill_instrumentation(
            conn, do_apply=do_apply, batch_size=args.batch_size
        )
        keys_resolved, keys_applied = _backfill_musical_key(
            conn, do_apply=do_apply, batch_size=args.batch_size
        )
        wd_cons, wd_match, wd_year, wd_cat, wd_desc = _enrich_works_wikidata(
            conn, do_apply=do_apply, limit=args.wikidata_limit, sleep_s=args.sleep
        )
        mode = "APPLY" if do_apply else "DRY-RUN"
        pct = 100.0 * after_filled / total_works if total_works else 0.0
        _log(
            f"ok ({mode}): instrumentation resueltas={resolved} actualizadas={applied} "
            f"cobertura_instr={after_filled}/{total_works} ({pct:.1f}%) "
            f"musical_key resueltas={keys_resolved} actualizadas={keys_applied} "
            f"wikidata_works consultadas={wd_cons} coincidencias={wd_match} "
            f"(year=+{wd_year}, cat=+{wd_cat}, desc=+{wd_desc})"
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
