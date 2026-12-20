"""Pipeline diario unificado de enriquecimiento de PERSONAS (determinista + Wikidata).

Pasos:
  1. Determinista (BD local):
     - Sincroniza `persons_nationality` <-> `persons_biography_nationality` si falta uno.
     - Deriva `persons_biography_era` desde `persons_birth_year`/`persons_death_year` si falta.
  2. Wikidata (lote diario acotado, respetuoso con rate-limit):
     - Toma compositores visibles sin `persons_nationality` o sin `persons_image_url`
       (priorizando los que tienen más obras) no consultados previamente.
     - Valida humano (P31=Q5) y coincidencia de año de nacimiento/muerte si existe en BD.
     - Completa SOLO campos vacíos: `persons_nationality` (P27), `persons_image_url` (P18
       Wikimedia Commons), `persons_birth_year` (P569) y `persons_death_year` (P570).

Uso:
    python scripts/enrich_persons_pipeline.py --dry-run --wikidata-limit 10
    python scripts/enrich_persons_pipeline.py --apply --wikidata-limit 150
    python scripts/enrich_persons_pipeline.py --apply --allow-prod --wikidata-limit 150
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
LOG = ROOT / "data" / "enrich_persons_pipeline.log"
CHECKED_FILE = ROOT / "data" / "enrich_persons_wikidata_checked.txt"
WD_API = "https://www.wikidata.org/w/api.php"
USER_AGENT = "OSAP-Music-Catalogue/1.0 (https://openmusicrepository.com; contact@openmusicrepository.com)"

ERA_BY_EPOCH = {
    1: "Música Antigua",
    2: "Edad Media",
    3: "Renacimiento",
    4: "Barroco",
    5: "Clasicismo",
    6: "Romanticismo",
    7: "Siglo XX",
}


def _log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _is_production_host() -> bool:
    return Path("/home/ocw/openmusicrepository.com/osap-storage").exists()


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


def _era_from_dates(birth: Any, death: Any) -> str | None:
    b = _parse_year(birth)
    d = _parse_year(death)
    y: int | None = None
    if b is not None and d is not None and d >= b:
        y = (b + d) // 2
    elif b is not None:
        y = b + 30
    elif d is not None:
        y = d - 25
    if y is None:
        return None
    if y < 476:
        return ERA_BY_EPOCH[1]
    if y < 1450:
        return ERA_BY_EPOCH[2]
    if y < 1600:
        return ERA_BY_EPOCH[3]
    if y < 1750:
        return ERA_BY_EPOCH[4]
    if y < 1820:
        return ERA_BY_EPOCH[5]
    if y < 1900:
        return ERA_BY_EPOCH[6]
    return ERA_BY_EPOCH[7]


def _wd_year(claims: dict[str, Any], prop: str) -> int | None:
    items = claims.get(prop) or []
    for item in items:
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
                if 1 <= y <= 2100:
                    return y
    return None


def _wd_entity_ids(claims: dict[str, Any], prop: str) -> list[str]:
    out: list[str] = []
    for item in claims.get(prop) or []:
        qid = item.get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("id")
        if isinstance(qid, str):
            out.append(qid)
    return out


def _wd_string(claims: dict[str, Any], prop: str) -> str | None:
    for item in claims.get(prop) or []:
        val = item.get("mainsnak", {}).get("datavalue", {}).get("value")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _resolve_country_label(client: httpx.Client, qid: str, cache: dict[str, str | None]) -> str | None:
    if qid in cache:
        return cache[qid]
    try:
        r = client.get(
            WD_API,
            params={"action": "wbgetentities", "ids": qid, "props": "labels", "languages": "es|en", "format": "json"},
        )
        ent = (r.json().get("entities") or {}).get(qid) or {}
        labels = ent.get("labels") or {}
        label = (labels.get("es") or labels.get("en") or {}).get("value")
        cache[qid] = str(label).strip() if label else None
    except Exception:
        cache[qid] = None
    return cache[qid]


def _lookup_wikidata_person(
    client: httpx.Client,
    name: str,
    known_birth: int | None,
    known_death: int | None,
    country_cache: dict[str, str | None],
) -> dict[str, Any] | None:
    r = client.get(
        WD_API,
        params={
            "action": "wbsearchentities",
            "search": name,
            "language": "en",
            "type": "item",
            "limit": 5,
            "format": "json",
        },
    )
    if r.status_code != 200:
        return None
    hits = r.json().get("search") or []
    qids = [h["id"] for h in hits if isinstance(h, dict) and h.get("id")]
    if not qids:
        return None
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
        return None
    entities = r2.json().get("entities") or {}
    # Q5 = human; music occupations: Q36834 composer, Q639669 musician, Q158852 conductor, Q177220 singer, Q486748 pianist, Q765778 organist
    music_occ = {"Q36834", "Q639669", "Q158852", "Q177220", "Q486748", "Q765778", "Q1259917", "Q855091"}
    for qid in qids:
        ent = entities.get(qid) or {}
        claims = ent.get("claims") or {}
        if "Q5" not in _wd_entity_ids(claims, "P31"):
            continue
        wd_b = _wd_year(claims, "P569")
        wd_d = _wd_year(claims, "P570")
        # Si ya conocemos nacimiento/muerte, exigir coherencia (±2 años)
        if known_birth is not None and wd_b is not None and abs(known_birth - wd_b) > 2:
            continue
        if known_death is not None and wd_d is not None and abs(known_death - wd_d) > 2:
            continue
        occs = set(_wd_entity_ids(claims, "P106"))
        desc_text = " ".join(
            str((ent.get("descriptions") or {}).get(lang, {}).get("value") or "").lower()
            for lang in ("es", "en")
        )
        is_musical = bool(occs & music_occ) or any(
            k in desc_text for k in ("compos", "music", "músic", "organist", "pianist", "violin", "conductor", "cantor")
        )
        if not is_musical and known_birth is None and known_death is None:
            continue

        nat_qids = _wd_entity_ids(claims, "P27")
        nationality = _resolve_country_label(client, nat_qids[0], country_cache) if nat_qids else None
        img_name = _wd_string(claims, "P18")
        image_url = (
            f"https://commons.wikimedia.org/wiki/Special:FilePath/{quote(img_name.replace(' ', '_'))}?width=400"
            if img_name
            else None
        )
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
            "birth_year": wd_b,
            "death_year": wd_d,
            "nationality": nationality,
            "image_url": image_url,
            "es_title": es_title,
            "en_title": en_title,
            "wd_desc": wd_desc,
        }
    return None


def _fetch_wikipedia_summary(
    client: httpx.Client,
    *,
    es_title: str | None,
    en_title: str | None,
    fallback_desc: str | None,
) -> str | None:
    """Obtiene un resumen biográfico verificado de Wikipedia (es -> en) o descripción de Wikidata."""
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Pipeline unificado de enriquecimiento de personas")
    parser.add_argument("--config", default=str(ROOT / "config.yaml"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-prod", action="store_true")
    parser.add_argument("--wikidata-limit", type=int, default=150)
    parser.add_argument("--sleep", type=float, default=0.15)
    parser.add_argument("--recheck-missing-bio", action="store_true")
    args = parser.parse_args()

    do_apply = bool(args.apply and not args.dry_run)
    if do_apply and _is_production_host() and not args.allow_prod:
        _log("error: entorno de producción detectado; usa --allow-prod")
        return 2

    # 0. Paso de limpieza determinista de nombres y promoción de ocultos verificados
    clean_persons_script = ROOT / "scripts" / "clean_persons_names.py"
    if clean_persons_script.exists():
        clean_cmd = [sys.executable, str(clean_persons_script)]
        if do_apply:
            clean_cmd.append("--apply")
            if args.allow_prod:
                clean_cmd.append("--allow-prod")
        else:
            clean_cmd.append("--dry-run")
        clean_res = subprocess.run(clean_cmd, cwd=ROOT, text=True)
        if clean_res.returncode != 0:
            _log(f"warn: clean_persons_names.py devolvió {clean_res.returncode}")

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
        det_nat = 0
        det_era = 0
        with conn.cursor() as cur:
            # 1a. Sincronizar nationality <-> biography_nationality
            if do_apply:
                cur.execute(
                    "UPDATE persons SET persons_nationality = persons_biography_nationality "
                    "WHERE (persons_nationality IS NULL OR TRIM(persons_nationality) = '') "
                    "AND persons_biography_nationality IS NOT NULL AND TRIM(persons_biography_nationality) <> ''"
                )
                det_nat += cur.rowcount
                conn.commit()
            # 1b. Derivar persons_biography_era desde fechas cuando falta
            cur.execute(
                "SELECT persons_id, persons_birth_year, persons_death_year FROM persons "
                "WHERE persons_visible = 1 "
                "AND (persons_biography_era IS NULL OR TRIM(persons_biography_era) = '') "
                "AND (persons_birth_year IS NOT NULL OR persons_death_year IS NOT NULL)"
            )
            era_updates = []
            for row in cur.fetchall():
                era = _era_from_dates(row["persons_birth_year"], row["persons_death_year"])
                if era:
                    era_updates.append((era, str(row["persons_id"])))
            if do_apply and era_updates:
                cur.executemany(
                    "UPDATE persons SET persons_biography_era = %s WHERE persons_id = %s",
                    era_updates,
                )
                conn.commit()
                det_era = len(era_updates)
            else:
                det_era = len(era_updates)

            # 2. Lote Wikidata (priorizando compositores visibles con más obras)
            checked: set[str] = set()
            if CHECKED_FILE.exists():
                checked = {
                    line.strip()
                    for line in CHECKED_FILE.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                }

            wd_limit = max(0, int(args.wikidata_limit))
            wd_checked_now = 0
            wd_matched = 0
            wd_nat = 0
            wd_img = 0
            wd_dates = 0
            wd_bio = 0
            wd_qid = 0

            if wd_limit > 0:
                cur.execute(
                    """
                    SELECT p.persons_id, p.persons_name, p.persons_birth_year, p.persons_death_year,
                           p.persons_nationality, p.persons_image_url, p.persons_biography_summary,
                           p.persons_review_status,
                           COALESCE(wc.wcount, 0) AS wcount
                    FROM persons p
                    LEFT JOIN (
                      SELECT works_person_roles_person_id AS pid, COUNT(*) AS wcount
                      FROM works_person_roles
                      WHERE works_person_roles_role_id = 1
                      GROUP BY works_person_roles_person_id
                    ) wc ON wc.pid = p.persons_id
                    WHERE p.persons_visible = 1
                      AND p.persons_status = 'active'
                      AND (
                        p.persons_nationality IS NULL OR TRIM(p.persons_nationality) = ''
                        OR p.persons_image_url IS NULL OR TRIM(p.persons_image_url) = ''
                        OR p.persons_biography_summary IS NULL OR TRIM(p.persons_biography_summary) = ''
                      )
                    ORDER BY wcount DESC, p.persons_id ASC
                    LIMIT %s
                    """,
                    (wd_limit + len(checked) + 200,),
                )
                candidates = [
                    r for r in cur.fetchall()
                    if (
                        str(r["persons_id"]) not in checked
                        or (
                            args.recheck_missing_bio
                            and not str(r.get("persons_biography_summary") or "").strip()
                        )
                    )
                ][:wd_limit]

                country_cache: dict[str, str | None] = {}
                newly_checked: list[str] = []
                with httpx.Client(timeout=15.0, headers={"User-Agent": USER_AGENT}) as client:
                    for row in candidates:
                        pid = str(row["persons_id"])
                        name = str(row["persons_name"] or "").strip()
                        if not name:
                            continue
                        wd_checked_now += 1
                        newly_checked.append(pid)
                        kb = _parse_year(row["persons_birth_year"])
                        kd = _parse_year(row["persons_death_year"])
                        info = _lookup_wikidata_person(client, name, kb, kd, country_cache)
                        if info:
                            wd_matched += 1
                            sets: list[str] = []
                            vals: list[Any] = []
                            if (not row["persons_nationality"]) and info["nationality"]:
                                sets.append("persons_nationality = %s")
                                vals.append(info["nationality"][:120])
                                wd_nat += 1
                            if (not row["persons_image_url"]) and info["image_url"]:
                                sets.append("persons_image_url = %s")
                                vals.append(info["image_url"][:500])
                                wd_img += 1
                            if kb is None and info["birth_year"] is not None:
                                sets.append("persons_birth_year = %s")
                                vals.append(info["birth_year"])
                                wd_dates += 1
                            if kd is None and info["death_year"] is not None:
                                sets.append("persons_death_year = %s")
                                vals.append(info["death_year"])
                                wd_dates += 1
                            if not str(row.get("persons_biography_summary") or "").strip():
                                bio = _fetch_wikipedia_summary(
                                    client,
                                    es_title=info.get("es_title"),
                                    en_title=info.get("en_title"),
                                    fallback_desc=info.get("wd_desc"),
                                )
                                if bio:
                                    sets.append("persons_biography_summary = %s")
                                    vals.append(bio)
                                    wd_bio += 1
                            if info.get("qid") and str(row.get("persons_review_status") or "").startswith("not_reviewed"):
                                sets.append("persons_review_status = 'reviewed'")
                                sets.append("persons_reviewed_at = COALESCE(persons_reviewed_at, NOW(6))")
                            if do_apply and sets:
                                vals.append(pid)
                                cur.execute(
                                    f"UPDATE persons SET {', '.join(sets)} WHERE persons_id = %s",
                                    tuple(vals),
                                )
                            if do_apply and info.get("qid"):
                                try:
                                    cur.execute(
                                        "INSERT IGNORE INTO persons_identity (persons_id, identity_type, identity_value) "
                                        "VALUES (%s, 'wikidata_qid', %s)",
                                        (pid, str(info["qid"])),
                                    )
                                    if cur.rowcount > 0:
                                        wd_qid += 1
                                except Exception:
                                    pass
                            if do_apply:
                                conn.commit()
                        if args.sleep > 0:
                            time.sleep(args.sleep)

                if do_apply and newly_checked:
                    CHECKED_FILE.parent.mkdir(parents=True, exist_ok=True)
                    with CHECKED_FILE.open("a", encoding="utf-8") as fh:
                        for pid in newly_checked:
                            fh.write(pid + "\n")

        # Paso 3: separación de fichas compuestas (co-autores / roles pegados) y fusión de duplicados
        split_script = ROOT / "scripts" / "split_compound_persons.py"
        if split_script.exists():
            cmd_split = [sys.executable, str(split_script)]
            if do_apply:
                cmd_split.append("--apply")
                if _is_production_host():
                    cmd_split.append("--allow-prod")
            proc_split = subprocess.run(
                cmd_split, capture_output=True, text=True, encoding="utf-8", errors="replace"
            )
            if proc_split.returncode != 0:
                _log(
                    f"warn: split_compound_persons rc={proc_split.returncode}: "
                    f"{(proc_split.stderr or proc_split.stdout).strip()[:200]}"
                )

        dups_merged = 0
        cleanup_script = ROOT / "scripts" / "cleanup_person_duplicates.py"
        if cleanup_script.exists():
            cmd = [sys.executable, str(cleanup_script)]
            if do_apply:
                cmd.append("--apply")
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if proc.returncode == 0:
                m_app = re.search(r"APLICADO:\s*(\d+)\s+personas fusionadas", proc.stdout)
                m_dry = re.search(r"miembros AUTO=(\d+)", proc.stdout)
                if m_app:
                    dups_merged = int(m_app.group(1))
                elif m_dry:
                    dups_merged = int(m_dry.group(1))
            else:
                _log(f"warn: cleanup_person_duplicates rc={proc.returncode}: {(proc.stderr or proc.stdout).strip()[:200]}")

        mode = "APPLY" if do_apply else "DRY-RUN"
        _log(
            f"ok ({mode}): det_nat={det_nat} det_era={det_era} "
            f"wikidata_consultados={wd_checked_now} coincidencias={wd_matched} "
            f"(nat=+{wd_nat}, img=+{wd_img}, fechas=+{wd_dates}, bio=+{wd_bio}, qid=+{wd_qid}) dups_auto={dups_merged}"
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
