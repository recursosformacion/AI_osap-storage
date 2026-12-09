"""Limpieza segura de personas huérfanas (0 referencias) y ruido de importación.

Acciones:
  1. Reasigna casos conocidos de ruido tradicional (p. ej. "A B bars" -> "St Patrick's Day in The Morning"
     como TRADITIONAL) para liberar el registro corrupto.
  2. Oculta (`persons_visible = 0`) registros visibles vacíos cuyo nombre es ruido obvio de importación
     (p. ej. "A B bars", "aka ...", "OPB ...", "arr. ...", etc.).
  3. Elimina físicamente personas huérfanas a las que NO apunta ninguna tabla funcional
     (`works_person_roles`, `representation_persons`, `work_attribution_audit`,
      `work_ai_review_relations`, `work_person_ai_proposals`, `import_person_parse`).

Uso:
    python scripts/cleanup_orphan_and_noise_persons.py --dry-run
    python scripts/cleanup_orphan_and_noise_persons.py --apply
    python scripts/cleanup_orphan_and_noise_persons.py --apply --allow-prod
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import pymysql
import yaml

ROOT = Path(__file__).resolve().parent.parent

_NOISE_PATTERNS = [
    re.compile(r"^\s*[A-Za-z]\s+[A-Za-z]\s+bars\s*$", re.IGNORECASE),
    re.compile(r"\b(?:bars|measures|bpm)\s*$", re.IGNORECASE),
    re.compile(r"^\s*(?:aka|opb|arr\.?|arranged\s+by|transcribed\s+by|untitled|n/a)\b", re.IGNORECASE),
    re.compile(r"^[^A-Za-zÀ-ÿ]*$"),
]

_REF_TABLES = [
    ("works_person_roles", "works_person_roles_person_id"),
    ("representation_persons", "representation_persons_person_id"),
    ("work_attribution_audit", "person_id"),
    ("work_ai_review_relations", "person_id"),
    ("work_person_ai_proposals", "candidate_person_id"),
    ("import_person_parse", "person_id"),
]


def _is_production_host() -> bool:
    return Path("/home/ocw/openmusicrepository.com/osap-storage").exists()


def _is_noise_name(name: str | None) -> bool:
    s = (name or "").strip()
    if len(s) < 2:
        return True
    return any(p.search(s) for p in _NOISE_PATTERNS)


def main() -> int:
    parser = argparse.ArgumentParser(description="Limpia personas huérfanas y ruido de importación")
    parser.add_argument("--config", default=str(ROOT / "config.yaml"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-prod", action="store_true")
    args = parser.parse_args()

    do_apply = bool(args.apply and not args.dry_run)
    if do_apply and _is_production_host() and not args.allow_prod:
        print("error: entorno de producción detectado; usa --allow-prod")
        return 2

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
        with conn.cursor() as cur:
            # 1. Corregir "A B bars" -> "St Patrick's Day in The Morning" como Tradicional
            cur.execute("SELECT persons_id FROM persons WHERE persons_name = 'A B bars'")
            ab_rows = cur.fetchall()
            ab_fixed = 0
            for row in ab_rows:
                ab_pid = row["persons_id"]
                cur.execute(
                    "SELECT works_person_roles_work_id AS wid FROM works_person_roles "
                    "WHERE works_person_roles_person_id = %s",
                    (ab_pid,),
                )
                wids = [r["wid"] for r in cur.fetchall()]
                if wids:
                    ab_fixed += len(wids)
                    if do_apply:
                        cur.execute(
                            "DELETE FROM works_person_roles WHERE works_person_roles_person_id = %s",
                            (ab_pid,),
                        )
                        for wid in wids:
                            cur.execute(
                                "UPDATE works SET works_attribution_type = 'TRADITIONAL' WHERE id = %s",
                                (wid,),
                            )
                        conn.commit()

            # 2. Detectar ruido obvio en personas visibles vacías
            cur.execute(
                """
                SELECT persons_id, persons_name
                FROM persons
                WHERE persons_visible = 1
                  AND persons_birth_year IS NULL AND persons_death_year IS NULL
                  AND (persons_nationality IS NULL OR TRIM(persons_nationality) = '')
                  AND (persons_biography_summary IS NULL OR TRIM(persons_biography_summary) = '')
                """
            )
            noise_ids = [r["persons_id"] for r in cur.fetchall() if _is_noise_name(r["persons_name"])]
            if do_apply and noise_ids:
                for start in range(0, len(noise_ids), 500):
                    chunk = noise_ids[start : start + 500]
                    placeholders = ",".join(["%s"] * len(chunk))
                    cur.execute(
                        f"UPDATE persons SET persons_visible = 0 WHERE persons_id IN ({placeholders})",
                        tuple(chunk),
                    )
                conn.commit()

            # 3. Detectar personas verdaderamente huérfanas (0 referencias en todas las tablas funcionales)
            cur.execute(
                "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s",
                (cfg["name"],),
            )
            existing_tables = {r["TABLE_NAME"] for r in cur.fetchall()}
            not_exists_clauses = [
                f"NOT EXISTS (SELECT 1 FROM {tbl} t WHERE t.{col} = p.persons_id)"
                for tbl, col in _REF_TABLES
                if tbl in existing_tables
            ]
            where_orphans = " AND ".join(not_exists_clauses)
            cur.execute(f"SELECT p.persons_id FROM persons p WHERE {where_orphans}")
            orphan_ids = [r["persons_id"] for r in cur.fetchall()]

            deleted_orphans = 0
            if do_apply and orphan_ids:
                for start in range(0, len(orphan_ids), 500):
                    chunk = orphan_ids[start : start + 500]
                    placeholders = ",".join(["%s"] * len(chunk))
                    for sat_tbl in ("persons_evidence", "persons_identity"):
                        if sat_tbl in existing_tables:
                            cur.execute(
                                f"DELETE FROM {sat_tbl} WHERE persons_id IN ({placeholders})",
                                tuple(chunk),
                            )
                    cur.execute(
                        f"DELETE FROM persons WHERE persons_id IN ({placeholders})",
                        tuple(chunk),
                    )
                    deleted_orphans += cur.rowcount
                conn.commit()

        mode = "APPLY" if do_apply else "DRY-RUN"
        print(
            f"[{mode}] ab_bars_reassigned={ab_fixed} noise_hidden={len(noise_ids)} "
            f"orphans_found={len(orphan_ids)} orphans_deleted={deleted_orphans}"
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
