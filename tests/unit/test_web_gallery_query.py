"""Фильтры галереи обязаны переживать листание.

Ссылки «назад/вперёд» строятся из `gallery_query`: фильтр, которого там нет,
исчезает на второй странице, и человек видит весь архив, ничего об этом не
узнав. Так жил `significance` — он есть в форме фильтров, но не был в перечне, —
и так же начал бы жить новый `tag` (IDEAS, 2026-08-09).
"""

from __future__ import annotations

import pytest

from photoorg.web.render import environment
from photoorg.web.routes.common import gallery_query, media_ids_of
from photoorg.web.routes.pages import _real

FULL = {
    "year": "2019",
    "person_id": 4,
    "place_id": 7,
    "gps": "with",
    "significance": "has-circle",
    "tag": "на печать",
    "sort": "blur",
    "bbox": None,
}


def test_every_filter_reaches_the_paging_link():
    query = gallery_query(FULL)
    assert "year=2019" in query
    assert "person=4" in query
    assert "place=7" in query
    assert "gps=with" in query
    assert "significance=has-circle" in query
    assert "sort=blur" in query


def test_a_tag_is_percent_encoded():
    """Тег — свободный текст человека: пробел и кириллица обязаны уцелеть."""
    query = gallery_query({**FULL, "tag": "на печать"})
    assert "tag=%D0%BD%D0%B0%20%D0%BF%D0%B5%D1%87%D0%B0%D1%82%D1%8C" in query


def test_an_empty_filter_set_gives_an_empty_query():
    assert gallery_query({key: None for key in FULL}) == ""


def test_the_map_rectangle_still_survives():
    query = gallery_query({**FULL, "bbox": (37.5, 55.7, 37.6, 55.8)})
    assert "bbox=" in query


def _pager(**kwargs) -> str:
    """Разметка листалки: макрос вызывается так же, как из шаблона страницы."""
    template = environment.from_string(
        "{% import '_grid.html' as ui %}"
        "{{ ui.pager('/a/main/gallery', '', offset, limit, total, truncated) }}")
    return template.render(**kwargs)


def test_the_pager_does_not_end_the_gallery_at_the_counting_ceiling():
    """`count.total` при усечении — потолок счётчика, а не число кадров.

    На последней странице потолка ссылка «вперёд» пропадала, и «10 000 из
    10 000» читалось как конец выборки, хотя за потолком кадры есть
    (FINDINGS, 2026-08-15).
    """
    at_ceiling = _pager(offset=9800, limit=200, total=10_000, truncated=True)
    assert "вперёд" in at_ceiling
    assert "более 10000" in at_ceiling

    # Точный счёт ведёт себя как прежде: за последней страницей ничего нет.
    exact = _pager(offset=9800, limit=200, total=10_000, truncated=False)
    assert "вперёд" not in exact
    assert "более" not in exact


def _calendar(**filters) -> str:
    """Календарь с одной непустой ячейкой: июль 2020 года, три кадра."""
    from photoorg import completeness  # noqa: PLC0415

    found = completeness.Matrix(years=[2020], counts={(2020, 7): 3}, total=3)
    chosen = {"camera": None, "person_id": None, "place_id": None, **filters}
    return environment.get_template("calendar.html").render(
        prefix="/a/main", matrix=found, months=completeness.MONTHS, gaps=[],
        notes=[], cameras=[], people=[], places=[], low_share=0.2,
        min_neighbours=2, neighbourhood=2, **chosen)


def test_a_calendar_cell_keeps_month_person_place_and_camera():
    """Число в ячейке посчитано под фильтром — переход в галерею обязан его нести.

    Ссылка знала только год, и «3 кадра с Анной в июле» открывали в галерее
    весь год всех людей (FINDINGS, 2026-09-26).
    """
    page = _calendar(person_id=4, place_id=7, camera="Canon X")
    assert ('href="/a/main/gallery?year=2020&amp;month=07&amp;person=4&amp;place=7'
            '&amp;camera=Canon%20X"') in page
    # Пустые фильтры в адрес не попадают.
    assert 'href="/a/main/gallery?year=2020&amp;month=07"' in _calendar()


def test_indexed_date_cursor_crosses_nulls_and_keeps_equal_dates(tmp_path):
    from contextlib import closing

    from photoorg import db, review
    from photoorg.web import queries

    with closing(db.connect(tmp_path / "catalog.sqlite3")) as conn:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                     "VALUES (1, 'archive', 'fixed')")
        for media_id in range(1, 6):
            rel = f"test\\{media_id}.jpg"
            conn.execute(
                "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                "state, first_seen_at) VALUES (?, 1, ?, ?, 'indexed', 'fixed')",
                (media_id, rel, rel))
        conn.executemany(
            "INSERT INTO media_metadata (media_id, datetime_original, camera_model, updated_at) "
            "VALUES (?, ?, ?, 'fixed')",
            [(2, "2024-06-02T00:00:00", "old"), (3, "2024-06-02T00:00:00", "old"),
             (4, "2024-07-01T00:00:00", "recent")])
        first = queries.gallery(conn, limit=2)
        assert [row["id"] for row in first] == [1, 5]
        second = queries.gallery(conn, cursor=(None, 5), limit=2)
        assert [row["id"] for row in second] == [2, 3]
        third = queries.gallery(conn, cursor=(second[-1]["taken_at"], 3), limit=2)
        assert [row["id"] for row in third] == [4]
        previous = queries.gallery(conn, cursor=(third[0]["taken_at"], 4),
                                   limit=2, reverse=True)
        assert [row["id"] for row in previous] == [3, 2]
        assert [row["id"] for row in queries.gallery(conn, year="undated")] == [1, 5]
        assert [row["id"] for row in queries.gallery(conn, year="2024", month="06",
                                                    camera="old")] == [2, 3]
        assert queries.gallery_count(conn, camera="old")["total"] == 2
        correction, _ = review.add_override(
            conn, scope_type=review.SCOPE_MEDIA, scope_value="3",
            kind=review.KIND_REPLACE, value="2024-07-02T00:00:00")
        assert [row["id"] for row in queries.media_of_day(conn, "2024-06-02")] == [2]
        review.revoke_override(conn, correction)
        assert [row["id"] for row in queries.media_of_day(conn, "2024-06-02")] == [2, 3]


def test_archive_aggregates_follow_a_separate_writer(config):
    from contextlib import closing

    from photoorg import db
    from photoorg.web import deps, queries

    with closing(db.connect(config.storage.database)) as writer:
        db.apply_migrations(writer)
        item = deps.Archive("main", "Archive", config)
        with closing(item.read_only()) as reader:
            reader.execute("BEGIN")
            first = item.summary(reader, queries.dashboard, "ui-summary")
            assert item.summary(reader, queries.dashboard, "ui-summary") is first
        writer.execute("INSERT INTO file_errors (stage, category, transient, first_seen_at, "
                       "last_seen_at) VALUES ('scan', 'test', 0, 'fixed', 'fixed')")
        writer.commit()
        with closing(item.read_only()) as reader:
            reader.execute("BEGIN")
            second = item.summary(reader, queries.dashboard, "ui-summary")
        assert second["errors"] == first["errors"] + 1


def test_a_sweep_row_link_keeps_the_margin():
    """Строка развёртки посчитана при отрыве из формы — переход обязан его нести.

    Ссылка знала порог и фильтры, но не отрыв: щелчок по строке молча
    возвращал отрыв по умолчанию, и открывшаяся страница считала не то, что
    человек выбрал в таблице.
    """
    from photoorg.faces.lab import Thresholds  # noqa: PLC0415

    result = {
        "manifest_hash": "0" * 64, "similarity_high": 0.60, "margin_min": 0.13,
        "active": Thresholds(similarity_high=0.55, margin_min=0.05),
        "holdout": 0, "distractors": 0, "precision": None, "precision_low": 0.0,
        "far": None, "auto_confirm_allowed": False, "false_accept": [],
        "false_reject": [], "pairs": [],
    }
    row = {"similarity_high": 0.65, "batch": 0, "correct": 0, "precision": None,
           "precision_low": 0.0, "recall": None, "far": None}
    page = environment.get_template("faces-lab.html").render(
        prefix="/a/main", result=result, sweep=[row], people=[], decades=[],
        bins=[], history=[], person_id=4, decade=None, quality_bin=None)
    assert 'href="/a/main/faces/lab?high=0.65&margin=0.13&person=4"' in page


def test_the_selection_never_exceeds_its_own_limit():
    """Проверка стояла после добавления, и список вырастал до `limit + 1`."""
    chosen = media_ids_of([str(value) for value in range(50)], limit=10)
    assert chosen == list(range(10))


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "NaN"])
def test_a_threshold_that_is_not_a_number_is_not_a_threshold(value):
    """`nan` и `inf` разбираются `float()` без исключения — и это не число.

    Порог NaN доезжал до `lab.measure` целым, все сравнения с ним давали ложь, и
    страница показывала пустой результат вместо «не задано»
    (FINDINGS, 2026-09-19).
    """
    assert _real(value) is None


def test_a_real_number_still_passes():
    assert _real("0.72") == 0.72
    assert _real("") is None and _real(None) is None
