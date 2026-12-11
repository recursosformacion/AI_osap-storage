"""Vincula `wikidata_qid` en `persons_identity` a partir de identificadores RISM/VIAF/GND.

Consulta el endpoint SPARQL público de Wikidata en lotes de 200 valores (`VALUES`) para
todas las personas visibles (`persons_visible = 1`) que tienen `viaf`, `gnd` o `rism` en
`persons_identity` pero aún no tienen `wikidata_qid`.

Es 100% determinista (por identificador de autoridad, sin búsquedas por texto) y permite
que `enrich_persons_from_wikidata_qid.py` rellene después biografías Wikipedia, nacionalidad,
imagen, fechas y época.

Uso:
    .venv/bin/python scripts/link_wikidata_qids_via_authorities.py --dry-run
    .venv/bin/python scripts/link_wikidata_qids_via_authorities.py --apply --allow-prod
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
import time
from typing import Any

import httpx
import pymysql
import yaml

ROOT = Path(__file__).resolve().parent.parent
SPARQL_URL = "https://query.wikidata.org/sparql"
USER_AGENT = "OSAP-Music-Catalogue/1.0 (https://openmusicrepository.com; contact@openmusicrepository.com)"

# (identity_type en BD, propiedad Wikidata)
PROP_MAP = [
    ("viaf", "P214"),
    ("gnd", "P227"),
    ("rism", "P5504"),
]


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


def query_sparql_batch(client: httpx.Client, prop: str, values: list[str]) -> dict[str, str]:
    """Devuelve {authority_value: QID} para valores con exactamente 1 humano (Q5) en Wikidata."""
    if not values:
        return {}
    escaped = " ".join(f'"{v}"' for v in values)
    sparql = (
        f"SELECT ?val ?item WHERE {{ "
        f"VALUES ?val {{ {escaped} }} "
        f"?item wdt:{prop} ?val . "
        f"?item wdt:P31 wd:Q5 . "
        f"}}"
    )
    for attempt in range(3):
        try:
            resp = client.post(
                SPARQL_URL,
                data={"query": sparql},
                headers={"Accept": "application/sparql-results+json"},
                timeout=45.0,
            )
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep(3.0 * (attempt + 1))
                continue
            resp.raise_for_status()
            bindings = resp.json().get("results", {}).get("bindings", [])
            hits: dict[str, set[str]] = {}
            for b in bindings:
                val = b["val"]["value"]
                uri = b["item"]["value"]
                m = re.search(r"/(Q\d+)$", uri)
                if m:
                    hits.setdefault(val, set()).add(m.group(1))
            return {val: next(iter(qids)) for val, qids in hits.items() if len(qids) == 1}
        except Exception:
            time.sleep(2.0 * (attempt + 1))
    return {}


def run(args: argparse.Namespace) -> int:
    db_cfg = load_db_config(args.db)
    if args.apply and db_cfg["database"] == "osap_storage" and not args.allow_prod:
        print("ERROR: --apply sobre osap_storage requiere --allow-prod", file=sys.stderr)
        return 2

    conn = pymysql.connect(**db_cfg)
    cur = conn.cursor()
    print(f"Conectado a {db_cfg['database']} ({'APPLY' if args.apply else 'DRY-RUN'})")

    found_qids: dict[str, tuple[str, str, str]] = {}  # persons_id -> (qid, name, source_prop)

    with httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
        for id_type, prop in PROP_MAP:
            cur.execute(
                "SELECT pi.persons_id, p.persons_name, pi.identity_value "
                "FROM persons_identity pi "
                "JOIN persons p ON p.persons_id = pi.persons_id "
                "WHERE p.persons_visible = 1 AND pi.identity_type = %s "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM persons_identity pi2 "
                "  WHERE pi2.persons_id = pi.persons_id AND pi2.identity_type = 'wikidata_qid'"
                ")",
                (id_type,),
            )
            rows = [r for r in cur.fetchall() if r["persons_id"] not in found_qids]
            val_to_rows: dict[str, list[dict[str, Any]]] = {}
            for r in rows:
                v = (r["identity_value"] or "").strip()
                if not v or '"' in v or "\\" in v:
                    continue
                val_to_rows.setdefault(v, []).append(r)
            vals = sorted(val_to_rows.keys())
            print(f"[{id_type} -> {prop}] consultando {len(vals):,} valores en lotes de 180...", flush=True)
            matched_here = 0
            for i in range(0, len(vals), 180):
                batch = vals[i : i + 180]
                res = query_sparql_batch(client, prop, batch)
                for val, qid in res.items():
                    for r in val_to_rows[val]:
                        if r["persons_id"] not in found_qids:
                            found_qids[r["persons_id"]] = (qid, r["persons_name"] or "", id_type)
                            matched_here += 1
                time.sleep(0.5)
            print(f"  -> {matched_here:,} QIDs encontrados vía {id_type}", flush=True)

    print(f"\nTotal personas visibles vinculables a wikidata_qid: {len(found_qids):,}")
    if not args.apply or not found_qids:
        conn.close()
        return 0

    inserts = []
    for pid, (qid, name, src) in found_qids.items():
        norm = re.sub(r"\s+", " ", name.lower()).strip()[:128]
        inserts.append((pid, name[:255], norm, "wikidata_qid", qid, f"sparql-{src}", 1))

    for i in range(0, len(inserts), 1000):
        chunk = inserts[i : i + 1000]
        cur.executemany(
            "INSERT IGNORE INTO persons_identity "
            "(persons_id, identity_name, identity_name_norm, identity_type, "
            "identity_value, identity_source, identity_is_anchor) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            chunk,
        )
        conn.commit()
    print(f"OK: {len(inserts):,} wikidata_qid insertados en persons_identity.")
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
