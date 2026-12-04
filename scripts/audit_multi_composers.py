"""Audita las obras con más de un compositor (rol 1).

Salida: informe CSV + resumen de causas.
- duplicado_exacto: dos personas con el mismo nombre normalizado.
- fuente_o_transcriptor: "transcribed by", "tome", "sung by", "arranger"...
- nombre_concatenado: un nombre contiene a otro compositor del mismo work.
- atribucion_conflictiva: obra ANONIMA/TRADICIONAL/VARIOS con varios autores.

Opcionalmente aplica solo duplicados exactos y fuentes/transcriptores, sin tocar
coautorías legítimas ni fusionar personas.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

import pymysql
import yaml
from pymysql.cursors import DictCursor

ROOT = Path(__file__).resolve().parent.parent
SOURCE_RE = re.compile(
    r"(?i)(transcribed by|sung by|scottish tome|arranger|arranged by|\bpage \d|"
    r"anged from|composer field|from barrett|folksong collection|recueil|"
    r"http|www\.)"
)
EXACT = re.compile(r"[^a-z0-9]+")


def norm(value: str) -> str:
    text = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    return EXACT.sub(" ", text.casefold()).strip()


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


def load(conn: pymysql.Connection) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT w.id AS work_id, w.works_title AS title, w.works_attr_type AS attr, "
            "p.persons_id AS person_id, p.persons_name AS name, p.persons_visible AS visible, "
            "(SELECT COUNT(*) FROM works_person_roles x "
            " WHERE x.works_person_roles_person_id=p.persons_id "
            " AND x.works_person_roles_role_id=1) AS person_works "
            "FROM works w JOIN works_person_roles r "
            " ON r.works_person_roles_work_id=w.id AND r.works_person_roles_role_id=1 "
            "JOIN persons p ON p.persons_id=r.works_person_roles_person_id "
            "ORDER BY w.id, p.persons_name"
        )
        rows = [dict(row) for row in cur.fetchall()]
    by_work: dict[int, list[dict]] = defaultdict(list)
    for row in rows:
        by_work[int(row["work_id"])].append(row)
    return [
        {
            "work_id": work_id,
            "title": roles[0]["title"],
            "attr": roles[0]["attr"],
            "roles": roles,
        }
        for work_id, roles in by_work.items()
        if len({role["person_id"] for role in roles}) > 1
    ]


def audit(works: list[dict]) -> tuple[list[dict], Counter]:
    out: list[dict] = []
    summary: Counter = Counter()
    for work in works:
        roles = work["roles"]
        names = [str(role["name"] or "") for role in roles]
        normalized = [norm(name) for name in names]
        flags: list[str] = []
        if len(set(normalized)) < len(normalized):
            flags.append("duplicado_exacto")
        if any(SOURCE_RE.search(name) for name in names):
            flags.append("fuente_o_transcriptor")
        for i, name in enumerate(normalized):
            if len(name) < 5:
                continue
            for j, other in enumerate(normalized):
                if i != j and other and f" {other} " in f" {name} ":
                    flags.append("nombre_concatenado")
                    break
        if str(work["attr"] or "").upper() in {"ANONIMA", "TRADICIONAL", "VARIOS", "DESCONOCIDO"}:
            flags.append("atribucion_conflictiva")
        for flag in flags or ["multi_legitimo"]:
            summary[flag] += 1
        out.append({**work, "names": names, "flags": ",".join(flags) or "multi_legitimo"})
    return out, summary


def apply_exact(conn: pymysql.Connection, works: list[dict]) -> int:
    removed = 0
    with conn.cursor() as cur:
        for work in works:
            groups: dict[str, list[dict]] = defaultdict(list)
            for role in work["roles"]:
                groups[norm(str(role["name"] or ""))].append(role)
            for roles in groups.values():
                if len(roles) < 2:
                    continue
                keep = sorted(
                    roles,
                    key=lambda role: (int(role["visible"] or 0), int(role["person_works"] or 0)),
                    reverse=True,
                )[0]
                for role in roles:
                    if role["person_id"] == keep["person_id"]:
                        continue
                    cur.execute(
                        "DELETE FROM works_person_roles WHERE works_person_roles_work_id=%s "
                        "AND works_person_roles_person_id=%s AND works_person_roles_role_id=1",
                        (work["work_id"], role["person_id"]),
                    )
                    removed += 1
    conn.commit()
    return removed


def apply_source(conn: pymysql.Connection, works: list[dict]) -> int:
    removed = 0
    with conn.cursor() as cur:
        for work in works:
            if len(work["roles"]) < 2:
                continue
            for role in work["roles"]:
                if not SOURCE_RE.search(str(role["name"] or "")):
                    continue
                if sum(1 for r in work["roles"] if not SOURCE_RE.search(str(r["name"] or ""))) < 1:
                    continue
                cur.execute(
                    "DELETE FROM works_person_roles WHERE works_person_roles_work_id=%s "
                    "AND works_person_roles_person_id=%s AND works_person_roles_role_id=1",
                    (work["work_id"], role["person_id"]),
                )
                removed += 1
    conn.commit()
    return removed


def apply_covered(conn: pymysql.Connection, works: list[dict]) -> int:
    """Elimina el rol resumen que contiene a los demás o el alias contenido.

    - Si un nombre contiene a dos o más roles del mismo work, es un resumen
      concatenado: se elimina y quedan los autores individuales.
    - Si solo hay dos y uno contiene al otro, se conserva el de más obras.
    No borra el último rol de una obra.
    """
    removed = 0
    with conn.cursor() as cur:
        for work in works:
            roles = work["roles"]
            if len(roles) < 2:
                continue
            target = None
            for role in roles:
                name = f" {norm(str(role['name'] or ''))} "
                others = [other for other in roles if other["person_id"] != role["person_id"]]
                contained = [
                    other
                    for other in others
                    if len(norm(str(other["name"] or ""))) >= 4
                    and f" {norm(str(other['name'] or ''))} " in name
                ]
                if len(contained) >= 2:
                    target = role
                    break
                if len(contained) == 1 and len(others) == 1:
                    other = contained[0]
                    keep = max(
                        (role, other),
                        key=lambda item: (
                            int(item["visible"] or 0),
                            int(item["person_works"] or 0),
                        ),
                    )
                    target = other if keep is role else role
                    break
            if target is None:
                continue
            cur.execute(
                "DELETE FROM works_person_roles WHERE works_person_roles_work_id=%s "
                "AND works_person_roles_person_id=%s AND works_person_roles_role_id=1",
                (work["work_id"], target["person_id"]),
            )
            removed += 1
    conn.commit()
    return removed


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply-exact", action="store_true")
    ap.add_argument("--apply-source", action="store_true")
    ap.add_argument("--apply-covered", action="store_true")
    ap.add_argument("--allow-prod", action="store_true")
    args = ap.parse_args()
    if (args.apply_exact or args.apply_source or args.apply_covered) and not args.allow_prod:
        raise SystemExit("Para aplicar usa --allow-prod")
    conn = connect()
    try:
        works = load(conn)
        audited, summary = audit(works)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        out = ROOT / "var" / f"multi_composer_audit_{stamp}.csv"
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(
                handle, fieldnames=["work_id", "title", "attr", "names", "flags"]
            )
            writer.writeheader()
            for row in audited:
                writer.writerow(
                    {
                        "work_id": row["work_id"],
                        "title": row["title"],
                        "attr": row["attr"],
                        "names": " | ".join(row["names"]),
                        "flags": row["flags"],
                    }
                )
        report = {
            "works": len(audited),
            "summary": dict(summary),
            "csv": str(out),
        }
        if args.apply_exact:
            report["exact_removed"] = apply_exact(conn, audited)
        if args.apply_source:
            report["source_removed"] = apply_source(conn, audited)
        if args.apply_covered:
            report["covered_removed"] = apply_covered(conn, audited)
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        conn.close()


if __name__ == "__main__":
    main()

