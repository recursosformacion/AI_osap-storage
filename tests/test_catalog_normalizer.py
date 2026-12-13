"""Pruebas unitarias de normalización al alta de obras y personas."""

from __future__ import annotations

from domain.services.catalog_normalizer import normalize_person_fields, normalize_work_fields


def test_normalize_work_bne_marc21_preserves_song_name_and_extracts_subtitle_and_inst():
    res = normalize_work_fields(
        "¡Adiós! :: barcarola : para guitarra.",
        origin="BNE",
    )
    assert res.title == "¡Adiós!"
    assert res.song_name == "¡Adiós! :: barcarola : para guitarra."
    assert res.subtitle == "barcarola"
    assert res.instrumentation == "guitarra"


def test_normalize_work_strips_composer_and_extracts_key():
    res = normalize_work_fields(
        "Johann Sebastian Bach - Prelude (in C major)",
        composer_name="Johann Sebastian Bach",
        origin="PDMX",
    )
    assert res.title == "Prelude"
    assert res.musical_key == "C major"
    assert res.song_name == "Johann Sebastian Bach - Prelude (in C major)"


def test_normalize_work_preserves_abbreviations_outside_marc21():
    res = normalize_work_fields("The Country Coll.", origin="PDMX")
    assert res.title == "The Country Coll."
    assert res.song_name is None


def test_normalize_person_strips_cpdl_tag_role_dates_and_all_caps():
    r1 = normalize_person_fields("John @Welsh author Williams")
    assert r1.name == "John Williams"

    r2 = normalize_person_fields("Composer ZUN")
    assert r2.name == "ZUN"

    r3 = normalize_person_fields("Franz Abt (1819-1885)")
    assert r3.name == "Franz Abt"
    assert r3.birth_year == "1819"
    assert r3.death_year == "1885"

    r4 = normalize_person_fields("BILL NOKES")
    assert r4.name == "Bill Nokes"
