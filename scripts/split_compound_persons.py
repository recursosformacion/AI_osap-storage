"""Separa fichas compuestas de `osap_storage.persons` en personas individuales con su rol.

Detecta registros que agrupan a dos o más personas (p. ej. "Alain Boublil and Claude-Michel
Schönberg", "A Orłowskiharm pr Andris Solims", "Music by A Million in Vermillionand Isabella
LeVan", "Arr. by C. Lindsay"), reutiliza fichas existentes en `persons`/`persons_aliases` o
crea las faltantes, traslada sus obras en `works_person_roles` con el rol adecuado
(Compositor=1, Letrista=2, Arreglista=3, Orquestador=4, Transcriptor=5, Editor=6, Adaptador=16)
y marca la ficha compuesta como oculta (`compound_person_split`).

Uso:
    python scripts/split_compound_persons.py --dry-run
    python scripts/split_compound_persons.py --apply --allow-prod
"""

from __future__ import annotations

import argparse
import re
import uuid
from pathlib import Path

import pymysql
import yaml
from pymysql.cursors import DictCursor

ROOT = Path(__file__).resolve().parent.parent

ROLE_COMPOSER = 1
ROLE_LYRICIST = 2
ROLE_ARRANGER = 3
ROLE_ORCHESTRATOR = 4
ROLE_TRANSCRIBER = 5
ROLE_EDITOR = 6
ROLE_ADAPTER = 16

_BAND_TAIL_RE = re.compile(
    r"^(?:the|his|her|their|its)\b|"
    r"\b(?:orchestra|band|choir|chorus|singers|quartet|quintet|trio|ensemble|"
    r"music|sons|brothers|sisters|friends|chipmunks|pipers|players|group)\b",
    re.IGNORECASE,
)

_NON_PERSON_PART_RE = re.compile(
    r"^(?:trad\.?|traditional|anonymous|anon\.?|unknown|various|a someone online|"
    r"arrangement|arranged|http|www\.)",
    re.IGNORECASE,
)

# Marcadores de cambio de rol (ordenados de más específico a más general)
_GLUED_PREFIX = r"(?:\b|(?<=[a-záčďéěíňóřšťúůýžłńśźż]))"
_ROLE_SPLIT_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(_GLUED_PREFIX + r"(?:harmonized\s+by|harm\.?\s*(?:by)?\s+)", re.IGNORECASE), ROLE_ARRANGER),
    (
        re.compile(
            _GLUED_PREFIX + r"(?:arranged\s+by|arr\.?\s+by|arr[:.]\s+|aranżacja\s+|aranžējis\s+)",
            re.IGNORECASE,
        ),
        ROLE_ARRANGER,
    ),
    (re.compile(_GLUED_PREFIX + r"(?:orchestrated\s+by|orch\.?\s+by|orch[:.]\s+)", re.IGNORECASE), ROLE_ORCHESTRATOR),
    (re.compile(_GLUED_PREFIX + r"(?:transcribed\s+by|transcr\.?\s+(?:by)?\s*)", re.IGNORECASE), ROLE_TRANSCRIBER),
    (re.compile(r"\b(?:edited\s+by|ed\.\s+by\s+)", re.IGNORECASE), ROLE_EDITOR),
    (re.compile(r"\b(?:adapted\s+by\s+)", re.IGNORECASE), ROLE_ADAPTER),
    (
        re.compile(r"\b(?:lyrics\s+by|words\s+by|text\s+by|lyrics:\s*|words:\s*|text:\s*)", re.IGNORECASE),
        ROLE_LYRICIST,
    ),
]

_LEADING_ROLE_RE: list[tuple[re.Pattern[str], int]] = [
    (
        re.compile(r"^(?:arranged\s+by|arr\.?\s+by|arr[:.]\s+|harm\.?\s+by|harmonized\s+by)\s*", re.IGNORECASE),
        ROLE_ARRANGER,
    ),
    (re.compile(r"^(?:orchestrated\s+by|orch\.?\s+by)\s*", re.IGNORECASE), ROLE_ORCHESTRATOR),
    (re.compile(r"^(?:transcribed\s+by|transcr\.?\s+by)\s*", re.IGNORECASE), ROLE_TRANSCRIBER),
    (re.compile(r"^(?:edited\s+by|ed\.\s+by)\s*", re.IGNORECASE), ROLE_EDITOR),
    (re.compile(r"^(?:lyrics\s+by|words\s+by|text\s+by)\s*", re.IGNORECASE), ROLE_LYRICIST),
    (re.compile(r"^(?:composed\s+by|music\s+by|kompozytor\s+|mel\.?\s+)", re.IGNORECASE), ROLE_COMPOSER),
]

_TITLE_PREFIX_RE = re.compile(r"^(?:pr\.?|rev\.?|fr\.?|dr\.?|prof\.?)\s+", re.IGNORECASE)
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
# Solo separar 'and' pegado tras palabra larga (>=8 letras) para no partir Ferdinand/Armand/Rowland/Grand.
_GLUED_AND_RE = re.compile(r"(?<=[A-Za-z]{8})and\s+(?=[A-Z])")


def _fix_mojibake(text: str) -> str:
    """Repara secuencias comunes de UTF-8 mal decodificado como Latin-1/CP1252."""
    cleaned = text.replace("Å1⁄4", "ż").replace("Å3⁄4", "ž").replace("Å‚", "ł").replace("Ä“", "ē")
    if "Ã" in cleaned or "Å" in cleaned or "Ä" in cleaned:
        try:
            candidate = cleaned.encode("latin-1").decode("utf-8")
            if candidate:
                return candidate
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    # Caso específico visto en PDMX polaco: 'OrÅowski' -> 'Orłowski'
    cleaned = re.sub(r"(?<=[A-Za-z])Å(?=[a-z])", "ł", cleaned)
    return cleaned


def _clean_part(part: str) -> str:
    text = _URL_RE.sub("", part or "").strip()
    text = re.sub(r"^[,;:/\-–—&+\s]+|[,;:/\-–—&+\s]+$", "", text)
    text = _TITLE_PREFIX_RE.sub("", text).strip()
    text = re.sub(r"\s{2,}", " ", text)
    return text


def _looks_like_person(name: str) -> bool:
    if not name or len(name) < 3 or len(name) > 80:
        return False
    if _NON_PERSON_PART_RE.search(name):
        return False
    if _BAND_TAIL_RE.search(name):
        return False
    words = [w for w in re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿĀ-ž]+", name) if len(w) >= 1]
    return len(words) >= 2


def parse_compound_person(raw_name: str) -> list[tuple[str, int]] | None:
    """Devuelve lista de `(nombre_limpio, role_id)` si es ficha compuesta o con marcador de rol."""
    if not raw_name or len(raw_name.strip()) < 5:
        return None
    text = _fix_mojibake(raw_name.strip())
    text = _GLUED_AND_RE.sub(" and ", text)

    # 1) Prefijo explícito de rol (ej. "Arr. by C. Lindsay", "Music by A and B")
    default_role = ROLE_COMPOSER
    had_prefix = False
    for pat, role_id in _LEADING_ROLE_RE:
        m = pat.match(text)
        if m:
            default_role = role_id
            text = text[m.end() :].strip()
            had_prefix = True
            break

    # 2) División por marcador de rol interno (ej. "A. Orłowski harm. pr. Andris Solims")
    for pat, right_role in _ROLE_SPLIT_PATTERNS:
        m = pat.search(text)
        if m:
            left = _clean_part(text[: m.start()])
            right = _clean_part(text[m.end() :])
            results: list[tuple[str, int]] = []
            if _looks_like_person(left):
                results.append((left, default_role))
            if _looks_like_person(right):
                results.append((right, right_role))
            if results:
                return results

    # 3) Co-autores con " and " / " & " / " ; " (solo si ambos lados parecen personas completas)
    if re.search(r"\s+(?:and|&)\s+|;\s*", text):
        # Soporta "A, B & C" y "A and B"
        pieces = re.split(r"\s+(?:and|&)\s+|;\s*", text)
        expanded: list[str] = []
        for idx, piece in enumerate(pieces):
            if idx < len(pieces) - 1 and "," in piece:
                sub = [p.strip() for p in piece.split(",") if p.strip()]
                if all(_looks_like_person(p) for p in sub):
                    expanded.extend(sub)
                    continue
            expanded.append(piece)
        cleaned = [_clean_part(p) for p in expanded]
        if len(cleaned) >= 2 and all(_looks_like_person(p) for p in cleaned):
            return [(p, default_role) for p in cleaned]

    # 4) Solo prefijo de rol limpio sobre una única persona (ej. "Arr. by C. Lindsay")
    if had_prefix:
        single = _clean_part(text)
        if _looks_like_person(single):
            return [(single, default_role)]

    return None


def _is_production_host() -> bool:
    return Path("/home/ocw/openmusicrepository.com/osap-storage").exists()


def _load_db_config() -> dict[str, object]:
    for candidate in (ROOT / "config.yaml", Path("/home/ocw/openmusicrepository.com/osap-storage/config.yaml")):
        if candidate.is_file():
            doc = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
            db = doc.get("db") or doc.get("database") or doc.get("mysql") or {}
            if db.get("host") and db.get("user"):
                return db
    raise RuntimeError("No se encontró config.yaml de osap-storage")


def _connect(cfg: dict[str, object]) -> pymysql.Connection:
    return pymysql.connect(
        host=str(cfg.get("host") or "127.0.0.1"),
        port=int(cfg.get("port") or 3306),
        user=str(cfg.get("user") or "root"),
        password=str(cfg.get("password") or ""),
        database=str(cfg.get("name") or cfg.get("database") or "osap_storage"),
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=False,
    )


def _find_or_create_person(
    cur: pymysql.cursors.DictCursor,
    name: str,
    visible: int,
    do_apply: bool,
) -> tuple[str, bool]:
    """Busca persona existente por nombre/alias; si no existe, la crea. Devuelve (id, created)."""
    cur.execute(
        "SELECT persons_id FROM persons WHERE LOWER(persons_name) = LOWER(%s) "
        "AND persons_status = 'active' ORDER BY persons_visible DESC LIMIT 1",
        (name,),
    )
    row = cur.fetchone()
    if row:
        return str(row["persons_id"]), False

    cur.execute(
        "SELECT a.person_id FROM persons_aliases a "
        "JOIN persons p ON p.persons_id = a.person_id "
        "WHERE LOWER(a.person_aliases_alias) = LOWER(%s) AND p.persons_status = 'active' "
        "ORDER BY p.persons_visible DESC LIMIT 1",
        (name,),
    )
    row = cur.fetchone()
    if row:
        return str(row["person_id"]), False

    new_id = str(uuid.uuid4())
    if do_apply:
        parts = name.split()
        given = " ".join(parts[:-1]) if len(parts) > 1 else None
        family = parts[-1] if len(parts) > 1 else name
        sort_name = f"{family}, {given}" if given else name
        cur.execute(
            """
            INSERT INTO persons (
                persons_id, persons_name, persons_visible,
                persons_givenname, persons_familyname, persons_sortname,
                persons_status, persons_review_status, persons_source_system, persons_type
            ) VALUES (%s, %s, %s, %s, %s, %s, 'active', 'not_reviewed', 'maestro', 'person')
            """,
            (new_id, name, visible, given, family, sort_name),
        )
    return new_id, True


def main() -> int:
    parser = argparse.ArgumentParser(description="Separa fichas compuestas en osap_storage.persons.")
    parser.add_argument("--apply", action="store_true", help="Aplicar cambios (por defecto dry-run).")
    parser.add_argument("--allow-prod", action="store_true", help="Requerido para escribir en producción.")
    parser.add_argument("--include-hidden", action="store_true", help="Incluir fichas ocultas.")
    parser.add_argument("--limit", type=int, default=0, help="Máximo de fichas a procesar (0=todas).")
    args = parser.parse_args()

    do_apply = bool(args.apply)
    if do_apply and _is_production_host() and not args.allow_prod:
        print("Error: en producción se requiere --allow-prod junto a --apply.")
        return 2

    cfg = _load_db_config()
    conn = _connect(cfg)
    try:
        with conn.cursor() as cur:
            vis_sql = "" if args.include_hidden else "AND persons_visible = 1"
            cur.execute(
                f"""
                SELECT persons_id, persons_name, persons_visible
                FROM persons
                WHERE persons_status = 'active' {vis_sql}
                  AND (
                    persons_name REGEXP ' (and|&) |;'
                    OR LOWER(persons_name) REGEXP
                       '(arr\\.?|harm\\.?|arranged by|harmonized|transcr|lyrics|words by|text by|orch\\.?|music by)'
                    OR persons_name REGEXP '[A-Za-z]{8}and [A-Z]'
                  )
                ORDER BY persons_name ASC
                """
            )
            candidates = list(cur.fetchall() or [])

        planned: list[tuple[dict[str, object], list[tuple[str, int]]]] = []
        for row in candidates:
            parsed = parse_compound_person(str(row["persons_name"]))
            if parsed:
                planned.append((row, parsed))
                if args.limit > 0 and len(planned) >= args.limit:
                    break

        print(f"Candidatos inspeccionados: {len(candidates)} | Fichas a separar: {len(planned)}")
        for row, parts in planned[:30]:
            desc = " + ".join(f"{name!r} (role={rid})" for name, rid in parts)
            print(f"  SPLIT {row['persons_name']!r} -> {desc}")

        if not do_apply:
            print("Modo --dry-run: no se ha modificado nada.")
            return 0

        split_count = 0
        created_persons = 0
        reused_persons = 0
        links_added = 0
        with conn.cursor() as cur:
            for row, parts in planned:
                old_id = str(row["persons_id"])
                vis = int(row.get("persons_visible") or 0)
                cur.execute(
                    "SELECT works_person_roles_work_id, works_person_roles_order "
                    "FROM works_person_roles WHERE works_person_roles_person_id = %s",
                    (old_id,),
                )
                work_links = list(cur.fetchall() or [])

                target_entries: list[tuple[str, int]] = []
                for name, role_id in parts:
                    pid, created = _find_or_create_person(cur, name, vis, True)
                    if created:
                        created_persons += 1
                    else:
                        reused_persons += 1
                    target_entries.append((pid, role_id))

                for wl in work_links:
                    wid = int(wl["works_person_roles_work_id"])
                    for order_idx, (pid, role_id) in enumerate(target_entries):
                        cur.execute(
                            """
                            INSERT IGNORE INTO works_person_roles (
                                works_person_roles_work_id,
                                works_person_roles_person_id,
                                works_person_roles_role_id,
                                works_person_roles_order
                            ) VALUES (%s, %s, %s, %s)
                            """,
                            (wid, pid, role_id, order_idx),
                        )
                        links_added += int(cur.rowcount or 0)

                cur.execute(
                    "DELETE FROM works_person_roles WHERE works_person_roles_person_id = %s",
                    (old_id,),
                )
                cur.execute(
                    """
                    UPDATE persons
                    SET persons_visible = 0,
                        persons_review_status = 'incorrect',
                        persons_review_reason = 'compound_person_split',
                        persons_reviewed_at = NOW(6)
                    WHERE persons_id = %s
                    """,
                    (old_id,),
                )
                split_count += 1
            conn.commit()
        print(
            f"APLICADO: {split_count} fichas separadas | "
            f"reutilizadas={reused_persons} | creadas={created_persons} | "
            f"vínculos obra-persona añadidos={links_added}"
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
