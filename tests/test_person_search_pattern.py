from infrastructure.repositories.sql_person_query_repository import _like_pattern


def test_busqueda_sin_comodines_es_subcadena() -> None:
    assert _like_pattern("  Bach  ") == "%Bach%"


def test_asterisco_y_interrogacion_se_traducen() -> None:
    assert _like_pattern("*") == "%"
    assert _like_pattern("Bach*") == "Bach%"
    assert _like_pattern("*Bach") == "%Bach"
    assert _like_pattern("*Bach*") == "%Bach%"
    assert _like_pattern("J?hn") == "J_hn"


def test_porcentaje_y_guion_bajo_son_literales() -> None:
    assert _like_pattern("50%_") == "%50\\%\\_%"
