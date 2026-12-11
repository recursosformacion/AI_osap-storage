"""Enriquecimiento masivo por lotes de documentación de personas visibles con Wikidata QID.

Para todas las personas con `persons_visible = 1` que ya tienen `wikidata_qid` en
`persons_identity` y les falta alguno de los campos de documentación:
  - `persons_birth_year` (P569) / `persons_death_year` (P570)
  - `persons_nationality` y `persons_biography_nationality` (P27 -> etiqueta en español)
  - `persons_image_url` (P18 -> Wikimedia Commons `Special:FilePath`)
  - `persons_biography_era` (derivada de año nacimiento/muerte)
  - `persons_biography_summary` (intro de Wikipedia `eswiki`, o `enwiki` si no hay `eswiki`,
    en lotes de 20 títulos por petición HTTP)

Solo rellena campos vacíos/NULL; nunca sobrescribe contenido existente.

Uso:
    .venv/bin/python scripts/enrich_persons_from_wikidata_qid.py --dry-run
    .venv/bin/python scripts/enrich_persons_from_wikidata_qid.py --apply --allow-prod
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import quote

import httpx
import pymysql
import yaml

ROOT = Path(__file__).resolve().parent.parent
WD_API = "https://www.wikidata.org/w/api.php"
WP_API_TMPL = "https://{lang}.wikipedia.org/w/api.php"
USER_AGENT = "OSAP-Music-Catalogue/1.0 (https://openmusicrepository.com; contact@openmusicrepository.com)"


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


def extract_year(claims: dict[str, Any], prop: str) -> str | None:
    for st in claims.get(prop, []):
        dv = st.get("mainsnak", {}).get("datavalue", {}).get("value", {})
        t = dv.get("time") if isinstance(dv, dict) else None
        if t:
            m = re.match(r"^[+-]?(\d{4})-", t)
            if m and 1000 <= int(m.group(1)) <= 2025:
                return m.group(1)
    return None


def extract_first_qid(claims: dict[str, Any], prop: str) -> str | None:
    for st in claims.get(prop, []):
        val = st.get("mainsnak", {}).get("datavalue", {}).get("value")
        if isinstance(val, dict) and val.get("id"):
            return str(val["id"])
    return None


def extract_first_str(claims: dict[str, Any], prop: str) -> str | None:
    for st in claims.get(prop, []):
        val = st.get("mainsnak", {}).get("datavalue", {}).get("value")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def derive_era(birth: str | None, death: str | None) -> str | None:
    yr = None
    for raw in (birth, death):
        if raw and re.match(r"^\d{4}$", str(raw).strip()):
            yr = int(str(raw).strip())
            break
    if yr is None:
        return None
    # Aproximar periodo activo (+30 años si solo tenemos nacimiento)
    ref = yr + 30 if birth and re.match(r"^\d{4}$", str(birth).strip()) else yr
    if ref < 1400:
        return "Edad Media"
    if ref < 1600:
        return "Renacimiento"
    if ref < 1750:
        return "Barroco"
    if ref < 1820:
        return "Clasicismo"
    if ref < 1900:
        return "Romanticismo"
    if ref < 2000:
        return "Siglo XX"
    return "Contemporánea"


def commons_image_url(filename: str) -> str:
    clean = filename.strip().replace(" ", "_")
    return f"https://commons.wikimedia.org/wiki/Special:FilePath/{quote(clean)}?width=400"


def fetch_wd_entities(client: httpx.Client, qids: list[str], props: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(qids), 50):
        batch = qids[i : i + 50]
        for attempt in range(3):
            try:
                resp = client.get(
                    WD_API,
                    params={
                        "action": "wbgetentities",
                        "ids": "|".join(batch),
                        "props": props,
                        "languages": "es|en",
                        "format": "json",
                    },
                    timeout=25.0,
                )
                if resp.status_code == 429:
                    time.sleep(3.0 * (attempt + 1))
                    continue
                resp.raise_for_status()
                for qid, ent in resp.json().get("entities", {}).items():
                    if isinstance(ent, dict) and not ent.get("missing"):
                        out[qid] = ent
                break
            except Exception:
                time.sleep(1.0)
        time.sleep(0.12)
        if (i + 50) % 500 == 0:
            print(f"  ... Wikidata {min(i + 50, len(qids))}/{len(qids)}", flush=True)
    return out


def fetch_wikipedia_extracts(client: httpx.Client, lang: str, titles: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    url = WP_API_TMPL.format(lang=lang)
    for i in range(0, len(titles), 20):
        batch = titles[i : i + 20]
        for attempt in range(3):
            try:
                resp = client.get(
                    url,
                    params={
                        "action": "query",
                        "prop": "extracts",
                        "exintro": 1,
                        "explaintext": 1,
                        "exsentences": 4,
                        "redirects": 1,
                        "titles": "|".join(batch),
                        "format": "json",
                    },
                    timeout=25.0,
                )
                if resp.status_code == 429:
                    time.sleep(3.0 * (attempt + 1))
                    continue
                resp.raise_for_status()
                qdata = resp.json().get("query", {})
                norm_map = {n["to"]: n["from"] for n in qdata.get("normalized", [])}
                redir_map = {r["to"]: r["from"] for r in qdata.get("redirects", [])}
                for page in qdata.get("pages", {}).values():
                    extract = (page.get("extract") or "").strip()
                    title = page.get("title") or ""
                    if not extract or len(extract) < 30:
                        continue
                    # Limpiar saltos excesivos y truncar a 1200 chars
                    extract = re.sub(r"\s+", " ", extract).strip()[:1200]
                    out[title] = extract
                    if title in redir_map:
                        out[redir_map[title]] = extract
                    if title in norm_map:
                        out[norm_map[title]] = extract
                break
            except Exception:
                time.sleep(1.0)
        time.sleep(0.12)
    return out


def run(args: argparse.Namespace) -> int:
    db_cfg = load_db_config(args.db)
    if args.apply and db_cfg["database"] == "osap_storage" and not args.allow_prod:
        print("ERROR: --apply sobre osap_storage requiere --allow-prod", file=sys.stderr)
        return 2

    conn = pymysql.connect(**db_cfg)
    cur = conn.cursor()
    print(f"Conectado a {db_cfg['database']} ({'APPLY' if args.apply else 'DRY-RUN'})")

    # 1. Paso determinista previo: derivar era si ya tiene fechas y sincronizar nacionalidad
    if args.apply:
        cur.execute(
            "UPDATE persons SET persons_nationality = persons_biography_nationality "
            "WHERE persons_visible = 1 "
            "AND (persons_nationality IS NULL OR persons_nationality = '') "
            "AND persons_biography_nationality IS NOT NULL AND persons_biography_nationality != ''"
        )
        synced_nat = cur.rowcount
        cur.execute(
            "UPDATE persons SET persons_biography_nationality = persons_nationality "
            "WHERE persons_visible = 1 "
            "AND (persons_biography_nationality IS NULL OR persons_biography_nationality = '') "
            "AND persons_nationality IS NOT NULL AND persons_nationality != ''"
        )
        synced_bionat = cur.rowcount
        conn.commit()
        print(f"  [det] nacionalidad sincronizada: {synced_nat} / {synced_bionat}", flush=True)

    # 2. Cargar personas visibles con wikidata_qid que necesiten algún campo
    cur.execute(
        "SELECT p.persons_id, p.persons_name, p.persons_birth_year, p.persons_death_year, "
        "p.persons_nationality, p.persons_biography_nationality, p.persons_biography_era, "
        "p.persons_image_url, p.persons_biography_summary, MIN(pi.identity_value) AS qid "
        "FROM persons p "
        "JOIN persons_identity pi ON pi.persons_id = p.persons_id AND pi.identity_type = 'wikidata_qid' "
        "WHERE p.persons_visible = 1 "
        "AND (p.persons_biography_summary IS NULL OR p.persons_biography_summary = '' "
        "  OR p.persons_nationality IS NULL OR p.persons_nationality = '' "
        "  OR p.persons_image_url IS NULL OR p.persons_image_url = '' "
        "  OR p.persons_birth_year IS NULL "
        "  OR p.persons_biography_era IS NULL OR p.persons_biography_era = '') "
        "GROUP BY p.persons_id"
    )
    rows = cur.fetchall()
    if args.limit > 0:
        rows = rows[: args.limit]
    print(f"Personas visibles con wikidata_qid a enriquecer: {len(rows):,}", flush=True)

    qids = sorted({r["qid"] for r in rows if r["qid"] and r["qid"].startswith("Q")})
    with httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
        print(f"Descargando {len(qids):,} entidades Wikidata en lotes de 50...", flush=True)
        entities = fetch_wd_entities(client, qids, props="claims|sitelinks|descriptions")

        # Recopilar QIDs de países (P27) para resolver etiquetas en español
        country_qids: set[str] = set()
        es_titles: list[str] = []
        en_titles: list[str] = []
        need_bio_by_qid: dict[str, tuple[str | None, str | None]] = {}

        for r in rows:
            ent = entities.get(r["qid"])
            if not ent:
                continue
            claims = ent.get("claims", {})
            c_qid = extract_first_qid(claims, "P27")
            if c_qid:
                country_qids.add(c_qid)
            if not (r["persons_biography_summary"] or "").strip():
                sl = ent.get("sitelinks", {})
                es_t = (sl.get("eswiki") or {}).get("title")
                en_t = (sl.get("enwiki") or {}).get("title")
                need_bio_by_qid[r["qid"]] = (es_t, en_t)
                if es_t:
                    es_titles.append(es_t)
                elif en_t:
                    en_titles.append(en_t)

        print(f"Resolviendo {len(country_qids):,} países (P27) en Wikidata...", flush=True)
        country_ents = fetch_wd_entities(client, sorted(country_qids), props="labels")
        country_labels: dict[str, str] = {}
        for cqid, cent in country_ents.items():
            lbls = cent.get("labels", {})
            lbl = (lbls.get("es") or {}).get("value") or (lbls.get("en") or {}).get("value")
            if lbl:
                country_labels[cqid] = lbl

        es_titles_uniq = sorted(set(es_titles))
        en_titles_uniq = sorted(set(en_titles))
        print(
            f"Descargando resúmenes Wikipedia: es={len(es_titles_uniq):,}, en={len(en_titles_uniq):,}...",
            flush=True,
        )
        es_extracts = fetch_wikipedia_extracts(client, "es", es_titles_uniq) if es_titles_uniq else {}
        en_extracts = fetch_wikipedia_extracts(client, "en", en_titles_uniq) if en_titles_uniq else {}

    # 3. Preparar actualizaciones (solo campos vacíos)
    updates: list[tuple[Any, ...]] = []
    stats = defaultdict(int)
    for r in rows:
        ent = entities.get(r["qid"])
        if not ent:
            continue
        claims = ent.get("claims", {})
        birth = r["persons_birth_year"] or extract_year(claims, "P569")
        death = r["persons_death_year"] or extract_year(claims, "P570")

        c_qid = extract_first_qid(claims, "P27")
        nat = (r["persons_nationality"] or "").strip() or (country_labels.get(c_qid or "") or None)
        bionat = (r["persons_biography_nationality"] or "").strip() or nat

        img_file = extract_first_str(claims, "P18")
        img = (r["persons_image_url"] or "").strip() or (commons_image_url(img_file) if img_file else None)

        era = (r["persons_biography_era"] or "").strip() or derive_era(birth, death)

        bio = (r["persons_biography_summary"] or "").strip() or None
        if not bio:
            es_t, en_t = need_bio_by_qid.get(r["qid"], (None, None))
            if es_t and es_t in es_extracts:
                bio = es_extracts[es_t]
            elif en_t and en_t in en_extracts:
                bio = en_extracts[en_t]
            else:
                descs = ent.get("descriptions", {})
                d = (descs.get("es") or {}).get("value") or (descs.get("en") or {}).get("value")
                if d and len(d) >= 15:
                    bio = d[0].upper() + d[1:] + "."

        changed = False
        if birth and not r["persons_birth_year"]:
            stats["birth"] += 1
            changed = True
        if death and not r["persons_death_year"]:
            stats["death"] += 1
            changed = True
        if nat and not (r["persons_nationality"] or "").strip():
            stats["nationality"] += 1
            changed = True
        if img and not (r["persons_image_url"] or "").strip():
            stats["image"] += 1
            changed = True
        if era and not (r["persons_biography_era"] or "").strip():
            stats["era"] += 1
            changed = True
        if bio and not (r["persons_biography_summary"] or "").strip():
            stats["bio"] += 1
            changed = True

        if changed:
            updates.append((birth, death, nat, bionat, era, img, bio, r["persons_id"]))

    # También derivar era para TODAS las personas visibles con fechas pero sin era (100% local)
    cur.execute(
        "SELECT persons_id, persons_birth_year, persons_death_year FROM persons "
        "WHERE persons_visible = 1 "
        "AND (persons_biography_era IS NULL OR persons_biography_era = '') "
        "AND (persons_birth_year IS NOT NULL OR persons_death_year IS NOT NULL)"
    )
    era_only: list[tuple[str, str]] = []
    for r in cur.fetchall():
        e = derive_era(r["persons_birth_year"], r["persons_death_year"])
        if e:
            era_only.append((e, r["persons_id"]))

    print("\n================ RESUMEN ENRIQUECIMIENTO PERSONAS ================")
    print(f"Personas con mejoras Wikidata/Wikipedia : {len(updates):,}")
    print(f"  + biografías (Wikipedia/WD)           : {stats['bio']:,}")
    print(f"  + nacionalidades (P27)                : {stats['nationality']:,}")
    print(f"  + imágenes Wikimedia Commons (P18)    : {stats['image']:,}")
    print(f"  + años nacimiento / muerte            : {stats['birth']:,} / {stats['death']:,}")
    print(f"  + épocas derivadas (QID + local)      : {stats['era']:,} + {len(era_only):,}")

    if not args.apply:
        conn.close()
        return 0

    for i in range(0, len(updates), 500):
        chunk = updates[i : i + 500]
        cur.executemany(
            "UPDATE persons SET "
            "persons_birth_year = COALESCE(persons_birth_year, %s), "
            "persons_death_year = COALESCE(persons_death_year, %s), "
            "persons_nationality = COALESCE(NULLIF(persons_nationality, ''), %s), "
            "persons_biography_nationality = COALESCE(NULLIF(persons_biography_nationality, ''), %s), "
            "persons_biography_era = COALESCE(NULLIF(persons_biography_era, ''), %s), "
            "persons_image_url = COALESCE(NULLIF(persons_image_url, ''), %s), "
            "persons_biography_summary = COALESCE(NULLIF(persons_biography_summary, ''), %s), "
            "persons_updated_at = NOW(6) "
            "WHERE persons_id = %s",
            chunk,
        )
        conn.commit()
    for i in range(0, len(era_only), 1000):
        chunk = era_only[i : i + 1000]
        cur.executemany(
            "UPDATE persons SET persons_biography_era = %s, persons_updated_at = NOW(6) "
            "WHERE persons_id = %s AND (persons_biography_era IS NULL OR persons_biography_era = '')",
            chunk,
        )
        conn.commit()
    print("OK: enriquecimiento aplicado en producción.")
    conn.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=None)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--allow-prod", action="store_true")
    args = ap.parse_args()
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
