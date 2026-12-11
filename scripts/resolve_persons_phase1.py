"""Fase 1 — Resolución determinista local de personas (ocultas + cola works_person_import).

Resuelve personas SIN llamadas externas usando únicamente las tablas locales de
`osap_storage` (`persons`, `persons_aliases`, `persons_identity`, `rism_persons`,
`rism_person_names`):

  Puente RISM -> persona visible existente:
    Vincula cada `rism_canonical_id` con las personas visibles ya existentes en `persons`
    (por `persons_identity` RISM/GND/VIAF o por nombre exacto en `persons.persons_name`).
    Así nunca se promociona ni se crea un duplicado cuando la persona ya existe con otra
    grafía (p. ej. "Ignace Pleyel" -> "Ignaz Pleyel", "Enric Granados" -> "Enrique Granados",
    "Johann Pachelbel(1653-1706 Germany)" -> "Johann Pachelbel").

  1A. Fusión de personas ocultas (`persons_visible=0`) que coinciden de forma exacta y
      unívoca (≥2 tokens) con una persona visible por `persons.persons_name` o vía puente
      `rism_canonical_id`. Reapunta todas las FKs y elimina el duplicado.
  1B. Promoción a visibles de personas ocultas verificadas de forma unívoca en RISM
      (`rism_canonical_id`) que NO existen todavía como visibles, rellenando fechas vacías
      y añadiendo identidades RISM/GND/VIAF.
  1C. Promoción a visibles de personas ocultas que ya tienen `persons_review_status='reviewed'`
      sin motivo de exclusión ni patrones de ruido/manuscrito.
  1D. Resolución de `works_person_import` (`resolved=0`):
      - 1D-i: marca `resolved=2` solo en entidades no-persona explícitas (respetando
        alfabetos no latinos como cirílico/griego).
      - 1D-ii: enlaza en `works_person_roles` las filas que coinciden de forma unívoca con
        una persona existente (por nombre, alias limpio o puente `rism_canonical_id`).
      - 1D-iii: da de alta en `persons` (`visible=1`, `source_system='rism'`) los nombres
        con match unívoco en RISM (≥2 tokens) que NO existen todavía en `persons`, crea sus
        aliases e identidades RISM/GND/VIAF y enlaza todas sus obras.

Por defecto corre en modo `--dry-run` (solo lectura). Para aplicar cambios requiere
`--apply` (y `--allow-prod` sobre `osap_storage`).

Uso:
    .venv/bin/python scripts/resolve_persons_phase1.py --dry-run
    .venv/bin/python scripts/resolve_persons_phase1.py --apply --allow-prod
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import UTC, datetime
import json
from pathlib import Path
import re
import sys
import unicodedata
import uuid
from typing import Any

import pymysql
import yaml

ROOT = Path(__file__).resolve().parent.parent

EXCLUDED_REASONS = {
    "not_person",
    "traditional",
    "no es persona",
}

NON_PERSON_EXACT = {
    "anonymous",
    "anon",
    "anonimo",
    "anonima",
    "desconocido",
    "desconocida",
    "desconegut",
    "desconeguda",
    "unknown",
    "various",
    "varios",
    "varias",
    "trad",
    "traditional",
    "tradicional",
    "popular",
    "composer",
    "compositor",
    "urheber unbekannt",
    "library of congress",
    "biblioteca nacional",
    "biblioteca nacional de espana",
    "s n",
    "s a",
    "n a",
    "none",
    "null",
    "misc",
    "misc tunes",
    "misc traditional",
}

NON_PERSON_RE = re.compile(
    r"(^|\b)(library of congress|biblioteca nacional|urheber unbekannt|"
    r"misc\s+(tunes|traditional|christmas|soundtrack|cartoons|praise|computer)|"
    r"some asian kids|swagg innovations)(\b|$)",
    re.IGNORECASE,
)

# Patrones que indican ruido/nota en lugar de un nombre limpio (para no promover en 1C)
JUNK_NOTE_RE = re.compile(
    r"(\b(composed by|arranged by|arranged for|transcripted by|transcribed by|"
    r"attributed to|feltwell ms|manuscript|ms\.|melodie|satz\b|op\.\s*\d+)\b|^no\s+)",
    re.IGNORECASE,
)

# Patrones de limpieza conservadora (fechas, catálogos, paréntesis con años/país).
_PAREN_DATES = re.compile(
    r"\s*\([^)]*(?:\d{3,4}|germany|france|italy|spain|austria|england|arr\.?|ed\.?)[^)]*\)",
    re.IGNORECASE,
)
_OPEN_PAREN_YEAR = re.compile(r"\s*\(\s*(?:ca?\.?\s*)?\d{3,8}.*$")
_DATE_RANGE = re.compile(
    r"\(?\b(?:ca?\.?|fl\.?|m\.|n\.|d\.|b\.)?\s*\d{3,4}\??\s*[-–—]\s*\d{0,4}\??\)?",
    re.IGNORECASE,
)
_CATALOG_TAIL = re.compile(
    r"\s+\b(?:op\.?|bwv|kv|k\.|hob\.?|woo|hwv|rv|d\.|no\.?|nr\.?)\s*\d+.*$",
    re.IGNORECASE,
)
_BARE_QMARK = re.compile(r"(?<!\w)[,\s]*\?[,\s]*(?!\w)")
_YEAR_RE = re.compile(r"\b(1[0-9]{3}|20[0-2][0-9])\b")
_NON_LATIN_LETTER_RE = re.compile(r"[^\x00-\x7f]")

ROLE_MAP = {
    "composer": 1,
    "lyricist": 2,
    "arranger": 3,
    "orchestrator": 4,
    "transcriber": 5,
    "editor": 6,
    "conductor": 8,
    "artist": 10,
    "performer": 10,
}


def strip_accents(text: str) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")


def clean_display_name(raw: str) -> str:
    s = (raw or "").strip()
    s = _PAREN_DATES.sub(" ", s)
    s = _OPEN_PAREN_YEAR.sub(" ", s)
    s = _DATE_RANGE.sub(" ", s)
    s = _CATALOG_TAIL.sub(" ", s)
    s = _BARE_QMARK.sub(" ", s)
    s = re.sub(r"\s*/+\s*$", "", s)
    s = re.sub(r"\s+", " ", s).strip(" ,;.-")
    return s


_HONORIFIC_RE = re.compile(r"^(?:sir|dr|prof|herr|madame|mme|monsieur|mr|mrs|ms)\s+", re.IGNORECASE)


def norm_key(raw: str) -> str:
    s = strip_accents(clean_display_name(raw)).lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return _HONORIFIC_RE.sub("", s).strip()


def names_compatible(name_a: str, name_b: str) -> bool:
    """Evita falsos merges entre parientes (p. ej. Bernhard vs Heinrich Romberg)."""
    ka = norm_key(flip_comma(name_a))
    kb = norm_key(flip_comma(name_b))
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    ta = [t for t in ka.split() if any(c.isalpha() for c in t)]
    tb = [t for t in kb.split() if any(c.isalpha() for c in t)]
    if len(ta) < 2 or len(tb) < 2:
        return False
    # Tokens de nombre (todos salvo el último apellido)
    fa = ta[:-1]
    fb = tb[:-1]
    for a in fa:
        for b in fb:
            if a == b:
                return True
            if len(a) == 1 and b.startswith(a):
                return True
            if len(b) == 1 and a.startswith(b):
                return True
            if len(a) >= 3 and len(b) >= 3 and (a[:3] == b[:3] or a.startswith(b) or b.startswith(a)):
                return True
    # Permitir variantes ortográficas fonéticas conocidas (Carl/Karl, Ch/Charles, etc.)
    for a in fa:
        for b in fb:
            a_ph = a.replace("k", "c").replace("ph", "f").replace("th", "t")
            b_ph = b.replace("k", "c").replace("ph", "f").replace("th", "t")
            if len(a_ph) >= 3 and len(b_ph) >= 3 and a_ph[:3] == b_ph[:3]:
                return True
    return False


def flip_comma(raw: str) -> str:
    c = clean_display_name(raw)
    if "," in c:
        parts = [p.strip() for p in c.split(",", 1)]
        if parts[0] and parts[1]:
            return f"{parts[1]} {parts[0]}"
    return c


def candidate_keys(raw: str) -> set[str]:
    k1 = norm_key(raw)
    k2 = norm_key(flip_comma(raw))
    return {k for k in (k1, k2) if k}


def has_two_tokens(key: str) -> bool:
    tokens = [t for t in key.split() if any(ch.isalpha() for ch in t)]
    return len(tokens) >= 2


def is_non_person(raw: str) -> bool:
    s = (raw or "").strip()
    if not s:
        return True
    k = norm_key(s)
    # Si al quitar acentos queda vacío pero tiene letras no latinas (cirílico, griego, CJK...),
    # NO es ruido vacío.
    if not k:
        if any(ch.isalpha() for ch in s):
            return False
        return True
    if k in NON_PERSON_EXACT:
        return True
    if NON_PERSON_RE.search(strip_accents(s)):
        return True
    return False


def parse_rism_dates(dates: str | None) -> tuple[str | None, str | None]:
    if not dates:
        return None, None
    m = re.match(r"^\s*(?:ca?\.?\s*)?(\d{4})\??\s*[-–—]\s*(?:ca?\.?\s*)?(\d{4})?", dates)
    if m:
        return m.group(1), (m.group(2) or None)
    m_death = re.match(r"^\s*[-–—]\s*(?:ca?\.?\s*)?(\d{4})", dates)
    if m_death:
        return None, m_death.group(1)
    years = _YEAR_RE.findall(dates)
    if len(years) >= 2:
        return years[0], years[1]
    return None, None


def format_rism_display_name(rism_name: str) -> str:
    s = (rism_name or "").strip()
    if "," in s:
        parts = [p.strip() for p in s.split(",", 1)]
        if parts[0] and parts[1]:
            return f"{parts[1]} {parts[0]}"
    return s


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


def merge_person(cur: pymysql.cursors.DictCursor, dup_id: str, canon_id: str, dup_name: str) -> None:
    """Reapunta todas las FKs de dup_id -> canon_id y elimina dup_id."""
    cur.execute(
        "SELECT works_person_roles_work_id AS wid, works_person_roles_role_id AS rid, "
        "works_person_roles_order AS ord "
        "FROM works_person_roles WHERE works_person_roles_person_id=%s",
        (dup_id,),
    )
    for r in cur.fetchall():
        cur.execute(
            "INSERT IGNORE INTO works_person_roles "
            "(works_person_roles_work_id, works_person_roles_person_id, "
            "works_person_roles_role_id, works_person_roles_order) "
            "VALUES (%s, %s, %s, %s)",
            (r["wid"], canon_id, r["rid"], r["ord"]),
        )
    cur.execute("DELETE FROM works_person_roles WHERE works_person_roles_person_id=%s", (dup_id,))

    cur.execute(
        "UPDATE IGNORE representation_persons SET representation_persons_person_id=%s "
        "WHERE representation_persons_person_id=%s",
        (canon_id, dup_id),
    )
    cur.execute(
        "DELETE FROM representation_persons WHERE representation_persons_person_id=%s",
        (dup_id,),
    )

    for table, col in (
        ("import_person_parse", "person_id"),
        ("work_attribution_audit", "person_id"),
        ("work_ai_review_relations", "person_id"),
        ("work_person_ai_proposals", "candidate_person_id"),
        ("persons_evidence", "persons_id"),
    ):
        cur.execute(f"UPDATE IGNORE `{table}` SET `{col}`=%s WHERE `{col}`=%s", (canon_id, dup_id))
        cur.execute(f"DELETE FROM `{table}` WHERE `{col}`=%s", (dup_id,))

    cur.execute(
        "UPDATE IGNORE persons_identity SET persons_id=%s WHERE persons_id=%s",
        (canon_id, dup_id),
    )
    cur.execute("DELETE FROM persons_identity WHERE persons_id=%s", (dup_id,))

    cur.execute(
        "UPDATE IGNORE persons_aliases SET person_id=%s WHERE person_id=%s",
        (canon_id, dup_id),
    )
    cur.execute("DELETE FROM persons_aliases WHERE person_id=%s", (dup_id,))

    norm_dup = norm_key(dup_name)
    if norm_dup and len(dup_name) <= 255 and not is_non_person(dup_name) and not JUNK_NOTE_RE.search(dup_name):
        cur.execute(
            "INSERT IGNORE INTO persons_aliases "
            "(person_id, person_aliases_alias, person_aliases_normalized_alias, "
            "person_aliases_name_type, person_aliases_source) "
            "VALUES (%s, %s, %s, 'alias', 'phase1-merge')",
            (canon_id, dup_name[:1024], norm_dup[:1024]),
        )

    cur.execute("DELETE FROM persons WHERE persons_id=%s", (dup_id,))


def add_rism_identities(
    cur: pymysql.cursors.DictCursor,
    person_id: str,
    person_name: str,
    rism_row: dict[str, Any],
) -> None:
    norm_name = norm_key(person_name)[:128]
    pairs = [("rism", rism_row.get("canon_id") or rism_row["rism_person_id"])]
    if rism_row.get("rism_gnd"):
        pairs.append(("gnd", str(rism_row["rism_gnd"]).strip()))
    if rism_row.get("rism_viaf"):
        pairs.append(("viaf", str(rism_row["rism_viaf"]).strip()))

    for id_type, id_val in pairs:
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
                "VALUES (%s, %s, %s, %s, %s, 'rism', 1)",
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

    # 1. Cargar personas + conteo de obras
    cur.execute(
        "SELECT p.persons_id, p.persons_name, p.persons_visible, p.persons_source_system, "
        "p.persons_review_status, p.persons_review_reason, p.persons_birth_year, "
        "p.persons_death_year, COUNT(DISTINCT r.works_person_roles_work_id) AS works_count "
        "FROM persons p "
        "LEFT JOIN works_person_roles r ON r.works_person_roles_person_id = p.persons_id "
        "GROUP BY p.persons_id"
    )
    all_persons = cur.fetchall()
    persons_by_id = {p["persons_id"]: p for p in all_persons}

    # Índice limpio solo por persons_name (sin aliases ruidosos para 1A)
    vis_name_index: dict[str, set[str]] = defaultdict(set)
    hid_name_index: dict[str, set[str]] = defaultdict(set)
    for p in all_persons:
        target = vis_name_index if p["persons_visible"] else hid_name_index
        for k in candidate_keys(p["persons_name"]):
            target[k].add(p["persons_id"])

    # 2. Cargar RISM (usando rism_canonical_id para deduplicar)
    cur.execute(
        "SELECT rism_person_id, COALESCE(rism_canonical_id, rism_person_id) AS canon_id, "
        "rism_name, rism_dates, rism_professions, rism_is_composer, rism_gnd, rism_viaf "
        "FROM rism_persons"
    )
    rism_by_canon: dict[str, dict[str, Any]] = {}
    rism_pid_to_canon: dict[str, str] = {}
    rism_gnd_to_canon: dict[str, set[str]] = defaultdict(set)
    rism_viaf_to_canon: dict[str, set[str]] = defaultdict(set)
    for r in cur.fetchall():
        cid = r["canon_id"]
        rism_pid_to_canon[r["rism_person_id"]] = cid
        if r.get("rism_gnd"):
            rism_gnd_to_canon[str(r["rism_gnd"]).strip()].add(cid)
        if r.get("rism_viaf"):
            rism_viaf_to_canon[str(r["rism_viaf"]).strip()].add(cid)
        prev = rism_by_canon.get(cid)
        if prev is None or (r["rism_person_id"] == cid) or (not prev["rism_dates"] and r["rism_dates"]):
            rism_by_canon[cid] = r

    rism_name_index: dict[str, set[str]] = defaultdict(set)
    rism_variants_by_canon: dict[str, set[str]] = defaultdict(set)
    cur.execute("SELECT rism_person_id, rism_person_names_name FROM rism_person_names")
    for row in cur.fetchall():
        cid = rism_pid_to_canon.get(row["rism_person_id"])
        if not cid:
            continue
        name = (row["rism_person_names_name"] or "").strip()
        if not name:
            continue
        rism_variants_by_canon[cid].add(name)
        for k in candidate_keys(name):
            rism_name_index[k].add(cid)

    # 3. Puente: rism_canonical_id -> personas VISIBLES ya existentes
    #    (vía persons_identity rism/gnd/viaf O vía coincidencia exacta de persons.persons_name)
    rism_canon_to_vis_pid: dict[str, set[str]] = defaultdict(set)
    cur.execute(
        "SELECT pi.persons_id, pi.identity_type, pi.identity_value "
        "FROM persons_identity pi "
        "JOIN persons p ON p.persons_id = pi.persons_id "
        "WHERE p.persons_visible = 1 AND pi.identity_type IN ('rism', 'gnd', 'viaf')"
    )
    for row in cur.fetchall():
        pid = row["persons_id"]
        itype = row["identity_type"]
        ival = (row["identity_value"] or "").strip()
        if not ival:
            continue
        if itype == "rism":
            cid = rism_pid_to_canon.get(ival) or (ival if ival in rism_by_canon else None)
            if cid:
                rism_canon_to_vis_pid[cid].add(pid)
        elif itype == "gnd":
            for cid in rism_gnd_to_canon.get(ival, set()):
                rism_canon_to_vis_pid[cid].add(pid)
        elif itype == "viaf":
            for cid in rism_viaf_to_canon.get(ival, set()):
                rism_canon_to_vis_pid[cid].add(pid)

    for p in all_persons:
        if not p["persons_visible"]:
            continue
        multi_keys = {k for k in candidate_keys(p["persons_name"]) if has_two_tokens(k)}
        rm: set[str] = set()
        for k in multi_keys:
            rm.update(rism_name_index.get(k, set()))
        if len(rm) == 1:
            rism_canon_to_vis_pid[next(iter(rm))].add(p["persons_id"])

    # === FASE 1A, 1B, 1C sobre personas ocultas ===
    plan_1a_merges: list[dict[str, Any]] = []
    plan_1b_rism_promote: list[dict[str, Any]] = []
    plan_1c_reviewed_promote: list[dict[str, Any]] = []
    hidden_skipped_excluded = 0
    hidden_ambiguous_vis = 0
    hidden_ambiguous_rism = 0

    hidden_persons = [p for p in all_persons if not p["persons_visible"]]
    hidden_persons.sort(key=lambda x: (-int(x["works_count"]), x["persons_name"]))

    merged_to_canon: dict[str, str] = {}
    promoted_ids: set[str] = set()
    # Si varias ocultas apuntan al mismo rism_canonical_id (sin visible previo),
    # la primera (con más obras) se promueve en 1B y las demás se fusionan en ella (1A).
    rism_canon_promoted_pid: dict[str, str] = {}

    for p in hidden_persons:
        pid = p["persons_id"]
        name = p["persons_name"] or ""
        reason = (p["persons_review_reason"] or "").strip().lower()
        if reason in EXCLUDED_REASONS or is_non_person(name):
            hidden_skipped_excluded += 1
            continue

        keys = candidate_keys(name)
        multi_keys = {k for k in keys if has_two_tokens(k)}

        # 1A-i: Match exacto unívoco contra persons.persons_name visible (≥2 tokens)
        vis_matches: set[str] = set()
        for k in multi_keys:
            vis_matches.update(vis_name_index.get(k, set()))
        if len(vis_matches) == 1:
            canon_id = next(iter(vis_matches))
            if canon_id != pid:
                plan_1a_merges.append(
                    {
                        "dup_id": pid,
                        "dup_name": name,
                        "works_count": int(p["works_count"]),
                        "canon_id": canon_id,
                        "canon_name": persons_by_id[canon_id]["persons_name"],
                        "via": "name",
                    }
                )
                merged_to_canon[pid] = canon_id
                continue
        elif len(vis_matches) > 1:
            hidden_ambiguous_vis += 1
            continue

        # 1A-ii / 1B: Match unívoco contra RISM (≥2 tokens)
        rism_matches: set[str] = set()
        for k in multi_keys:
            rism_matches.update(rism_name_index.get(k, set()))
        if len(rism_matches) == 1:
            cid = next(iter(rism_matches))
            existing_vis = rism_canon_to_vis_pid.get(cid, set())
            if len(existing_vis) == 1:
                canon_id = next(iter(existing_vis))
                canon_name = persons_by_id[canon_id]["persons_name"]
                if names_compatible(name, canon_name):
                    # Ya existe como persona visible -> FUSIONAR (1A), no promocionar duplicado
                    plan_1a_merges.append(
                        {
                            "dup_id": pid,
                            "dup_name": name,
                            "works_count": int(p["works_count"]),
                            "canon_id": canon_id,
                            "canon_name": canon_name,
                            "via": f"rism:{cid}",
                        }
                    )
                    merged_to_canon[pid] = canon_id
                    continue
                else:
                    hidden_ambiguous_vis += 1
                    continue
            elif len(existing_vis) > 1:
                hidden_ambiguous_vis += 1
                continue

            # Si otra oculta con más obras ya se promovió para este mismo RISM -> fusionar con ella
            if cid in rism_canon_promoted_pid:
                canon_id = rism_canon_promoted_pid[cid]
                plan_1a_merges.append(
                    {
                        "dup_id": pid,
                        "dup_name": name,
                        "works_count": int(p["works_count"]),
                        "canon_id": canon_id,
                        "canon_name": persons_by_id[canon_id]["persons_name"],
                        "via": f"rism-hidden-dedup:{cid}",
                    }
                )
                merged_to_canon[pid] = canon_id
                continue

            # No existe visible: promover en 1B (limpiando sufijo '/' si lo tenía)
            rrow = rism_by_canon[cid]
            b_yr, d_yr = parse_rism_dates(rrow.get("rism_dates"))
            clean_name = clean_display_name(name)
            plan_1b_rism_promote.append(
                {
                    "persons_id": pid,
                    "persons_name": name,
                    "clean_name": clean_name if clean_name and clean_name != name else None,
                    "works_count": int(p["works_count"]),
                    "rism_canonical_id": cid,
                    "rism_name": rrow["rism_name"],
                    "rism_dates": rrow["rism_dates"],
                    "fill_birth": b_yr if not p["persons_birth_year"] else None,
                    "fill_death": d_yr if not p["persons_death_year"] else None,
                }
            )
            promoted_ids.add(pid)
            rism_canon_promoted_pid[cid] = pid
            rism_canon_to_vis_pid[cid].add(pid)
            continue
        elif len(rism_matches) > 1:
            hidden_ambiguous_rism += 1
            continue

        # 1C: Ya reviewed, sin motivo de exclusión y sin pinta de ruido/nota
        if (
            p["persons_review_status"] == "reviewed"
            and (not reason or reason.startswith("revisado por ia"))
            and not JUNK_NOTE_RE.search(name)
        ):
            plan_1c_reviewed_promote.append(
                {
                    "persons_id": pid,
                    "persons_name": name,
                    "works_count": int(p["works_count"]),
                    "source": p["persons_source_system"],
                }
            )
            promoted_ids.add(pid)

    # Construir índice actualizado de personas activas (visibles + promovidas en 1B/1C) para 1D
    active_index: dict[str, set[str]] = defaultdict(set)
    for k, pids in vis_name_index.items():
        active_index[k].update(pids)
    for k, pids in hid_name_index.items():
        for pid in pids:
            if pid in merged_to_canon:
                active_index[k].add(merged_to_canon[pid])
            elif pid in promoted_ids:
                active_index[k].add(pid)

    # === FASE 1D sobre works_person_import (resolved=0) ===
    cur.execute(
        "SELECT id, works_id, works_person_import_name AS name, "
        "works_person_import_role AS role, works_person_import_source AS source "
        "FROM works_person_import WHERE works_person_import_resolved = 0"
    )
    wpi_rows = cur.fetchall()

    wpi_by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in wpi_rows:
        wpi_by_name[row["name"]].append(row)

    plan_1d_noise: list[dict[str, Any]] = []
    plan_1d_link_existing: list[dict[str, Any]] = []
    rism_create_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    wpi_ambiguous_existing = 0
    wpi_ambiguous_rism = 0
    wpi_unmatched_names = 0
    wpi_unmatched_rows = 0

    for raw_name, rows in sorted(wpi_by_name.items(), key=lambda kv: -len(kv[1])):
        if is_non_person(raw_name):
            plan_1d_noise.append({"name": raw_name, "rows": len(rows), "ids": [r["id"] for r in rows]})
            continue

        keys = candidate_keys(raw_name)
        multi_keys = {k for k in keys if has_two_tokens(k)}

        # 1D-ii (por nombre exacto limpio contra personas visibles/promovidas)
        matches: set[str] = set()
        for k in multi_keys:
            matches.update(active_index.get(k, set()))
        if len(matches) == 1:
            pid = next(iter(matches))
            plan_1d_link_existing.append(
                {
                    "raw_name": raw_name,
                    "person_id": pid,
                    "person_name": persons_by_id[pid]["persons_name"],
                    "via": "name",
                    "rows": len(rows),
                    "items": [(r["id"], r["works_id"], r["role"]) for r in rows],
                }
            )
            continue
        elif len(matches) > 1:
            wpi_ambiguous_existing += 1
            wpi_unmatched_names += 1
            wpi_unmatched_rows += len(rows)
            continue

        # 1D-ii / 1D-iii vía RISM unívoco (≥2 tokens)
        rism_matches: set[str] = set()
        for k in multi_keys:
            rism_matches.update(rism_name_index.get(k, set()))
        if len(rism_matches) == 1:
            cid = next(iter(rism_matches))
            existing_vis = rism_canon_to_vis_pid.get(cid, set())
            if len(existing_vis) == 1:
                pid = next(iter(existing_vis))
                canon_name = persons_by_id[pid]["persons_name"]
                if names_compatible(raw_name, canon_name):
                    # Ya existe como persona visible (o promovida en 1B) -> ENLAZAR (1D-ii)
                    plan_1d_link_existing.append(
                        {
                            "raw_name": raw_name,
                            "person_id": pid,
                            "person_name": canon_name,
                            "via": f"rism:{cid}",
                            "rows": len(rows),
                            "items": [(r["id"], r["works_id"], r["role"]) for r in rows],
                        }
                    )
                    continue
                else:
                    wpi_ambiguous_existing += 1
                    wpi_unmatched_names += 1
                    wpi_unmatched_rows += len(rows)
                    continue
            elif len(existing_vis) > 1:
                wpi_ambiguous_existing += 1
                wpi_unmatched_names += 1
                wpi_unmatched_rows += len(rows)
                continue
            else:
                # No existe todavía -> CREAR en 1D-iii
                rism_create_groups[cid].append({"raw_name": raw_name, "rows": rows})
                continue
        elif len(rism_matches) > 1:
            wpi_ambiguous_rism += 1

        wpi_unmatched_names += 1
        wpi_unmatched_rows += len(rows)

    plan_1d_create_rism: list[dict[str, Any]] = []
    for cid, grp in sorted(
        rism_create_groups.items(),
        key=lambda kv: -sum(len(g["rows"]) for g in kv[1]),
    ):
        rrow = rism_by_canon[cid]
        b_yr, d_yr = parse_rism_dates(rrow.get("rism_dates"))
        total_rows = sum(len(g["rows"]) for g in grp)
        plan_1d_create_rism.append(
            {
                "rism_canonical_id": cid,
                "display_name": format_rism_display_name(rrow["rism_name"]),
                "rism_name": rrow["rism_name"],
                "rism_dates": rrow["rism_dates"],
                "birth_year": b_yr,
                "death_year": d_yr,
                "raw_names": [g["raw_name"] for g in grp],
                "rows": total_rows,
                "items": [
                    (r["id"], r["works_id"], r["role"])
                    for g in grp
                    for r in g["rows"]
                ],
            }
        )

    # === RESUMEN ===
    print("\n================ RESUMEN FASE 1 (v2 con puente RISM) ================")
    print(f"[1A] Ocultas -> fusionar con visible/RISM  : {len(plan_1a_merges):,} personas "
          f"({sum(x['works_count'] for x in plan_1a_merges):,} obras)")
    print(f"[1B] Ocultas -> promover por RISM (nuevas) : {len(plan_1b_rism_promote):,} personas "
          f"({sum(x['works_count'] for x in plan_1b_rism_promote):,} obras)")
    print(f"[1C] Ocultas -> promover ya 'reviewed'     : {len(plan_1c_reviewed_promote):,} personas "
          f"({sum(x['works_count'] for x in plan_1c_reviewed_promote):,} obras)")
    print(f"     (ocultas excluidas/ruido: {hidden_skipped_excluded:,} | "
          f"ambiguas vis: {hidden_ambiguous_vis:,} | ambiguas RISM: {hidden_ambiguous_rism:,})")
    print(f"[1D-i]  WPI -> marcar no-persona (res=2)   : {len(plan_1d_noise):,} nombres "
          f"({sum(x['rows'] for x in plan_1d_noise):,} filas)")
    print(f"[1D-ii] WPI -> enlazar a persona existente : {len(plan_1d_link_existing):,} nombres "
          f"({sum(x['rows'] for x in plan_1d_link_existing):,} filas)")
    print(f"[1D-iii] WPI -> crear desde RISM y enlazar : {len(plan_1d_create_rism):,} personas nuevas "
          f"({sum(len(x['raw_names']) for x in plan_1d_create_rism):,} nombres, "
          f"{sum(x['rows'] for x in plan_1d_create_rism):,} filas)")
    print(f"     (WPI pendientes tras Fase 1: {wpi_unmatched_names:,} nombres / {wpi_unmatched_rows:,} filas | "
          f"ambiguos vis: {wpi_ambiguous_existing:,} | ambiguos RISM: {wpi_ambiguous_rism:,})")

    print("\n--- Muestra 1A (Top 15 fusiones oculta -> visible) ---")
    for x in plan_1a_merges[:15]:
        print(f"  {x['works_count']:>5} obras | {x['dup_name']!r}  -->  {x['canon_name']!r}  [{x['via']}]")

    print("\n--- Muestra 1B (Top 15 ocultas promovidas por RISM) ---")
    for x in plan_1b_rism_promote[:15]:
        print(f"  {x['works_count']:>5} obras | {x['persons_name']!r}  ==  RISM {x['rism_name']!r} ({x['rism_dates']})")

    print("\n--- Muestra 1C (Top 10 ocultas ya reviewed promovidas) ---")
    for x in plan_1c_reviewed_promote[:10]:
        print(f"  {x['works_count']:>5} obras | {x['persons_name']!r} [{x['source']}]")

    print("\n--- Muestra 1D-i (no-persona marcados resolved=2) ---")
    for x in plan_1d_noise[:15]:
        print(f"  {x['rows']:>5} filas | {x['name']!r}")

    print("\n--- Muestra 1D-ii (Top 15 WPI enlazados a persona existente) ---")
    for x in plan_1d_link_existing[:15]:
        print(f"  {x['rows']:>5} filas | {x['raw_name']!r}  -->  {x['person_name']!r}  [{x['via']}]")

    print("\n--- Muestra 1D-iii (Top 15 personas nuevas creadas desde RISM) ---")
    for x in plan_1d_create_rism[:15]:
        print(f"  {x['rows']:>5} filas | {x['display_name']!r} ({x['rism_dates']})  <-  {x['raw_names'][:2]}")

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_path = ROOT / "var" / f"resolve_persons_phase1_{stamp}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {
                "applied": args.apply,
                "database": db_cfg["database"],
                "counts": {
                    "1a_merges": len(plan_1a_merges),
                    "1b_rism_promote": len(plan_1b_rism_promote),
                    "1c_reviewed_promote": len(plan_1c_reviewed_promote),
                    "1d_noise_names": len(plan_1d_noise),
                    "1d_noise_rows": sum(x["rows"] for x in plan_1d_noise),
                    "1d_link_existing_names": len(plan_1d_link_existing),
                    "1d_link_existing_rows": sum(x["rows"] for x in plan_1d_link_existing),
                    "1d_create_rism_persons": len(plan_1d_create_rism),
                    "1d_create_rism_rows": sum(x["rows"] for x in plan_1d_create_rism),
                },
                "plan_1a_merges": plan_1a_merges,
                "plan_1b_rism_promote": plan_1b_rism_promote,
                "plan_1c_reviewed_promote": plan_1c_reviewed_promote,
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

    # === APLICACIÓN EN TRANSACCIONES POR BLOQUE ===
    print("\nAplicando cambios...")

    # 1B primero (por si 1A fusiona una oculta contra otra oculta recién promovida)
    for x in plan_1b_rism_promote:
        pid = x["persons_id"]
        rrow = rism_by_canon[x["rism_canonical_id"]]
        new_name = x["clean_name"] or x["persons_name"]
        cur.execute(
            "UPDATE persons SET persons_visible=1, persons_review_status='reviewed', "
            "persons_name=%s, "
            "persons_birth_year=COALESCE(persons_birth_year, %s), "
            "persons_death_year=COALESCE(persons_death_year, %s), "
            "persons_updated_at=NOW(6) WHERE persons_id=%s",
            (new_name[:1024], x["fill_birth"], x["fill_death"], pid),
        )
        add_rism_identities(cur, pid, new_name, rrow)
        cur.execute(
            "INSERT INTO persons_evidence (persons_id, persons_evidence_rule, "
            "persons_evidence_decision, persons_evidence_reason, persons_evidence_anchor_type, "
            "persons_evidence_anchor_value, persons_evidence_channels, "
            "persons_evidence_identifiers_used, persons_evidence_matcher_version) "
            "VALUES (%s,'phase1-rism','promote','rism_exact_unique','rism',%s,"
            "'[\"rism\"]','[\"rism\"]','phase1-v2')",
            (pid, x["rism_canonical_id"]),
        )
    conn.commit()
    print(f"  [1B] OK: {len(plan_1b_rism_promote):,} personas promovidas vía RISM")

    # 1A: Fusiones
    for x in plan_1a_merges:
        merge_person(cur, x["dup_id"], x["canon_id"], x["dup_name"])
    conn.commit()
    print(f"  [1A] OK: {len(plan_1a_merges):,} fusiones aplicadas")

    # 1C: Promociones ya reviewed
    for x in plan_1c_reviewed_promote:
        pid = x["persons_id"]
        cur.execute(
            "UPDATE persons SET persons_visible=1, persons_updated_at=NOW(6) WHERE persons_id=%s",
            (pid,),
        )
        cur.execute(
            "INSERT INTO persons_evidence (persons_id, persons_evidence_rule, "
            "persons_evidence_decision, persons_evidence_reason, persons_evidence_anchor_type, "
            "persons_evidence_anchor_value, persons_evidence_channels, "
            "persons_evidence_identifiers_used, persons_evidence_matcher_version) "
            "VALUES (%s,'phase1-reviewed','promote','already_reviewed','none','none',"
            "'[\"reviewed\"]','[]','phase1-v2')",
            (pid,),
        )
    conn.commit()
    print(f"  [1C] OK: {len(plan_1c_reviewed_promote):,} personas reviewed promovidas")

    # 1D-i: Marcar ruido como resolved=2
    noise_ids = [wid for x in plan_1d_noise for wid in x["ids"]]
    for i in range(0, len(noise_ids), 2000):
        chunk = noise_ids[i : i + 2000]
        ph = ",".join(["%s"] * len(chunk))
        cur.execute(
            f"UPDATE works_person_import SET works_person_import_resolved=2 WHERE id IN ({ph})",
            chunk,
        )
    conn.commit()
    print(f"  [1D-i] OK: {len(noise_ids):,} filas ruido marcadas resolved=2")

    # 1D-ii: Enlazar WPI existentes
    linked_rows = 0
    for x in plan_1d_link_existing:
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
    print(f"  [1D-ii] OK: {linked_rows:,} filas WPI enlazadas a personas existentes")

    # 1D-iii: Crear nuevas personas desde RISM y enlazar
    created_persons = 0
    created_links = 0
    for x in plan_1d_create_rism:
        new_pid = str(uuid.uuid4())
        rrow = rism_by_canon[x["rism_canonical_id"]]
        display = x["display_name"][:1024]
        cur.execute(
            "INSERT INTO persons "
            "(persons_id, persons_name, persons_visible, persons_birth_year, persons_death_year, "
            "persons_status, persons_review_status, persons_source_system, persons_type) "
            "VALUES (%s, %s, 1, %s, %s, 'active', 'reviewed', 'rism', 'person')",
            (new_pid, display, x["birth_year"], x["death_year"]),
        )
        aliases_to_add = set(rism_variants_by_canon.get(x["rism_canonical_id"], set()))
        aliases_to_add.update(x["raw_names"])
        for al in aliases_to_add:
            nal = norm_key(al)
            if nal and len(al) <= 1024:
                cur.execute(
                    "INSERT IGNORE INTO persons_aliases "
                    "(person_id, person_aliases_alias, person_aliases_normalized_alias, "
                    "person_aliases_name_type, person_aliases_source) "
                    "VALUES (%s, %s, %s, 'alias', 'rism')",
                    (new_pid, al[:1024], nal[:1024]),
                )
        add_rism_identities(cur, new_pid, display, rrow)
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
        created_links += len(wpi_ids)
        if created_persons % 250 == 0:
            conn.commit()
    conn.commit()
    print(f"  [1D-iii] OK: {created_persons:,} personas RISM creadas y {created_links:,} filas enlazadas")

    conn.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=None, help="Override del nombre de BD (por defecto config.yaml)")
    ap.add_argument("--dry-run", action="store_true", help="Solo simulación (comportamiento por defecto)")
    ap.add_argument("--apply", action="store_true", help="Aplicar cambios en BD")
    ap.add_argument("--allow-prod", action="store_true", help="Confirmación explícita sobre osap_storage")
    args = ap.parse_args()
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
