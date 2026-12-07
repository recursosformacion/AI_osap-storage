"""Relleno determinista e idempotente de `works.works_epoch_id` (sin IA).

Deriva la época musical (tabla `epochs`, IDs 1..7) únicamente para obras con
`works_epoch_id IS NULL`, en tres niveles estrictos de prioridad:
  1. Año de la obra (`works_year`, o media de `works_year_from`..`works_year_to`).
  2. Época biográfica del compositor (`persons.persons_biography_era`, rol 1).
  3. Vida activa del compositor (`persons_birth_year` / `persons_death_year`).

Uso:
    python scripts/backfill_works_epoch.py --dry-run
    python scripts/backfill_works_epoch.py --apply
    python scripts/backfill_works_epoch.py --apply --allow-prod
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
import time
import unicodedata
from typing import Any

import pymysql
import yaml

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "data" / "backfill_works_epoch.log"


def _log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _norm(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", stripped).strip().lower()


def epoch_from_year(year: int | None) -> int | None:
    if year is None or year < 1 or year > 2100:
        return None
    if year < 476:
        return 1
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


def epoch_from_era_text(raw: str | None) -> int | None:
    if not raw:
        return None
    s = _norm(str(raw))
    if not s:
        return None
    if s in {"1", "2", "3", "4", "5", "6", "7"}:
        return int(s)
    # Ordenado de más específico a más general
    if any(k in s for k in ("prehist", "antigua", "ancient", "antiquity")):
        return 1
    if any(k in s for k in ("edad media", "medieval", "middle ages", "ars nova", "gregorian")):
        return 2
    if any(k in s for k in ("renacim", "renaissance", "siglo xvi", "16th")):
        return 3
    if any(k in s for k in ("barroc", "baroque", "siglo xvii", "17th")):
        return 4
    if any(k in s for k in ("clasic", "classical", "galant", "siglo xviii", "18th")):
        return 5
    # Transición XIX-XX o XX/XXI → 7 si explícitamente contemporáneo/XX/XXI; si es XIX/Romántico → 6
    if any(k in s for k in ("siglo xxi", "21st", "contempor", "modern", "impresion", "impression", "siglo xx", "20th")):
        return 7
    if any(k in s for k in ("romantic", "siglo xix", "19th")):
        return 6
    return None


def _parse_year(val: Any) -> int | None:
    if val is None:
        return None
    if isinstance(val, int):
        return val if 1 <= val <= 2100 else None
    m = re.search(r"\b(\d{3,4})\b", str(val))
    if not m:
        return None
    y = int(m.group(1))
    return y if 1 <= y <= 2100 else None


def epoch_from_lifespan(birth: Any, death: Any) -> int | None:
    b = _parse_year(birth)
    d = _parse_year(death)
    if b is not None and d is not None and d >= b:
        return epoch_from_year((b + d) // 2)
    if b is not None:
        return epoch_from_year(b + 30)
    if d is not None:
        return epoch_from_year(d - 25)
    return None


def _is_production_host() -> bool:
    return Path("/home/ocw/openmusicrepository.com/osap-storage").exists()


def main() -> int:
    parser = argparse.ArgumentParser(description="Relleno determinista de works.works_epoch_id")
    parser.add_argument("--config", default=str(ROOT / "config.yaml"))
    parser.add_argument("--apply", action="store_true", help="Aplica los cambios (por defecto dry-run)")
    parser.add_argument("--dry-run", action="store_true", help="Solo calcula y muestra resumen")
    parser.add_argument("--allow-prod", action="store_true", help="Permite escribir en producción")
    parser.add_argument("--batch-size", type=int, default=5000)
    args = parser.parse_args()

    do_apply = bool(args.apply and not args.dry_run)
    if do_apply and _is_production_host() and not args.allow_prod:
        _log("error: entorno de producción detectado; usa --allow-prod para aplicar cambios")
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
            cur.execute("SELECT COUNT(*) AS tot, SUM(works_epoch_id IS NOT NULL) AS with_ep FROM works")
            before = cur.fetchone()
            total_works = int(before["tot"] or 0)
            before_with = int(before["with_ep"] or 0)

            # Cargar compositores (role_id = 1) una sola vez en memoria: mapa person_id -> (era_epoch, life_epoch)
            cur.execute(
                "SELECT persons_id, persons_biography_era, persons_birth_year, persons_death_year FROM persons"
            )
            person_epochs: dict[str, tuple[int | None, int | None]] = {}
            for row in cur.fetchall():
                pid = str(row["persons_id"])
                era_ep = epoch_from_era_text(row["persons_biography_era"])
                life_ep = epoch_from_lifespan(row["persons_birth_year"], row["persons_death_year"])
                if era_ep is not None or life_ep is not None:
                    person_epochs[pid] = (era_ep, life_ep)

            # Mapa work_id -> primer composer person_id (ordenado por works_person_roles_order)
            cur.execute(
                "SELECT works_person_roles_work_id AS wid, works_person_roles_person_id AS pid "
                "FROM works_person_roles WHERE works_person_roles_role_id = 1 "
                "ORDER BY works_person_roles_work_id, works_person_roles_order"
            )
            work_composer: dict[str, str] = {}
            for row in cur.fetchall():
                wid = str(row["wid"])
                if wid not in work_composer:
                    work_composer[wid] = str(row["pid"])

            # Recorrer obras sin época
            cur.execute(
                "SELECT id, works_origin, works_year, works_year_from, works_year_to "
                "FROM works WHERE works_epoch_id IS NULL"
            )
            missing_rows = cur.fetchall()

            updates: list[tuple[int, str]] = []
            by_source = {"work_year": 0, "composer_era": 0, "composer_lifespan": 0}
            by_origin: dict[str, int] = {}
            unresolved = 0

            for row in missing_rows:
                wid = str(row["id"])
                ep: int | None = None
                src: str | None = None

                # Tier 1: año de la obra
                y = _parse_year(row["works_year"])
                yf = _parse_year(row["works_year_from"])
                yt = _parse_year(row["works_year_to"])
                if y is None and yf is not None and yt is not None:
                    y = (yf + yt) // 2
                elif y is None and yf is not None:
                    y = yf
                ep = epoch_from_year(y)
                if ep is not None:
                    src = "work_year"

                # Tier 2 y 3: época/vida del compositor
                if ep is None:
                    pid = work_composer.get(wid)
                    if pid is not None and pid in person_epochs:
                        era_ep, life_ep = person_epochs[pid]
                        if era_ep is not None:
                            ep = era_ep
                            src = "composer_era"
                        elif life_ep is not None:
                            ep = life_ep
                            src = "composer_lifespan"

                if ep is not None and src is not None:
                    updates.append((ep, wid))
                    by_source[src] += 1
                    origin = str(row["works_origin"] or "OTHER")
                    by_origin[origin] = by_origin.get(origin, 0) + 1
                else:
                    unresolved += 1

            applied = 0
            if do_apply and updates:
                step = max(100, int(args.batch_size))
                for start in range(0, len(updates), step):
                    chunk = updates[start : start + step]
                    cur.executemany(
                        "UPDATE works SET works_epoch_id = %s WHERE id = %s AND works_epoch_id IS NULL",
                        chunk,
                    )
                    conn.commit()
                    applied += len(chunk)

            after_with = before_with + (applied if do_apply else len(updates))
            mode = "APPLY" if do_apply else "DRY-RUN"
            origin_str = " ".join(f"{k}={v}" for k, v in sorted(by_origin.items()))
            _log(
                f"ok ({mode}): candidatas={len(missing_rows)} resueltas={len(updates)} "
                f"actualizadas={applied} sin_resolver={unresolved} "
                f"(work_year={by_source['work_year']}, composer_era={by_source['composer_era']}, "
                f"composer_lifespan={by_source['composer_lifespan']}) "
                f"por_origen=[{origin_str}] "
                f"cobertura={before_with}/{total_works} ({100.0*before_with/total_works if total_works else 0:.1f}%) "
                f"-> {after_with}/{total_works} ({100.0*after_with/total_works if total_works else 0:.1f}%)"
            )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
