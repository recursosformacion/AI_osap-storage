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

import pymysql
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
LOG = ROOT / "data" / "enrich_works_pipeline.log"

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


def main() -> int:
    parser = argparse.ArgumentParser(description="Pipeline unificado de enriquecimiento de obras")
    parser.add_argument("--config", default=str(ROOT / "config.yaml"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-prod", action="store_true")
    parser.add_argument("--batch-size", type=int, default=5000)
    args = parser.parse_args()

    do_apply = bool(args.apply and not args.dry_run)
    if do_apply and _is_production_host() and not args.allow_prod:
        _log("error: entorno de producción detectado; usa --allow-prod")
        return 2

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
        mode = "APPLY" if do_apply else "DRY-RUN"
        pct = 100.0 * after_filled / total_works if total_works else 0.0
        _log(
            f"ok ({mode}): instrumentation resueltas={resolved} actualizadas={applied} "
            f"cobertura_instr={after_filled}/{total_works} ({pct:.1f}%) "
            f"musical_key resueltas={keys_resolved} actualizadas={keys_applied}"
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
