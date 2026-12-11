"""Enriquecimiento determinista rápido de metadatos para obras de fuentes abiertas.

Opera sobre `osap_storage.works` (`works_origin NOT IN ('IMSLP','PDMX','CPDL')`) rellenando
SOLO campos vacíos/NULL:
  1. `works_instrumentation`: extrae la plantilla instrumental/vocal de títulos bibliográficos
     en español, catalán, inglés y francés (p. ej. "para piano", "para canto y piano",
     "para guitarra", "per a cor", "for voice and piano", "string quartet", etc.).
  2. `works_year`: extrae años explícitos entre paréntesis/corchetes `(1874, ...)` o `[1920]`.
  3. `works_epoch_id`: deriva la época (2..7) desde `works_year` o, en su defecto, desde
     `persons_birth_year`/`persons_death_year` del compositor enlazado (rol 1).

Uso:
    .venv/bin/python scripts/enrich_open_works_metadata.py --dry-run
    .venv/bin/python scripts/enrich_open_works_metadata.py --apply --allow-prod
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
from typing import Any

import pymysql
import yaml

ROOT = Path(__file__).resolve().parent.parent

# Patrón para "para ...", "per a ...", "for ...", "pour ..." en títulos bibliográficos
_INST_CLAUSE_RE = re.compile(
    r"(?:[:;,/\(\[]|\s)\b(?:para|per\s+a|for|pour|für)\s+"
    r"([^:;.\[\]\(\)/]{3,75})",
    re.IGNORECASE,
)

# Vocabulario de instrumentos/formaciones que valida que la cláusula extraída es musical
_INST_VALID_RE = re.compile(
    r"\b(piano|pianoforte|guitarra|guitar|canto|voz|voces|voice|voices|coro|cor|choir|chorus|"
    r"viol[ií]n|viola|violonchelo|violoncello|cello|contrabajo|flauta|flute|oboe|clarinete|"
    r"clarinet|fagot|bassoon|trompa|horn|trompeta|trumpet|tromb[oó]n|tuba|arpa|harp|"
    r"[oó]rgano|organ|clave|harpsichord|banda|orquesta|orchestra|rondalla|bandurria|la[uú]d|"
    r"mandolina|acorde[oó]n|saxof[oó]n|cuarteto|quartet|tr[ií]o|quinteto|quintet|d[uú]o|duet|"
    r"soprano|mezzo|alto|contralto|tenor|bar[ií]tono|bajo|bass|satb|ssa|ttbb|tiple|cobla|"
    r"chirim[ií]a|dulzaina|txistu|gaita|armonio|harmonium|celesta|percusi[oó]n)\b",
    re.IGNORECASE,
)

_YEAR_PAREN_RE = re.compile(r"[\(\[]\s*(?:ca?\.?\s*)?(1[4-9]\d{2}|20[0-2]\d)\b")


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


def extract_instrumentation(title: str, origin: str) -> str | None:
    for m in _INST_CLAUSE_RE.finditer(title or ""):
        cand = re.sub(r"\s+", " ", m.group(1)).strip(" ,;.-")
        if _INST_VALID_RE.search(cand):
            return cand[:120]
    # Orígenes corales conocidos si no se extrajo nada del título
    if origin in ("CRIM_CHORAL", "JRP_CHORAL"):
        return "Coro a capella"
    if origin == "OPENSCORE":
        return "Voz y piano"
    return None


def extract_year(title: str) -> int | None:
    m = _YEAR_PAREN_RE.search(title or "")
    if m:
        yr = int(m.group(1))
        if 1400 <= yr <= 2025:
            return yr
    return None


def year_to_epoch(year: int | None) -> int | None:
    if year is None:
        return None
    if year < 1450:
        return 2
    if year < 1600:
        return 3
    if year < 1750:
        return 4
    if year < 1820:
        return 5
    if year < 1900:
        return 6
    return 7


def person_years_to_epoch(birth: Any, death: Any) -> int | None:
    b = int(birth) if str(birth or "").strip().isdigit() else None
    d = int(death) if str(death or "").strip().isdigit() else None
    if b and d:
        ref = (b + d) // 2
    elif b:
        ref = b + 35
    elif d:
        ref = d - 20
    else:
        return None
    return year_to_epoch(ref)


def run(args: argparse.Namespace) -> int:
    db_cfg = load_db_config(args.db)
    if args.apply and db_cfg["database"] == "osap_storage" and not args.allow_prod:
        print("ERROR: --apply sobre osap_storage requiere --allow-prod", file=sys.stderr)
        return 2

    conn = pymysql.connect(**db_cfg)
    cur = conn.cursor()
    print(f"Conectado a {db_cfg['database']} ({'APPLY' if args.apply else 'DRY-RUN'})")

    cur.execute(
        "SELECT w.id, w.works_origin, w.works_title, w.works_instrumentation, "
        "w.works_year, w.works_epoch_id, "
        "MIN(p.persons_birth_year) AS birth_year, MIN(p.persons_death_year) AS death_year "
        "FROM works w "
        "LEFT JOIN works_person_roles r ON r.works_person_roles_work_id = w.id AND r.works_person_roles_role_id = 1 "
        "LEFT JOIN persons p ON p.persons_id = r.works_person_roles_person_id "
        "WHERE w.works_origin IS NOT NULL "
        "AND w.works_origin NOT IN ('IMSLP', 'PDMX', 'CPDL') "
        "GROUP BY w.id"
    )
    rows = cur.fetchall()
    print(f"Obras de fuentes abiertas leídas: {len(rows):,}", flush=True)

    updates: list[tuple[Any, Any, Any, int]] = []
    n_inst = n_year = n_epoch = 0
    for r in rows:
        title = r["works_title"] or ""
        origin = r["works_origin"] or ""

        inst = (r["works_instrumentation"] or "").strip() or None
        if not inst:
            inst = extract_instrumentation(title, origin)
            if inst:
                n_inst += 1

        yr = r["works_year"]
        if yr is None:
            yr = extract_year(title)
            if yr is not None:
                n_year += 1

        ep = r["works_epoch_id"]
        if ep is None:
            ep = year_to_epoch(int(yr) if str(yr or "").isdigit() else None)
            if ep is None:
                ep = person_years_to_epoch(r["birth_year"], r["death_year"])
            if ep is not None:
                n_epoch += 1

        if (
            (inst and not (r["works_instrumentation"] or "").strip())
            or (yr is not None and r["works_year"] is None)
            or (ep is not None and r["works_epoch_id"] is None)
        ):
            updates.append((inst, yr, ep, int(r["id"])))

    print("\n================ RESUMEN ENRIQUECIMIENTO OBRAS ABIERTAS ================")
    print(f"Obras a actualizar       : {len(updates):,}")
    print(f"  + instrumentación      : {n_inst:,}")
    print(f"  + año de obra          : {n_year:,}")
    print(f"  + época (epoch_id)     : {n_epoch:,}")

    if not args.apply:
        conn.close()
        return 0

    for i in range(0, len(updates), 2000):
        chunk = updates[i : i + 2000]
        cur.executemany(
            "UPDATE works SET "
            "works_instrumentation = COALESCE(NULLIF(works_instrumentation, ''), %s), "
            "works_year = COALESCE(works_year, %s), "
            "works_epoch_id = COALESCE(works_epoch_id, %s) "
            "WHERE id = %s",
            chunk,
        )
        conn.commit()
    print("OK: metadatos de obras abiertas aplicados en producción.")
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
