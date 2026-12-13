"""Limpia nombres malformados en `osap_storage.persons` y promueve autores verificables.

Acciones deterministas sobre `persons` (solo filas activas `persons_merged_into IS NULL`):
  1. Elimina etiquetas `@desambiguación` heredadas de CPDL (`John @Welsh author Williams`).
  2. Elimina prefijos de rol (`Composer `, `Arranger `, `Editor `, `By `) y puntuación suelta
     en extremos (`/`, `,`, `;`, `:`, `-`).
  3. Extrae fechas entre paréntesis al final del nombre (`Nombre (1804-1857)`) rellenando
     `persons_birth_year` / `persons_death_year` si estaban vacíos.
  4. Normaliza nombres completamente en MAYÚSCULAS (`BILL NOKES` -> `Bill Nokes`)
     respetando iniciales y números romanos.
  5. Si tras limpiar un `persons_visible = 0` coincide exactamente con un `persons_visible = 1`
     existente, reasigna sus filas de `works_person_roles` al canónico y marca `persons_merged_into`.
  6. Promueve a `persons_visible = 1` las personas ocultas con obras cuyo nombre es limpio
     y que tienen evidencia (fechas, biografía, nacionalidad, `persons_identity` o match en `rism_persons`).

Por defecto corre en `--dry-run`. Para aplicar: `--apply --allow-prod`.

Uso:
    .venv/bin/python scripts/clean_persons_names.py --dry-run
    .venv/bin/python scripts/clean_persons_names.py --apply --allow-prod
"""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
import re
import sys
from typing import Any
import unicodedata

import pymysql
import yaml

ROOT = Path(__file__).resolve().parent.parent

_CPDL_AT_RE = re.compile(r"\s*@[a-zA-Z0-9_]+(?:\s+(?:author|era|composer|publisher|tenor|bass|soprano|alto|priest|monk|king|duke|bishop|poet|organist|violinist|pianist|jr|sr|the\s+\w+))?\s*", re.IGNORECASE)
_ROLE_PREFIX_RE = re.compile(r"^(?:composer|arranger|editor|transcriber|lyricist|librettist|music\s+by|arranged\s+by|edited\s+by|by)\s*[:\-]?\s+", re.IGNORECASE)
_PAREN_DATES_RE = re.compile(r"\s*\(\s*(?:(?:b\.|c\.|ca\.|fl\.)\s*)?(1[0-9]{3}|20[0-2][0-9])\s*[-–—]\s*(1[0-9]{3}|20[0-2][0-9])?\s*\)\s*$")
_MOJIBAKE_RE = re.compile(r"[ÃÂÐÑ][\x80-\xbf]|ãã|Â½|1⁄2")
_BAD_PROMOTE_RE = re.compile(
    r"\b(?:anon|anonymous|unknown|traditional|tradicional|various|varios|http|www\.|@|musescore|arr\.|arranged|lyrics|accompaniment|taken down|donated by|ensemble|band|orchestra|choir|chorus|quartet|trio|quintet)\b",
    re.IGNORECASE,
)
_ROMAN_RE = re.compile(r"^(?:I|II|III|IV|V|VI|VII|VIII|IX|X)$")
_PARTICLES = {"da", "de", "del", "della", "di", "du", "la", "le", "van", "von", "zu", "zum", "zur", "y", "e", "d'", "l'"}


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


def norm_name(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^a-z0-9\s]", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def smart_title_case(s: str) -> str:
    tokens = s.split()
    out = []
    for i, tok in enumerate(tokens):
        if _ROMAN_RE.match(tok):
            out.append(tok)
        elif re.match(r"^[A-Z]\.$", tok):
            out.append(tok)
        elif i > 0 and tok.lower() in _PARTICLES:
            out.append(tok.lower())
        else:
            out.append(tok.capitalize())
    return " ".join(out)


def clean_person_name(name: str) -> tuple[str, str | None, str | None]:
    s = (name or "").strip()
    if not s:
        return s, None, None
    birth: str | None = None
    death: str | None = None

    # No tocar si es una URL larga, mojibake o nota con varias personas
    if "http://" in s.lower() or "https://" in s.lower() or "http //" in s.lower() or _MOJIBAKE_RE.search(s):
        return s, None, None
    if re.search(r"[ØÙÐÑ]{2,}", s):
        return s, None, None

    # 1. CPDL @disambiguation (ej. "John @Welsh author Williams")
    if "@" in s and " " in s and not re.search(r"\S+@\S+\.\S+", s):
        s2 = _CPDL_AT_RE.sub(" ", s)
        s2 = re.sub(r"\s+", " ", s2).strip()
        if len(s2) >= 4:
            s = s2

    # 2. Prefijo de rol ("Composer ZUN", "music by John Lennon") — evitar frases tipo "By permission..."
    if not re.match(r"^by\s+(?:permission|courtesy|request|the|a|an)\b", s, re.IGNORECASE):
        s2 = _ROLE_PREFIX_RE.sub("", s).strip()
        if len(s2) >= 3 and len(s2.split()) <= 4:
            s = s2

    # 3. Fechas entre paréntesis al final ("Name (1804-1857)")
    m = _PAREN_DATES_RE.search(s)
    if m:
        cand = s[: m.start()].strip(" ,;:-")
        if len(cand) >= 4:
            birth = m.group(1)
            death = m.group(2)
            s = cand

    # 4. Puntuación suelta en extremos
    s = re.sub(r"^[\s/,:;\-]+|[\s/,:;\-]+$", "", s).strip()
    s = re.sub(r"\s+", " ", s).strip()

    # 5. ALL CAPS -> Title Case (solo si >= 2 palabras, >= 6 chars, sin dígitos)
    if len(s) >= 6 and " " in s and s.isupper() and not any(ch.isdigit() for ch in s):
        s = smart_title_case(s)

    return s, birth, death


def is_clean_promotable_name(name: str) -> bool:
    s = (name or "").strip()
    if len(s) < 5 or len(s) > 80:
        return False
    if any(ch.isdigit() for ch in s):
        return False
    if _MOJIBAKE_RE.search(s) or _BAD_PROMOTE_RE.search(s):
        return False
    if re.search(r"[/\\|@<>{}\[\]=()]", s):
        return False
    if re.match(r"^(?:aka|from|would|untitled|tunes|carol|hymn|song|psalm|dance|march|waltz)\b", s, re.IGNORECASE):
        return False
    if s[0].islower():
        return False
    tokens = [t for t in re.split(r"[\s,]+", s) if t]
    if len(tokens) < 2 or len(tokens) > 5:
        return False
    alpha_tokens = [t for t in tokens if len(re.sub(r"[^A-Za-zÀ-ÿ]", "", t)) >= 2]
    return len(alpha_tokens) >= 2


def run(args: argparse.Namespace) -> int:
    db_cfg = load_db_config(args.db)
    if args.apply and db_cfg["database"] == "osap_storage" and not args.allow_prod:
        print("ERROR: --apply sobre osap_storage requiere --allow-prod", file=sys.stderr)
        return 2

    conn = pymysql.connect(**db_cfg)
    cur = conn.cursor()
    print(f"Conectado a {db_cfg['database']} ({'APPLY' if args.apply else 'DRY-RUN'})", flush=True)

    # Cargar conjunto de personas con obras
    cur.execute("SELECT DISTINCT works_person_roles_person_id AS pid FROM works_person_roles")
    with_works = {str(r["pid"]) for r in cur.fetchall()}

    # Cargar personas con identidad externa real (Wikidata/VIAF/ISNI/RISM/MusicBrainz/BNE/LCCN/GND/BnF)
    cur.execute(
        "SELECT DISTINCT persons_id AS pid FROM persons_identity "
        "WHERE persons_id IS NOT NULL "
        "  AND LOWER(identity_type) IN ('wikidata', 'viaf', 'isni', 'rism', 'musicbrainz', 'bne', 'lccn', 'gnd', 'bnf', 'imslp')"
    )
    with_identity = {str(r["pid"]) for r in cur.fetchall()}

    # Cargar nombres normalizados de rism_persons
    rism_names: set[str] = set()
    cur.execute(
        "SELECT DISTINCT rism_person_names_normalized AS nm "
        "FROM rism_person_names WHERE rism_person_names_normalized IS NOT NULL AND rism_person_names_normalized != ''"
    )
    for r in cur.fetchall():
        rism_names.add(str(r["nm"]).strip().lower())
    print(f"Cargados: {len(with_works):,} con obras, {len(with_identity):,} con identidad, {len(rism_names):,} nombres RISM", flush=True)

    cur.execute(
        "SELECT persons_id, persons_name, persons_visible, persons_birth_year, persons_death_year, "
        "persons_biography_summary, persons_nationality "
        "FROM persons WHERE persons_merged_into IS NULL"
    )
    rows = cur.fetchall()

    visible_by_norm: dict[str, str] = {}
    for r in rows:
        if int(r["persons_visible"] or 0) == 1:
            k = norm_name(str(r["persons_name"] or ""))
            if k and k not in visible_by_norm:
                visible_by_norm[k] = str(r["persons_id"])

    renames: list[tuple[str, str | None, str | None, str, str, str]] = []
    merges: list[tuple[str, str, str]] = []  # (hidden_pid, target_visible_pid, name)
    promotes: list[tuple[str, str, str]] = []  # (pid, name, reason)
    promote_reasons: Counter[str] = Counter()

    for r in rows:
        pid = str(r["persons_id"])
        orig_name = str(r["persons_name"] or "").strip()
        vis = int(r["persons_visible"] or 0)
        new_name, birth, death = clean_person_name(orig_name)
        eff_birth = (r["persons_birth_year"] or "").strip() or birth
        eff_death = (r["persons_death_year"] or "").strip() or death

        if new_name != orig_name or (birth and not (r["persons_birth_year"] or "").strip()) or (death and not (r["persons_death_year"] or "").strip()):
            # Si es oculta y el nombre limpio ya existe como persona visible -> fusionar
            k_new = norm_name(new_name)
            if vis == 0 and k_new in visible_by_norm and visible_by_norm[k_new] != pid:
                merges.append((pid, visible_by_norm[k_new], orig_name))
                continue
            renames.append((new_name[:1024], eff_birth, eff_death, pid, orig_name, str(vis)))

        if vis == 0 and pid in with_works and is_clean_promotable_name(new_name):
            k_eff = norm_name(new_name)
            # Evitar duplicar una persona visible ya existente
            if k_eff in visible_by_norm and visible_by_norm[k_eff] != pid:
                merges.append((pid, visible_by_norm[k_eff], orig_name))
                continue
            reason = None
            if pid in with_identity:
                reason = "identity"
            elif eff_birth or eff_death:
                reason = "dates"
            elif (r["persons_biography_summary"] or "").strip() or (r["persons_nationality"] or "").strip():
                reason = "bio_or_nat"
            elif k_eff in rism_names:
                reason = "rism_match"
            if reason:
                promotes.append((pid, new_name, reason))
                promote_reasons[reason] += 1
                visible_by_norm[k_eff] = pid

    print("\n================ RESUMEN LIMPIEZA Y PROMOCIÓN PERSONS ================")
    print(f"Nombres a limpiar/normalizar : {len(renames):,}")
    print(f"Ocultos a fusionar en visible: {len(merges):,}")
    print(f"Ocultos a promover a visible : {len(promotes):,}  {dict(promote_reasons)}")
    print("\n--- Muestra limpiezas (15) ---")
    for new_n, b, d, _pid, orig_n, v in renames[:15]:
        print(f"  [vis={v}] {orig_n!r}  -->  {new_n!r}" + (f" ({b or ''}-{d or ''})" if (b or d) else ""))
    print("\n--- Muestra fusiones oculto -> visible (10) ---")
    for h_pid, v_pid, orig_n in merges[:10]:
        print(f"  {orig_n!r} ({h_pid[:8]} -> {v_pid[:8]})")
    print("\n--- Muestra promociones a visible (10) ---")
    for pid, name, reason in promotes[:10]:
        print(f"  [{reason}] {name!r} ({pid[:8]})")

    if not args.apply:
        conn.close()
        return 0

    if renames:
        cur.executemany(
            "UPDATE persons SET "
            "persons_name = %s, "
            "persons_birth_year = COALESCE(NULLIF(persons_birth_year, ''), %s), "
            "persons_death_year = COALESCE(NULLIF(persons_death_year, ''), %s) "
            "WHERE persons_id = %s",
            [(n, b, d, pid) for n, b, d, pid, _, _ in renames],
        )

    for h_pid, v_pid, _orig_n in merges:
        cur.execute(
            "UPDATE IGNORE works_person_roles SET works_person_roles_person_id = %s WHERE works_person_roles_person_id = %s",
            (v_pid, h_pid),
        )
        cur.execute("DELETE FROM works_person_roles WHERE works_person_roles_person_id = %s", (h_pid,))
        cur.execute(
            "UPDATE persons SET persons_merged_into = %s, persons_merged_at = NOW(6), persons_visible = 0 WHERE persons_id = %s",
            (v_pid, h_pid),
        )

    if promotes:
        cur.executemany(
            "UPDATE persons SET persons_visible = 1 WHERE persons_id = %s",
            [(pid,) for pid, _, _ in promotes],
        )

    conn.commit()
    print(f"OK: {len(renames):,} nombres limpiados, {len(merges):,} ocultos fusionados, {len(promotes):,} promovidos a visibles.")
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
