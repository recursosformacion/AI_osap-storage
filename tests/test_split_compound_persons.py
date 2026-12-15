"""Pruebas unitarias de scripts/split_compound_persons.py."""

from __future__ import annotations

from scripts.split_compound_persons import (
    ROLE_ARRANGER,
    ROLE_COMPOSER,
    ROLE_LYRICIST,
    parse_compound_person,
)


def test_split_glued_harm_and_mojibake() -> None:
    parts = parse_compound_person("A OrÅowskiharm pr Andris Solims")
    assert parts == [("A Orłowski", ROLE_COMPOSER), ("Andris Solims", ROLE_ARRANGER)]


def test_split_glued_and_long_word_with_music_by_prefix() -> None:
    parts = parse_compound_person("Music by A Million in Vermillionand Isabella LeVan")
    assert parts == [
        ("A Million in Vermillion", ROLE_COMPOSER),
        ("Isabella LeVan", ROLE_COMPOSER),
    ]


def test_split_three_coauthors_and_lyrics_role() -> None:
    assert parse_compound_person("Booker T. Jones, Steve Cropper & Al Jackson Jr") == [
        ("Booker T. Jones", ROLE_COMPOSER),
        ("Steve Cropper", ROLE_COMPOSER),
        ("Al Jackson Jr", ROLE_COMPOSER),
    ]
    assert parse_compound_person("JAMIE SCOTT Lyrics by LOUIS TOMLINSON") == [
        ("JAMIE SCOTT", ROLE_COMPOSER),
        ("LOUIS TOMLINSON", ROLE_LYRICIST),
    ]


def test_does_not_split_bands_or_names_ending_in_and() -> None:
    assert parse_compound_person("Alvin and The Chipmunks") is None
    assert parse_compound_person("Franz Ferdinand Georg Müller") is None
    assert parse_compound_person("Ernst Ludwig Grand Duke of Hesse") is None
    assert parse_compound_person("Gustave Armand Henri de Reiset") is None
    assert parse_compound_person("Aarre Merikanto") is None
