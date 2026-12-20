"""Приёмка календаря полноты: чего в архиве нет, но, похоже, должно быть.

Ценность календаря целиком в правиле, по которому месяц объявляется пропуском.
Оно намеренно грубое и детерминированное, и проверяется здесь именно оно:

* пропуск объявляется только там, где соседние годы этот месяц снимали — иначе
  единственный июль с фотографиями сделал бы пропуском все остальные июли;
* «необычно мало» не срабатывает на маленьких числах: при медиане 3 кадра
  «меньше пятой части» состоит из шума целиком;
* кадры без действующей даты считаются отдельно, а не сваливаются в январь;
* отметка человека объясняет пропуск, но не убирает его из списка и не меняет
  чисел — иначе через год никто не вспомнит, почему строки нет.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import completeness, db
from photoorg.config import load, writable_dirs
from photoorg.review import ReviewError

from ..conftest import Client, serve

NOW = "2026-08-07T00:00:00+00:00"


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root)
    return root


@pytest.fixture
def config(project_dir: Path):
    value = load(project_dir / "config.toml", project_root=project_dir)
    for path in writable_dirs(value):
        path.mkdir(parents=True, exist_ok=True)
    return value


@pytest.fixture
def conn(config):
    connection = db.connect(config.storage.database)
    db.apply_migrations(connection)
    connection.execute(
        "INSERT INTO archive_roots (unc_path, read_only, created_at) "
        "VALUES ('\\\\\\\\host\\\\share', 1, ?)", (NOW,))
    connection.commit()
    yield connection
    connection.close()


def add(conn, month: str, count: int, *, folder: str | None = None,
        camera: str | None = None) -> None:
    """`count` кадров с действующей датой в месяце `ГГГГ-ММ`."""
    where = folder or month.replace("-", "\\")
    for index in range(count):
        rel_path = f"{where}\\IMG_{month}_{camera or ''}_{index}.jpg"
        cursor = conn.execute(
            "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, "
            "size, state, format, first_seen_at) "
            "VALUES (1, ?, ?, 1000, 'indexed', 'jpeg', ?)",
            (rel_path, rel_path.lower(), NOW))
        conn.execute(
            "INSERT INTO media_metadata (media_id, datetime_original, "
            "datetime_source, camera_model, updated_at) "
            "VALUES (?, ?, 'exif', ?, ?)",
            (int(cursor.lastrowid), f"{month}-15T12:00:00", camera, NOW))
    conn.commit()


def add_undated(conn, count: int = 1) -> None:
    for index in range(count):
        rel_path = f"без даты\\X{index}.jpg"
        conn.execute(
            "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, "
            "size, state, format, first_seen_at) "
            "VALUES (1, ?, ?, 1000, 'indexed', 'jpeg', ?)",
            (rel_path, rel_path.lower(), NOW))
    conn.commit()


def keys(items) -> set[str]:
    return {gap.key for gap in items}


# --- матрица ------------------------------------------------------------------

def test_matrix_counts_by_effective_month(conn):
    add(conn, "2020-07", 5)
    add(conn, "2020-08", 3)
    found = completeness.matrix(conn)
    assert found.cell(2020, 7) == 5
    assert found.cell(2020, 8) == 3
    assert found.year_total(2020) == 8
    assert found.total == 8


def test_undated_frames_are_counted_apart(conn):
    """«Дата неизвестна» — не «снято в январе»: иначе в январе был бы пик."""
    add(conn, "2020-07", 2)
    add_undated(conn, 4)
    found = completeness.matrix(conn)
    assert found.cell(2020, 1) == 0
    assert found.undated == 4
    assert found.total == 2


def test_years_between_the_extremes_are_present_even_when_empty(conn):
    add(conn, "2010-05", 1)
    add(conn, "2013-05", 1)
    assert completeness.matrix(conn).years == [2010, 2011, 2012, 2013]


def test_camera_filter_narrows_the_matrix(conn):
    add(conn, "2020-07", 4, camera="Canon")
    add(conn, "2020-07", 2, camera="Nokia")
    assert completeness.matrix(conn, camera="Canon").cell(2020, 7) == 4
    assert completeness.matrix(conn).cell(2020, 7) == 6


# --- пропуски -----------------------------------------------------------------

def test_empty_month_is_a_gap_when_neighbours_shot_it(conn):
    for year in (2018, 2019, 2021, 2022):
        add(conn, f"{year}-07", 40)
    add(conn, "2020-01", 5)          # год существует, но июля в нём нет

    found = completeness.gaps(conn, completeness.matrix(conn))
    assert "2020-07" in keys(found)
    gap = next(item for item in found if item.key == "2020-07")
    assert gap.kind == "empty"
    assert gap.expected == 40


def test_single_neighbour_is_not_enough(conn):
    """Один июль с фотографиями — это привычка, а не доказательство потери."""
    add(conn, "2019-07", 40)
    add(conn, "2020-01", 5)
    add(conn, "2021-01", 5)
    assert "2020-07" not in keys(completeness.gaps(conn, completeness.matrix(conn)))


def test_unusually_low_month_is_reported(conn):
    for year in (2018, 2019, 2021, 2022):
        add(conn, f"{year}-07", 50)
    add(conn, "2020-07", 3)

    gap = next(item for item in completeness.gaps(conn, completeness.matrix(conn))
               if item.key == "2020-07")
    assert gap.kind == "low"
    assert gap.count == 3


def test_small_numbers_do_not_produce_low_alarms(conn):
    """При медиане 3 «меньше пятой части» — это ноль или один: сигнал из шума."""
    for year in (2018, 2019, 2021, 2022):
        add(conn, f"{year}-07", 3)
    add(conn, "2020-07", 1)

    found = {gap.key: gap for gap in completeness.gaps(conn, completeness.matrix(conn))}
    assert "2020-07" not in found


def test_gap_names_the_folders_around_it(conn):
    for year in (2018, 2019, 2021, 2022):
        add(conn, f"{year}-07", 20, folder=f"{year}\\лето")
    add(conn, "2020-01", 5, folder="2020\\зима")
    add(conn, "2020-12", 5, folder="2020\\новый год")

    gap = next(item for item in completeness.gaps(conn, completeness.matrix(conn))
               if item.key == "2020-07")
    assert gap.before["folder"] == "2020\\зима"
    assert gap.after["folder"] == "2020\\новый год"


# --- отметки человека ---------------------------------------------------------

def test_note_explains_the_gap_without_hiding_it(conn):
    for year in (2018, 2019, 2021, 2022):
        add(conn, f"{year}-07", 20)
    add(conn, "2020-01", 5)

    completeness.add_note(conn, start_month="2020-05", end_month="2020-09",
                          note="камера в ремонте", author="тест")
    conn.commit()

    found = completeness.gaps(conn, completeness.matrix(conn))
    gap = next(item for item in found if item.key == "2020-07")
    assert gap.note == "камера в ремонте"
    # Отметка ничего не спрятала и не изменила чисел.
    assert gap.kind == "empty"
    assert gap.expected == 20


def test_note_demands_a_sane_period_and_a_reason(conn):
    with pytest.raises(ReviewError):
        completeness.add_note(conn, start_month="2020-13", end_month="2020-14",
                              note="что-то", author="тест")
    with pytest.raises(ReviewError):
        completeness.add_note(conn, start_month="2020-09", end_month="2020-05",
                              note="что-то", author="тест")
    with pytest.raises(ReviewError):
        completeness.add_note(conn, start_month="2020-05", end_month="2020-09",
                              note="   ", author="тест")


# --- интерфейс ----------------------------------------------------------------

@pytest.fixture
def server(config, conn):
    for year in (2018, 2019, 2021, 2022):
        add(conn, f"{year}-07", 20)
    add(conn, "2020-01", 5)
    conn.commit()
    yield from serve(config)


@pytest.fixture
def client(server) -> Client:
    handle = Client(server)
    handle.login()
    return handle


def test_page_shows_the_matrix_and_the_rule(client):
    status, _, payload = client.get("/calendar")
    text = payload.decode("utf-8")
    assert status == 200
    assert "Календарь полноты" in text
    assert "пусто, а обычно снимали" in text
    # Правило напечатано, а не спрятано: с ним можно спорить.
    assert "медианы соседей" in text


def test_note_is_added_and_removed_through_the_form(client, conn):
    status, _, _ = client.post("/calendar/note", {
        "start": "2020-05", "end": "2020-09", "note": "камера в ремонте"})
    assert status == 303
    rows = completeness.notes(conn)
    assert len(rows) == 1

    status, _, _ = client.post("/calendar/note", {"drop": str(rows[0]["id"])})
    assert status == 303
    assert completeness.notes(conn) == []


def test_broken_period_is_refused_with_an_explanation(client):
    status, _, payload = client.post("/calendar/note", {
        "start": "май", "end": "2020-09", "note": "что-то"})
    assert status == 400
    assert "ГГГГ-ММ" in payload.decode("utf-8")
