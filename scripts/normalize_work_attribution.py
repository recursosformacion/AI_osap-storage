"""Normaliza compositores placeholder y atribuciones de obras.

Detecta personas usadas como compositoras con nombres que no son identidades
reales (`Anonymous`, `anon`, `Trad`, `Traditional`, `Various`, `desconocido`...)
y las sustituye por el atributo canónico de la obra:

- anónimo/anon/desconocido -> ANONIMA o DESCONOCIDO
- trad/traditional/tradicional -> TRADICIONAL
- various -> VARIOS

Si la obra conserva un compositor real, solo se elimina el vínculo placeholder.
Si no le queda ninguno, se actualiza `works.works_attr_type` cuando está vacío o
es un placeholder; los conflictos se dejan intactos y se informan.

Por defecto es un dry-run: escribe el informe/backup en `var/` pero no modifica
la base de datos. Para aplicar hace falta `--apply --allow-prod` explícitamente.

Uso:
    .venv\\Scripts\\python.exe scripts/normalize_work_attribution.py
    .venv\\Scripts\\python.exe scripts/normalize_work_attribution.py --apply --allow-prod
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from infrastructure.config import PROJECT_ROOT, Settings  # noqa: E402
from infrastructure.db.connection import Database  # noqa: E402

PLACEHOLDER_MAP = {
    "anonymous": "ANONIMA",
    "anon": "ANONIMA",
    "anon.": "ANONIMA",
    "anónimo": "ANONIMA",
    "anonimo": "ANONIMA",
    "desconocido": "DESCONOCIDO",
    "desconocida": "DESCONOCIDO",
    "composer": "DESCONOCIDO",
    "composer unknown": "DESCONOCIDO",
    "unknown composer": "DESCONOCIDO",
    "trad": "TRADICIONAL",
    "trad.": "TRADICIONAL",
    "traditional": "TRADICIONAL",
    "tradicional": "TRADICIONAL",
    "volksweise / autor unbekannt": "TRADICIONAL",
    "various": "VARIOS",
}
PLACEHOLDER_PATTERNS = (
    (
        re.compile(
            r"\burheber unbekannt|\bautor unbekannt|\bunknown composer\b|"
            r"\bcomposer unknown\b",
            re.I,
        ),
        "DESCONOCIDO",
    ),
    (
        re.compile(
            r"\bkomponist unbekannt\b|\bunknown\b|\bvarrious\b|"
            r"\btranscribed from oral tradition\b|^composer\b",
            re.I,
        ),
        "DESCONOCIDO",
    ),
    (re.compile(r"\banonymous\b|\banónim|\banonim|\banon\b|\banonymus\b", re.I), "ANONIMA"),
    (
        re.compile(
            r"\btraditional\b|\btradicional\b|\btraditionell\b|\btraditionnel\b|"
            r"\btraditioneel\b|\btraditoineel\b|\bvolksweise\b|\bfolk (?:songs?|music)\b|"
            r"\btrad\.?\b",
            re.I,
        ),
        "TRADICIONAL",
    ),
    (re.compile(r"\bvarious\b", re.I), "VARIOS"),
)
CANONICAL_ATTRS = {"ANONIMA", "TRADICIONAL", "DESCONOCIDO", "VARIOS", "POPULAR"}
PRIORITY = {"TRADICIONAL": 3, "ANONIMA": 2, "DESCONOCIDO": 1, "VARIOS": 0}


def _attr_for(names: list[str]) -> str | None:
    values: list[str] = []
    for name in names:
        clean = name.strip().casefold().strip(" .,'\"")
        value = PLACEHOLDER_MAP.get(clean)
        if value is None:
            for pattern, candidate in PLACEHOLDER_PATTERNS:
                if pattern.search(name):
                    value = candidate
                    break
        if value:
            values.append(value)
    return max(values, key=lambda value: PRIORITY.get(value, -1)) if values else None


def _placeholders(count: int) -> str:
    return ", ".join(["%s"] * count)


async def run(db_name: str, *, apply: bool, allow_prod: bool) -> None:
    if apply and not allow_prod:
        raise SystemExit("Para aplicar cambios usa --apply --allow-prod de forma explícita.")

    base = Settings()  # type: ignore[call-arg]
    db = Database(base.model_copy(update={"db_name": db_name}))
    await db.connect()

    async with db.transaction() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT p.persons_id, p.persons_name, r.works_person_roles_id AS role_id, "
            "r.works_person_roles_work_id AS work_id "
            "FROM persons p JOIN works_person_roles r "
            "  ON r.works_person_roles_person_id = p.persons_id "
            "WHERE r.works_person_roles_role_id = 1 "
            "AND LOWER(p.persons_name) REGEXP "
            "'anonym|anon|trad|various|unknown|unbekannt|volksweise|folk|composer|"
            "desconoc|autor|urheber'"
        )
        links = [dict(row) for row in await cur.fetchall()]
        if not links:
            print("No hay compositores placeholder.")
            return

        by_work: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for link in links:
            by_work[int(link["work_id"])].append(link)
        work_ids = sorted(by_work)
        work_ph = _placeholders(len(work_ids))
        await cur.execute(
            "SELECT r.works_person_roles_work_id AS work_id, p.persons_id, p.persons_name "
            "FROM works_person_roles r JOIN persons p "
            "  ON p.persons_id = r.works_person_roles_person_id "
            "WHERE r.works_person_roles_role_id = 1 "
            f"AND r.works_person_roles_work_id IN ({work_ph})",
            work_ids,
        )
        all_roles: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for row in await cur.fetchall():
            all_roles[int(row["work_id"])].append(dict(row))
        await cur.execute(
            f"SELECT id, works_attr_type FROM works WHERE id IN ({work_ph})", work_ids
        )
        attrs = {int(row["id"]): row["works_attr_type"] for row in await cur.fetchall()}

        placeholder_ids = {str(link["persons_id"]) for link in links}
        decisions: list[dict[str, Any]] = []
        summary = Counter()
        for work_id in work_ids:
            placeholder_roles = by_work[work_id]
            real = [
                row
                for row in all_roles.get(work_id, [])
                if str(row["persons_id"]) not in placeholder_ids
                and str(row["persons_name"] or "").strip()
            ]
            proposed = _attr_for([str(link["persons_name"]) for link in placeholder_roles])
            current = attrs.get(work_id)
            summary["works_placeholder"] += 1
            if proposed is None:
                summary["unclassified_placeholder_works"] += 1
                decisions.append(
                    {
                        "work_id": work_id,
                        "role_ids": [int(link["role_id"]) for link in placeholder_roles],
                        "placeholder_names": [link["persons_name"] for link in placeholder_roles],
                        "current_attr": current,
                        "proposed_attr": None,
                        "action": "skip_unclassified",
                        "real_composers": [row["persons_name"] for row in real],
                    }
                )
                continue
            if real:
                summary["works_with_real_composer"] += 1
                action = "remove_placeholder_keep_composer"
            else:
                summary["works_only_placeholder"] += 1
                if current is None or not str(current).strip() or (
                    str(current).strip().upper() not in CANONICAL_ATTRS
                ):
                    action = "remove_and_set_attr"
                    summary["attr_updates"] += 1
                else:
                    action = "remove_keep_attr"
                    summary["attr_kept"] += 1
            decisions.append(
                {
                    "work_id": work_id,
                    "role_ids": [int(link["role_id"]) for link in placeholder_roles],
                    "placeholder_names": [link["persons_name"] for link in placeholder_roles],
                    "current_attr": current,
                    "proposed_attr": proposed,
                    "action": action,
                    "real_composers": [row["persons_name"] for row in real],
                }
            )

        await cur.execute(
            "SELECT w.id, w.works_title AS title, w.works_catalogue AS catalogue, "
            "w.works_attr_type AS attribution, "
            "COALESCE(w.works_attribution_note, '') AS note, "
            "COALESCE(w.works_source_url, '') AS source_url, "
            "(SELECT GROUP_CONCAT(p.persons_name ORDER BY p.persons_name SEPARATOR ', ') "
            " FROM works_person_roles r JOIN persons p "
            " ON p.persons_id = r.works_person_roles_person_id "
            " WHERE r.works_person_roles_work_id = w.id "
            " AND r.works_person_roles_role_id = 1) AS composer "
            "FROM works w "
            "WHERE UPPER(TRIM(COALESCE(w.works_attr_type, ''))) = 'DESCONOCIDO' "
            "OR (NOT EXISTS (SELECT 1 FROM works_person_roles r "
            "  WHERE r.works_person_roles_work_id = w.id "
            "  AND r.works_person_roles_role_id = 1) "
            "  AND (w.works_attr_type IS NULL OR TRIM(w.works_attr_type) = '')) "
            "ORDER BY w.id"
        )
        research_queue = [dict(row) for row in await cur.fetchall()]
        unclassified = {
            decision["work_id"]
            for decision in decisions
            if decision["action"] == "skip_unclassified"
        }
        queued = {int(row["id"]) for row in research_queue}
        pending = sorted(unclassified - queued)
        if pending:
            pending_ph = _placeholders(len(pending))
            await cur.execute(
                "SELECT w.id, w.works_title AS title, w.works_catalogue AS catalogue, "
                "w.works_attr_type AS attribution, "
                "COALESCE(w.works_attribution_note, '') AS note, "
                "COALESCE(w.works_source_url, '') AS source_url, "
                "(SELECT GROUP_CONCAT(p.persons_name ORDER BY p.persons_name SEPARATOR ', ') "
                " FROM works_person_roles r JOIN persons p "
                " ON p.persons_id = r.works_person_roles_person_id "
                " WHERE r.works_person_roles_work_id = w.id "
                " AND r.works_person_roles_role_id = 1) AS composer "
                f"FROM works w WHERE w.id IN ({pending_ph}) ORDER BY w.id",
                pending,
            )
            research_queue.extend(dict(row) for row in await cur.fetchall())
        queue_path = (
            PROJECT_ROOT
            / "var"
            / f"work_attribution_research_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.csv"
        )
        with queue_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=["id", "title", "catalogue", "attribution", "composer", "note", "source_url"],
            )
            writer.writeheader()
            writer.writerows(research_queue)

        report = {
            "generated_at": datetime.now(UTC).isoformat(),
            "database": db_name,
            "applied": apply,
            "placeholder_persons": len(placeholder_ids),
            "placeholder_roles": len(links),
            "works": len(work_ids),
            "summary": dict(summary),
            "research_queue": len(research_queue),
            "research_queue_csv": str(queue_path),
            "samples": decisions[:50],
            "backup_links": links,
            "backup_attrs": attrs,
        }
        backup_path = (
            PROJECT_ROOT
            / "var"
            / f"normalize_work_attribution_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
        )
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        print(
            {
                "placeholder_persons": len(placeholder_ids),
                "placeholder_roles": len(links),
                "works": len(work_ids),
                "research_queue": len(research_queue),
                **dict(summary),
                "backup": str(backup_path),
                "queue_csv": str(queue_path),
            }
        )
        if not apply:
            print("DRY-RUN: no se ha modificado la base de datos.")
            return

        role_ids = [
            role_id
            for decision in decisions
            if decision["action"] != "skip_unclassified"
            for role_id in decision["role_ids"]
        ]
        role_ph = _placeholders(len(role_ids))
        await cur.execute(
            f"DELETE FROM works_person_roles WHERE works_person_roles_id IN ({role_ph})",
            role_ids,
        )
        updates = [
            (decision["proposed_attr"], decision["work_id"])
            for decision in decisions
            if decision["action"] == "remove_and_set_attr" and decision["proposed_attr"]
        ]
        if updates:
            await cur.executemany(
                "UPDATE works SET works_attr_type = %s "
                "WHERE id = %s AND (works_attr_type IS NULL OR TRIM(works_attr_type) = '' "
                "OR UPPER(TRIM(works_attr_type)) NOT IN "
                "('ANONIMA','TRADICIONAL','DESCONOCIDO','VARIOS','POPULAR'))",
                updates,
            )
        print(f"Aplicado: {len(role_ids)} vínculos eliminados, {len(updates)} atributos.")

    await db.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default="osap_storage")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--allow-prod", action="store_true")
    args = ap.parse_args()
    asyncio.run(run(args.db, apply=args.apply, allow_prod=args.allow_prod))


if __name__ == "__main__":
    main()
