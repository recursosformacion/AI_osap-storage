"""Investiga obras con atribución desconocida usando web + fuentes + LLM.

No modifica la base de datos. Genera propuestas con evidencia para revisión:

1. Busca el título (y compositor si existe) en DuckDuckGo HTML.
2. Descarga páginas de fuentes musicales (IMSLP, CPDL, Wikipedia, Wikidata…).
3. Pide al modelo una decisión estricta basada SOLO en el texto descargado:
   compositor / anónimo / tradicional / desconocido, con confianza y evidencias.
4. Escribe JSON y CSV en `var/`. La decisión "desconocido" es solo temporal.

Uso:
    .venv/bin/python scripts/research_work_attribution.py --limit 10
    .venv/bin/python scripts/research_work_attribution.py --id 287 --id 344
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import csv
import html as html_lib
import json
import os
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import llm_client  # noqa: E402
from infrastructure.config import PROJECT_ROOT, Settings  # noqa: E402
from infrastructure.db.connection import Database  # noqa: E402
from research_person_web import AUTHORITATIVE, Source, _domain, fetch_sources  # noqa: E402

PROMPT = """Eres un investigador musicológico. Decide la atribución de una obra usando
SOLO las fuentes proporcionadas. No inventes ni completes con conocimiento general.

Devuelve un array JSON con un único objeto:
{
  "work_id": <id>,
  "decision": "composer" | "anonymous" | "traditional" | "unknown",
  "composer_name": "<nombre exacto o null>",
  "confidence": <0..1>,
  "evidence": [{"url": "...", "quote": "..."}],
  "notes": "..."
}

Reglas:
- "traditional" si la fuente la presenta como melodía/canción tradicional, folk o popular.
- "anonymous" si la fuente la atribuye explícitamente a Anónimo sin compositor identificable.
- "composer" solo si aparece un compositor concreto y la fuente lo vincula a esta obra.
- "unknown" si las fuentes no permiten decidir. No adivines.
- Cada evidencia debe incluir una URL usada y una cita breve literal.
"""


def _load_groq_key() -> str:
    env = os.environ.get("GROQ_API_KEY", "").strip()
    if env:
        return env
    path = PROJECT_ROOT / "secrets" / "groq.prod.key"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            value = line.split("=", 1)[-1].strip() if "=" in line else line.strip()
            if value:
                return value
    return ""


def _load_gemini_key() -> str:
    env = os.environ.get("GEMINI_API_KEY", "").strip()
    if env:
        return env
    path = PROJECT_ROOT / "secrets" / "gemini.prod.key"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            value = line.split("=", 1)[-1].strip() if "=" in line else line.strip()
            if value:
                return value
    return ""


def _gemini_json(model: str, prompt: str) -> list[dict[str, Any]]:
    key = _load_gemini_key()
    if not key:
        raise RuntimeError("falta GEMINI_API_KEY o secrets/gemini.prod.key")
    name = model or "gemini-flash-lite-latest"
    response = None
    for attempt in range(5):
        response = httpx.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{name}:generateContent",
            params={"key": key},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.1,
                    "responseMimeType": "application/json",
                    "maxOutputTokens": 4000,
                },
            },
            timeout=120,
        )
        if response.status_code < 500:
            break
        time.sleep(5 * (attempt + 1))
    assert response is not None
    response.raise_for_status()
    text = response.json()["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(text)
    if isinstance(parsed, dict):
        parsed = parsed.get("results", [parsed])
    if not isinstance(parsed, list):
        raise RuntimeError("Gemini no devolvió una lista")
    return [item for item in parsed if isinstance(item, dict)]


async def load_works(
    db_name: str, ids: list[int], limit: int, missing_only: bool = False
) -> list[dict[str, Any]]:
    settings = Settings()  # type: ignore[call-arg]
    db = Database(settings.model_copy(update={"db_name": db_name}))
    await db.connect()
    try:
        async with db.connection() as conn, conn.cursor() as cur:
            no_composer = (
                "NOT EXISTS (SELECT 1 FROM works_person_roles r "
                " WHERE r.works_person_roles_work_id = w.id "
                " AND r.works_person_roles_role_id = 1)"
            )
            if missing_only:
                where = [
                    no_composer
                    + " AND (w.works_attr_type IS NULL OR TRIM(w.works_attr_type) = '')"
                ]
            else:
                where = [
                    "UPPER(TRIM(COALESCE(w.works_attr_type, ''))) = 'DESCONOCIDO' OR ("
                    + no_composer
                    + " AND (w.works_attr_type IS NULL OR TRIM(w.works_attr_type) = ''))"
                ]
            params: list[Any] = []
            if ids:
                where.append(f"w.id IN ({', '.join(['%s'] * len(ids))})")
                params.extend(ids)
            await cur.execute(
                "SELECT w.id, w.works_title AS title, w.works_catalogue AS catalogue, "
                "w.works_attr_type AS attribution, "
                "COALESCE(w.works_source_url, '') AS source_url, "
                "COALESCE(w.works_attribution_note, '') AS note, "
                "(SELECT GROUP_CONCAT(p.persons_name ORDER BY p.persons_name SEPARATOR ', ') "
                " FROM works_person_roles r JOIN persons p "
                " ON p.persons_id = r.works_person_roles_person_id "
                " WHERE r.works_person_roles_work_id = w.id "
                " AND r.works_person_roles_role_id = 1) AS composer "
                "FROM works w WHERE "
                + " AND ".join(where)
                + " ORDER BY w.id LIMIT %s",
                [*params, limit],
            )
            return [dict(row) for row in await cur.fetchall()]
    finally:
        await db.close()


def _decode_bing(href: str) -> str:
    match = re.search(r"[?&]u=a1([^&]+)", html_lib.unescape(href))
    if not match:
        return html_lib.unescape(href)
    try:
        return base64.urlsafe_b64decode(match.group(1) + "===").decode("utf-8", "ignore")
    except (ValueError, UnicodeDecodeError):
        return html_lib.unescape(href)


def bing_sources(query: str, *, limit: int = 8) -> list[Source]:
    try:
        response = httpx.get(
            "https://www.bing.com/search",
            params={"q": query},
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/124 Safari/537.36",
                "Accept-Language": "en,es;q=0.8",
            },
            timeout=20,
            follow_redirects=True,
        )
        response.raise_for_status()
    except httpx.HTTPError:
        return []
    found: list[Source] = []
    for block in re.findall(r'<li class="b_algo".*?</li>', response.text, re.S):
        href = re.search(r'<h2[^>]*>.*?<a[^>]+href="([^"]+)"', block, re.S)
        title = re.search(r"<h2[^>]*>.*?<a[^>]*>(.*?)</a>", block, re.S)
        snippet = re.search(r"<p[^>]*>(.*?)</p>", block, re.S)
        if not href:
            continue
        url = _decode_bing(href.group(1))
        if not url.startswith("http"):
            continue
        found.append(
            Source(
                html_lib.unescape(re.sub("<[^>]+>", "", title.group(1))).strip() if title else url,
                url,
                html_lib.unescape(re.sub("<[^>]+>", " ", snippet.group(1))).strip()
                if snippet
                else "",
            )
        )
        if len(found) >= limit:
            break
    return found


def imslp_work_sources(title: str) -> list[Source]:
    try:
        data = httpx.get(
            "https://imslp.org/api.php",
            params={"action": "query", "list": "search", "srsearch": title, "format": "json"},
            timeout=20,
        ).json()
    except (httpx.HTTPError, ValueError):
        return []
    found: list[Source] = []
    for item in data.get("query", {}).get("search", [])[:5]:
        page = str(item.get("title") or "")
        if not page:
            continue
        found.append(Source(page, "https://imslp.org/wiki/" + quote(page.replace(" ", "_"), safe="/:()'")))
    return found


def thesession_sources(title: str) -> list[Source]:
    try:
        data = httpx.get(
            "https://thesession.org/tunes/search",
            params={"q": title, "format": "json"},
            timeout=20,
        ).json()
    except (httpx.HTTPError, ValueError):
        return []
    def norm(value: str) -> str:
        return re.sub(r"^the\s+", "", re.sub(r"[^a-z0-9]+", " ", value.casefold())).strip()

    needle = norm(title)
    found: list[Source] = []
    for tune in data.get("tunes", [])[:10]:
        name = str(tune.get("name") or "")
        alias = str(tune.get("alias") or "")
        names = {norm(name), norm(alias)}
        if not any(
            value == needle
            or (len(needle) >= 5 and (needle in value or value in needle))
            for value in names
            if value
        ):
            continue
        found.append(
            Source(f"The Session: {name} ({tune.get('type')})", str(tune.get("url") or ""))
        )
    return found


def collect_sources(work: dict[str, Any]) -> list[Source]:
    title = str(work.get("title") or "").strip()
    composer = str(work.get("composer") or "").strip()
    queries = [
        f'"{title}" {composer} traditional'.strip(),
        f'"{title}" folk tune dance'.strip(),
        f'"{title}" polka waltz Volkstanz'.strip(),
    ]
    snippets: list[Source] = []
    with contextlib.suppress(Exception):
        snippets.extend(imslp_work_sources(title))
        snippets.extend(thesession_sources(title))
    for query in queries:
        with contextlib.suppress(Exception):
            snippets.extend(bing_sources(query, limit=8))
        if len(snippets) >= 12:
            break
        time.sleep(1.2)
    unique = list({source.url: source for source in snippets if source.url}.values())
    return fetch_sources(unique, max_pages=5)


def _call_model(provider: str, model: str, user: str) -> list[dict[str, Any]]:
    if provider == "gemini":
        return _gemini_json(model, user)
    return llm_client.call_json(provider, model, "Devuelve solo JSON válido.", user)


PRIOR_PROMPT = """Clasifica la atribución de esta obra musical. No hay fuentes web útiles.
No inventes un compositor: solo usa "composer" si estás muy seguro y puedes nombrarlo.
Para melodías folclóricas, danzas o canciones populares sin autor conocido usa
"traditional"; para obras explícitamente anónimas usa "anonymous". Si no lo sabes,
usa "unknown". Devuelve un array JSON con work_id, decision, composer_name,
confidence (0..1), notes y evidence (puede ser vacío)."""


def extract(work: dict[str, Any], sources: list[Source], provider: str, model: str) -> dict[str, Any] | None:
    corpus = "\n\n".join(
        f"URL: {source.url}\nTITLE: {source.title}\nTEXT: {source.text[:7000]}"
        for source in sources
    )
    prompt = PROMPT if corpus.strip() else PRIOR_PROMPT
    user = (
        f"{prompt}\n\nObra: {json.dumps(work, ensure_ascii=False)}\n\n"
        f"Fuentes:\n{corpus}"
    )
    results = _call_model(provider, model, user)
    for item in results:
        if not isinstance(item, dict):
            continue
        try:
            if int(item.get("work_id", 0)) == int(work["id"]):
                return item
        except (TypeError, ValueError):
            continue
    return results[0] if results and isinstance(results[0], dict) else None


def valid_proposal(work: dict[str, Any], proposal: dict[str, Any], sources: list[Source]) -> dict[str, Any]:
    allowed_domains = {_domain(source.url) for source in sources}
    evidence = [
        item
        for item in proposal.get("evidence", [])
        if isinstance(item, dict)
        and _domain(str(item.get("url") or "")) in allowed_domains
        and str(item.get("quote") or "").strip()
    ]
    decision = str(proposal.get("decision") or "unknown").strip().lower()
    if decision not in {"composer", "anonymous", "traditional", "unknown"}:
        decision = "unknown"
    composer = str(proposal.get("composer_name") or "").strip() or None
    if decision != "composer":
        composer = None
    confidence = max(0.0, min(1.0, float(proposal.get("confidence") or 0)))
    return {
        "work_id": int(work["id"]),
        "title": work.get("title"),
        "current_attribution": work.get("attribution"),
        "decision": decision,
        "composer_name": composer,
        "confidence": round(confidence, 3),
        "authoritative": any(_domain(source.url) in AUTHORITATIVE for source in sources),
        "basis": "sources" if sources else "model",
        "evidence": evidence,
        "notes": str(proposal.get("notes") or ""),
        "sources": [{"title": source.title, "url": source.url} for source in sources],
    }


async def apply_proposals(
    proposals: list[dict[str, Any]], db_name: str, *, min_confidence: float
) -> dict[str, int]:
    settings = Settings()  # type: ignore[call-arg]
    db = Database(settings.model_copy(update={"db_name": db_name}))
    await db.connect()
    applied = skipped = 0
    try:
        async with db.transaction() as conn, conn.cursor() as cur:
            for proposal in proposals:
                if (
                    proposal.get("decision") not in {"anonymous", "traditional", "composer"}
                    or float(proposal.get("confidence") or 0) < min_confidence
                    or not proposal.get("authoritative")
                    or not proposal.get("evidence")
                ):
                    skipped += 1
                    continue
                work_id = int(proposal["work_id"])
                await cur.execute(
                    "SELECT p.persons_name FROM works_person_roles r "
                    "JOIN persons p ON p.persons_id=r.works_person_roles_person_id "
                    "WHERE r.works_person_roles_work_id=%s AND r.works_person_roles_role_id=1",
                    (work_id,),
                )
                existing = [str(row["persons_name"]) for row in await cur.fetchall()]
                evidence = " | ".join(
                    str(item.get("url") or "") for item in proposal.get("evidence", [])[:3]
                )
                if proposal["decision"] == "composer":
                    name = str(proposal.get("composer_name") or "").strip()
                    if len(str(proposal.get("title") or "").strip()) < 4:
                        skipped += 1
                        continue
                    if not name or existing:
                        skipped += 1
                        continue
                    await cur.execute(
                        "SELECT persons_id FROM persons WHERE LOWER(TRIM(persons_name))=%s "
                        "ORDER BY persons_visible DESC LIMIT 1",
                        (name.casefold(),),
                    )
                    person = await cur.fetchone()
                    if not person:
                        skipped += 1
                        continue
                    await cur.execute(
                        "INSERT INTO works_person_roles (works_person_roles_work_id, "
                        "works_person_roles_person_id, works_person_roles_role_id, "
                        "works_person_roles_order) VALUES (%s,%s,1,0) "
                        "ON DUPLICATE KEY UPDATE works_person_roles_order=VALUES(works_person_roles_order)",
                        (work_id, person["persons_id"]),
                    )
                    await cur.execute(
                        "UPDATE works SET works_attr_type=NULL, "
                        "works_attribution_note=%s WHERE id=%s",
                        (f"Investigado: {evidence}"[:512], work_id),
                    )
                else:
                    if existing:
                        skipped += 1
                        continue
                    attr = "ANONIMA" if proposal["decision"] == "anonymous" else "TRADICIONAL"
                    await cur.execute(
                        "UPDATE works SET works_attr_type=%s, works_attribution_note=%s "
                        "WHERE id=%s",
                        (attr, f"Investigado: {evidence}"[:512], work_id),
                    )
                applied += 1
            return {"applied": applied, "skipped": skipped}
    finally:
        await db.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default="osap_storage")
    ap.add_argument("--id", action="append", type=int, default=[])
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--missing-only", action="store_true")
    ap.add_argument("--provider", default="gemini")
    ap.add_argument("--model", default="")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--allow-prod", action="store_true")
    ap.add_argument("--min-confidence", type=float, default=0.9)
    args = ap.parse_args()

    key = _load_groq_key()
    if key and args.provider == "groq":
        os.environ["GROQ_API_KEY"] = key

    works = asyncio.run(load_works(args.db, args.id, args.limit, args.missing_only))
    proposals: list[dict[str, Any]] = []
    for index, work in enumerate(works, start=1):
        print(f"[{index}/{len(works)}] {work['id']} — {work.get('title')}")
        try:
            sources = collect_sources(work)
            print(f"  fuentes: {len(sources)}")
            proposal = extract(work, sources, args.provider, args.model)
        except Exception as exc:  # noqa: BLE001 — una obra no debe detener el lote
            print(f"  error: {exc}")
            continue
        if proposal:
            proposals.append(valid_proposal(work, proposal, sources))

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_dir = PROJECT_ROOT / "var"
    json_path = out_dir / f"work_attribution_proposals_{stamp}.json"
    csv_path = out_dir / f"work_attribution_proposals_{stamp}.csv"
    json_path.write_text(
        json.dumps(proposals, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "work_id",
                "title",
                "current_attribution",
                "decision",
                "composer_name",
                "confidence",
                "authoritative",
                "basis",
                "notes",
            ],
        )
        writer.writeheader()
        for proposal in proposals:
            writer.writerow({key: proposal.get(key) for key in writer.fieldnames})
    print({"proposals": len(proposals), "json": str(json_path), "csv": str(csv_path)})
    if args.apply:
        if not args.allow_prod:
            raise SystemExit("Para aplicar propuestas usa --apply --allow-prod")
        result = asyncio.run(apply_proposals(proposals, args.db, min_confidence=args.min_confidence))
        print({"apply": result})


if __name__ == "__main__":
    main()

