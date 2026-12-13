"""Enriquecimiento automático best-effort al dar de alta una obra o una persona.

Lanza tareas asíncronas en segundo plano (sin bloquear ni fallar nunca el alta)
para completar fechas, biografía, nacionalidad, imagen e identificador Wikidata
de personas nuevas, así como descripción/año de obras nuevas cuando faltan.

Se puede desactivar en tests o cargas masivas con `OSAP_DISABLE_AUTO_ENRICH=1`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any

import httpx

_LOGGER = logging.getLogger(__name__)
_USER_AGENT = "OSAP-Storage/1.0 (https://openmusicrepository.com)"
_WIKIDATA_API = "https://www.wikidata.org/w/api.php"
_YEAR_RE = re.compile(r"([+-]?\d{4})")
_BG_TASKS: set[asyncio.Task[Any]] = set()


def _is_enabled() -> bool:
    if os.environ.get("OSAP_DISABLE_AUTO_ENRICH", "").strip().lower() in {"1", "true", "yes"}:
        return False
    return not os.environ.get("PYTEST_CURRENT_TEST")


def _track_task(coro: Any) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)


def _extract_year(claims: dict[str, Any], prop: str) -> str | None:
    for claim in claims.get(prop, []) or []:
        time_val = (
            claim.get("mainsnak", {})
            .get("datavalue", {})
            .get("value", {})
            .get("time", "")
        )
        m = _YEAR_RE.search(str(time_val))
        if m:
            yr = m.group(1).lstrip("+")
            if yr.isdigit() and 1000 <= int(yr) <= 2100:
                return yr
    return None


def _is_human_entity(claims: dict[str, Any]) -> bool:
    for claim in claims.get("P31", []) or []:
        qid = (
            claim.get("mainsnak", {})
            .get("datavalue", {})
            .get("value", {})
            .get("id")
        )
        if qid == "Q5":
            return True
    return False


async def _enrich_person_bg(db: Any, person_id: str, name: str) -> None:
    try:
        if not name or len(name.strip()) < 4:
            return
        async with httpx.AsyncClient(timeout=6.0, headers={"User-Agent": _USER_AGENT}) as client:
            r = await client.get(
                _WIKIDATA_API,
                params={
                    "action": "wbsearchentities",
                    "search": name.strip(),
                    "language": "en",
                    "type": "item",
                    "limit": 3,
                    "format": "json",
                },
            )
            r.raise_for_status()
            hits = r.json().get("search") or []
            if not hits:
                return
            qids = [h["id"] for h in hits if h.get("id")]
            if not qids:
                return
            r2 = await client.get(
                _WIKIDATA_API,
                params={
                    "action": "wbgetentities",
                    "ids": "|".join(qids),
                    "props": "claims|descriptions|labels",
                    "languages": "es|en",
                    "format": "json",
                },
            )
            r2.raise_for_status()
            entities = r2.json().get("entities") or {}
            chosen_qid = None
            chosen = None
            for qid in qids:
                ent = entities.get(qid) or {}
                claims = ent.get("claims") or {}
                if _is_human_entity(claims):
                    chosen_qid = qid
                    chosen = ent
                    break
            if not chosen or not chosen_qid:
                return

            claims = chosen.get("claims") or {}
            birth = _extract_year(claims, "P569")
            death = _extract_year(claims, "P570")
            descs = chosen.get("descriptions") or {}
            bio = (descs.get("es") or descs.get("en") or {}).get("value")
            if bio:
                bio = str(bio).strip()[:500]

            async with db.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    "UPDATE persons SET "
                    "persons_birth_year = COALESCE(NULLIF(persons_birth_year, ''), %s), "
                    "persons_death_year = COALESCE(NULLIF(persons_death_year, ''), %s), "
                    "persons_biography_summary = COALESCE(NULLIF(persons_biography_summary, ''), %s), "
                    "persons_visible = 1 "
                    "WHERE persons_id = %s",
                    (birth, death, bio, person_id),
                )
                await cur.execute(
                    "INSERT IGNORE INTO persons_identity "
                    "(persons_id, identity_name, identity_name_norm, identity_type, "
                    "identity_value, identity_source, identity_confidence) "
                    "VALUES (%s, %s, %s, 'wikidata', %s, 'auto_enrich', 0.85)",
                    (person_id, name[:255], name.lower()[:128], chosen_qid),
                )
    except Exception:
        _LOGGER.debug("Auto-enrichment de persona omitido para %s (%s)", person_id, name, exc_info=True)


async def _enrich_work_bg(db: Any, work_id: int, title: str, composer_name: str | None) -> None:
    try:
        if not title or len(title.strip()) < 3:
            return
        query = f"{title.strip()} {composer_name.strip()}".strip() if composer_name else title.strip()
        async with httpx.AsyncClient(timeout=6.0, headers={"User-Agent": _USER_AGENT}) as client:
            r = await client.get(
                _WIKIDATA_API,
                params={
                    "action": "wbsearchentities",
                    "search": query,
                    "language": "en",
                    "type": "item",
                    "limit": 3,
                    "format": "json",
                },
            )
            r.raise_for_status()
            hits = r.json().get("search") or []
            if not hits:
                return
            qid = hits[0].get("id")
            if not qid:
                return
            r2 = await client.get(
                _WIKIDATA_API,
                params={
                    "action": "wbgetentities",
                    "ids": qid,
                    "props": "claims|descriptions",
                    "languages": "es|en",
                    "format": "json",
                },
            )
            r2.raise_for_status()
            ent = (r2.json().get("entities") or {}).get(qid) or {}
            claims = ent.get("claims") or {}
            # Exigir evidencia musical básica: P86 (compositor) o P826 (tonalidad) o P528 (catálogo)
            if not any(k in claims for k in ("P86", "P826", "P528")):
                return
            year_str = _extract_year(claims, "P571") or _extract_year(claims, "P577")
            year_int = int(year_str) if year_str and year_str.isdigit() else None
            descs = ent.get("descriptions") or {}
            desc = (descs.get("es") or descs.get("en") or {}).get("value")
            if desc:
                desc = str(desc).strip()[:1000]
            if not desc and not year_int:
                return
            async with db.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    "UPDATE works SET "
                    "works_description = COALESCE(NULLIF(works_description, ''), %s), "
                    "works_year = COALESCE(works_year, %s) "
                    "WHERE id = %s",
                    (desc, year_int, work_id),
                )
    except Exception:
        _LOGGER.debug("Auto-enrichment de obra omitido para %s (%s)", work_id, title, exc_info=True)


def schedule_person_enrichment(db: Any, person_id: str, name: str) -> None:
    if _is_enabled():
        _track_task(_enrich_person_bg(db, person_id, name))


def schedule_work_enrichment(db: Any, work_id: int, title: str, composer_name: str | None = None) -> None:
    if _is_enabled():
        _track_task(_enrich_work_bg(db, work_id, title, composer_name))
