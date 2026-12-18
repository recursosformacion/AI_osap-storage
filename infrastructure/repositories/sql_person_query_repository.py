"""Consultas de personas por rol para la API pública/admin de osap-storage.

Modelo nuevo: la identidad vive en `persons` y sus roles en `works_person_roles`
(`works_person_roles_role_id` → `roles.id`). La API acepta los roles por **clave inglesa**
(`composer`, `arranger`, `performer`, `editor`…), que se traducen a ids con
`domain.services.person_roles`.

Estas consultas son de **lectura** y específicas de la API (listado de personas por rol,
ficha y obras de una persona con género e instrumentos). No tocan otras aplicaciones.
"""

from __future__ import annotations

from typing import Any

from infrastructure.db.connection import Database

_ANY_ROLE = "works_person_roles_role_id IN (__ROLES__)"


def _roles_placeholder(role_ids: tuple[int, ...]) -> str:
    return ", ".join(str(int(role_id)) for role_id in role_ids)


def _like_pattern(value: str) -> str:
    """Traduce la búsqueda del usuario a un patrón LIKE seguro.

    Sin comodines se mantiene la búsqueda por subcadena. Con `*` (cualquier
    secuencia) o `?` (un carácter), el patrón se interpreta tal cual: `Bach*`
    empieza por Bach, `*Bach` termina en Bach y `*Bach*` lo contiene. `%`, `_`
    y `\\` se escapan para que sean literales.
    """
    text = value.strip()
    if "*" not in text and "?" not in text:
        return f"%{_escape_like(text)}%"
    out: list[str] = []
    for char in text:
        if char == "*":
            out.append("%")
        elif char == "?":
            out.append("_")
        else:
            out.append(_escape_like(char))
    return "".join(out)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SqlPersonQueryRepository:
    """Lecturas de personas/obras por rol, devolviendo dicts listos para la API."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def list_persons(
        self,
        role_ids: tuple[int, ...],
        *,
        q: str | None,
        limit: int,
        offset: int,
        include_hidden: bool = False,
        visible: str | None = None,
        review: str | None = None,
        epoch_id: int | None = None,
        genre_id: int | None = None,
        instrument_id: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        roles_sql = _roles_placeholder(role_ids)
        where: list[str] = ["p.persons_status = 'active'"]
        params: list[Any] = []
        if not include_hidden or visible == "visible":
            where.append("p.persons_visible = 1")
        elif visible == "hidden":
            where.append("p.persons_visible = 0")
        if include_hidden and review:
            if review == "reviewed":
                where.append("p.persons_review_status IN ('reviewed', 'correct', 'incorrect')")
            elif review == "correct":
                where.append("p.persons_review_status IN ('reviewed', 'correct')")
            elif review == "not_reviewed":
                where.append(
                    "p.persons_review_status IN "
                    "('not_reviewed', 'not_reviewed_1', 'not_reviewed_2', 'not_reviewed_3')"
                )
            elif review in {"incorrect", "not_reviewed_1", "not_reviewed_2", "not_reviewed_3"}:
                where.append("p.persons_review_status = %s")
                params.append(review)
        if q and q.strip():
            pattern = _like_pattern(q)
            where.append(
                "(p.persons_name LIKE %s ESCAPE '\\\\' OR EXISTS ("
                "SELECT 1 FROM persons_aliases a WHERE a.person_id = p.persons_id "
                "AND a.person_aliases_alias LIKE %s ESCAPE '\\\\'))"
            )
            params.extend([pattern, pattern])
        # Los filtros de clasificación se exigen sobre la **misma obra** y se resuelven
        # empezando por la tabla más selectiva (instrumento > género > época), no
        # recorriendo las 30k+ personas visibles.
        role_filter = _ANY_ROLE.replace("__ROLES__", roles_sql)
        taxonomy_params: list[Any] = []
        if instrument_id is not None:
            candidate = (
                "SELECT DISTINCT rf.works_person_roles_person_id "
                "FROM work_instruments base "
                "JOIN works wf ON wf.id = base.works_id "
                "JOIN works_person_roles rf "
                "  ON rf.works_person_roles_work_id = wf.id "
                f"WHERE {role_filter} AND base.instruments_id = %s"
            )
            taxonomy_params.append(instrument_id)
            if epoch_id is not None:
                candidate += " AND wf.works_epoch_id = %s"
                taxonomy_params.append(epoch_id)
            if genre_id is not None:
                candidate += (
                    " AND EXISTS (SELECT 1 FROM work_genres wg "
                    "WHERE wg.works_id = wf.id AND wg.genres_id = %s)"
                )
                taxonomy_params.append(genre_id)
        elif genre_id is not None:
            candidate = (
                "SELECT DISTINCT rf.works_person_roles_person_id "
                "FROM work_genres base "
                "JOIN works wf ON wf.id = base.works_id "
                "JOIN works_person_roles rf "
                "  ON rf.works_person_roles_work_id = wf.id "
                f"WHERE {role_filter} AND base.genres_id = %s"
            )
            taxonomy_params.append(genre_id)
            if epoch_id is not None:
                candidate += " AND wf.works_epoch_id = %s"
                taxonomy_params.append(epoch_id)
        elif epoch_id is not None:
            candidate = (
                "SELECT DISTINCT rf.works_person_roles_person_id "
                "FROM works wf JOIN works_person_roles rf "
                "  ON rf.works_person_roles_work_id = wf.id "
                f"WHERE {role_filter} AND wf.works_epoch_id = %s"
            )
            taxonomy_params.append(epoch_id)
        else:
            candidate = ""
        candidate_join = (
            f"JOIN ({candidate}) cand "
            "  ON cand.works_person_roles_person_id = p.persons_id"
            if candidate
            else ""
        )
        where_sql = " AND ".join(where)
        all_params = [*taxonomy_params, *params]
        # Si hay candidato, ya está restringido al rol; no repetir el EXISTS.
        # En mantenimiento con `review=incorrect` se omiten roles porque las fichas
        # marcadas como incorrectas suelen no tener ya obras vinculadas.
        role_guard = (
            ""
            if candidate or (include_hidden and review == "incorrect")
            else " AND EXISTS (SELECT 1 FROM works_person_roles r "
            "WHERE r.works_person_roles_person_id = p.persons_id "
            f"AND {_ANY_ROLE.replace('__ROLES__', roles_sql)})"
        )
        order_sql = "ORDER BY p.persons_name"
        order_params: list[Any] = []
        if q and q.strip():
            pattern = _like_pattern(q)
            clean = q.strip().strip("*?").strip()
            esc = _escape_like(clean) if clean else ""
            if esc:
                order_sql = (
                    "ORDER BY CASE "
                    "WHEN p.persons_name = %s THEN 0 "
                    "WHEN p.persons_name LIKE %s ESCAPE '\\\\' "
                    "  OR p.persons_name LIKE %s ESCAPE '\\\\' "
                    "  OR p.persons_name LIKE %s ESCAPE '\\\\' "
                    "  OR p.persons_name LIKE %s ESCAPE '\\\\' THEN 1 "
                    "WHEN p.persons_name LIKE %s ESCAPE '\\\\' THEN 2 "
                    "ELSE 3 END, "
                    "(SELECT COUNT(DISTINCT r2.works_person_roles_work_id) "
                    " FROM works_person_roles r2 "
                    " WHERE r2.works_person_roles_person_id = p.persons_id "
                    f" AND {_ANY_ROLE.replace('__ROLES__', roles_sql)}) DESC, "
                    "p.persons_name"
                )
                order_params = [
                    clean,
                    f"{esc} %",
                    f"% {esc}",
                    f"% {esc} %",
                    f"{esc},%",
                    pattern,
                ]
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) AS total FROM persons p "
                f"{candidate_join} WHERE {where_sql}{role_guard}",
                all_params,
            )
            total = int((await cur.fetchone())["total"] or 0)
            await cur.execute(
                "SELECT p.persons_id AS id, p.persons_name AS name, "
                "p.persons_sortname AS sort_name, p.persons_birth_year AS birth_year, "
                "p.persons_death_year AS death_year, p.persons_visible AS visible, "
                "p.persons_updated_at AS updated_at, "
                "p.persons_review_status AS review_status, "
                "p.persons_biography_summary AS biography_summary, "
                "p.persons_biography_era AS biography_era, "
                "p.persons_biography_nationality AS biography_nationality "
                f"FROM persons p {candidate_join} "
                f"WHERE {where_sql}{role_guard} "
                f"{order_sql} LIMIT %s OFFSET %s",
                [*all_params, *order_params, limit, offset],
            )
            items = [dict(row) for row in await cur.fetchall()]
            await self._attach_counts(cur, items, roles_sql)
            await self._attach_roles(cur, items)
        return items, total

    async def get_person(self, person_id: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT p.persons_id AS id, p.persons_name AS name, "
                "p.persons_givenname AS given_name, p.persons_familyname AS family_name, "
                "p.persons_sortname AS sort_name, p.persons_birth_year AS birth_year, "
                "p.persons_death_year AS death_year, p.persons_visible AS visible, "
                "p.persons_status AS status, p.persons_review_status AS review_status, "
                "p.persons_type AS person_type, p.persons_nationality AS nationality, "
                "p.persons_image_url AS image_url, "
                "p.persons_biography_summary AS biography_summary, "
                "p.persons_biography_era AS biography_era, "
                "p.persons_biography_nationality AS biography_nationality, "
                "p.persons_biography_key_works AS biography_key_works, "
                "p.persons_biography_key_fact AS biography_key_fact "
                "FROM persons p WHERE p.persons_id = %s",
                (person_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            person = dict(row)
            await cur.execute(
                "SELECT person_aliases_alias AS alias FROM persons_aliases "
                "WHERE person_id = %s ORDER BY person_aliases_alias",
                (person_id,),
            )
            person["aliases"] = [r["alias"] for r in await cur.fetchall()]
            await self._attach_roles(cur, [person])
        return person

    async def works_for_person(
        self,
        person_id: str,
        role_ids: tuple[int, ...],
        *,
        limit: int,
        offset: int,
    ) -> tuple[list[dict[str, Any]], int]:
        roles_sql = _roles_placeholder(role_ids)
        role_filter = f"AND r.works_person_roles_role_id IN ({roles_sql})"
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(DISTINCT r.works_person_roles_work_id) AS total "
                "FROM works_person_roles r WHERE r.works_person_roles_person_id = %s "
                f"{role_filter}",
                (person_id,),
            )
            total = int((await cur.fetchone())["total"] or 0)
            await cur.execute(
                "SELECT w.id AS work_id, w.works_title AS title, w.works_subtitle AS subtitle, "
                "w.works_catalogue AS catalogue, w.works_year AS year, "
                "r.works_person_roles_role_id AS role_id "
                "FROM works_person_roles r JOIN works w ON w.id = r.works_person_roles_work_id "
                "WHERE r.works_person_roles_person_id = %s "
                f"{role_filter} ORDER BY w.works_title LIMIT %s OFFSET %s",
                (person_id, limit, offset),
            )
            items = [dict(row) for row in await cur.fetchall()]
            await self._attach_work_facets(cur, items)
        for item in items:
            item["roles"] = _role_keys([item.pop("role_id", None)])
        return items, total

    async def _attach_counts(
        self, cur: Any, items: list[dict[str, Any]], roles_sql: str
    ) -> None:
        """Cuenta alias y obras solo para las personas de la página actual."""
        ids = [str(item["id"]) for item in items if item.get("id")]
        if not ids:
            return
        placeholders = ", ".join(["%s"] * len(ids))
        await cur.execute(
            "SELECT person_id, COUNT(*) AS aliases_count FROM persons_aliases "
            f"WHERE person_id IN ({placeholders}) GROUP BY person_id",
            ids,
        )
        aliases = {str(row["person_id"]): int(row["aliases_count"]) for row in await cur.fetchall()}
        await cur.execute(
            "SELECT works_person_roles_person_id AS person_id, "
            "COUNT(DISTINCT works_person_roles_work_id) AS works_count "
            "FROM works_person_roles "
            f"WHERE works_person_roles_person_id IN ({placeholders}) "
            f"AND {_ANY_ROLE.replace('__ROLES__', roles_sql)} "
            "GROUP BY works_person_roles_person_id",
            ids,
        )
        works = {str(row["person_id"]): int(row["works_count"]) for row in await cur.fetchall()}
        for item in items:
            person_id = str(item.get("id") or "")
            item["aliases_count"] = aliases.get(person_id, 0)
            item["works_count"] = works.get(person_id, 0)

    async def _attach_roles(self, cur: Any, items: list[dict[str, Any]]) -> None:
        """Añade `roles` (claves inglesas) a cada persona según `works_person_roles`."""
        ids = [str(item["id"]) for item in items if item.get("id")]
        if not ids:
            return
        placeholders = ", ".join(["%s"] * len(ids))
        await cur.execute(
            "SELECT DISTINCT works_person_roles_person_id AS pid, "
            "works_person_roles_role_id AS role_id "
            f"FROM works_person_roles WHERE works_person_roles_person_id IN ({placeholders})",
            ids,
        )
        by_person: dict[str, list[int]] = {}
        for row in await cur.fetchall():
            by_person.setdefault(str(row["pid"]), []).append(int(row["role_id"]))
        for item in items:
            item["roles"] = _role_keys(by_person.get(str(item.get("id")), []))

    async def _attach_work_facets(self, cur: Any, items: list[dict[str, Any]]) -> None:
        """Añade `genres` e `instruments` a las obras de una persona."""
        work_ids = [int(item["work_id"]) for item in items if item.get("work_id") is not None]
        if not work_ids:
            return
        placeholders = ", ".join(["%s"] * len(work_ids))
        await cur.execute(
            "SELECT wg.works_id AS work_id, g.name AS name FROM work_genres wg "
            "JOIN genres g ON g.id = wg.genres_id "
            f"WHERE wg.works_id IN ({placeholders}) ORDER BY g.name",
            work_ids,
        )
        genres: dict[int, list[str]] = {}
        for row in await cur.fetchall():
            genres.setdefault(int(row["work_id"]), []).append(str(row["name"]))
        await cur.execute(
            "SELECT wi.works_id AS work_id, i.name_en AS name_en, i.name_es AS name_es, "
            "i.code AS code FROM work_instruments wi "
            "JOIN instruments i ON i.id = wi.instruments_id "
            f"WHERE wi.works_id IN ({placeholders}) ORDER BY i.sort, i.name_en",
            work_ids,
        )
        instruments: dict[int, list[str]] = {}
        for row in await cur.fetchall():
            label = row.get("name_es") or row.get("name_en") or row.get("code") or ""
            instruments.setdefault(int(row["work_id"]), []).append(str(label))
        for item in items:
            work_id = int(item["work_id"])
            item["genres"] = genres.get(work_id, [])
            item["instruments"] = instruments.get(work_id, [])


def _role_keys(role_ids: Any) -> list[str]:
    """Ids de rol → claves inglesas de la API (las desconocidas se ignoran)."""
    from domain.services.person_roles import role_key

    keys: list[str] = []
    for value in role_ids if isinstance(role_ids, list) else [role_ids]:
        if value is None:
            continue
        key = role_key(int(value))
        if key and key not in keys:
            keys.append(key)
    return keys
