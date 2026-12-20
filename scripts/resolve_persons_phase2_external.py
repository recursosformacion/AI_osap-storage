"""Fase 2 — Verificación y resolución externa de personas vía Wikidata (ocultas + WPI).

Prioriza por número de obras (`works_count DESC`) para maximizar impacto en cada lote:
  - Consulta Wikidata (`wbsearchentities` en es/en/ca + `wbgetentities` por lotes de 50).
  - Valida humano (`P31=Q5`) + ocupación musical (`P106`) o identificador musical/autoridad
    (`P434` MusicBrainz, `P839` IMSLP, `P5504` RISM, `P950` BNE, `P214` VIAF, `P227` GND).
  - Construye un puente `QID / MBID / VIAF / GND / RISM / IMSLP / label -> persona visible`
    para **enlazar/fusionar** transliteraciones y variantes multilingües/catalanas (p. ej.
    "Piotr Ilich Chaikovskiï" -> "Pyotr Ilyich Tchaikovsky") sin crear duplicados.
  - Si la persona verificada no existe todavía:
      * Oculta -> la promueve a `persons_visible = 1`, limpia sufijos, rellena fechas vacías
        y añade identidades Wikidata/VIAF/GND/BNE/MusicBrainz/IMSLP.
      * WPI -> crea la persona visible (`source_system='wikidata'`), añade aliases e
        identidades, y enlaza todas sus obras en `works_person_roles`.
  - Guarda caché local en `var/phase2_wikidata_cache.json` para que `--apply` tras
    `--dry-run` sea casi instantáneo y los lotes siguientes sean reanudables.

Uso:
    .venv/bin/python scripts/resolve_persons_phase2_external.py --dry-run --limit-hidden 100 --limit-wpi 100
    .venv/bin/python scripts/resolve_persons_phase2_external.py --apply --allow-prod --limit-hidden 100 --limit-wpi 100
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import UTC, datetime
import json
from pathlib import Path
import re
import sys
import time
import unicodedata
import uuid
from typing import Any

import httpx
import pymysql
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from resolve_persons_phase1 import (  # noqa: E402
    EXCLUDED_REASONS,
    JUNK_NOTE_RE,
    ROLE_MAP,
    candidate_keys,
    clean_display_name,
    flip_comma,
    has_two_tokens,
    is_non_person,
    load_db_config,
    merge_person,
    names_compatible,
    norm_key,
)

WD_API = "https://www.wikidata.org/w/api.php"
USER_AGENT = "OSAP-Music-Catalogue/1.0 (https://openmusicrepository.com; contact@openmusicrepository.com)"
CACHE_PATH = ROOT / "var" / "phase2_wikidata_cache.json"

# Ocupaciones musicales aceptadas en Wikidata (P106)
MUSICAL_OCCUPATIONS = {
    "Q36834",    # composer
    "Q639669",   # musician
    "Q753110",   # songwriter
    "Q486748",   # pianist
    "Q765778",   # organist
    "Q1259917",  # violinist
    "Q158852",   # conductor
    "Q177220",   # singer
    "Q822146",   # lyricist
    "Q14915627", # musicologist
    "Q855091",   # guitarist
    "Q13219637", # cellist
    "Q1640290",  # arranger
    "Q8178443",  # librettist
    "Q1076502",  # choir director
    "Q5371902",  # harpsichordist
    "Q12902372", # flautist
    "Q16003954", # oboist
    "Q12377274", # trumpeter
    "Q12800682", # saxophonist
    "Q118865",   # clarinetist
    "Q21680663", # classical composer
    "Q1415090",  # film score composer
    "Q18814623", # autobiographer? no - omit; keep music
    "Q2643890",  # music educator
    "Q16145150", # music teacher
    "Q5716684",  # music theorist
    "Q488205",   # singer-songwriter
    "Q2865819",  # opera singer
    "Q16003550", # harpist
    "Q512714",   # chapelmaster / kapellmeister
    "Q15981151", # jazz musician
    "Q1278335",  # instrumentalist
    "Q2405480",  # voice actor? no
} - {"Q18814623", "Q2405480"}

# Propiedades de identidad musical / bibliográfica en Wikidata
MUSIC_ID_PROPS = {
    "P434": "musicbrainz",
    "P839": "imslp",
    "P5504": "rism",
}
AUTHORITY_ID_PROPS = {
    "P214": "viaf",
    "P227": "gnd",
    "P950": "bne",
    "P244": "lccn",
}

_MULTI_CREDIT_RE = re.compile(
    r"\b(and|&|arr\.?|arranged|composed by|lyrics by|text|transcribed|edited by|after)\b",
    re.IGNORECASE,
)


def load_cache() -> dict[str, Any]:
    if CACHE_PATH.exists():
        try:
            return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_cache(cache: dict[str, Any]) -> None:
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")


def extract_year(claims: dict[str, Any], prop: str) -> str | None:
    for st in claims.get(prop, []):
        dv = st.get("mainsnak", {}).get("datavalue", {}).get("value", {})
        t = dv.get("time") if isinstance(dv, dict) else None
        if t:
            m = re.match(r"^[+-]?(\d{4})-", t)
            if m and 1000 <= int(m.group(1)) <= 2025:
                return m.group(1)
    return None


def extract_first_str(claims: dict[str, Any], prop: str) -> str | None:
    for st in claims.get(prop, []):
        val = st.get("mainsnak", {}).get("datavalue", {}).get("value")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def extract_qids(claims: dict[str, Any], prop: str) -> set[str]:
    out: set[str] = set()
    for st in claims.get(prop, []):
        val = st.get("mainsnak", {}).get("datavalue", {}).get("value")
        if isinstance(val, dict) and val.get("id"):
            out.add(str(val["id"]))
    return out


def search_wikidata_candidates(client: httpx.Client, query: str) -> list[str]:
    """Devuelve hasta 5 QIDs candidatos buscando en es y en."""
    qids: list[str] = []
    seen: set[str] = set()
    for lang in ("es", "en"):
        try:
            resp = client.get(
                WD_API,
                params={
                    "action": "wbsearchentities",
                    "search": query,
                    "language": lang,
                    "uselang": lang,
                    "type": "item",
                    "limit": 5,
                    "format": "json",
                },
                timeout=15.0,
            )
            if resp.status_code == 429:
                time.sleep(3.0)
                continue
            resp.raise_for_status()
            data = resp.json()
            for item in data.get("search", []):
                qid = item.get("id")
                if qid and qid not in seen:
                    seen.add(qid)
                    qids.append(qid)
            if qids:
                break
        except Exception:
            continue
        time.sleep(0.15)
    return qids[:5]


def fetch_wikidata_entities(client: httpx.Client, qids: list[str]) -> dict[str, dict[str, Any]]:
    if not qids:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(qids), 40):
        batch = qids[i : i + 40]
        try:
            resp = client.get(
                WD_API,
                params={
                    "action": "wbgetentities",
                    "ids": "|".join(batch),
                    "props": "labels|aliases|descriptions|claims",
                    "languages": "es|en|ca|fr|de|it|pt|ru",
                    "format": "json",
                },
                timeout=20.0,
            )
            if resp.status_code == 429:
                time.sleep(4.0)
                continue
            resp.raise_for_status()
            entities = resp.json().get("entities", {})
            for qid, ent in entities.items():
                if isinstance(ent, dict) and not ent.get("missing"):
                    out[qid] = ent
        except Exception:
            continue
        time.sleep(0.15)
    return out


def entity_summary(qid: str, ent: dict[str, Any]) -> dict[str, Any] | None:
    claims = ent.get("claims", {})
    # Debe ser humano (P31 = Q5)
    if "Q5" not in extract_qids(claims, "P31"):
        return None
    occupations = extract_qids(claims, "P106")
    has_music_occ = bool(occupations & MUSICAL_OCCUPATIONS)
    music_ids = {k: v for p, k in MUSIC_ID_PROPS.items() if (v := extract_first_str(claims, p))}
    auth_ids = {k: v for p, k in AUTHORITY_ID_PROPS.items() if (v := extract_first_str(claims, p))}
    # Aceptamos si tiene ocupación musical O identificador musical directo (MusicBrainz/IMSLP/RISM)
    if not has_music_occ and not music_ids:
        return None

    labels = ent.get("labels", {})
    # Preferir etiqueta en es o en (evitando formas solo en alfabeto no latino)
    display = (
        (labels.get("es") or {}).get("value")
        or (labels.get("en") or {}).get("value")
        or (labels.get("ca") or {}).get("value")
        or next((v.get("value") for v in labels.values() if v.get("value")), qid)
    )
    all_names: set[str] = set()
    for v in labels.values():
        if v.get("value"):
            all_names.add(v["value"])
    for al_list in ent.get("aliases", {}).values():
        for v in al_list:
            if v.get("value"):
                all_names.add(v["value"])

    return {
        "qid": qid,
        "display": display,
        "birth_year": extract_year(claims, "P569"),
        "death_year": extract_year(claims, "P570"),
        "identities": {**music_ids, **auth_ids, "wikidata_qid": qid},
        "all_names": sorted(all_names),
        "has_music_occ": has_music_occ,
        "has_music_id": bool(music_ids),
    }


def match_query_to_entity(query: str, summaries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Devuelve el único resumen Wikidata cuyo label/alias coincide con query."""
    q_keys = candidate_keys(query)
    if not q_keys:
        return None
    exact_hits: list[dict[str, Any]] = []
    for s in summaries:
        ent_keys: set[str] = set()
        for n in s["all_names"]:
            ent_keys.update(candidate_keys(n))
        if q_keys & ent_keys:
            exact_hits.append(s)
    if len(exact_hits) == 1:
        return exact_hits[0]
    # Si hay >1 humano musical con el mismo nombre exacto, elegir solo si exactamente uno
    # tiene identificador musical fuerte (IMSLP/RISM/MusicBrainz) y los demás no.
    if len(exact_hits) > 1:
        strong = [h for h in exact_hits if h["has_music_id"]]
        if len(strong) == 1:
            return strong[0]
    return None


def add_external_identities(
    cur: pymysql.cursors.DictCursor,
    person_id: str,
    person_name: str,
    identities: dict[str, str],
) -> None:
    norm_name = norm_key(person_name)[:128]
    for id_type, id_val in identities.items():
        if not id_val:
            continue
        cur.execute(
            "SELECT 1 FROM persons_identity "
            "WHERE persons_id=%s AND identity_type=%s AND identity_value=%s LIMIT 1",
            (person_id, id_type, id_val),
        )
        if not cur.fetchone():
            cur.execute(
                "INSERT INTO persons_identity "
                "(persons_id, identity_name, identity_name_norm, identity_type, "
                "identity_value, identity_source, identity_is_anchor) "
                "VALUES (%s, %s, %s, %s, %s, 'wikidata', 1)",
                (person_id, person_name[:255], norm_name, id_type, id_val[:255]),
            )


def run(args: argparse.Namespace) -> int:
    db_cfg = load_db_config(args.db)
    if args.apply and db_cfg["database"] == "osap_storage" and not args.allow_prod:
        print("ERROR: --apply sobre osap_storage requiere --allow-prod", file=sys.stderr)
        return 2

    conn = pymysql.connect(**db_cfg)
    cur = conn.cursor()
    print(f"Conectado a {db_cfg['database']} ({'APPLY' if args.apply else 'DRY-RUN'})")

    # 1. Cargar personas visibles + identidades externas (puente anti-duplicados)
    cur.execute(
        "SELECT persons_id, persons_name, persons_visible, persons_birth_year, persons_death_year, "
        "persons_review_reason FROM persons"
    )
    all_persons = cur.fetchall()
    persons_by_id = {p["persons_id"]: p for p in all_persons}

    vis_by_name: dict[str, set[str]] = defaultdict(set)
    for p in all_persons:
        if p["persons_visible"]:
            for k in candidate_keys(p["persons_name"]):
                vis_by_name[k].add(p["persons_id"])

    vis_by_identity: dict[tuple[str, str], set[str]] = defaultdict(set)
    cur.execute(
        "SELECT pi.persons_id, pi.identity_type, pi.identity_value "
        "FROM persons_identity pi "
        "JOIN persons p ON p.persons_id = pi.persons_id "
        "WHERE p.persons_visible = 1 "
        "AND pi.identity_type IN ('wikidata_qid','musicbrainz','viaf','gnd','rism','imslp','bne')"
    )
    for r in cur.fetchall():
        val = (r["identity_value"] or "").strip()
        if val:
            vis_by_identity[(r["identity_type"], val)].add(r["persons_id"])

    # Cargar caché persistente ANTES de seleccionar lotes para saltar misses previos y avanzar en la cola
    cache = load_cache()
    retry_misses = bool(getattr(args, "retry_misses", False))
    skipped_hidden_misses = 0
    skipped_wpi_misses = 0

    # 2. Seleccionar Top-N personas ocultas con obras (candidatas limpias no agotadas en caché)
    cur.execute(
        "SELECT p.persons_id, p.persons_name, p.persons_birth_year, p.persons_death_year, "
        "p.persons_review_reason, COUNT(DISTINCT r.works_person_roles_work_id) AS works_count "
        "FROM persons p "
        "JOIN works_person_roles r ON r.works_person_roles_person_id = p.persons_id "
        "WHERE p.persons_visible = 0 AND p.persons_status = 'active' "
        "GROUP BY p.persons_id "
        "ORDER BY works_count DESC"
    )
    hidden_candidates: list[dict[str, Any]] = []
    for p in cur.fetchall():
        name = p["persons_name"] or ""
        reason = (p["persons_review_reason"] or "").strip().lower()
        if reason in EXCLUDED_REASONS or is_non_person(name) or JUNK_NOTE_RE.search(name):
            continue
        if _MULTI_CREDIT_RE.search(name):
            continue
        cleaned = clean_display_name(name)
        if not has_two_tokens(norm_key(cleaned)):
            continue
        if not retry_misses and cleaned in cache and cache[cleaned] is None:
            skipped_hidden_misses += 1
            continue
        hidden_candidates.append({**p, "query": cleaned})
        if len(hidden_candidates) >= args.limit_hidden:
            break

    # 3. Seleccionar Top-N nombres pendientes en works_person_import
    cur.execute(
        "SELECT works_person_import_name AS name, COUNT(*) AS rows_count "
        "FROM works_person_import WHERE works_person_import_resolved = 0 "
        "GROUP BY works_person_import_name ORDER BY rows_count DESC"
    )
    wpi_candidates: list[dict[str, Any]] = []
    for row in cur.fetchall():
        name = row["name"] or ""
        if is_non_person(name) or JUNK_NOTE_RE.search(name):
            continue
        if _MULTI_CREDIT_RE.search(name):
            continue
        cleaned = clean_display_name(flip_comma(name))
        if not has_two_tokens(norm_key(cleaned)):
            continue
        if not retry_misses and cleaned in cache and cache[cleaned] is None:
            skipped_wpi_misses += 1
            continue
        wpi_candidates.append({"raw_name": name, "rows_count": int(row["rows_count"]), "query": cleaned})
        if len(wpi_candidates) >= args.limit_wpi:
            break

    print(
        f"Candidatos a consultar en Wikidata: ocultas={len(hidden_candidates)} "
        f"(saltadas caché None={skipped_hidden_misses}), "
        f"WPI={len(wpi_candidates)} (saltadas caché None={skipped_wpi_misses})"
    )

    # 4. Consultar Wikidata con caché persistente
    queries_needed = sorted(
        {c["query"] for c in hidden_candidates} | {c["query"] for c in wpi_candidates}
    )
    to_fetch = [q for q in queries_needed if q not in cache]
    print(f"Queries únicos: {len(queries_needed)} (en caché: {len(queries_needed) - len(to_fetch)}, a consultar: {len(to_fetch)})")

    if to_fetch:
        with httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
            query_to_qids: dict[str, list[str]] = {}
            all_qids: list[str] = []
            seen_qids: set[str] = set()
            for idx, q in enumerate(to_fetch, 1):
                qids = search_wikidata_candidates(client, q)
                query_to_qids[q] = qids
                for qid in qids:
                    if qid not in seen_qids:
                        seen_qids.add(qid)
                        all_qids.append(qid)
                if idx % 25 == 0:
                    print(f"  ... buscados {idx}/{len(to_fetch)} en Wikidata", flush=True)
            print(f"  Descargando {len(all_qids)} entidades Wikidata en lotes de 40...", flush=True)
            entities = fetch_wikidata_entities(client, all_qids)
            for q, qids in query_to_qids.items():
                summaries = []
                for qid in qids:
                    ent = entities.get(qid)
                    if ent:
                        s = entity_summary(qid, ent)
                        if s:
                            summaries.append(s)
                matched = match_query_to_entity(q, summaries)
                cache[q] = matched  # None si no hubo match verificable
            save_cache(cache)

    def find_existing_visible(summary: dict[str, Any], source_name: str) -> str | None:
        """Busca si la entidad Wikidata ya existe como persona visible (por ID o por label/alias)."""
        hits: set[str] = set()
        for itype, ival in summary["identities"].items():
            hits.update(vis_by_identity.get((itype, ival), set()))
        hits = {pid for pid in hits if names_compatible(source_name, persons_by_id[pid]["persons_name"])}
        if len(hits) == 1:
            return next(iter(hits))
        if len(hits) > 1:
            return "AMBIGUOUS"
        # Fallback por etiquetas exactas de Wikidata
        name_hits: set[str] = set()
        for n in summary["all_names"]:
            for k in candidate_keys(n):
                if has_two_tokens(k):
                    name_hits.update(vis_by_name.get(k, set()))
        name_hits = {pid for pid in name_hits if names_compatible(source_name, persons_by_id[pid]["persons_name"])}
        if len(name_hits) == 1:
            return next(iter(name_hits))
        if len(name_hits) > 1:
            return "AMBIGUOUS"
        return None

    # 5. Construir planes (ocultas + WPI)
    plan_hidden_merge: list[dict[str, Any]] = []
    plan_hidden_promote: list[dict[str, Any]] = []
    qid_promoted_pid: dict[str, str] = {}
    hidden_no_match = 0
    hidden_ambiguous = 0

    for c in hidden_candidates:
        s = cache.get(c["query"])
        if not s:
            hidden_no_match += 1
            continue
        qid = s["qid"]
        existing = find_existing_visible(s, c["persons_name"])
        if existing == "AMBIGUOUS":
            hidden_ambiguous += 1
            continue
        if existing and existing != c["persons_id"]:
            plan_hidden_merge.append(
                {
                    "dup_id": c["persons_id"],
                    "dup_name": c["persons_name"],
                    "works_count": int(c["works_count"]),
                    "canon_id": existing,
                    "canon_name": persons_by_id[existing]["persons_name"],
                    "qid": qid,
                }
            )
            continue
        if qid in qid_promoted_pid:
            canon_id = qid_promoted_pid[qid]
            plan_hidden_merge.append(
                {
                    "dup_id": c["persons_id"],
                    "dup_name": c["persons_name"],
                    "works_count": int(c["works_count"]),
                    "canon_id": canon_id,
                    "canon_name": persons_by_id[canon_id]["persons_name"],
                    "qid": qid,
                }
            )
            continue
        plan_hidden_promote.append(
            {
                "persons_id": c["persons_id"],
                "persons_name": c["persons_name"],
                "clean_name": c["query"] if c["query"] != c["persons_name"] else None,
                "works_count": int(c["works_count"]),
                "qid": qid,
                "wd_display": s["display"],
                "birth_year": s["birth_year"],
                "death_year": s["death_year"],
                "identities": s["identities"],
            }
        )
        qid_promoted_pid[qid] = c["persons_id"]
        vis_by_identity[("wikidata_qid", qid)].add(c["persons_id"])

    # Cargar filas reales de WPI solo para los nombres que hicieron match
    matched_wpi_names = [c["raw_name"] for c in wpi_candidates if cache.get(c["query"])]
    wpi_rows_by_name: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
    if matched_wpi_names:
        for i in range(0, len(matched_wpi_names), 200):
            chunk = matched_wpi_names[i : i + 200]
            ph = ",".join(["%s"] * len(chunk))
            cur.execute(
                f"SELECT id, works_id, works_person_import_name AS name, works_person_import_role AS role "
                f"FROM works_person_import WHERE works_person_import_resolved = 0 "
                f"AND works_person_import_name IN ({ph})",
                chunk,
            )
            for r in cur.fetchall():
                wpi_rows_by_name[r["name"]].append((r["id"], r["works_id"], r["role"]))

    plan_wpi_link: list[dict[str, Any]] = []
    wpi_create_by_qid: dict[str, dict[str, Any]] = {}
    wpi_no_match = 0
    wpi_ambiguous = 0

    for c in wpi_candidates:
        s = cache.get(c["query"])
        if not s:
            wpi_no_match += 1
            continue
        qid = s["qid"]
        items = wpi_rows_by_name.get(c["raw_name"], [])
        if not items:
            continue
        existing = find_existing_visible(s, c["raw_name"])
        if existing == "AMBIGUOUS":
            wpi_ambiguous += 1
            continue
        if existing:
            plan_wpi_link.append(
                {
                    "raw_name": c["raw_name"],
                    "person_id": existing,
                    "person_name": persons_by_id[existing]["persons_name"],
                    "qid": qid,
                    "rows": len(items),
                    "items": items,
                }
            )
        else:
            grp = wpi_create_by_qid.setdefault(
                qid,
                {
                    "qid": qid,
                    "display_name": s["display"],
                    "birth_year": s["birth_year"],
                    "death_year": s["death_year"],
                    "identities": s["identities"],
                    "all_names": s["all_names"],
                    "raw_names": [],
                    "items": [],
                },
            )
            grp["raw_names"].append(c["raw_name"])
            grp["items"].extend(items)

    plan_wpi_create = sorted(wpi_create_by_qid.values(), key=lambda x: -len(x["items"]))

    # === RESUMEN ===
    print("\n================ RESUMEN FASE 2 (Wikidata) ================")
    print(f"[2A] Ocultas -> fusionar con visible (vía WD) : {len(plan_hidden_merge):,} personas "
          f"({sum(x['works_count'] for x in plan_hidden_merge):,} obras)")
    print(f"[2B] Ocultas -> promover a visible (vía WD)   : {len(plan_hidden_promote):,} personas "
          f"({sum(x['works_count'] for x in plan_hidden_promote):,} obras)")
    print(f"     (ocultas sin match WD: {hidden_no_match:,} | ambiguas: {hidden_ambiguous:,})")
    print(f"[2C] WPI -> enlazar a visible existente (WD)  : {len(plan_wpi_link):,} nombres "
          f"({sum(x['rows'] for x in plan_wpi_link):,} filas)")
    print(f"[2D] WPI -> crear nueva persona (vía WD)      : {len(plan_wpi_create):,} personas "
          f"({sum(len(x['items']) for x in plan_wpi_create):,} filas)")
    print(f"     (WPI sin match WD: {wpi_no_match:,} | ambiguas: {wpi_ambiguous:,})")

    print("\n--- Muestra 2A (Ocultas -> fusionar con visible) ---")
    for x in plan_hidden_merge[:12]:
        print(f"  {x['works_count']:>5} obras | {x['dup_name']!r} --> {x['canon_name']!r} [{x['qid']}]")

    print("\n--- Muestra 2B (Ocultas -> promover vía Wikidata) ---")
    for x in plan_hidden_promote[:15]:
        print(f"  {x['works_count']:>5} obras | {x['persons_name']!r} == {x['wd_display']!r} ({x['birth_year']}-{x['death_year']}) [{x['qid']}]")

    print("\n--- Muestra 2C (WPI -> enlazar a visible existente) ---")
    for x in plan_wpi_link[:15]:
        print(f"  {x['rows']:>5} filas | {x['raw_name']!r} --> {x['person_name']!r} [{x['qid']}]")

    print("\n--- Muestra 2D (WPI -> crear persona nueva vía Wikidata) ---")
    for x in plan_wpi_create[:15]:
        print(f"  {len(x['items']):>5} filas | {x['display_name']!r} ({x['birth_year']}-{x['death_year']}) [{x['qid']}] <- {x['raw_names'][:2]}")

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_path = ROOT / "var" / f"resolve_persons_phase2_{stamp}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {
                "applied": args.apply,
                "counts": {
                    "2a_hidden_merge": len(plan_hidden_merge),
                    "2b_hidden_promote": len(plan_hidden_promote),
                    "2c_wpi_link_names": len(plan_wpi_link),
                    "2c_wpi_link_rows": sum(x["rows"] for x in plan_wpi_link),
                    "2d_wpi_create_persons": len(plan_wpi_create),
                    "2d_wpi_create_rows": sum(len(x["items"]) for x in plan_wpi_create),
                },
                "plan_hidden_merge": plan_hidden_merge,
                "plan_hidden_promote": plan_hidden_promote,
                "plan_wpi_link": [{k: v for k, v in x.items() if k != "items"} for x in plan_wpi_link],
                "plan_wpi_create": [
                    {k: v for k, v in x.items() if k not in ("items", "all_names")}
                    for x in plan_wpi_create
                ],
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    print(f"\nPlan/backup guardado en: {out_path}")

    if not args.apply:
        conn.close()
        return 0

    print("\nAplicando cambios Fase 2...")
    # 2B primero (promociones)
    for x in plan_hidden_promote:
        pid = x["persons_id"]
        new_name = x["clean_name"] or x["persons_name"]
        cur.execute(
            "UPDATE persons SET persons_visible=1, persons_review_status='reviewed', "
            "persons_name=%s, "
            "persons_birth_year=COALESCE(persons_birth_year, %s), "
            "persons_death_year=COALESCE(persons_death_year, %s), "
            "persons_updated_at=NOW(6) WHERE persons_id=%s",
            (new_name[:1024], x["birth_year"], x["death_year"], pid),
        )
        add_external_identities(cur, pid, new_name, x["identities"])
        cur.execute(
            "INSERT INTO persons_evidence (persons_id, persons_evidence_rule, "
            "persons_evidence_decision, persons_evidence_reason, persons_evidence_anchor_type, "
            "persons_evidence_anchor_value, persons_evidence_channels, "
            "persons_evidence_identifiers_used, persons_evidence_matcher_version) "
            "VALUES (%s,'phase2-wikidata','promote','wikidata_music_verified','wikidata_qid',%s,"
            "'[\"wikidata\"]','[\"wikidata_qid\"]','phase2-v1')",
            (pid, x["qid"]),
        )
    conn.commit()
    print(f"  [2B] OK: {len(plan_hidden_promote):,} ocultas promovidas vía Wikidata")

    # 2A fusiones
    for x in plan_hidden_merge:
        merge_person(cur, x["dup_id"], x["canon_id"], x["dup_name"])
    conn.commit()
    print(f"  [2A] OK: {len(plan_hidden_merge):,} ocultas fusionadas")

    # 2C WPI link
    linked_rows = 0
    for x in plan_wpi_link:
        pid = x["person_id"]
        wpi_ids = []
        for wpi_id, work_id, role in x["items"]:
            rid = ROLE_MAP.get((role or "").lower(), 1)
            cur.execute(
                "INSERT IGNORE INTO works_person_roles "
                "(works_person_roles_work_id, works_person_roles_person_id, "
                "works_person_roles_role_id, works_person_roles_order) "
                "VALUES (%s, %s, %s, 0)",
                (work_id, pid, rid),
            )
            wpi_ids.append(wpi_id)
        for i in range(0, len(wpi_ids), 2000):
            chunk = wpi_ids[i : i + 2000]
            ph = ",".join(["%s"] * len(chunk))
            cur.execute(
                f"UPDATE works_person_import SET works_person_import_resolved=1 WHERE id IN ({ph})",
                chunk,
            )
        linked_rows += len(wpi_ids)
    conn.commit()
    print(f"  [2C] OK: {linked_rows:,} filas WPI enlazadas a personas existentes")

    # 2D WPI create
    created_persons = 0
    created_rows = 0
    for x in plan_wpi_create:
        new_pid = str(uuid.uuid4())
        display = x["display_name"][:1024]
        cur.execute(
            "INSERT INTO persons "
            "(persons_id, persons_name, persons_visible, persons_birth_year, persons_death_year, "
            "persons_status, persons_review_status, persons_source_system, persons_type) "
            "VALUES (%s, %s, 1, %s, %s, 'active', 'reviewed', 'wikidata', 'person')",
            (new_pid, display, x["birth_year"], x["death_year"]),
        )
        aliases = set(x["all_names"]) | set(x["raw_names"])
        for al in aliases:
            nal = norm_key(al)
            if nal and len(al) <= 1024:
                cur.execute(
                    "INSERT IGNORE INTO persons_aliases "
                    "(person_id, person_aliases_alias, person_aliases_normalized_alias, "
                    "person_aliases_name_type, person_aliases_source) "
                    "VALUES (%s, %s, %s, 'alias', 'wikidata')",
                    (new_pid, al[:1024], nal[:1024]),
                )
        add_external_identities(cur, new_pid, display, x["identities"])
        wpi_ids = []
        for wpi_id, work_id, role in x["items"]:
            rid = ROLE_MAP.get((role or "").lower(), 1)
            cur.execute(
                "INSERT IGNORE INTO works_person_roles "
                "(works_person_roles_work_id, works_person_roles_person_id, "
                "works_person_roles_role_id, works_person_roles_order) "
                "VALUES (%s, %s, %s, 0)",
                (work_id, new_pid, rid),
            )
            wpi_ids.append(wpi_id)
        for i in range(0, len(wpi_ids), 2000):
            chunk = wpi_ids[i : i + 2000]
            ph = ",".join(["%s"] * len(chunk))
            cur.execute(
                f"UPDATE works_person_import SET works_person_import_resolved=1 WHERE id IN ({ph})",
                chunk,
            )
        created_persons += 1
        created_rows += len(wpi_ids)
        if created_persons % 100 == 0:
            conn.commit()
    conn.commit()
    print(f"  [2D] OK: {created_persons:,} personas creadas vía Wikidata y {created_rows:,} filas enlazadas")

    conn.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=None)
    ap.add_argument("--limit-hidden", type=int, default=100)
    ap.add_argument("--limit-wpi", type=int, default=100)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--allow-prod", action="store_true")
    ap.add_argument("--retry-misses", action="store_true", help="Reintentar queries ya cacheadas como None")
    args = ap.parse_args()
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
