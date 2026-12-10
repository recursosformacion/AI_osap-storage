"""Unit tests for `scripts.ingest_open_sources`."""

from __future__ import annotations

import json
from unittest.mock import patch

from scripts.ingest_open_sources import (
    _clean_bne_person,
    _format_thesession_abc,
    iter_archive_org,
    iter_humdrum,
    iter_thesession,
)


def test_clean_bne_person() -> None:
    assert _clean_bne_person("Vives, Amadeo, ( 1871-1932)( compositor) /**/ Lizárraga Martínez, Francisco") == "Amadeo Vives"
    assert _clean_bne_person("Manjón, Antonio J., ( 1866-1919)( compositor)") == "Antonio J. Manjón"
    assert _clean_bne_person("") is None


def test_iter_thesession_dedup_and_abc() -> None:
    sample = [
        {
            "tune_id": "1",
            "setting_id": "10",
            "name": "Cooley's",
            "type": "reel",
            "meter": "4/4",
            "mode": "Edorian",
            "abc": "D2|EBBA B2EB|",
            "composer": "",
        },
        {
            "tune_id": "1",
            "setting_id": "11",
            "name": "Cooley's",
            "type": "reel",
            "meter": "4/4",
            "mode": "Edorian",
            "abc": "D2|EBBA B2EB|",
            "composer": "",
        },
    ]
    with patch("scripts.ingest_open_sources._http_get_bytes", return_value=json.dumps(sample).encode("utf-8")):
        items = list(iter_thesession(limit=10))
    assert len(items) == 1
    item = items[0]
    assert item.origin == "THESESSION"
    assert item.origin_id == "1"
    assert item.title == "Cooley's (reel)"
    assert item.attr_type == "TRADICIONAL"
    assert item.resources[0].res_type == "ABC"
    assert b"T:Cooley's" in (item.resources[0].content_bytes or b"")


def test_iter_humdrum_parses_krn_tree() -> None:
    def fake_get(url: str, **kwargs):
        if "/git/trees/" in url:
            return json.dumps(
                {
                    "tree": [
                        {"type": "blob", "path": "README.md"},
                        {"type": "blob", "path": "kern/chor001.krn"},
                    ]
                }
            ).encode("utf-8")
        return json.dumps({"default_branch": "master"}).encode("utf-8")

    with patch("scripts.ingest_open_sources._http_get_bytes", side_effect=fake_get):
        items = list(iter_humdrum(limit=1, fetch_bytes=False))
    assert len(items) == 1
    assert items[0].origin == "HUMDRUM"
    assert items[0].composer == "Johann Sebastian Bach"
    assert items[0].resources[0].res_type == "KRN"
    assert items[0].resources[0].name == "chor001.krn"


def test_iter_archive_org_parses_docs() -> None:
    payload = {
        "response": {
            "docs": [
                {
                    "identifier": "loc-sheet-001",
                    "title": ["Sonata Op. 1"],
                    "creator": ["Ludwig van Beethoven"],
                    "licenseurl": "https://creativecommons.org/publicdomain/mark/1.0/",
                }
            ]
        }
    }
    with patch("scripts.ingest_open_sources._http_get_bytes", return_value=json.dumps(payload).encode("utf-8")):
        items = list(iter_archive_org(limit=1))
    assert len(items) == 1
    assert items[0].origin == "ARCHIVE_ORG"
    assert items[0].composer == "Ludwig van Beethoven"
    assert items[0].resources[0].res_type == "PDF"
    assert items[0].resources[0].url == "https://archive.org/download/loc-sheet-001"
