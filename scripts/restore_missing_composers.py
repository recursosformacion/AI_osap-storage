"""Restaura compositores de obras que quedaron sin rol tras una clasificación agresiva.

Usa `works_person_import` (nombre original) + `persons`/alias. No crea personas.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pymysql
import yaml
from pymysql.cursors import DictCursor

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from resolve_persons import clean_name, norm  # noqa: E402


def connect() -> pymysql.Connection:
    conf = (yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}).get("db") or {}
    return pymysql.connect(
        host=conf.get("host", "127.0.0.1"),
        port=int(conf.get("port", 3306)),
        user=conf.get("user"),
        password=conf.get("password"),
        database=conf.get("name") or conf.get("database"),
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=False,
    )


def run(apply: bool, allow_prod: bool) -> None:
    if apply and not allow_prod:
        raise SystemExit("Para aplicar usa --apply --allow-prod")
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT w.id AS work_id, i.works_person_import_name AS raw FROM works w "
                "JOIN works_person_import i ON i.works_id=w.id "
                "AND i.works_person_import_role='composer' "
                "WHERE NOT EXISTS (SELECT 1 FROM works_person_roles r "
                " WHERE r.works_person_roles_work_id=w.id "
                " AND r.works_person_roles_role_id=1) "
                "AND (w.works_attr_type IS NULL OR TRIM(w.works_attr_type)='')"
            )
            rows = [dict(row) for row in cur.fetchall()]
            cur.execute("SELECT persons_id, persons_name FROM persons")
            people = [dict(row) for row in cur.fetchall()]
            cur.execute("SELECT person_id, person_aliases_alias FROM persons_aliases")
            aliases = [dict(row) for row in cur.fetchall()]
        by_name: dict[str, str] = {}
        for person in people:
            by_name.setdefault(norm(str(person["persons_name"])), str(person["persons_id"]))
        for alias in aliases:
            by_name.setdefault(norm(str(alias["person_aliases_alias"])), str(alias["person_id"]))
        # Nombres únicos por apellido para variantes abreviadas (C. L. HANON).
        by_last: dict[str, set[str]] = {}
        for person in people:
            tokens = norm(str(person["persons_name"])).split()
            if tokens:
                by_last.setdefault(tokens[-1], set()).add(str(person["persons_id"]))
        metadata: dict[int, list[tuple[int, str, str]]] = {}
        for row in rows:
            work_id = int(row["work_id"])
            raw = str(row["raw"] or "")
            candidates = {raw, clean_name(raw)}
            if " - " in raw:
                candidates.update(part.strip() for part in raw.split(" - "))
            target = None
            for candidate in sorted(candidates, key=len, reverse=True):
                key = norm(candidate)
                if key in by_name:
                    target = by_name[key]
                    break
                tokens = key.split()
                if len(tokens) == 1 and len(tokens[0]) >= 5:
                    matches = by_last.get(tokens[0], set())
                    if len(matches) == 1:
                        target = next(iter(matches))
                        break
            if target:
                metadata.setdefault(work_id, []).append((1, target, raw))
        if apply:
            with conn.cursor() as cur:
                for work_id, links in metadata.items():
                    for role_id, person_id, _raw in links:
                        cur.execute(
                            "INSERT IGNORE INTO works_person_roles "
                            "(works_person_roles_work_id, works_person_roles_person_id, "
                            "works_person_roles_role_id, works_person_roles_order) "
                            "VALUES (%s,%s,%s,0)",
                            (work_id, person_id, role_id),
                        )
            conn.commit()
        print(
            {
                "missing_works": len({int(row['work_id']) for row in rows}),
                "restorable_works": len(metadata),
                "applied": apply,
            }
        )
    finally:
        conn.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--allow-prod", action="store_true")
    args = ap.parse_args()
    run(args.apply, args.allow_prod)

