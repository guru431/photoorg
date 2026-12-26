"""Поиск по индексу географических названий: что считается «ничего не найдено».

Ввод человека до FTS5 доходит только через `_expression` — каждое слово в
кавычках с экранированием, — поэтому синтаксической ошибки FTS5 он не даёт.
Значит, `OperationalError` на запросе — это непригодный индекс, и выдавать его
за пустую выдачу нельзя.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from photoorg.geo import gazetteer


def write_index(geodata: Path) -> None:
    geodata.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(gazetteer.index_path(geodata))
    conn.executescript(gazetteer.SCHEMA)
    conn.execute("INSERT INTO geo_features (id, name, latitude, longitude, country, "
                 "population) VALUES (1, 'Moscow', 55.7, 37.6, 'Россия', 1000)")
    conn.execute("INSERT INTO geo_names (names, feature_id) VALUES ('Moscow Москва', 1)")
    conn.commit()
    conn.close()


@pytest.mark.parametrize("query", ['NEAR(a b)', 'AND OR NOT', '"Моск', 'a:b', '-',
                                   '*', '^Moscow', "Moscow'", '{names}: x'])
def test_odd_input_is_an_empty_answer_not_an_error(tmp_path, query):
    write_index(tmp_path)
    assert isinstance(gazetteer.geonames(tmp_path, query), list)


def test_index_without_its_tables_is_reported_not_shown_as_no_matches(tmp_path):
    """Битый индекс выглядел как «такого места нет» — и пересобирать его было
    не по чему догадаться."""
    sqlite3.connect(gazetteer.index_path(tmp_path)).close()
    with pytest.raises(gazetteer.IndexMissing, match="build-index"):
        gazetteer.geonames(tmp_path, "Москва")

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE places (id INTEGER, name TEXT, center_lat REAL, "
                 "center_lon REAL, radius_m REAL, member_count INTEGER, active INTEGER)")
    found = gazetteer.search(conn, tmp_path, "Москва")
    assert found["results"] == [] and "build-index" in found["problem"]


def test_own_places_find_cyrillic_insensitively_and_apply_limit_after_matching():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE places (id INTEGER, name TEXT, center_lat REAL, "
                     "center_lon REAL, radius_m REAL, member_count INTEGER, active INTEGER)")
        conn.executemany("INSERT INTO places VALUES (?, ?, 55, 37, 100, ?, ?)", [
            (1, "Дача", 2, 1),
            (2, "Дача у реки", 5, 1),
            (3, "Парк", 10, 1),
            (4, "Дача старая", 20, 0),
        ])
        assert [row["title"] for row in gazetteer.own_places(conn, "ДАЧА", limit=1)] == [
            "Дача у реки"]
        assert gazetteer.own_places(conn, "%") == []
