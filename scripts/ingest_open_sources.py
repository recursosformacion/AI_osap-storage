#!/usr/bin/env python
"""Ingesta secuencial e idempotente de fuentes abiertas de partituras en `osap-storage`.

Crea/enlaza de extremo a extremo:
  1. `works` (`works_origin`, `works_origin_id`, `works_title`, `works_attr_type`, ...)
  2. `works_person_roles` (si el compositor resuelve de forma única contra `persons`/aliases)
     o `works_person_import` (para resolución posterior con el pipeline habitual)
  3. `representations` (`representations_works_id`, `representations_origin`, `representations_origin_id`, ...)
  4. Opcionalmente (`--upload-r2`): sube los bytes (PDF, MXL, ABC, LY, KRN, MEI, MIDI...)
     a Cloudflare R2 (`osap-storage` -> `cdn.openmusicrepository.com`), deduplicando por SHA-256
     en `files`.
  5. `works_resources` enlazando `work_id`, `representation_id`, `file_id` y `url`.

Fuentes soportadas (`--source`):
  - `thesession`  : dump completo `adactio/TheSession-data` (>45k melodías tradicionales en ABC)
  - `humdrum`     : colecciones clásicas CC0/PD de `craigsapp` en GitHub (Bach, Mozart, Beethoven,
                    Chopin, Haydn, Scarlatti, Joplin...) en formato `.krn` (y `.mxl` si hay verovio)
  - `archive_org` : colección pública `sheetmusic` de Internet Archive (incluye Library of Congress)
  - `all`         : ejecuta las 3 fuentes en secuencia

Uso:
  python -m scripts.ingest_open_sources --source thesession --limit 50              # dry-run
  python -m scripts.ingest_open_sources --source thesession --limit 500 --apply --upload-r2
  python -m scripts.ingest_open_sources --source all --apply --upload-r2
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
import csv
import io

from domain.services.composer_names import normalize_composer_name
from infrastructure.config import Settings
from infrastructure.db.connection import Database
from infrastructure.providers.cloudflare_r2 import CloudflareR2Backend

_USER_AGENT = "OSAP-Ingest/1.0 (+https://app.openmusicrepository.com)"
_ROLE_COMPOSER = 1

_MIME_BY_TYPE: dict[str, tuple[str, str]] = {
    "PDF": ("application/pdf", "pdf"),
    "MXL": ("application/vnd.recordare.musicxml", "mxl"),
    "MusicXML": ("application/vnd.recordare.musicxml+xml", "musicxml"),
    "ABC": ("text/vnd.abc", "abc"),
    "LY": ("text/x-lilypond", "ly"),
    "KRN": ("text/x-humdrum", "krn"),
    "MEI": ("application/mei+xml", "mei"),
    "MIDI": ("audio/midi", "mid"),
}

_THESESSION_JSON_URL = "https://raw.githubusercontent.com/adactio/TheSession-data/main/json/tunes.json"

_HUMDRUM_CORPORA: tuple[dict[str, str], ...] = (
    {"repo": "craigsapp/bach-370-chorales", "composer": "Johann Sebastian Bach", "license": "CC0-1.0"},
    {"repo": "craigsapp/mozart-piano-sonatas", "composer": "Wolfgang Amadeus Mozart", "license": "CC0-1.0"},
    {"repo": "craigsapp/beethoven-piano-sonatas", "composer": "Ludwig van Beethoven", "license": "CC0-1.0"},
    {"repo": "craigsapp/chopin-mazurkas", "composer": "Frédéric Chopin", "license": "CC0-1.0"},
    {"repo": "craigsapp/chopin-preludes", "composer": "Frédéric Chopin", "license": "CC0-1.0"},
    {"repo": "craigsapp/haydn-string-quartets", "composer": "Joseph Haydn", "license": "CC0-1.0"},
    {"repo": "craigsapp/scarlatti-keyboard-sonatas", "composer": "Domenico Scarlatti", "license": "CC0-1.0"},
    {"repo": "craigsapp/joplin", "composer": "Scott Joplin", "license": "CC0-1.0"},
)


@dataclass
class IngestResource:
    res_type: str  # PDF, MXL, ABC, LY, KRN, MEI, MIDI
    name: str
    url: str | None = None
    content_bytes: bytes | None = None
    relative_path: str | None = None


@dataclass
class IngestItem:
    origin: str  # THESESSION, HUMDRUM, ARCHIVE_ORG
    origin_id: str
    title: str
    composer: str | None = None
    attr_type: str = "ATRIBUIDA"  # ATRIBUIDA, TRADICIONAL, ANONIMA
    catalogue: str | None = None
    musical_key: str | None = None
    license: str | None = None
    public_domain: int = 1
    source_url: str | None = None
    source_name: str | None = None
    rep_type: str = "score"
    resources: list[IngestResource] = field(default_factory=list)


def _http_get_bytes(url: str, timeout: int = 45, headers: dict[str, str] | None = None) -> bytes:
    hdrs = {"User-Agent": _USER_AGENT}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return resp.read()


def _format_thesession_abc(entry: dict[str, Any]) -> bytes:
    lines = [
        f"X:{entry.get('setting_id') or 1}",
        f"T:{entry.get('name') or 'Untitled'}",
    ]
    if entry.get("composer"):
        lines.append(f"C:{entry['composer']}")
    if entry.get("type"):
        lines.append(f"R:{entry['type']}")
    if entry.get("meter"):
        lines.append(f"M:{entry['meter']}")
    if entry.get("mode"):
        lines.append(f"K:{entry['mode']}")
    lines.append(str(entry.get("abc") or "").replace("\r\n", "\n").strip())
    return ("\n".join(lines) + "\n").encode("utf-8")


def iter_thesession(limit: int = 0) -> Iterator[IngestItem]:
    """Itera melodías únicas del dump público `adactio/TheSession-data`."""
    raw = _http_get_bytes(_THESESSION_JSON_URL, timeout=90)
    rows = json.loads(raw.decode("utf-8", errors="replace"))
    seen_tunes: set[str] = set()
    emitted = 0
    for entry in rows:
        if not isinstance(entry, dict):
            continue
        tune_id = str(entry.get("tune_id") or "").strip()
        name = str(entry.get("name") or "").strip()
        if not tune_id or not name or tune_id in seen_tunes:
            continue
        seen_tunes.add(tune_id)
        composer = str(entry.get("composer") or "").strip() or None
        tune_type = str(entry.get("type") or "").strip()
        title = f"{name} ({tune_type})" if tune_type and tune_type.lower() not in name.lower() else name
        mode = str(entry.get("mode") or "").strip() or None
        abc_bytes = _format_thesession_abc(entry)
        yield IngestItem(
            origin="THESESSION",
            origin_id=tune_id,
            title=title[:255],
            composer=composer,
            attr_type="ATRIBUIDA" if composer else "TRADICIONAL",
            catalogue=tune_type or None,
            musical_key=mode[:32] if mode else None,
            license="Public Domain",
            public_domain=1,
            source_url=f"https://thesession.org/tunes/{tune_id}",
            source_name="The Session",
            rep_type="abc",
            resources=[
                IngestResource(
                    res_type="ABC",
                    name=f"thesession-{tune_id}.abc",
                    url=f"https://thesession.org/tunes/{tune_id}/abc",
                    content_bytes=abc_bytes,
                )
            ],
        )
        emitted += 1
        if limit > 0 and emitted >= limit:
            return


def _github_headers() -> dict[str, str]:
    hdrs = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("OSAP_GITHUB_TOKEN")
    if token:
        hdrs["Authorization"] = f"Bearer {token.strip()}"
    return hdrs


def _clean_stem_title(path: str) -> str:
    stem = Path(path).stem
    return " ".join(stem.replace("_", " ").replace("-", " ").split()).strip() or stem


def iter_humdrum(limit: int = 0, fetch_bytes: bool = False) -> Iterator[IngestItem]:
    """Itera partituras `.krn` de los repositorios clásicos CC0 de `craigsapp` en GitHub."""
    hdrs = _github_headers()
    emitted = 0
    for corpus in _HUMDRUM_CORPORA:
        repo = corpus["repo"]
        composer = corpus["composer"]
        lic = corpus["license"]
        try:
            meta = json.loads(_http_get_bytes(f"https://api.github.com/repos/{repo}", headers=hdrs).decode("utf-8"))
            branch = str(meta.get("default_branch") or "master")
            tree_doc = json.loads(
                _http_get_bytes(
                    f"https://api.github.com/repos/{repo}/git/trees/{branch}?recursive=1",
                    headers=hdrs,
                ).decode("utf-8")
            )
        except Exception as exc:  # noqa: BLE001
            print(f"  humdrum skip {repo}: {exc}", flush=True)
            continue

        for node in tree_doc.get("tree") or []:
            if not isinstance(node, dict) or node.get("type") != "blob":
                continue
            rel_path = str(node.get("path") or "")
            if not rel_path.lower().endswith(".krn"):
                continue
            origin_id = f"{repo}:{rel_path}"
            raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{urllib.parse.quote(rel_path)}"
            html_url = f"https://github.com/{repo}/blob/{branch}/{urllib.parse.quote(rel_path)}"
            content: bytes | None = None
            if fetch_bytes:
                try:
                    content = _http_get_bytes(raw_url, timeout=30)
                except Exception:  # noqa: BLE001
                    content = None
            yield IngestItem(
                origin="HUMDRUM",
                origin_id=origin_id[:255],
                title=_clean_stem_title(rel_path)[:255],
                composer=composer,
                attr_type="ATRIBUIDA",
                license=lic,
                public_domain=1,
                source_url=html_url,
                source_name=f"Humdrum ({repo})",
                rep_type="kern",
                resources=[
                    IngestResource(
                        res_type="KRN",
                        name=Path(rel_path).name[:255],
                        url=raw_url,
                        content_bytes=content,
                        relative_path=rel_path[:255],
                    )
                ],
            )
            emitted += 1
            if limit > 0 and emitted >= limit:
                return


def iter_archive_org(limit: int = 0) -> Iterator[IngestItem]:
    """Itera partituras públicas de Internet Archive (`collection:sheetmusic`)."""
    page = 1
    rows_per_page = 100
    emitted = 0
    while limit <= 0 or emitted < limit:
        batch = min(rows_per_page, limit - emitted) if limit > 0 else rows_per_page
        params = urllib.parse.urlencode(
            [
                ("q", '(collection:sheetmusic OR subject:"sheet music") AND mediatype:texts'),
                ("fl[]", "identifier"),
                ("fl[]", "title"),
                ("fl[]", "creator"),
                ("fl[]", "licenseurl"),
                ("rows", str(batch)),
                ("page", str(page)),
                ("output", "json"),
            ]
        )
        try:
            doc = json.loads(_http_get_bytes(f"https://archive.org/advancedsearch.php?{params}", timeout=45).decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"  archive_org error page={page}: {exc}", flush=True)
            break
        docs = ((doc.get("response") or {}).get("docs")) or []
        if not docs:
            break
        for d in docs:
            if not isinstance(d, dict):
                continue
            ident = str(d.get("identifier") or "").strip()
            raw_title = d.get("title")
            title = (raw_title[0] if isinstance(raw_title, list) and raw_title else str(raw_title or "")).strip()
            if not ident or not title:
                continue
            raw_creator = d.get("creator")
            composer = (
                raw_creator[0] if isinstance(raw_creator, list) and raw_creator else str(raw_creator or "")
            ).strip() or None
            lic = str(d.get("licenseurl") or "Public Domain").strip()
            quoted = urllib.parse.quote(ident)
            yield IngestItem(
                origin="ARCHIVE_ORG",
                origin_id=ident[:255],
                title=title[:255],
                composer=composer[:255] if composer else None,
                attr_type="ATRIBUIDA" if composer else "ANONIMA",
                license=lic[:255],
                public_domain=1,
                source_url=f"https://archive.org/details/{quoted}",
                source_name="Internet Archive",
                rep_type="pdf",
                resources=[
                    IngestResource(
                        res_type="PDF",
                        name=f"{ident}.pdf"[:255],
                        url=f"https://archive.org/download/{quoted}",
                    )
                ],
            )
            emitted += 1
            if limit > 0 and emitted >= limit:
                return
        page += 1
        time.sleep(0.3)


def _clean_bne_person(raw: str) -> str | None:
    """'Vives, Amadeo, ( 1871-1932)( compositor) /**/ ...' -> 'Amadeo Vives'."""
    text = (raw or "").strip()
    if not text:
        return None
    first = re.split(r"\s*(?:/\*\*/|//|\*\*)\s*", text, maxsplit=1)[0].strip()
    first = re.sub(r"\([^)]*\)", "", first)
    first = re.sub(r"\b\d{4}\s*-\s*(?:\d{4})?\b", "", first)
    first = first.strip(" ,.;:/")
    if not first:
        return None
    if "," in first:
        last, _, given = first.partition(",")
        given = given.strip(" ,.;:/")
        last = last.strip(" ,.;:/")
        if given and last:
            return f"{given} {last}"
    return first


def _clean_bne_title(raw: str) -> str:
    return " ".join((raw or "").split()).strip(" :;/")


def _first_bne_url(raw: str) -> str | None:
    for part in re.split(r"\s*(?:\*\*|/\*\*/|//|\s+)\s*", raw or ""):
        u = part.strip()
        if u.startswith(("http://", "https://")):
            return u.replace("http://bdh-rd.bne.es/", "https://bdh-rd.bne.es/")
    return None


def iter_bne_bdh(zip_path: str, limit: int = 0) -> Iterator[IngestItem]:
    """Itera partituras digitalizadas de BNE Digital (`musica_csv-utf8.zip`, CC-BY 4.0)."""
    emitted = 0
    seen: set[str] = set()
    with zipfile.ZipFile(zip_path) as zf:
        csv_names = sorted(n for n in zf.namelist() if n.lower().endswith(".csv"))
        for name in csv_names:
            raw = zf.read(name).decode("utf-8-sig", errors="replace")
            reader = csv.DictReader(io.StringIO(raw), delimiter=";")
            for row in reader:
                bne_id = str(row.get("idBNE") or "").strip()
                title = _clean_bne_title(str(row.get("Título uniforme") or row.get("Título") or ""))
                if not bne_id or not title or bne_id in seen:
                    continue
                seen.add(bne_id)
                composer = _clean_bne_person(str(row.get("Autor Personas") or ""))
                viewer_url = _first_bne_url(str(row.get("version_digital") or "")) or f"https://datos.bne.es/edicion/{urllib.parse.quote(bne_id)}.html"
                yield IngestItem(
                    origin="BNE_BDH",
                    origin_id=bne_id[:255],
                    title=title[:255],
                    composer=composer[:255] if composer else None,
                    attr_type="ATRIBUIDA" if composer else "ANONIMA",
                    license="CC-BY-4.0 (BNE)",
                    public_domain=1,
                    source_url=viewer_url[:500],
                    source_name="Biblioteca Nacional de España (BDH)",
                    rep_type="bdh",
                    resources=[
                        IngestResource(
                            res_type="PDF",
                            name=f"BNE-BDH-{bne_id}.pdf"[:255],
                            url=viewer_url[:500],
                        )
                    ],
                )
                emitted += 1
                if limit > 0 and emitted >= limit:
                    return


def iter_bne_cat(zip_path: str, limit: int = 0) -> Iterator[IngestItem]:
    """Itera el catálogo bibliográfico de partituras de la BNE (`musicaescrita-UTF8.zip`, CC-BY 4.0)."""
    emitted = 0
    seen: set[str] = set()
    with zipfile.ZipFile(zip_path) as zf:
        csv_names = sorted(n for n in zf.namelist() if n.lower().endswith(".csv"))
        for name in csv_names:
            with zf.open(name) as fh:
                reader = csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8-sig", errors="replace"), delimiter=";")
                for row in reader:
                    rec_id = str(row.get("id_symphony") or row.get("id") or "").strip()
                    title = _clean_bne_title(str(row.get("titulo_normalizado") or row.get("titulo") or ""))
                    if not rec_id or not title or rec_id in seen:
                        continue
                    seen.add(rec_id)
                    composer = _clean_bne_person(str(row.get("autores") or ""))
                    direct_url = _first_bne_url(str(row.get("url") or ""))
                    id_sym = str(row.get("id_symphony") or "").strip()
                    alma_id = str(row.get("id") or "").strip()
                    if direct_url:
                        source_url = direct_url
                    elif id_sym:
                        source_url = f"https://datos.bne.es/edicion/{urllib.parse.quote(id_sym)}.html"
                    else:
                        source_url = f"https://catalogo.bne.es/permalink/34BNE_INST/f0imjg/alma{urllib.parse.quote(alma_id)}"
                    yield IngestItem(
                        origin="BNE",
                        origin_id=rec_id[:255],
                        title=title[:255],
                        composer=composer[:255] if composer else None,
                        attr_type="ATRIBUIDA" if composer else "ANONIMA",
                        license="CC-BY-4.0 (BNE)",
                        public_domain=1,
                        source_url=source_url[:500],
                        source_name="Biblioteca Nacional de España",
                        rep_type="catalog",
                        resources=[
                            IngestResource(
                                res_type="HTML",
                                name=f"BNE-{rec_id}"[:255],
                                url=source_url[:500],
                            )
                        ],
                    )
                    emitted += 1
                    if limit > 0 and emitted >= limit:
                        return


def _build_r2_backend(settings: Settings) -> CloudflareR2Backend | None:
    if not settings.r2_bucket or not settings.r2_endpoint:
        return None
    return CloudflareR2Backend(
        {
            "bucket": settings.r2_bucket,
            "endpoint": settings.r2_endpoint,
            "access_key": settings.r2_access_key,
            "secret_key": settings.r2_secret_key,
            "public_url": settings.r2_public_url,
            "path_prefix": settings.r2_path_prefix or "",
        }
    )


async def _upload_to_r2(
    cur: Any,
    r2: CloudflareR2Backend,
    origin: str,
    res: IngestResource,
) -> tuple[int, str]:
    """Deduplica por sha256 en `files`, sube a R2 si no existe, devuelve `(file_id, public_url)`."""
    assert res.content_bytes is not None
    data = res.content_bytes
    sha = hashlib.sha256(data).hexdigest()
    mime, ext = _MIME_BY_TYPE.get(res.res_type, ("application/octet-stream", "bin"))
    object_key = f"ingested/{origin.lower()}/{sha[:2]}/{sha}.{ext}"

    await cur.execute("SELECT id, storage_key FROM files WHERE sha256 = %s LIMIT 1", (sha,))
    existing = await cur.fetchone()
    if existing:
        file_id = int(existing["id"])
        key = str(existing["storage_key"] or object_key)
        pub = (await r2.url_for(key)) or res.url or ""
        return file_id, pub

    with tempfile.NamedTemporaryFile(delete=False, suffix=f".{ext}") as tmp:
        tmp.write(data)
        tmp_path = tmp.name
    try:
        await r2.store(tmp_path, object_key)
    finally:
        Path(tmp_path).unlink(missing_ok=True)

    await cur.execute(
        "INSERT INTO files (sha256, name, mime_type, size_bytes, status, storage_key) "
        "VALUES (%s, %s, %s, %s, 'available', %s)",
        (sha, res.name[:255], mime, len(data), object_key),
    )
    file_id = int(cur.lastrowid)
    pub = (await r2.url_for(object_key)) or res.url or ""
    return file_id, pub


async def _load_person_index(cur: Any) -> dict[str, set[str]]:
    by_norm: dict[str, set[str]] = defaultdict(set)
    await cur.execute("SELECT persons_id, persons_name FROM persons")
    for row in await cur.fetchall():
        norm = normalize_composer_name(str(row["persons_name"] or ""))
        if norm:
            by_norm[norm].add(str(row["persons_id"]))
    await cur.execute("SELECT person_id, person_aliases_normalized_alias FROM persons_aliases")
    for row in await cur.fetchall():
        norm = str(row["person_aliases_normalized_alias"] or "").strip()
        if norm:
            by_norm[norm].add(str(row["person_id"]))
    return by_norm


async def _ingest_items(
    db: Database,
    items: Iterator[IngestItem],
    *,
    origin: str,
    apply: bool,
    upload_r2: bool,
    r2: CloudflareR2Backend | None,
) -> dict[str, int]:
    stats = {"added": 0, "skipped": 0, "linked_persons": 0, "queued_persons": 0, "r2_uploaded": 0}
    async with db.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT works_origin_id FROM works WHERE works_origin = %s", (origin,))
        existing = {str(r["works_origin_id"]) for r in await cur.fetchall()}
        person_index = await _load_person_index(cur) if apply else {}

        for item in items:
            if item.origin_id in existing:
                stats["skipped"] += 1
                continue
            existing.add(item.origin_id)
            if not apply:
                stats["added"] += 1
                continue

            first_type = item.resources[0].res_type if item.resources else None
            await cur.execute(
                "INSERT INTO works "
                "(works_origin, works_origin_id, works_title, works_attr_type, works_catalogue, "
                " works_musical_key, works_license, works_public_domain, works_source_url, works_type_file) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    item.origin,
                    item.origin_id,
                    item.title,
                    item.attr_type,
                    item.catalogue,
                    item.musical_key,
                    item.license,
                    item.public_domain,
                    item.source_url,
                    first_type,
                ),
            )
            work_id = int(cur.lastrowid)

            if item.composer:
                norm = normalize_composer_name(item.composer)
                matches = person_index.get(norm, set())
                if len(matches) == 1:
                    person_id = next(iter(matches))
                    await cur.execute(
                        "INSERT IGNORE INTO works_person_roles "
                        "(works_person_roles_work_id, works_person_roles_person_id, "
                        " works_person_roles_role_id, works_person_roles_order) "
                        "VALUES (%s, %s, %s, 1)",
                        (work_id, person_id, _ROLE_COMPOSER),
                    )
                    stats["linked_persons"] += 1
                else:
                    await cur.execute(
                        "INSERT INTO works_person_import "
                        "(works_id, works_person_import_name, works_person_import_role, "
                        " works_person_import_source) VALUES (%s, %s, 'composer', %s)",
                        (work_id, item.composer[:255], item.origin.lower()),
                    )
                    stats["queued_persons"] += 1

            await cur.execute(
                "INSERT INTO representations "
                "(representations_works_id, representations_origin, representations_origin_id, "
                " representations_type, representations_source_name, representations_license) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    work_id,
                    item.origin,
                    item.origin_id,
                    item.rep_type,
                    item.source_name,
                    item.license,
                ),
            )
            rep_id = int(cur.lastrowid)

            first_resource_id: int | None = None
            for res in item.resources:
                file_id: int | None = None
                res_url = res.url
                status = "available"
                if upload_r2 and r2 is not None and res.content_bytes:
                    file_id, res_url = await _upload_to_r2(cur, r2, item.origin, res)
                    status = "stored"
                    stats["r2_uploaded"] += 1
                await cur.execute(
                    "INSERT INTO works_resources "
                    "(works_resources_work_id, works_resources_representation_id, "
                    " works_resources_type, works_resources_name, works_resources_relative_path, "
                    " works_resources_status, works_resources_file_id, works_resources_url) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        work_id,
                        rep_id,
                        res.res_type,
                        res.name,
                        res.relative_path,
                        status,
                        file_id,
                        res_url,
                    ),
                )
                if first_resource_id is None:
                    first_resource_id = int(cur.lastrowid)

            if first_resource_id is not None:
                await cur.execute(
                    "UPDATE works SET reference_resource_id = %s WHERE id = %s",
                    (first_resource_id, work_id),
                )

            stats["added"] += 1
            if stats["added"] % 250 == 0:
                await conn.commit()
                print(f"  [{origin}] ... +{stats['added']} works (R2: {stats['r2_uploaded']})", flush=True)

        if apply:
            await conn.commit()
    return stats


async def run(source: str, db_name: str | None, apply: bool, upload_r2: bool, limit: int, file_path: str | None = None) -> None:
    settings = Settings()  # type: ignore[call-arg]
    if db_name:
        settings = settings.model_copy(update={"db_name": db_name})
    db = Database(settings)
    await db.connect()
    r2 = _build_r2_backend(settings) if (apply and upload_r2) else None
    if apply and upload_r2 and r2 is None:
        print("AVISO: --upload-r2 solicitado pero R2 no está configurado; se enlazará por URL.", flush=True)

    sources = ["thesession", "humdrum", "archive_org"] if source == "all" else [source]
    modo = "APPLY" if apply else "DRY-RUN"
    try:
        for src in sources:
            if src == "thesession":
                items = iter_thesession(limit=limit)
                origin = "THESESSION"
            elif src == "humdrum":
                items = iter_humdrum(limit=limit, fetch_bytes=(apply and upload_r2))
                origin = "HUMDRUM"
            elif src == "archive_org":
                items = iter_archive_org(limit=limit)
                origin = "ARCHIVE_ORG"
            elif src == "bne_bdh":
                if not file_path:
                    raise ValueError("--file es obligatorio para --source bne_bdh")
                items = iter_bne_bdh(file_path, limit=limit)
                origin = "BNE_BDH"
            elif src == "bne_cat":
                if not file_path:
                    raise ValueError("--file es obligatorio para --source bne_cat")
                items = iter_bne_cat(file_path, limit=limit)
                origin = "BNE"
            else:
                raise ValueError(f"Fuente desconocida: {src}")
            stats = await _ingest_items(db, items, origin=origin, apply=apply, upload_r2=upload_r2, r2=r2)
            print(
                f"{origin} [{modo}]: +{stats['added']} | omitidas: {stats['skipped']} | "
                f"persons enlazadas: {stats['linked_persons']} | en cola person_import: {stats['queued_persons']} | "
                f"R2: {stats['r2_uploaded']}",
                flush=True,
            )
    finally:
        await db.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", choices=["thesession", "humdrum", "archive_org", "bne_bdh", "bne_cat", "all"], required=True)
    ap.add_argument("--file", default=None, help="ruta al ZIP local (para bne_bdh / bne_cat)")
    ap.add_argument("--db", default=None, help="override nombre BD (por defecto Settings().db_name)")
    ap.add_argument("--apply", action="store_true", help="escribe en BD (por defecto dry-run)")
    ap.add_argument("--upload-r2", action="store_true", help="sube los ficheros propios a Cloudflare R2")
    ap.add_argument("--limit", type=int, default=0, help="máximo de obras por fuente (0 = todas)")
    args = ap.parse_args()
    asyncio.run(run(args.source, args.db, args.apply, args.upload_r2, args.limit, args.file))


if __name__ == "__main__":
    main()
