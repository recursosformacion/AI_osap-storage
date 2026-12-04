"""Clasifica los nombres de compositor restantes que parecen placeholders.

No borra por patrón ciego: pide al modelo que separe autor real, tradicional,
anónimo, varios, fuente/transcriptor o desconocido. Después aplica solo los
casos de confianza alta.

Uso:
    .venv/bin/python scripts/classify_placeholder_composers.py --dry-run
    .venv/bin/python scripts/classify_placeholder_composers.py --apply --allow-prod
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pymysql
import yaml
from pymysql.cursors import DictCursor

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from research_work_attribution import _gemini_json  # noqa: E402

PATTERN = (
    "anonym|anon|trad|various|unknown|unbekannt|volksweise|folk|composer|"
    "desconoc|autor|urheber"
)
PROMPT = """Clasifica cada nombre de compositor de una base de datos musical.
No inventes identidades. Devuelve un array JSON, un objeto por entrada:
{"person_id":"...","action":"composer|traditional|anonymous|various|source|unknown",
 "composers":["nombre canónico"], "confidence":0..1, "reason":"..."}

Reglas:
- composer: hay una persona/compositor identificable, aunque el texto tenga
  años, "Urheber", "Composed by", "Revised", etc. Extrae solo el nombre.
- traditional: melodía/canción/danza folclórica, Volkstanz, folk tune.
- anonymous: Anónimo/Anonymus/Anonymous sin autor.
- various: Various/Arrrious/Varios autores.
- source: es un transcriptor, coleccionista, fuente, URL o nota, no autor.
- unknown: no se puede determinar. No adivines.
No cambies nombres reales como Alessandro Stradella o Charles-Louis Hanon.
"""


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


def load_people(conn: pymysql.Connection) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT p.persons_id AS person_id, p.persons_name AS name, "
            "COUNT(*) AS works FROM works_person_roles r "
            "JOIN persons p ON p.persons_id=r.works_person_roles_person_id "
            "WHERE r.works_person_roles_role_id=1 AND LOWER(p.persons_name) REGEXP %s "
            "GROUP BY p.persons_id,p.persons_name ORDER BY works DESC, p.persons_name",
            (PATTERN,),
        )
        return [dict(row) for row in cur.fetchall()]


def classify(people: list[dict[str, Any]], batch: int = 8) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for start in range(0, len(people), batch):
        chunk = people[start : start + batch]
        prompt = PROMPT + "\n\nEntradas:\n" + json.dumps(chunk, ensure_ascii=False)
        try:
            items = _gemini_json("", prompt)
        except Exception as exc:  # noqa: BLE001
            print("batch error", start, exc)
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            item["person_id"] = str(item.get("person_id") or "")
            if not item["person_id"]:
                continue
            result.append(item)
        print(f"clasificados {len(result)}/{len(people)}")
    return result


def apply(conn: pymysql.Connection, proposals: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"composer": 0, "traditional": 0, "anonymous": 0, "various": 0, "source": 0, "skipped": 0}
    with conn.cursor() as cur:
        for proposal in proposals:
            action = str(proposal.get("action") or "unknown")
            confidence = float(proposal.get("confidence") or 0)
            person_id = str(proposal.get("person_id") or "")
            if confidence < 0.85 or action not in {
                "composer",
                "traditional",
                "anonymous",
                "various",
                "source",
            }:
                counts["skipped"] += 1
                continue
            cur.execute(
                "SELECT works_person_roles_work_id AS work_id FROM works_person_roles "
                "WHERE works_person_roles_person_id=%s AND works_person_roles_role_id=1",
                (person_id,),
            )
            work_ids = [int(row["work_id"]) for row in cur.fetchall()]
            if not work_ids:
                counts["skipped"] += 1
                continue
            if action == "composer":
                names = [str(name).strip() for name in proposal.get("composers") or [] if str(name).strip()]
                if len(names) != 1:
                    counts["skipped"] += 1
                    continue
                cur.execute(
                    "SELECT persons_id FROM persons WHERE LOWER(TRIM(persons_name))=%s "
                    "ORDER BY persons_visible DESC LIMIT 1",
                    (names[0].casefold(),),
                )
                target = cur.fetchone()
                if not target:
                    counts["skipped"] += 1
                    continue
                target_id = target["persons_id"]
                if target_id == person_id:
                    # El nombre ya era el canónico: no borrar el vínculo existente.
                    counts["skipped"] += 1
                    continue
                for work_id in work_ids:
                    cur.execute(
                        "INSERT IGNORE INTO works_person_roles "
                        "(works_person_roles_work_id,works_person_roles_person_id,"
                        "works_person_roles_role_id,works_person_roles_order) VALUES (%s,%s,1,0)",
                        (work_id, target_id),
                    )
                    cur.execute(
                        "DELETE FROM works_person_roles WHERE works_person_roles_work_id=%s "
                        "AND works_person_roles_person_id=%s AND works_person_roles_role_id=1",
                        (work_id, person_id),
                    )
                counts["composer"] += len(work_ids)
            else:
                attr = {
                    "traditional": "TRADICIONAL",
                    "anonymous": "ANONIMA",
                    "various": "VARIOS",
                    "source": "TRADICIONAL",
                }[action]
                cur.execute(
                    "DELETE FROM works_person_roles WHERE works_person_roles_person_id=%s "
                    "AND works_person_roles_role_id=1",
                    (person_id,),
                )
                for work_id in work_ids:
                    cur.execute(
                        " SELECT 1 FROM works_person_roles WHERE works_person_roles_work_id=%s "
                        "AND works_person_roles_role_id=1 LIMIT 1",
                        (work_id,),
                    )
                    if cur.fetchone():
                        continue
                    cur.execute(
                        "UPDATE works SET works_attr_type=%s, works_attribution_note=%s WHERE id=%s",
                        (attr, "Clasificado desde nombre de autoría", work_id),
                    )
                counts[action] += len(work_ids)
    conn.commit()
    return counts


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--allow-prod", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--proposals", default="")
    args = ap.parse_args()
    if args.apply and not args.allow_prod:
        raise SystemExit("Para aplicar usa --apply --allow-prod")
    conn = connect()
    people = load_people(conn)
    proposals = (
        json.loads(Path(args.proposals).read_text(encoding="utf-8"))
        if args.proposals
        else classify(people)
    )
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out = ROOT / "var" / f"placeholder_classification_{stamp}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(proposals, ensure_ascii=False, indent=2), encoding="utf-8")
    print({"people": len(people), "classified": len(proposals), "report": str(out)})
    if args.apply and not args.dry_run:
        print({"applied": apply(conn, proposals)})
    conn.close()


if __name__ == "__main__":
    main()




