from __future__ import annotations

import json
import re
from datetime import datetime
from uuid import uuid4

from domain.entities.composer import (
    Composer,
    ComposerAlias,
    ComposerCreationEvidence,
    ComposerDetail,
    ComposerEvidence,
    ComposerIdentifier,
    ComposerResolution,
    ComposerStatus,
    ComposerSummary,
    ComposerWorkRef,
    MergeComposersResult,
)
from domain.entities.person import PersonType
from domain.exceptions import DuplicateComposerAlias, EntityNotFound, InvalidMerge
from domain.ports.composer_repository import ComposerRepository
from domain.services.composer_names import normalize_composer_name

from infrastructure.db.connection import Database


def _parse_references(raw: object) -> list[dict[str, str]]:
    """Normaliza `persons_biography_references` a una lista de fuentes.

    En producción conviven tres formatos: JSON de lista (nuevo), lista Python ya
    deserializada y texto plano separado por `;`/saltos de línea (legado). Antes el
    `json.loads` fallaba con el texto legado y se perdían las referencias.
    """
    if raw is None:
        return []
    if isinstance(raw, list):
        return [item if isinstance(item, dict) else {"source": str(item)} for item in raw]
    if not isinstance(raw, str):
        return []
    text = raw.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, list):
        return [item if isinstance(item, dict) else {"source": str(item)} for item in parsed]
    return [{"source": part.strip()} for part in re.split(r"[;\n]+", text) if part.strip()]


def _composer_scope_sql(include_all: bool) -> str:
    """Filtro de personas del mantenimiento de compositores.

    Por defecto: solo personas con obra en rol compositor (role_id=1).
    `include_all=True` añade personas sin ninguna obra (candidatas a compositor),
    pero excluye a quien solo tiene obras en otros roles (intérpretes, etc.).
    """
    composer = (
        "EXISTS (SELECT 1 FROM works_person_roles r "
        "WHERE r.works_person_roles_person_id = c.persons_id "
        "AND r.works_person_roles_role_id = 1)"
    )
    if not include_all:
        return composer
    return (
        f"({composer} OR NOT EXISTS (SELECT 1 FROM works_person_roles r "
        "WHERE r.works_person_roles_person_id = c.persons_id))"
    )


# Columnas del esquema nuevo aliasadas a los nombres que esperan los mappers
# (la entidad Composer se mantiene; la tabla es `persons`).
_COMPOSER_COLS = (
    "persons_id AS id, persons_name AS name, persons_status AS status, "
    "persons_visible AS visible, persons_birth_year AS birth_year, "
    "persons_death_year AS death_year, persons_givenname AS given_name, "
    "persons_familyname AS family_name, persons_sortname AS sort_name, "
    "persons_review_reason AS review_reason, "
    "persons_source_system AS source_system, persons_merged_into AS merged_into, "
    "persons_merged_at AS merged_at, persons_review_status AS review_status, "
    "persons_reviewed_at AS reviewed_at, persons_created_at AS created_at, "
    "persons_updated_at AS updated_at, "
    "persons_nationality AS nationality, persons_image_url AS image_url, "
    "persons_type AS person_type, persons_attribution_note AS attribution_note"
)
_ALIAS_COLS = (
    "id, person_id AS person_id, person_aliases_alias AS alias, "
    "person_aliases_normalized_alias AS normalized_alias, "
    "person_aliases_name_type AS name_type, NULL AS language, "
    "person_aliases_language_id AS language_id, "
    "person_aliases_source AS source, created_at"
)
_IDENTIFIER_COLS = (
    "id, persons_id AS person_id, identity_type AS id_type, "
    "identity_value AS id_value, identity_source AS source, "
    "identity_is_anchor AS is_identity_anchor, "
    "identity_strength AS strength, identity_channels AS channels, "
    "identity_confidence AS confidence, identity_retrieved_at AS retrieved_at"
)
_EVIDENCE_COLS = (
    "id, persons_id AS person_id, persons_evidence_rule AS rule, "
    "persons_evidence_decision AS decision, persons_evidence_reason AS reason, "
    "persons_evidence_anchor_type AS anchor_type, "
    "persons_evidence_anchor_value AS anchor_value, "
    "persons_evidence_channels AS channels, "
    "persons_evidence_identifiers_used AS identifiers_used, "
    "persons_evidence_matcher_version AS matcher_version, "
    "persons_evidence_created_at AS created_at"
)


def _row_to_composer(row: dict) -> Composer:
    review_reason = row.get("review_reason")
    return Composer(
        id=row["id"],
        name=row["name"],
        musicbrainz_id=row.get("musicbrainz_id"),
        homepage=row.get("homepage"),
        status=row.get("status") or ComposerStatus.ACTIVE,
        visible=bool(row.get("visible", 1)),
        birth_year=row.get("birth_year"),
        death_year=row.get("death_year"),
        given_name=row.get("given_name"),
        family_name=row.get("family_name"),
        sort_name=row.get("sort_name"),
        nationality=row.get("nationality"),
        image_url=row.get("image_url"),
        person_type=row.get("person_type") or PersonType.PERSON,
        attribution_note=row.get("attribution_note"),
        cluster_id=row.get("cluster_id"),
        review_reason=review_reason,
        source_system=row.get("source_system") or "maestro",
        merged_into=row.get("merged_into"),
        merged_at=row.get("merged_at"),
        review_status=row.get("review_status") or "not_reviewed",
        reviewed_at=row.get("reviewed_at"),
        suspicious=review_reason is not None,
        suspicious_reason=review_reason,
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )


def _row_to_alias(row: dict) -> ComposerAlias:
    return ComposerAlias(
        id=row["id"],
        person_id=row["person_id"],
        alias=row["alias"],
        normalized_alias=row["normalized_alias"],
        name_type=row.get("name_type") or "alias",
        language=row.get("language"),
        source=row.get("source") or "musicbrainz",
        created_at=row.get("created_at"),
    )


def _json_list(value: object) -> list | None:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        import json

        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, list) else None
    return None


def _json_obj(value: object) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        import json

        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _row_to_identifier(row: dict) -> ComposerIdentifier:
    return ComposerIdentifier(
        person_id=row["person_id"],
        id_type=row["id_type"],
        id_value=row["id_value"],
        is_identity_anchor=bool(row.get("is_identity_anchor")),
        source=row.get("source") or "musicbrainz",
        strength=row.get("strength"),
        channels=_json_list(row.get("channels")),
        confidence=float(row.get("confidence")) if row.get("confidence") is not None else 0.0,
        retrieved_at=row.get("retrieved_at"),
    )


def _row_to_evidence(row: dict) -> ComposerEvidence:
    return ComposerEvidence(
        id=row["id"],
        person_id=row["person_id"],
        rule=row["rule"],
        decision=row["decision"],
        reason=row["reason"],
        anchor_type=row.get("anchor_type") or "none",
        anchor_value=row.get("anchor_value") or "none",
        channels=_json_list(row.get("channels")),
        identifiers_used=_json_list(row.get("identifiers_used")),
        matcher_version=row.get("matcher_version") or "",
        created_at=row.get("created_at"),
    )


def _row_to_creation_evidence(row: dict) -> ComposerCreationEvidence:
    """Evidencia de creación mapeada desde composer_evidence (rule='creation')."""
    payload = _json_obj(row.get("identifiers_used"))
    return ComposerCreationEvidence(
        id=row["id"],
        person_id=row["person_id"],
        work_id=payload.get("work_id"),
        work_title=payload.get("work_title"),
        extracted_author=payload.get("extracted_author"),
        provider=payload.get("provider"),
        resource_reference=payload.get("resource_reference"),
        created_at=row.get("created_at"),
    )


class SqlPersonRepository(ComposerRepository):
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create(self, composer: Composer) -> Composer:
        import re as _re

        from application.services.auto_enrichment import schedule_person_enrichment
        from domain.services.catalog_normalizer import normalize_person_fields
        from domain.services.composer_names import normalize_composer_name

        explicit_id = bool(composer.id)
        norm = normalize_person_fields(composer.name)
        composer.name = norm.name
        norm_key = normalize_composer_name(composer.name)
        birth_year = norm.birth_year
        death_year = norm.death_year
        visible = 1 if composer.visible else 0
        rism_id: str | None = None

        async with self._db.connection() as conn, conn.cursor() as cur:
            # Fase 1 local (< 5 ms): evitar duplicados contra persons / persons_aliases
            if not explicit_id and norm_key:
                await cur.execute(
                    f"SELECT {_COMPOSER_COLS} FROM persons "
                    "WHERE persons_name = %s AND persons_merged_into IS NULL "
                    "ORDER BY persons_visible DESC LIMIT 1",
                    (composer.name,),
                )
                hit = await cur.fetchone()
                if hit is None:
                    await cur.execute(
                        f"SELECT {_COMPOSER_COLS} FROM persons p "
                        "JOIN persons_aliases pa ON pa.person_id = p.persons_id "
                        "WHERE pa.person_aliases_normalized_alias = %s "
                        "  AND p.persons_merged_into IS NULL "
                        "ORDER BY p.persons_visible DESC LIMIT 1",
                        (norm_key,),
                    )
                    hit = await cur.fetchone()
                if hit is not None:
                    return _row_to_composer(hit)

                # Cruce rápido con autoridad RISM local: si existe, heredar fechas y marcar visible
                await cur.execute(
                    "SELECT rp.rism_person_id, rp.rism_dates "
                    "FROM rism_person_names rpn "
                    "JOIN rism_persons rp ON rp.rism_person_id = rpn.rism_person_id "
                    "WHERE rpn.rism_person_names_normalized = %s "
                    "ORDER BY rp.rism_is_composer DESC LIMIT 1",
                    (norm_key,),
                )
                rism_row = await cur.fetchone()
                if rism_row:
                    rism_id = str(rism_row.get("rism_person_id") or "") or None
                    dates_raw = str(rism_row.get("rism_dates") or "")
                    years = _re.findall(r"\b(1[0-9]{3}|20[0-2][0-9])\b", dates_raw)
                    if not birth_year and len(years) >= 1:
                        birth_year = years[0]
                    if not death_year and len(years) >= 2:
                        death_year = years[1]
                    visible = 1

            if not composer.id:
                composer.id = str(uuid4())
            composer.visible = bool(visible)
            await cur.execute(
                "INSERT INTO persons (persons_id, persons_name, persons_status, "
                "persons_merged_into, persons_source_system, persons_visible, "
                "persons_birth_year, persons_death_year) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (composer.id, composer.name, composer.status, composer.merged_into,
                 composer.source_system or "app", visible,
                 birth_year, death_year),
            )
            if rism_id:
                await cur.execute(
                    "INSERT IGNORE INTO persons_identity "
                    "(persons_id, identity_name, identity_name_norm, identity_type, "
                    "identity_value, identity_source, identity_confidence) "
                    "VALUES (%s, %s, %s, 'rism', %s, 'local_rism', 0.95)",
                    (composer.id, composer.name[:255], norm_key[:128], rism_id),
                )
        schedule_person_enrichment(self._db, composer.id, composer.name)
        return composer

    async def ensure_unknown_composer(self) -> Composer:
        from domain.entities.composer import UNKNOWN_COMPOSER, UNKNOWN_COMPOSER_ID

        existing = await self.get_by_id(UNKNOWN_COMPOSER_ID)
        if existing is not None:
            return existing
        return await self.create(Composer(id=UNKNOWN_COMPOSER_ID, name=UNKNOWN_COMPOSER))

    async def get_by_id(self, person_id: str) -> Composer | None:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_COMPOSER_COLS} FROM persons WHERE persons_id = %s", (person_id,)
            )
            row = await cur.fetchone()
            return _row_to_composer(row) if row else None

    async def get_by_name(self, name: str) -> Composer | None:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_COMPOSER_COLS} FROM persons "
                "WHERE persons_name = %s AND persons_status = %s LIMIT 1",
                (name, ComposerStatus.ACTIVE),
            )
            row = await cur.fetchone()
            return _row_to_composer(row) if row else None

    async def add_alias(self, person_id: str, alias: str, normalized_alias: str) -> ComposerAlias:
        try:
            async with self._db.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO persons_aliases (person_id, person_aliases_alias, "
                    "person_aliases_normalized_alias) VALUES (%s, %s, %s)",
                    (person_id, alias, normalized_alias),
                )
                await cur.execute(
                    f"SELECT {_ALIAS_COLS} FROM persons_aliases WHERE id = %s", (cur.lastrowid,)
                )
                return _row_to_alias(await cur.fetchone())
        except Exception as exc:
            if self._is_duplicate(exc):
                raise DuplicateComposerAlias(normalized_alias) from None
            raise

    async def list_aliases(self, person_id: str) -> list[ComposerAlias]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_ALIAS_COLS} FROM persons_aliases "
                "WHERE person_id = %s ORDER BY id",
                (person_id,),
            )
            return [_row_to_alias(row) for row in await cur.fetchall()]

    async def add_creation_evidence(
        self,
        person_id: str,
        *,
        work_id: int | None = None,
        work_title: str | None = None,
        extracted_author: str | None = None,
        provider: str | None = None,
        resource_reference: str | None = None,
    ) -> ComposerCreationEvidence:
        """Persiste evidencia de creación en composer_evidence (rule='creation')."""
        import json as _json

        anchor = str(work_id) if work_id is not None else "none"
        payload = _json.dumps({
            "work_id": work_id, "work_title": work_title,
            "extracted_author": extracted_author, "provider": provider,
            "resource_reference": resource_reference,
        }, ensure_ascii=False)
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO persons_evidence "
                "(persons_id, persons_evidence_rule, persons_evidence_decision, "
                "persons_evidence_reason, persons_evidence_anchor_type, "
                "persons_evidence_anchor_value, persons_evidence_identifiers_used, "
                "persons_evidence_matcher_version) "
                "VALUES (%s, 'creation', 'auto', 'creation', 'work', %s, %s, 'legacy')",
                (person_id, anchor, payload),
            )
            await cur.execute(
                f"SELECT {_EVIDENCE_COLS} FROM persons_evidence WHERE id = %s",
                (cur.lastrowid,),
            )
            return _row_to_creation_evidence(await cur.fetchone())

    async def list_creation_evidence(self, person_id: str) -> list[ComposerCreationEvidence]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_EVIDENCE_COLS} FROM persons_evidence "
                "WHERE persons_id = %s AND persons_evidence_rule = 'creation' ORDER BY id",
                (person_id,),
            )
            return [_row_to_creation_evidence(row) for row in await cur.fetchall()]

    async def backfill_creation_evidence(self, provider: str | None = None) -> int:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO persons_evidence "
                "(persons_id, persons_evidence_rule, persons_evidence_decision, "
                "persons_evidence_reason, persons_evidence_anchor_type, "
                "persons_evidence_anchor_value, persons_evidence_identifiers_used, "
                "persons_evidence_matcher_version) "
                "SELECT c.persons_id, 'creation', 'auto', 'creation', 'work', CAST(w.id AS CHAR), "
                "JSON_OBJECT('work_id', w.id, 'work_title', w.works_title, "
                "'extracted_author', c.persons_name, 'provider', %s), 'legacy' "
                "FROM persons c "
                "JOIN works_person_roles r ON r.works_person_roles_person_id = c.persons_id "
                "  AND r.works_person_roles_role_id = 1 "
                "JOIN works w ON w.id = r.works_person_roles_work_id "
                "JOIN (SELECT works_person_roles_person_id AS pid, "
                "             MIN(works_person_roles_work_id) AS wid "
                "      FROM works_person_roles WHERE works_person_roles_role_id = 1 "
                "      GROUP BY works_person_roles_person_id) m "
                "  ON m.wid = w.id AND m.pid = c.persons_id "
                "WHERE c.persons_status = 'active' "
                "AND NOT EXISTS (SELECT 1 FROM persons_evidence e "
                "                WHERE e.persons_id = c.persons_id "
                "                AND e.persons_evidence_rule = 'creation')",
                (provider,),
            )
            return cur.rowcount

    async def prune_zero_work_composers(self) -> int:
        from domain.entities.composer import UNKNOWN_COMPOSER_ID

        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM persons "
                "WHERE persons_status = %s AND persons_id <> %s "
                "AND NOT EXISTS (SELECT 1 FROM works_person_roles r "
                "                WHERE r.works_person_roles_person_id = persons.persons_id)",
                (ComposerStatus.ACTIVE, UNKNOWN_COMPOSER_ID),
            )
            return cur.rowcount

    async def resolve_by_normalized(self, normalized: str) -> tuple[str, str] | None:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT a.person_aliases_normalized_alias AS norm, "
                "c.persons_id AS id, c.persons_name AS name, "
                "c.persons_status AS status, c.persons_merged_into AS merged_into "
                "FROM persons_aliases a JOIN persons c ON c.persons_id = a.person_id "
                "WHERE a.person_aliases_normalized_alias = %s LIMIT 1",
                (normalized,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            return await self._canonical_of(conn, row["id"], row)

    async def resolve_many_by_normalized(
        self, normalized: list[str]
    ) -> dict[str, tuple[str, str]]:
        if not normalized:
            return {}
        placeholders = ", ".join(["%s"] * len(normalized))
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT a.person_aliases_normalized_alias AS norm, "
                "c.persons_id AS id, c.persons_name AS name, "
                "c.persons_status AS status, c.persons_merged_into AS merged_into "
                "FROM persons_aliases a JOIN persons c ON c.persons_id = a.person_id "
                f"WHERE a.person_aliases_normalized_alias IN ({placeholders})",
                normalized,
            )
            rows = await cur.fetchall()
        canonical = await self._canonical_map([r["id"] for r in rows])
        return {r["norm"]: canonical[r["id"]] for r in rows if r["id"] in canonical}

    async def list_summaries(
        self, *, limit: int, offset: int, q: str | None = None, review: str | None = None,
        visible: str = "visible", include_all: bool = False,
    ) -> list[ComposerSummary]:
        where: list[str] = [_composer_scope_sql(include_all)]
        params: list = []
        if visible == "visible":
            where.append("c.persons_visible = 1")
        elif visible == "hidden":
            where.append("c.persons_visible = 0")
        # 'all' → sin filtro de visibilidad
        if review and (review := review.strip()):
            if review == "reviewed":
                where.append("c.persons_review_status IN ('reviewed', 'correct', 'incorrect')")
            elif review == "correct":
                where.append("c.persons_review_status IN ('reviewed', 'correct')")
            elif review == "not_reviewed":
                where.append(
                    "c.persons_review_status IN ('not_reviewed', 'not_reviewed_1', 'not_reviewed_2', 'not_reviewed_3')"
                )
            else:
                where.append("c.persons_review_status = %s")
                params.append(review)
        if q and (q := q.strip()):
            norm = normalize_composer_name(q)
            where.append(
                "(c.persons_name LIKE %s OR EXISTS ("
                "SELECT 1 FROM persons_aliases a WHERE a.person_id = c.persons_id "
                "AND a.person_aliases_normalized_alias LIKE %s))"
            )
            params.extend([f"%{q}%", f"%{norm}%"])
        where_sql = " AND ".join(where) if where else "1=1"
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT c.persons_id AS id, c.persons_name AS name, "
                "c.persons_status AS status, c.persons_review_status AS review_status, "
                "c.persons_visible AS visible, "
                "c.persons_givenname AS given_name, c.persons_familyname AS family_name, "
                "c.persons_sortname AS sort_name, "
                "c.persons_type AS person_type, c.persons_nationality AS nationality, "
                "(SELECT COUNT(*) FROM persons_aliases a WHERE a.person_id = c.persons_id) AS aliases_count, "
                "(SELECT COUNT(*) FROM works_person_roles r "
                " WHERE r.works_person_roles_person_id = c.persons_id "
                " AND r.works_person_roles_role_id = 1) AS works_count, "
                "(SELECT COUNT(DISTINCT r.works_person_roles_work_id) FROM works_person_roles r "
                " WHERE r.works_person_roles_person_id = c.persons_id) AS works_total, "
                "(SELECT GROUP_CONCAT(DISTINCT ro.role_name ORDER BY ro.role_name SEPARATOR ', ') "
                " FROM works_person_roles r JOIN roles ro ON ro.id = r.works_person_roles_role_id "
                " WHERE r.works_person_roles_person_id = c.persons_id) AS roles, "
                "c.persons_biography_summary AS biography_summary, "
                "c.persons_biography_era AS biography_era, "
                "c.persons_biography_nationality AS biography_nationality "
                "FROM persons c "
                f"WHERE {where_sql} "
                "ORDER BY (c.persons_name = '') ASC, c.persons_name, c.persons_id "
                "LIMIT %s OFFSET %s",
                [*params, limit, offset],
            )
            return [
                ComposerSummary(
                    id=r["id"],
                    name=r["name"],
                    status=r["status"],
                    review_status=r["review_status"] or "not_reviewed",
                    visible=bool(r.get("visible", 1)),
                    aliases_count=int(r["aliases_count"] or 0),
                    works_count=int(r["works_count"] or 0),
                    works_total=int(r.get("works_total") or 0),
                    roles=r.get("roles"),
                    biography_summary=r.get("biography_summary"),
                    biography_era=r.get("biography_era"),
                    biography_nationality=r.get("biography_nationality"),
                    given_name=r.get("given_name"),
                    family_name=r.get("family_name"),
                    sort_name=r.get("sort_name"),
                    nationality=r.get("nationality"),
                    person_type=r.get("person_type") or PersonType.PERSON,
                )
                for r in await cur.fetchall()
            ]

    async def count(self, q: str | None = None, review: str | None = None,
                    visible: str = "visible", include_all: bool = False) -> int:
        where: list[str] = [_composer_scope_sql(include_all)]
        params: list = []
        if visible == "visible":
            where.append("c.persons_visible = 1")
        elif visible == "hidden":
            where.append("c.persons_visible = 0")
        if review and (review := review.strip()):
            if review == "reviewed":
                where.append("c.persons_review_status IN ('reviewed', 'correct', 'incorrect')")
            elif review == "correct":
                where.append("c.persons_review_status IN ('reviewed', 'correct')")
            elif review == "not_reviewed":
                where.append(
                    "c.persons_review_status IN ('not_reviewed', 'not_reviewed_1', 'not_reviewed_2', 'not_reviewed_3')"
                )
            else:
                where.append("c.persons_review_status = %s")
                params.append(review)
        if q and (q := q.strip()):
            norm = normalize_composer_name(q)
            where.append(
                "(c.persons_name LIKE %s OR EXISTS ("
                "SELECT 1 FROM persons_aliases a WHERE a.person_id = c.persons_id "
                "AND a.person_aliases_normalized_alias LIKE %s))"
            )
            params.extend([f"%{q}%", f"%{norm}%"])
        async with self._db.connection() as conn, conn.cursor() as cur:
            where_sql = " AND ".join(where) if where else "1=1"
            await cur.execute(
                f"SELECT COUNT(*) AS total FROM persons c WHERE {where_sql}",
                params,
            )
            return int((await cur.fetchone())["total"])

    async def review_counts(self) -> dict[str, int]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT c.persons_review_status AS review_status, COUNT(*) AS total "
                "FROM persons c WHERE c.persons_status = %s "
                "AND EXISTS (SELECT 1 FROM works_person_roles r "
                "  WHERE r.works_person_roles_person_id = c.persons_id "
                "  AND r.works_person_roles_role_id = 1) "
                "GROUP BY c.persons_review_status",
                (ComposerStatus.ACTIVE,),
            )
            rows = await cur.fetchall()
        counts: dict[str, int] = {"total": 0, "correct": 0, "incorrect": 0, "reviewed": 0, "not_reviewed": 0}
        for row in rows:
            status = row.get("review_status") or "not_reviewed"
            total = int(row.get("total") or 0)
            counts[status] = counts.get(status, 0) + total
            counts["total"] += total
        return counts

    async def set_review_status(self, person_id: str, review_status: str) -> None:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "UPDATE persons SET persons_review_status = %s, persons_reviewed_at = NOW(6) "
                "WHERE persons_id = %s",
                (review_status, person_id),
            )

    async def set_musicbrainz_id(self, person_id: str, musicbrainz_id: str | None) -> None:
        # `musicbrainz_id` ya no vive en persons: se guarda como identificador.
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM persons_identity WHERE persons_id = %s "
                "AND identity_type = 'musicbrainz'",
                (person_id,),
            )
            if musicbrainz_id:
                await cur.execute(
                    "SELECT persons_name FROM persons WHERE persons_id = %s", (person_id,)
                )
                name_row = await cur.fetchone()
                name = str((name_row or {}).get("persons_name") or "")
                await cur.execute(
                    "INSERT INTO persons_identity "
                    "(persons_id, identity_name, identity_name_norm, identity_type, "
                    " identity_value, identity_source, identity_is_anchor, "
                    " identity_confidence, identity_retrieved_at) "
                    "VALUES (%s, %s, %s, 'musicbrainz', %s, 'maestro', 1, 0.0, NOW(6))",
                    (person_id, name, normalize_composer_name(name)[:128], musicbrainz_id),
                )
            await cur.execute(
                "UPDATE persons SET persons_updated_at = NOW(6) WHERE persons_id = %s",
                (person_id,),
            )

    async def set_suspicious(self, person_id: str, suspicious: bool, reason: str | None = None) -> None:
        # En el nuevo esquema, "sospechoso" se conserva en review_reason/review_status.
        async with self._db.connection() as conn, conn.cursor() as cur:
            if suspicious:
                await cur.execute(
                    "UPDATE persons SET persons_review_reason = %s, "
                    "persons_review_status = 'review_required', persons_reviewed_at = NOW(6) "
                    "WHERE persons_id = %s",
                    (reason or "suspicious", person_id),
                )
            else:
                await cur.execute(
                    "UPDATE persons SET persons_review_reason = NULL, "
                    "persons_review_status = 'not_reviewed', persons_reviewed_at = NOW(6) "
                    "WHERE persons_id = %s",
                    (person_id,),
                )

    async def record_resolution(self, resolution: ComposerResolution) -> ComposerResolution:
        # `composer_resolution` está retirado; la resolución se audita en
        # composer_evidence (rule='resolution') cuando hay un compositor implicado.
        import json as _json

        person_id = resolution.candidate_person_id or resolution.old_person_id
        if person_id is None:
            return resolution
        anchor_value = f"work:{resolution.work_id}"
        payload = _json.dumps({
            "work_id": resolution.work_id,
            "old_person_id": resolution.old_person_id,
            "candidate_person_id": resolution.candidate_person_id,
            "evidence": resolution.evidence,
            "confidence": resolution.confidence,
        }, ensure_ascii=False)
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO persons_evidence "
                "(persons_id, persons_evidence_rule, persons_evidence_decision, "
                "persons_evidence_reason, persons_evidence_anchor_type, "
                "persons_evidence_anchor_value, persons_evidence_identifiers_used, "
                "persons_evidence_matcher_version) "
                "VALUES (%s, 'resolution', %s, %s, 'resolution', %s, %s, %s)",
                (person_id, resolution.decision, resolution.reason, anchor_value,
                 payload, resolution.resolver_version),
            )
            resolution.id = cur.lastrowid
            return resolution

    async def list_resolutions(self, work_id: int) -> list[ComposerResolution]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_EVIDENCE_COLS} FROM persons_evidence "
                "WHERE persons_evidence_rule = 'resolution' "
                "AND persons_evidence_anchor_value LIKE %s ORDER BY id",
                (f"work:{work_id}%",),
            )
            rows = await cur.fetchall()
        result = []
        for r in rows:
            payload = _json_obj(r.get("identifiers_used"))
            result.append(ComposerResolution(
                id=r["id"],
                work_id=payload.get("work_id", work_id),
                old_person_id=payload.get("old_person_id"),
                candidate_person_id=payload.get("candidate_person_id"),
                reason=r["reason"],
                evidence=payload.get("evidence"),
                confidence=float(payload.get("confidence") or 0),
                resolver_version=r["matcher_version"] or "",
                decision=r["decision"],
                created_at=r["created_at"],
            ))
        return result

    async def find_by_identifier(self, id_type: str, id_value: str) -> list[Composer]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_COMPOSER_COLS} FROM persons WHERE persons_id IN ("
                "SELECT persons_id FROM persons_identity "
                "WHERE identity_type = %s AND identity_value = %s) "
                "ORDER BY persons_id",
                (id_type, id_value),
            )
            return [_row_to_composer(row) for row in await cur.fetchall()]

    async def add_identifier(
        self, person_id: str, id_type: str, id_value: str, *,
        is_identity_anchor: bool = False, source: str = "musicbrainz",
        strength: str | None = None, channels: list[str] | None = None,
        confidence: float = 0.0, retrieved_at: datetime | None = None,
    ) -> None:
        import json as _json

        ch = _json.dumps(channels) if channels else None
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT id FROM persons_identity WHERE persons_id = %s "
                "AND identity_type = %s AND identity_value = %s LIMIT 1",
                (person_id, id_type, id_value),
            )
            row = await cur.fetchone()
            if row is not None:
                if is_identity_anchor:
                    await cur.execute(
                        "UPDATE persons_identity SET identity_is_anchor = 1 "
                        "WHERE id = %s",
                        (row["id"],),
                    )
                return
            await cur.execute(
                "SELECT persons_name FROM persons WHERE persons_id = %s", (person_id,)
            )
            name_row = await cur.fetchone()
            name = str((name_row or {}).get("persons_name") or "")
            await cur.execute(
                "INSERT INTO persons_identity "
                "(persons_id, identity_name, identity_name_norm, identity_type, identity_value, "
                " identity_is_anchor, identity_source, identity_strength, identity_channels, "
                " identity_confidence, identity_retrieved_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (person_id, name, normalize_composer_name(name)[:128], id_type, id_value,
                 1 if is_identity_anchor else 0, source, strength, ch,
                 confidence, retrieved_at),
            )

    async def add_evidence(
        self, person_id: str, *, rule: str, decision: str, reason: str,
        anchor_type: str = "none", anchor_value: str = "none",
        channels: list | None = None, identifiers_used: list | None = None,
        matcher_version: str = "",
    ) -> None:
        import json as _json

        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO persons_evidence "
                "(persons_id, persons_evidence_rule, persons_evidence_decision, "
                "persons_evidence_reason, persons_evidence_anchor_type, "
                "persons_evidence_anchor_value, persons_evidence_channels, "
                "persons_evidence_identifiers_used, persons_evidence_matcher_version) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (person_id, rule, decision, reason, anchor_type, anchor_value,
                 _json.dumps(channels or []), _json.dumps(identifiers_used or []),
                 matcher_version),
            )

    async def list_identifiers(self, person_id: str) -> list[ComposerIdentifier]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_IDENTIFIER_COLS} FROM persons_identity "
                "WHERE persons_id = %s ORDER BY id",
                (person_id,),
            )
            return [_row_to_identifier(row) for row in await cur.fetchall()]

    async def list_evidence(self, person_id: str) -> list[ComposerEvidence]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_EVIDENCE_COLS} FROM persons_evidence "
                "WHERE persons_id = %s ORDER BY id",
                (person_id,),
            )
            return [_row_to_evidence(row) for row in await cur.fetchall()]

    async def rename_composer(self, person_id: str, new_name: str) -> None:
        from domain.services.composer_names import normalize_composer_name

        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "UPDATE persons SET persons_name = %s, persons_updated_at = NOW(6) "
                "WHERE persons_id = %s",
                (new_name, person_id),
            )
            await cur.execute(
                "INSERT IGNORE INTO persons_aliases "
                "(person_id, person_aliases_alias, person_aliases_normalized_alias) "
                "VALUES (%s, %s, %s)",
                (person_id, new_name, normalize_composer_name(new_name)),
            )

    async def update_composer(
        self, person_id: str, *,
        name: str | None = None,
        birth_year: str | None = None,
        death_year: str | None = None,
        homepage: str | None = None,
        given_name: str | None = None,
        family_name: str | None = None,
        sort_name: str | None = None,
        nationality: str | None = None,
        image_url: str | None = None,
        person_type: str | None = None,
        attribution_note: str | None = None,
        visible: bool | None = None,
        cluster_id: str | None = None,
        review_status: str | None = None,
        review_reason: str | None = None,
        musicbrainz_id: str | None = None,
        status: str | None = None,
    ) -> None:
        sets: list[str] = []
        params: list = []
        if name is not None:
            sets.append("persons_name = %s")
            params.append(name)
        if birth_year is not None:
            sets.append("persons_birth_year = %s")
            params.append(birth_year)
        if death_year is not None:
            sets.append("persons_death_year = %s")
            params.append(death_year)
        if given_name is not None:
            sets.append("persons_givenname = %s")
            params.append(given_name)
        if family_name is not None:
            sets.append("persons_familyname = %s")
            params.append(family_name)
        if sort_name is not None:
            sets.append("persons_sortname = %s")
            params.append(sort_name)
        if nationality is not None:
            sets.append("persons_nationality = %s")
            params.append(nationality)
        if image_url is not None:
            sets.append("persons_image_url = %s")
            params.append(image_url)
        if person_type is not None:
            sets.append("persons_type = %s")
            params.append(person_type)
        if attribution_note is not None:
            sets.append("persons_attribution_note = %s")
            params.append(attribution_note)
        if visible is not None:
            sets.append("persons_visible = %s")
            params.append(1 if visible else 0)
        if review_status is not None:
            sets.append("persons_review_status = %s")
            params.append(review_status)
        if review_reason is not None:
            sets.append("persons_review_reason = %s")
            params.append(review_reason)
        if status is not None:
            sets.append("persons_status = %s")
            params.append(status)
        if sets:
            sets.append("persons_updated_at = NOW(6)")
            async with self._db.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    f"UPDATE persons SET {', '.join(sets)} WHERE persons_id = %s",
                    [*params, person_id],
                )
        # `homepage` desaparece del esquema; `musicbrainz_id` y `cluster_id` pasan a
        # identificadores de persona.
        if musicbrainz_id is not None:
            await self.set_musicbrainz_id(person_id, musicbrainz_id)
        if cluster_id is not None:
            await self.add_identifier(person_id, "cluster", cluster_id, source="maestro")
        if name is not None:
            from domain.services.composer_names import normalize_composer_name

            async with self._db.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    "INSERT IGNORE INTO persons_aliases (person_id, person_aliases_alias, "
                    "person_aliases_normalized_alias) VALUES (%s, %s, %s)",
                    (person_id, name, normalize_composer_name(name)),
                )

    async def get_biography(self, person_id: str) -> ComposerDetail | None:
        return await self.get_detail(person_id)

    async def upsert_biography(
        self, person_id: str, *,
        summary: str | None = None,
        era: str | None = None,
        nationality: str | None = None,
        key_works: list[str] | None = None,
        key_fact: str | None = None,
        references: list[dict[str, str]] | None = None,
    ) -> None:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "UPDATE persons SET "
                "persons_biography_summary = COALESCE(%s, persons_biography_summary), "
                "persons_biography_era = COALESCE(%s, persons_biography_era), "
                "persons_biography_nationality = COALESCE(%s, persons_biography_nationality), "
                "persons_biography_key_works = COALESCE(%s, persons_biography_key_works), "
                "persons_biography_key_fact = COALESCE(%s, persons_biography_key_fact), "
                "persons_biography_references = COALESCE(%s, persons_biography_references) "
                "WHERE persons_id = %s",
                (summary, era, nationality,
                 json.dumps(key_works) if key_works is not None else None,
                 key_fact,
                 json.dumps(references) if references is not None else None,
                 person_id),
            )

    async def delete_identifier(self, person_id: str, identifier_id: int) -> None:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM persons_identity WHERE id = %s AND persons_id = %s",
                (identifier_id, person_id),
            )

    async def count_by_source(self, source: str) -> int:
        """Nº de identificadores de persona por fuente (sustituye a authority_identifiers)."""
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) AS total FROM persons_identity "
                "WHERE identity_source = %s",
                (source,),
            )
            row = await cur.fetchone()
        return int(row["total"]) if row else 0

    async def list_pending_review(self, *, limit: int, offset: int) -> list[ComposerSummary]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT c.persons_id AS id, c.persons_name AS name, "
                "c.persons_status AS status, c.persons_review_status AS review_status, "
                "0 AS aliases_count, 0 AS works_count "
                "FROM persons c WHERE c.persons_status = %s "
                "AND c.persons_review_status = 'not_reviewed' "
                "AND EXISTS (SELECT 1 FROM works_person_roles r "
                "  WHERE r.works_person_roles_person_id = c.persons_id "
                "  AND r.works_person_roles_role_id = 1) "
                "ORDER BY c.persons_id LIMIT %s OFFSET %s",
                (ComposerStatus.ACTIVE, limit, offset),
            )
            return [
                ComposerSummary(
                    id=r["id"], name=r["name"], status=r["status"],
                    review_status=r["review_status"] or "not_reviewed",
                )
                for r in await cur.fetchall()
            ]

    async def list_suspicious(self, *, limit: int, offset: int) -> list[ComposerSummary]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT c.persons_id AS id, c.persons_name AS name, "
                "c.persons_status AS status, c.persons_review_status AS review_status, "
                "c.persons_review_reason AS suspicious_reason, "
                "0 AS aliases_count, 0 AS works_count "
                "FROM persons c WHERE c.persons_status = %s "
                "AND c.persons_review_reason IS NOT NULL "
                "AND EXISTS (SELECT 1 FROM works_person_roles r "
                "  WHERE r.works_person_roles_person_id = c.persons_id "
                "  AND r.works_person_roles_role_id = 1) "
                "ORDER BY c.persons_id LIMIT %s OFFSET %s",
                (ComposerStatus.ACTIVE, limit, offset),
            )
            return [
                ComposerSummary(
                    id=r["id"], name=r["name"], status=r["status"],
                    review_status=r["review_status"] or "not_reviewed",
                )
                for r in await cur.fetchall()
            ]

    async def get_detail(self, person_id: str) -> ComposerDetail | None:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT c.persons_id AS id, c.persons_name AS name, c.persons_status AS status, "
                "c.persons_merged_into AS merged_into, c.persons_merged_at AS merged_at, "
                "c.persons_review_status AS review_status, c.persons_reviewed_at AS reviewed_at, "
                "c.persons_visible AS visible, c.persons_birth_year AS birth_year, "
                "c.persons_death_year AS death_year, NULL AS homepage, NULL AS cluster_id, "
                "c.persons_review_reason AS review_reason, c.persons_created_at AS created_at, "
                "c.persons_updated_at AS updated_at, "
                "c.persons_givenname AS given_name, c.persons_familyname AS family_name, "
                "c.persons_sortname AS sort_name, c.persons_nationality AS nationality, "
                "c.persons_image_url AS image_url, c.persons_type AS person_type, "
                "c.persons_attribution_note AS attribution_note, "
                "c.persons_biography_summary AS biography_summary, "
                "c.persons_biography_era AS biography_era, "
                "c.persons_biography_nationality AS biography_nationality, "
                "c.persons_biography_key_works AS biography_key_works, "
                "c.persons_biography_key_fact AS biography_key_fact, "
                "c.persons_biography_references AS biography_references "
                "FROM persons c WHERE c.persons_id = %s",
                (person_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            key_works = row.get("biography_key_works")
            if isinstance(key_works, str):
                try:
                    key_works = json.loads(key_works)
                except Exception:
                    key_works = []
            elif key_works is None:
                key_works = []
            references = _parse_references(row.get("biography_references"))
            await cur.execute(
                "SELECT person_aliases_alias AS alias FROM persons_aliases "
                "WHERE person_id = %s ORDER BY id",
                (person_id,),
            )
            aliases = [r["alias"] for r in await cur.fetchall()]
            await cur.execute(
                "SELECT COUNT(*) AS total FROM works_person_roles "
                "WHERE works_person_roles_person_id = %s AND works_person_roles_role_id = 1",
                (person_id,),
            )
            works_count = int((await cur.fetchone())["total"])
            await cur.execute(
                "SELECT id, persons_id AS person_id, identity_type AS id_type, "
                "identity_value AS id_value, identity_source AS source, "
                "identity_is_anchor AS is_identity_anchor, "
                "identity_strength AS strength, identity_channels AS channels, "
                "identity_confidence AS confidence, identity_retrieved_at AS retrieved_at "
                "FROM persons_identity WHERE persons_id = %s ORDER BY id",
                (person_id,),
            )
            identifiers = [_row_to_identifier(r) for r in await cur.fetchall()]
            await cur.execute(
                "SELECT id, persons_id AS person_id, persons_evidence_rule AS rule, "
                "persons_evidence_decision AS decision, persons_evidence_reason AS reason, "
                "persons_evidence_anchor_type AS anchor_type, "
                "persons_evidence_anchor_value AS anchor_value, "
                "persons_evidence_channels AS channels, "
                "persons_evidence_identifiers_used AS identifiers_used, "
                "persons_evidence_matcher_version AS matcher_version, "
                "persons_evidence_created_at AS created_at "
                "FROM persons_evidence WHERE persons_id = %s ORDER BY id",
                (person_id,),
            )
            evidence = [_row_to_evidence(r) for r in await cur.fetchall()]
            creation_evidence = [e for e in evidence if e.rule == "creation"]
            return ComposerDetail(
                id=row["id"],
                name=row["name"],
                status=row["status"],
                aliases=aliases,
                works_count=works_count,
                merged_into=row["merged_into"],
                merged_at=row["merged_at"],
                review_status=row.get("review_status") or "not_reviewed",
                reviewed_at=row.get("reviewed_at"),
                visible=bool(row.get("visible", 1)),
                birth_year=row.get("birth_year"),
                death_year=row.get("death_year"),
                homepage=row.get("homepage"),
                cluster_id=row.get("cluster_id"),
                review_reason=row.get("review_reason"),
                given_name=row.get("given_name"),
                family_name=row.get("family_name"),
                sort_name=row.get("sort_name"),
                nationality=row.get("nationality"),
                image_url=row.get("image_url"),
                person_type=row.get("person_type") or PersonType.PERSON,
                attribution_note=row.get("attribution_note"),
                biography_summary=row.get("biography_summary"),
                biography_era=row.get("biography_era"),
                biography_nationality=row.get("biography_nationality"),
                biography_key_works=key_works,
                biography_key_fact=row.get("biography_key_fact"),
                biography_references=references,
                identifiers=identifiers,
                evidence=evidence,
                creation_evidence=creation_evidence,
            )

    async def list_works(
        self, person_id: str, *, limit: int, offset: int
    ) -> list[ComposerWorkRef]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT w.id AS work_id, w.works_title AS title, "
                "r.works_person_roles_person_id AS person_id "
                "FROM works_person_roles r JOIN works w ON w.id = r.works_person_roles_work_id "
                "WHERE r.works_person_roles_person_id = %s "
                "AND r.works_person_roles_role_id = 1 "
                "ORDER BY w.id LIMIT %s OFFSET %s",
                (person_id, limit, offset),
            )
            return [
                ComposerWorkRef(
                    work_id=r["work_id"], title=r["title"], person_id=r["person_id"]
                )
                for r in await cur.fetchall()
            ]

    async def merge(
        self, target_id: str, source_ids: list[str], *, merged_by: str | None = None
    ) -> MergeComposersResult:
        ids: list[str] = list(dict.fromkeys(source_ids))
        if not ids:
            raise InvalidMerge("source_ids cannot be empty")
        if target_id in ids:
            raise InvalidMerge("target cannot appear among source_ids")

        operation_id = str(uuid4())
        async with self._db.transaction() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT persons_id AS id, persons_name AS name, persons_status AS status "
                "FROM persons WHERE persons_id = %s",
                (target_id,),
            )
            target = await cur.fetchone()
            if target is None:
                raise EntityNotFound("composer", target_id)
            if target["status"] == ComposerStatus.MERGED:
                raise InvalidMerge(f"target composer {target_id} is already merged")

            placeholders = ", ".join(["%s"] * len(ids))
            await cur.execute(
                f"SELECT persons_id AS id, persons_status AS status, "
                f"persons_merged_into AS merged_into FROM persons "
                f"WHERE persons_id IN ({placeholders})",
                ids,
            )
            found = {r["id"]: r for r in await cur.fetchall()}
            for sid in ids:
                if sid not in found:
                    raise EntityNotFound("composer", sid)

            to_merge: list[str] = []
            for sid in ids:
                s = found[sid]
                if s["status"] == ComposerStatus.MERGED:
                    if s["merged_into"] == target_id:
                        continue  # idempotente: ya fusionado en target
                    raise InvalidMerge(
                        f"source composer {sid} is already merged into {s['merged_into']}"
                    )
                to_merge.append(sid)

            if not to_merge:
                return MergeComposersResult(
                    target_id=target_id,
                    sources_merged=[],
                    aliases_transferred=0,
                    works_moved=0,
                    merge_operation_id=operation_id,
                )

            mph = ", ".join(["%s"] * len(to_merge))

            await cur.execute(
                f"SELECT COUNT(*) AS n FROM persons_aliases WHERE person_id IN ({mph})",
                to_merge,
            )
            aliases_transferred = int((await cur.fetchone())["n"])

            # Copia aliases al target (ON DUPLICATE evita colisiones por
            # (person_id, normalized_alias)); los originales se conservan.
            for sid in to_merge:
                await cur.execute(
                    "INSERT INTO persons_aliases "
                    "(person_id, person_aliases_alias, person_aliases_normalized_alias, "
                    " person_aliases_name_type, person_aliases_language_id, "
                    " person_aliases_source) "
                    "SELECT %s, person_aliases_alias, person_aliases_normalized_alias, "
                    "person_aliases_name_type, person_aliases_language_id, "
                    "person_aliases_source FROM persons_aliases WHERE person_id = %s "
                    "ON DUPLICATE KEY UPDATE "
                    "person_aliases_alias = VALUES(person_aliases_alias)",
                    (target_id, sid),
                )
                # Copia identificadores al target.
                await cur.execute(
                    "INSERT INTO persons_identity "
                    "(persons_id, identity_name, identity_name_norm, identity_type, identity_value, "
                    " identity_is_anchor, identity_source, "
                    " identity_strength, identity_channels, "
                    " identity_confidence, identity_retrieved_at) "
                    "SELECT %s, identity_name, identity_name_norm, identity_type, identity_value, "
                    "identity_is_anchor, identity_source, "
                    "identity_strength, identity_channels, "
                    "identity_confidence, identity_retrieved_at "
                    "FROM persons_identity src WHERE src.persons_id = %s",
                    (target_id, sid),
                )

            await cur.execute(
                f"UPDATE works_person_roles SET works_person_roles_person_id = %s "
                f"WHERE works_person_roles_person_id IN ({mph})",
                [target_id, *to_merge],
            )
            works_moved = cur.rowcount

            # La evidencia del maestro permanece en el compositor origen (no se borra);
            # el origen conserva también sus aliases e identificadores.
            await cur.execute(
                f"UPDATE persons SET persons_status = %s, persons_merged_into = %s, "
                f"persons_merged_at = NOW(6), persons_visible = 0 "
                f"WHERE persons_id IN ({mph})",
                [ComposerStatus.MERGED, target_id, *to_merge],
            )

            for sid in to_merge:
                await cur.execute(
                    "INSERT INTO persons_merge_history "
                    "(merge_operation_id, source_person_id, target_person_id, merged_by) "
                    "VALUES (%s, %s, %s, %s)",
                    (operation_id, sid, target_id, merged_by),
                )

        return MergeComposersResult(
            target_id=target_id,
            sources_merged=to_merge,
            aliases_transferred=aliases_transferred,
            works_moved=works_moved,
            merge_operation_id=operation_id,
        )

    async def move_alias(self, alias_id: int, target_id: str, from_person_id: str) -> ComposerAlias:
        """Mueve un alias a otro compositor y reasigna las obras que lo aportaron.

        El alias nunca se borra: se quita del compositor origen y se añade al destino
        (si no existe). Las obras cuyo person_id=origen y composer=alias pasan al destino.
        """
        async with self._db.transaction() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_ALIAS_COLS} FROM persons_aliases "
                "WHERE id = %s AND person_id = %s",
                (alias_id, from_person_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise EntityNotFound("composer_alias", alias_id)
            alias = _row_to_alias(row)
            await cur.execute(
                "INSERT IGNORE INTO persons_aliases (person_id, person_aliases_alias, "
                "person_aliases_normalized_alias, person_aliases_name_type, "
                "person_aliases_language_id, person_aliases_source) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (target_id, alias.alias, alias.normalized_alias,
                 row.get("name_type"), row.get("language_id"), row.get("source")),
            )
            await cur.execute("DELETE FROM persons_aliases WHERE id = %s", (alias_id,))
            return ComposerAlias(
                person_id=target_id, alias=alias.alias,
                normalized_alias=alias.normalized_alias, id=None,
            )

    async def promote_alias(self, alias_id: int, from_person_id: str) -> Composer:
        """Promueve un alias a su propio Composer y reasigna las obras que lo aportaron."""
        async with self._db.transaction() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_ALIAS_COLS} FROM persons_aliases "
                "WHERE id = %s AND person_id = %s",
                (alias_id, from_person_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise EntityNotFound("composer_alias", alias_id)
            alias = _row_to_alias(row)
            cid = str(uuid4())
            await cur.execute(
                "INSERT INTO persons (persons_id, persons_name, persons_visible, "
                "persons_status, persons_review_status, persons_source_system) "
                "VALUES (%s, %s, 1, 'active', 'not_reviewed', 'admin')",
                (cid, alias.alias),
            )
            await cur.execute(
                "INSERT INTO persons_aliases (person_id, person_aliases_alias, "
                "person_aliases_normalized_alias, person_aliases_name_type, "
                "person_aliases_language_id, person_aliases_source) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (cid, alias.alias, alias.normalized_alias,
                 row.get("name_type"), row.get("language_id"), row.get("source")),
            )
            await cur.execute("DELETE FROM persons_aliases WHERE id = %s", (alias_id,))
            composer = await self.get_by_id(cid)
            if composer is None:
                raise EntityNotFound("composer", cid)
            return composer

    async def set_attribution(self, person_ids: list[str], attribution_type: str) -> int:
        """Convierte compositores a atribución: sus obras guardan el tipo/nota y se retiran.

        Se borra person_id de sus obras y se guarda attribution_type + attribution_note
        (= nombre del compositor). El compositor queda retirado (merged, invisible, revisión incorrecta).
        """
        ids = list(dict.fromkeys(person_ids))
        if not ids:
            return 0
        async with self._db.transaction() as conn, conn.cursor() as cur:
            mph = ", ".join(["%s"] * len(ids))
            await cur.execute(
                f"SELECT persons_id AS id, persons_name AS name FROM persons "
                f"WHERE persons_id IN ({mph})",
                ids,
            )
            composers = {r["id"]: r["name"] for r in await cur.fetchall()}
            affected = 0
            for cid, name in composers.items():
                await cur.execute(
                    "UPDATE works w JOIN works_person_roles r "
                    "  ON r.works_person_roles_work_id = w.id "
                    "SET w.works_attr_type = %s, w.works_attribution_note = %s "
                    "WHERE r.works_person_roles_person_id = %s "
                    "AND r.works_person_roles_role_id = 1",
                    (attribution_type, (name or "")[:255], cid),
                )
                affected += cur.rowcount
                await cur.execute(
                    "DELETE FROM works_person_roles WHERE works_person_roles_person_id = %s "
                    "AND works_person_roles_role_id = 1",
                    (cid,),
                )
                await cur.execute(
                    "UPDATE persons SET persons_status = %s, persons_merged_into = NULL, "
                    "persons_visible = 0, persons_review_status = 'incorrect', "
                    "persons_review_reason = 'convertido a atribución' "
                    "WHERE persons_id = %s",
                    (ComposerStatus.MERGED, cid),
                )
            return affected

    async def _canonical_of(self, conn, person_id: str, first_row: dict) -> tuple[str, str]:
        canonical = await self._canonical_map([person_id])
        if person_id not in canonical:
            # No debería ocurrir (el alias ya apunta a un compositor), defensivo.
            return first_row["id"], first_row["name"]
        return canonical[person_id]

    async def _canonical_map(
        self, person_ids: list[str]
    ) -> dict[str, tuple[str, str]]:
        """Devuelve para cada id su compositor activo final, siguiendo merged_into."""
        if not person_ids:
            return {}
        unique: list[str] = list(dict.fromkeys(person_ids))
        result: dict[str, tuple[str, str]] = {}
        async with self._db.connection() as conn, conn.cursor() as cur:
            placeholders = ", ".join(["%s"] * len(unique))
            await cur.execute(
                f"SELECT persons_id AS id, persons_name AS name, "
                f"persons_status AS status, persons_merged_into AS merged_into "
                f"FROM persons WHERE persons_id IN ({placeholders})",
                unique,
            )
            rows = {r["id"]: r for r in await cur.fetchall()}
        for cid in unique:
            final_id, final_name = cid, None
            seen: set[str] = set()
            current = rows.get(cid)
            while current is not None and current["status"] == ComposerStatus.MERGED:
                if current["id"] in seen or not current["merged_into"]:
                    break
                seen.add(current["id"])
                target = rows.get(current["merged_into"])
                if target is None:
                    async with self._db.connection() as conn, conn.cursor() as cur:
                        await cur.execute(
                            "SELECT persons_id AS id, persons_name AS name, "
                            "persons_status AS status, "
                            "persons_merged_into AS merged_into "
                            "FROM persons WHERE persons_id = %s",
                            (current["merged_into"],),
                        )
                        t = await cur.fetchone()
                    if t is None:
                        break
                    rows[t["id"]] = t
                    target = t
                current = target
            if current is not None and current["status"] != ComposerStatus.MERGED:
                final_id = current["id"]
                final_name = current["name"]
            if final_name is not None:
                result[cid] = (final_id, final_name)
        return result

    def _is_duplicate(self, exc: Exception) -> bool:
        code = getattr(exc, "args", (None,))
        if code and code[0] in (1062, 23000):
            return True
        return "Duplicate entry" in str(exc)


# Compatibilidad: nombre histórico de la clase.
SqlComposerRepository = SqlPersonRepository
