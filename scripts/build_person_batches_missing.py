"""Genera lotes de personas visibles a las que les falta información.

Selecciona personas con obra como compositor y sin resumen, nacionalidad o
imagen, priorizando las que tienen más obras. Escribe el formato que consume
`persons_ai_runner.py` (`data/json_personas_lote_NNN.json`).

Uso:
    .venv/bin/python scripts/build_person_batches_missing.py --limit 200
    .venv/bin/python scripts/build_person_batches_missing.py --limit 2000 --min-works 5
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pymysql
import yaml
from pymysql.cursors import DictCursor

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
BATCH = 20


def _db():
    conf = (yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}).get("db") or {}
    return pymysql.connect(
        host=conf.get("host", "127.0.0.1"),
        port=int(conf.get("port", 3306)),
        user=conf.get("user"),
        password=conf.get("password"),
        database=conf.get("name"),
        charset="utf8mb4",
        cursorclass=DictCursor,
    )


def _next_batch_number() -> int:
    numbers = []
    for path in DATA.glob("json_personas_lote_*.json"):
        try:
            numbers.append(int(path.stem.rsplit("_", 1)[1]))
        except ValueError:
            continue
    return max(numbers, default=0) + 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--limit", type=int, default=200, help="número de personas a exportar")
    ap.add_argument("--min-works", type=int, default=1)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--offset", type=int, default=0)
    args = ap.parse_args()

    DATA.mkdir(parents=True, exist_ok=True)
    conn = _db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.persons_id, p.persons_name, p.persons_givenname,
                       p.persons_familyname, p.persons_sortname,
                       p.persons_birth_year, p.persons_death_year,
                       p.persons_reviewed_at, p.persons_biography_summary,
                       p.persons_biography_era, p.persons_biography_references,
                       p.persons_image_url,
                       COUNT(DISTINCT r.works_person_roles_work_id) AS works_count
                FROM persons p
                JOIN works_person_roles r
                  ON r.works_person_roles_person_id = p.persons_id
                 AND r.works_person_roles_role_id = 1
                WHERE p.persons_visible = 1
                  AND TRIM(COALESCE(p.persons_name, '')) <> ''
                  AND (
                       TRIM(COALESCE(p.persons_biography_summary, '')) = ''
                       OR TRIM(COALESCE(p.persons_nationality, '')) = ''
                       OR TRIM(COALESCE(p.persons_image_url, '')) = ''
                  )
                GROUP BY p.persons_id
                HAVING works_count >= %s
                ORDER BY works_count DESC, p.persons_name
                LIMIT %s OFFSET %s
                """,
                (args.min_works, args.limit, args.offset),
            )
            rows = [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()

    if not rows:
        print("No hay personas pendientes con ese filtro.")
        return 0

    n = args.start or _next_batch_number()
    written = 0
    for start in range(0, len(rows), BATCH):
        chunk = rows[start:start + BATCH]
        for row in chunk:
            row.pop("works_count", None)
        path = DATA / f"json_personas_lote_{n:03d}.json"
        if path.exists():
            raise SystemExit(f"Ya existe {path}; usa --start con otro número")
        path.write_text(json.dumps(chunk, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"{path.name}: {len(chunk)} personas")
        written += 1
        n += 1
    print(f"lotes escritos: {written}; personas: {len(rows)}; desde lote {args.start or 'auto'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


