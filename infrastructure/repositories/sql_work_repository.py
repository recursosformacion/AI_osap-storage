from __future__ import annotations

import json

from domain.entities.work import Work, WorkLists
from domain.ports.work_repository import WorkRepository

from infrastructure.db.connection import Database

# Roles de `works_person_roles`: 1 = Composer, 10 = Intérprete/Solista (ver tabla `roles`).
ROLE_COMPOSER = 1
ROLE_PERFORMER = 10


def _like_pattern(value: str) -> str:
    """`*` cualquier secuencia y `?` un carácter; sin comodines, subcadena."""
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

# Campos derivados de las relaciones del esquema nuevo (compositor, artista, género,
# instrumentación, tags e idioma ya no viven en `works`).
_DERIVED = """
    (SELECT p.persons_name FROM works_person_roles r
       JOIN persons p ON p.persons_id = r.works_person_roles_person_id
      WHERE r.works_person_roles_work_id = w.id AND r.works_person_roles_role_id = %(composer_role)s
      ORDER BY r.works_person_roles_order, r.works_person_roles_id LIMIT 1) AS composer,
    (SELECT r.works_person_roles_person_id FROM works_person_roles r
      WHERE r.works_person_roles_work_id = w.id AND r.works_person_roles_role_id = %(composer_role)s
      ORDER BY r.works_person_roles_order, r.works_person_roles_id LIMIT 1) AS person_id,
    (SELECT GROUP_CONCAT(DISTINCT p.persons_name ORDER BY p.persons_name SEPARATOR ', ')
       FROM works_person_roles r
       JOIN persons p ON p.persons_id = r.works_person_roles_person_id
      WHERE r.works_person_roles_work_id = w.id AND r.works_person_roles_role_id = %(performer_role)s) AS artist,
    (SELECT GROUP_CONCAT(DISTINCT g.name ORDER BY g.name SEPARATOR ', ')
       FROM work_genres wg JOIN genres g ON g.id = wg.genres_id
      WHERE wg.works_id = w.id) AS genre,
    (SELECT GROUP_CONCAT(DISTINCT i.name_en ORDER BY i.name_en SEPARATOR ', ')
       FROM work_instruments wi JOIN instruments i ON i.id = wi.instruments_id
      WHERE wi.works_id = w.id) AS instrumentation,
    (SELECT GROUP_CONCAT(DISTINCT tg.tag_texto ORDER BY tg.tag_texto SEPARATOR ', ')
       FROM work_tag wt JOIN tag_work tg ON tg.id = wt.tag_id
      WHERE wt.works_id = w.id) AS tags,
    (SELECT GROUP_CONCAT(DISTINCT l.languages_code ORDER BY l.languages_code SEPARATOR ', ')
       FROM work_language wl JOIN languages l ON l.id = wl.languages_id
      WHERE wl.works_id = w.id) AS language,
    (SELECT GROUP_CONCAT(DISTINCT e.ensembles_code ORDER BY e.ensembles_code SEPARATOR ', ')
       FROM work_ensembles we JOIN ensembles e ON e.id = we.ensembles_id
      WHERE we.works_id = w.id) AS voicing
"""

_SELECT_ONE = f"SELECT w.*, {_DERIVED} FROM works w"
_SELECT_PARAMS = {"composer_role": ROLE_COMPOSER, "performer_role": ROLE_PERFORMER}


def _terms_json(raw: str | None) -> str | None:
    """CSV de `GROUP_CONCAT` -> JSON array (formato histórico de `Work.voicing`)."""
    if not raw:
        return None
    terms = [part.strip() for part in str(raw).split(",") if part.strip()]
    return json.dumps(terms, ensure_ascii=False) if terms else None


def _row_to_work(row: dict) -> Work:
    return Work(
        id=row["id"],
        work_key=row.get("works_key"),
        composer=row.get("composer"),
        person_id=row.get("person_id"),
        attribution_type=row.get("works_attr_type"),
        attribution_note=row.get("works_attribution_note"),
        title=row.get("works_title"),
        subtitle=row.get("works_subtitle"),
        artist=row.get("artist"),
        song_name=row.get("works_song_name"),
        genre=row.get("genre"),
        opus=row.get("works_opus"),
        catalogue=row.get("works_catalogue"),
        musical_key=row.get("works_musical_key"),
        year=row.get("works_year"),
        instrumentation=row.get("instrumentation"),
        language=row.get("language"),
        tags=row.get("tags"),
        duration=row.get("works_duration"),
        measures=row.get("works_measures"),
        pages=row.get("works_pages"),
        parts=row.get("works_parts"),
        complexity=row.get("works_complexity"),
        license=row.get("works_license"),
        public_domain=bool(row.get("works_public_domain")),
        description=row.get("works_description"),
        relative_path=row.get("works_relative_path"),
        origin=row.get("works_origin"),
        origin_id=row.get("works_origin_id"),
        source_url=row.get("works_source_url"),
        voicing=_terms_json(row.get("voicing")),
        created_at=row.get("works_created_at"),
        updated_at=row.get("works_updated_at"),
    )


async def _resolve_genre(cur, name: str) -> int | None:
    code = (name or "").strip()
    if not code:
        return None
    await cur.execute("SELECT genre_id FROM genre_mappings WHERE code = %s LIMIT 1", (code,))
    row = await cur.fetchone()
    if row:
        return int(row["genre_id"])
    await cur.execute("SELECT id FROM genres WHERE name = %s LIMIT 1", (code,))
    row = await cur.fetchone()
    return int(row["id"]) if row else None


async def _resolve_instrument(cur, name: str) -> int | None:
    key = (name or "").strip()
    if not key:
        return None
    await cur.execute(
        "SELECT id FROM instruments WHERE code = %s OR name_en = %s OR name_es = %s "
        "OR JSON_CONTAINS(COALESCE(aliases, '[]'), JSON_QUOTE(%s)) LIMIT 1",
        (key, key, key, key),
    )
    row = await cur.fetchone()
    return int(row["id"]) if row else None


class SqlWorkRepository(WorkRepository):
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create(self, work: Work) -> Work:
        from application.services.auto_enrichment import schedule_work_enrichment
        from domain.services.catalog_normalizer import normalize_work_fields

        composer_name: str | None = None
        async with self._db.connection() as conn, conn.cursor() as cur:
            if work.person_id:
                await cur.execute(
                    "SELECT persons_name FROM persons WHERE persons_id = %s LIMIT 1",
                    (work.person_id,),
                )
                prow = await cur.fetchone()
                if prow:
                    composer_name = prow.get("persons_name")

            norm = normalize_work_fields(
                work.title,
                song_name=work.song_name,
                subtitle=work.subtitle,
                musical_key=work.musical_key,
                composer_name=composer_name,
                origin=work.origin,
            )
            work.title = norm.title
            work.song_name = norm.song_name
            work.subtitle = norm.subtitle
            work.musical_key = norm.musical_key

            await cur.execute(
                "INSERT INTO works (works_key, works_relative_path, works_attr_type, "
                "works_attribution_note, works_title, works_song_name, works_subtitle, "
                "works_opus, works_catalogue, works_musical_key, works_year, works_duration, "
                "works_measures, works_pages, works_parts, works_complexity, works_description, "
                "works_license, works_public_domain, works_origin, works_origin_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                "%s, %s, %s, %s)",
                (
                    work.work_key, work.relative_path, work.attribution_type,
                    work.attribution_note, work.title, work.song_name, work.subtitle,
                    work.opus, work.catalogue, work.musical_key, work.year, work.duration,
                    work.measures, work.pages, work.parts, work.complexity, work.description,
                    work.license, int(work.public_domain), work.origin, work.origin_id,
                ),
            )
            work.id = cur.lastrowid
            if norm.instrumentation and work.id:
                await cur.execute(
                    "UPDATE works SET works_instrumentation = "
                    "COALESCE(NULLIF(works_instrumentation, ''), %s) WHERE id = %s",
                    (norm.instrumentation, work.id),
                )
            if work.person_id:
                await cur.execute(
                    "INSERT IGNORE INTO works_person_roles (works_person_roles_work_id, "
                    "works_person_roles_person_id, works_person_roles_role_id) "
                    "VALUES (%s, %s, %s)",
                    (work.id, work.person_id, ROLE_COMPOSER),
                )
            if work.id and (not work.description or not work.year):
                schedule_work_enrichment(self._db, int(work.id), work.title, composer_name)
            return work

    async def update(self, work: Work) -> None:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "UPDATE works SET works_relative_path=%s, works_attr_type=%s, "
                "works_attribution_note=%s, works_title=%s, works_song_name=%s, "
                "works_subtitle=%s, works_opus=%s, works_catalogue=%s, works_musical_key=%s, "
                "works_year=%s, works_duration=%s, works_measures=%s, works_pages=%s, "
                "works_parts=%s, works_complexity=%s, works_description=%s, works_license=%s, "
                "works_public_domain=%s WHERE id=%s",
                (
                    work.relative_path, work.attribution_type, work.attribution_note,
                    work.title, work.song_name, work.subtitle, work.opus, work.catalogue,
                    work.musical_key, work.year, work.duration, work.measures, work.pages,
                    work.parts, work.complexity, work.description, work.license,
                    int(work.public_domain), work.id,
                ),
            )
            if work.person_id:
                await cur.execute(
                    "INSERT IGNORE INTO works_person_roles (works_person_roles_work_id, "
                    "works_person_roles_person_id, works_person_roles_role_id) "
                    "VALUES (%s, %s, %s)",
                    (work.id, work.person_id, ROLE_COMPOSER),
                )

    async def get_by_id(self, work_id: int) -> Work | None:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(f"{_SELECT_ONE} WHERE w.id = %(id)s", {**_SELECT_PARAMS, "id": work_id})
            row = await cur.fetchone()
            return _row_to_work(row) if row else None

    async def get_by_work_key(self, work_key: str) -> Work | None:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"{_SELECT_ONE} WHERE w.works_key = %(key)s", {**_SELECT_PARAMS, "key": work_key}
            )
            row = await cur.fetchone()
            return _row_to_work(row) if row else None

    async def search(
        self,
        query: str,
        *,
        limit: int = 50,
        offset: int = 0,
        origins: list[str] | None = None,
        epoch_id: int | None = None,
        genre_id: int | None = None,
        instrument_id: int | None = None,
    ) -> list[Work]:
        pattern = _like_pattern(query)
        prefix = pattern if ("*" in query or "?" in query) else f"{query}%"
        params: dict = {
            **_SELECT_PARAMS,
            "query": query,
            "prefix": prefix,
            "pattern": pattern,
            "limit": limit,
            "offset": offset,
        }
        origin_clause = ""
        if origins:
            origin_clause = "AND w.works_origin IN (" + ", ".join(
                f"%(origin{i})s" for i in range(len(origins))
            ) + ")"
            params.update({f"origin{i}": value for i, value in enumerate(origins)})
        taxonomy: list[str] = []
        if epoch_id is not None:
            taxonomy.append("w.works_epoch_id = %(epoch)s")
            params["epoch"] = epoch_id
        if genre_id is not None:
            taxonomy.append(
                "EXISTS (SELECT 1 FROM work_genres wg WHERE wg.works_id = w.id "
                "AND wg.genres_id = %(genre)s)"
            )
            params["genre"] = genre_id
        if instrument_id is not None:
            taxonomy.append(
                "EXISTS (SELECT 1 FROM work_instruments wi WHERE wi.works_id = w.id "
                "AND wi.instruments_id = %(instrument)s)"
            )
            params["instrument"] = instrument_id
        taxonomy_clause = (" AND " + " AND ".join(taxonomy)) if taxonomy else ""
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"{_SELECT_ONE} WHERE ("
                "w.works_title = %(query)s OR w.works_title LIKE %(prefix)s ESCAPE '\\\\' "
                "OR w.works_title LIKE %(pattern)s ESCAPE '\\\\' "
                "OR w.works_catalogue LIKE %(pattern)s ESCAPE '\\\\' "
                "OR w.works_attr_type LIKE %(pattern)s ESCAPE '\\\\' "
                "OR w.works_attribution_note LIKE %(pattern)s ESCAPE '\\\\' "
                "OR EXISTS (SELECT 1 FROM works_person_roles r JOIN persons p "
                "  ON p.persons_id = r.works_person_roles_person_id "
                "  WHERE r.works_person_roles_work_id = w.id "
                "  AND p.persons_name LIKE %(pattern)s ESCAPE '\\\\')) "
                f"{taxonomy_clause} {origin_clause} "
                "ORDER BY (CASE WHEN w.works_title = %(query)s THEN 100 "
                "  WHEN w.works_title LIKE %(prefix)s ESCAPE '\\\\' THEN 90 "
                "  WHEN w.works_title LIKE %(pattern)s ESCAPE '\\\\' THEN 70 "
                "  ELSE 40 END) DESC, w.id "
                "LIMIT %(limit)s OFFSET %(offset)s",
                params,
            )
            return [_row_to_work(row) for row in await cur.fetchall()]

    async def all_(
        self, *, limit: int = 100, offset: int = 0, origins: list[str] | None = None
    ) -> list[Work]:
        return await self.list_all(limit=limit, offset=offset, origins=origins)

    async def list_all(
        self, *, limit: int = 1000, offset: int = 0, origins: list[str] | None = None
    ) -> list[Work]:
        params: dict = {**_SELECT_PARAMS, "limit": limit, "offset": offset}
        origin_clause = ""
        if origins:
            origin_clause = "WHERE w.works_origin IN (" + ", ".join(
                f"%(origin{i})s" for i in range(len(origins))
            ) + ")"
            params.update({f"origin{i}": value for i, value in enumerate(origins)})
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"{_SELECT_ONE} {origin_clause} ORDER BY w.id LIMIT %(limit)s OFFSET %(offset)s",
                params,
            )
            return [_row_to_work(row) for row in await cur.fetchall()]

    async def list_by_composer(
        self, person_id: str, *, limit: int = 100, offset: int = 0
    ) -> list[Work]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"{_SELECT_ONE} WHERE EXISTS (SELECT 1 FROM works_person_roles r "
                "  WHERE r.works_person_roles_work_id = w.id AND "
                "        r.works_person_roles_person_id = %(cid)s AND "
                "        r.works_person_roles_role_id = %(composer_role)s) "
                "ORDER BY w.id LIMIT %(limit)s OFFSET %(offset)s",
                {**_SELECT_PARAMS, "cid": person_id, "limit": limit, "offset": offset},
            )
            return [_row_to_work(row) for row in await cur.fetchall()]

    async def search_light(
        self,
        query: str,
        *,
        limit: int = 30,
        offset: int = 0,
        epoch_id: int | None = None,
        genre_id: int | None = None,
        instrument_id: int | None = None,
    ) -> list[dict]:
        """Búsqueda de obras para el hub: sin las subconsultas pesadas de `_SELECT_ONE`."""
        pattern = _like_pattern(query)
        prefix = pattern if ("*" in query or "?" in query) else f"{query}%"
        params: dict = {
            "query": query,
            "prefix": prefix,
            "pattern": pattern,
            "limit": limit,
            "offset": offset,
        }
        taxonomy: list[str] = []
        if epoch_id is not None:
            taxonomy.append("w.works_epoch_id = %(epoch)s")
            params["epoch"] = epoch_id
        if genre_id is not None:
            taxonomy.append(
                "EXISTS (SELECT 1 FROM work_genres wg WHERE wg.works_id = w.id "
                "AND wg.genres_id = %(genre)s)"
            )
            params["genre"] = genre_id
        if instrument_id is not None:
            taxonomy.append(
                "EXISTS (SELECT 1 FROM work_instruments wi WHERE wi.works_id = w.id "
                "AND wi.instruments_id = %(instrument)s)"
            )
            params["instrument"] = instrument_id
        taxonomy_clause = (" AND " + " AND ".join(taxonomy)) if taxonomy else ""
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT w.id, w.works_title AS title, w.works_catalogue AS catalogue, "
                "w.works_year AS year, w.works_instrumentation AS instrumentation, "
                "w.works_attr_type AS attribution "
                "FROM works w WHERE ("
                "w.works_title = %(query)s OR w.works_title LIKE %(prefix)s ESCAPE '\\\\' "
                "OR w.works_title LIKE %(pattern)s ESCAPE '\\\\' "
                "OR w.works_catalogue LIKE %(pattern)s ESCAPE '\\\\' "
                "OR EXISTS (SELECT 1 FROM works_person_roles r JOIN persons p "
                "  ON p.persons_id = r.works_person_roles_person_id "
                "  WHERE r.works_person_roles_work_id = w.id "
                "  AND p.persons_name LIKE %(pattern)s ESCAPE '\\\\')) "
                "AND EXISTS (SELECT 1 FROM works_resources wr "
                "  WHERE wr.works_resources_work_id = w.id) "
                f"{taxonomy_clause} "
                "ORDER BY (CASE WHEN w.works_title = %(query)s THEN 100 "
                "  WHEN w.works_title LIKE %(prefix)s ESCAPE '\\\\' THEN 90 "
                "  ELSE 70 END) DESC, w.works_title, w.id "
                "LIMIT %(limit)s OFFSET %(offset)s",
                params,
            )
            rows = [dict(row) for row in await cur.fetchall()]
            if not rows:
                return []
            ids = [int(row["id"]) for row in rows]
            placeholders = ", ".join(["%s"] * len(ids))
            await cur.execute(
                "SELECT r.works_person_roles_work_id AS work_id, p.persons_name AS name "
                "FROM works_person_roles r JOIN persons p "
                "  ON p.persons_id = r.works_person_roles_person_id "
                f"WHERE r.works_person_roles_work_id IN ({placeholders}) "
                "AND r.works_person_roles_role_id = %s "
                "ORDER BY r.works_person_roles_order, r.works_person_roles_id",
                [*ids, ROLE_COMPOSER],
            )
            composers: dict[int, str] = {}
            for row in await cur.fetchall():
                composers.setdefault(int(row["work_id"]), str(row["name"]))
            await cur.execute(
                "SELECT works_resources_work_id AS work_id, "
                "GROUP_CONCAT(id ORDER BY id) AS ids "
                "FROM works_resources "
                f"WHERE works_resources_work_id IN ({placeholders}) "
                "GROUP BY works_resources_work_id",
                ids,
            )
            resources: dict[int, list[int]] = {}
            for row in await cur.fetchall():
                resources[int(row["work_id"])] = [
                    int(value) for value in str(row["ids"] or "").split(",") if value
                ]
        for row in rows:
            row["composer"] = composers.get(int(row["id"]))
            row["resource_ids"] = resources.get(int(row["id"]), [])
        return rows

    async def count(self) -> int:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute("SELECT COUNT(*) AS total FROM works")
            return int((await cur.fetchone())["total"])

    # ------------------------------------------------------------------ listas
    async def replace_tags(self, work_id: int, tags: list[str]) -> None:
        unique = list(dict.fromkeys(t.strip() for t in tags if t and t.strip()))
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute("DELETE FROM work_tag WHERE works_id = %s", (work_id,))
            for tag in unique:
                await cur.execute("INSERT IGNORE INTO tag_work (tag_texto) VALUES (%s)", (tag,))
                await cur.execute("SELECT id FROM tag_work WHERE tag_texto = %s", (tag,))
                row = await cur.fetchone()
                await cur.execute(
                    "INSERT IGNORE INTO work_tag (works_id, tag_id) VALUES (%s, %s)",
                    (work_id, row["id"]),
                )

    async def replace_genres(self, work_id: int, genres: list[str]) -> None:
        unique = list(dict.fromkeys(g.strip() for g in genres if g and g.strip()))
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute("DELETE FROM work_genres WHERE works_id = %s", (work_id,))
            for name in unique:
                gid = await _resolve_genre(cur, name)
                if gid is not None:
                    await cur.execute(
                        "INSERT IGNORE INTO work_genres (works_id, genres_id) VALUES (%s, %s)",
                        (work_id, gid),
                    )

    async def replace_instruments(self, work_id: int, instruments: list[str]) -> None:
        unique = list(dict.fromkeys(i.strip() for i in instruments if i and i.strip()))
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute("DELETE FROM work_instruments WHERE works_id = %s", (work_id,))
            for name in unique:
                iid = await _resolve_instrument(cur, name)
                if iid is not None:
                    await cur.execute(
                        "INSERT IGNORE INTO work_instruments (works_id, instruments_id) "
                        "VALUES (%s, %s)",
                        (work_id, iid),
                    )

    async def replace_parts(self, work_id: int, parts: list[str]) -> None:
        unique = list(dict.fromkeys(p.strip() for p in parts if p and p.strip()))
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute("DELETE FROM work_parts WHERE works_id = %s", (work_id,))
            if unique:
                await cur.executemany(
                    "INSERT INTO work_parts (works_id, work_parts_name) VALUES (%s, %s)",
                    [(work_id, p) for p in unique],
                )

    async def get_tags(self, work_id: int) -> list[str]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT t.tag_texto AS v FROM work_tag wt JOIN tag_work t ON t.id = wt.tag_id "
                "WHERE wt.works_id = %s ORDER BY t.tag_texto",
                (work_id,),
            )
            return [row["v"] for row in await cur.fetchall()]

    async def get_genres(self, work_id: int) -> list[str]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT g.name AS v FROM work_genres wg JOIN genres g ON g.id = wg.genres_id "
                "WHERE wg.works_id = %s ORDER BY g.name",
                (work_id,),
            )
            return [row["v"] for row in await cur.fetchall()]

    async def get_instruments(self, work_id: int) -> list[str]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT i.name_en AS v FROM work_instruments wi "
                "JOIN instruments i ON i.id = wi.instruments_id "
                "WHERE wi.works_id = %s ORDER BY i.name_en",
                (work_id,),
            )
            return [row["v"] for row in await cur.fetchall()]

    async def get_parts(self, work_id: int) -> list[str]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT work_parts_name AS v FROM work_parts WHERE works_id = %s "
                "ORDER BY id",
                (work_id,),
            )
            return [row["v"] for row in await cur.fetchall()]

    async def get_voices(self, work_id: int) -> list[str]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT v.voices_name AS v FROM work_voices wv "
                "JOIN voices v ON v.id = wv.voices_id WHERE wv.works_id = %s "
                "ORDER BY v.voices_sort, v.voices_name",
                (work_id,),
            )
            return [row["v"] for row in await cur.fetchall()]

    async def get_ensembles(self, work_id: int) -> list[str]:
        async with self._db.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT e.ensembles_code AS v FROM work_ensembles we "
                "JOIN ensembles e ON e.id = we.ensembles_id WHERE we.works_id = %s "
                "ORDER BY e.ensembles_code",
                (work_id,),
            )
            return [row["v"] for row in await cur.fetchall()]

    async def get_lists_bulk(self, work_ids: list[int]) -> dict[int, WorkLists]:
        if not work_ids:
            return {}
        result: dict[int, WorkLists] = {wid: WorkLists() for wid in work_ids}
        placeholders = ", ".join(["%s"] * len(work_ids))
        queries = (
            (
                f"SELECT wt.works_id AS wid, t.tag_texto AS v FROM work_tag wt "
                f"JOIN tag_work t ON t.id = wt.tag_id WHERE wt.works_id IN ({placeholders}) "
                "ORDER BY t.tag_texto",
                "tags",
            ),
            (
                f"SELECT wg.works_id AS wid, g.name AS v FROM work_genres wg "
                f"JOIN genres g ON g.id = wg.genres_id WHERE wg.works_id IN ({placeholders}) "
                "ORDER BY g.name",
                "genres",
            ),
            (
                f"SELECT wi.works_id AS wid, i.name_en AS v FROM work_instruments wi "
                f"JOIN instruments i ON i.id = wi.instruments_id "
                f"WHERE wi.works_id IN ({placeholders}) ORDER BY i.name_en",
                "instruments",
            ),
            (
                f"SELECT works_id AS wid, work_parts_name AS v FROM work_parts "
                f"WHERE works_id IN ({placeholders}) ORDER BY id",
                "parts_names",
            ),
            (
                f"SELECT wv.works_id AS wid, v.voices_name AS v FROM work_voices wv "
                f"JOIN voices v ON v.id = wv.voices_id WHERE wv.works_id IN ({placeholders}) "
                "ORDER BY v.voices_sort, v.voices_name",
                "voices",
            ),
            (
                f"SELECT we.works_id AS wid, e.ensembles_code AS v FROM work_ensembles we "
                f"JOIN ensembles e ON e.id = we.ensembles_id "
                f"WHERE we.works_id IN ({placeholders}) ORDER BY e.ensembles_code",
                "ensembles",
            ),
        )
        for sql, attr in queries:
            async with self._db.connection() as conn, conn.cursor() as cur:
                await cur.execute(sql, work_ids)
                for row in await cur.fetchall():
                    getattr(result[row["wid"]], attr).append(row["v"])
        return result
