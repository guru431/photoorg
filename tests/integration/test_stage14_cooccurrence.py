r"""Кто попадал в кадр вместе: счётчики пар по событиям и годам.

Интерфейс отвечал на вопрос «где этот человек». Здесь проверяется ответ на
другой — «кто часто был вместе и когда это изменилось», — и три свойства,
каждое из которых легко нарушить незаметно:

* считаются **только подтверждённые** присвоения: пара, собранная из догадок
  системы, читалась бы как факт жизни;
* пара всегда в одном порядке, и кадр с двумя лицами одного человека считается
  один раз — иначе сумма по матрице удваивается;
* рядом с матрицей возвращается покрытие разметки: пустой результат у архива,
  где размечен процент кадров, говорит о разметке, а не о людях.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import cooccurrence, db
from photoorg.config import writable_dirs

from ..conftest import Client, seed_people, serve, write_config

NOW = "2026-08-09T00:00:00+00:00"


@pytest.fixture
def marked(tmp_path: Path):
    """Три человека, четыре кадра, известная раскладка совместных появлений.

    Аня и Борис вместе на трёх кадрах в двух событиях и двух годах; Аня и Оля —
    на одном; Борис и Оля — ни на одном. Плюс кадр, где Аня предположена, а не
    подтверждена, и кадр с двумя её лицами.
    """
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n",
                                         encoding="utf-8")
    archive = tmp_path / "archive"
    archive.mkdir()
    write_config(root / "config.toml", archive, root)
    from photoorg.config import load  # noqa: PLC0415

    config = load(root / "config.toml", project_root=root)
    for path in writable_dirs(config):
        path.mkdir(parents=True, exist_ok=True)

    conn = db.connect(config.storage.database)
    db.apply_migrations(conn)
    conn.execute("INSERT INTO archive_roots (unc_path, read_only, created_at) "
                 "VALUES (?, 1, ?)", (str(archive), NOW))
    seed_people(config, conn, [(number, name, f"P{number}", None, NOW, NOW)
                              for number, name in ((1, "Аня"), (2, "Борис"), (3, "Оля"))])

    frames = [
        (1, r"2020\Лето\IMG_1.jpg", "2020-07-01T10:00:00"),
        (2, r"2020\Лето\IMG_2.jpg", "2020-07-02T10:00:00"),
        (3, r"2021\Зима\IMG_3.jpg", "2021-01-05T10:00:00"),
        (4, r"2021\Зима\IMG_4.jpg", "2021-01-06T10:00:00"),
    ]
    for media_id, rel, taken in frames:
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, "
            "rel_path_key, size, state, format, first_seen_at) "
            "VALUES (?,1,?,?,1000,'indexed','jpeg',?)",
            (media_id, rel, rel.lower(), NOW))
        conn.execute(
            "INSERT INTO media_metadata (media_id, datetime_original, "
            "datetime_source, datetime_confidence, updated_at) "
            "VALUES (?,?,'exif','high',?)", (media_id, taken, NOW))

    #: (кадр, человек, статус, геометрия рамки). Решение человека держится за
    #: геометрию, а не за id лица: `face_id` обнуляется пересчётом детекции.
    decisions = [
        (1, 1, "confirmed", "a"), (1, 2, "confirmed", "b"),
        (2, 1, "confirmed", "a"), (2, 2, "confirmed", "b"),
        (3, 1, "confirmed", "a"), (3, 2, "confirmed", "b"),
        # Второе лицо Ани на том же кадре: отражение или фото в кадре.
        (3, 1, "confirmed", "c"),
        (4, 1, "confirmed", "a"), (4, 3, "confirmed", "b"),
        # Предположение, а не решение человека: в матрицу не входит.
        (4, 2, "suggested", "c"),
    ]
    for media_id, person_id, status, geom in decisions:
        conn.execute(
            "INSERT INTO face_assignments (media_id, geom_key, person_id, "
            "person_key, status, source, author, created_at, updated_at) "
            "VALUES (?,?,?,?,?,'manual','test',?,?)",
            (media_id, geom, person_id, person_id, status, NOW, NOW))
    conn.commit()
    yield {"config": config, "conn": conn, "root": root}
    conn.close()


def pair_of(rows, first: int, second: int) -> dict | None:
    for row in rows:
        if (row["first_id"], row["second_id"]) == (first, second):
            return row
    return None


def test_only_confirmed_assignments_build_the_matrix(marked):
    rows = cooccurrence.pairs(marked["conn"])
    assert pair_of(rows, 2, 3) is None, "предположение попало в матрицу"


def test_a_pair_counts_frames_events_and_years(marked):
    rows = cooccurrence.pairs(marked["conn"])
    anya_egor = pair_of(rows, 1, 2)
    assert anya_egor["media"] == 3
    assert anya_egor["events"] == 2
    assert (anya_egor["first_year"], anya_egor["last_year"]) == ("2020", "2021")


def test_two_faces_of_one_person_do_not_double_the_frame(marked):
    """Отражение или фотография в кадре не делает встречу двумя встречами."""
    assert pair_of(cooccurrence.pairs(marked["conn"]), 1, 2)["media"] == 3


def test_the_pair_has_one_order_only(marked):
    conn = marked["conn"]
    assert cooccurrence.summary(conn, 2, 1) == cooccurrence.summary(conn, 1, 2)
    assert cooccurrence.summary(conn, 2, 1)["first_id"] == 1


def test_the_pair_page_warns_when_its_event_list_is_truncated(client, marked):
    conn = marked["conn"]
    for media_id in range(10, 210):
        path = f"synthetic\\event-{media_id}\\frame.jpg"
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
            "state, first_seen_at) VALUES (?,1,?,?,'indexed',?)", (media_id, path, path, NOW))
        conn.executemany(
            "INSERT INTO face_assignments (media_id, geom_key, person_id, person_key, "
            "status, source, author, created_at, updated_at) "
            "VALUES (?,?,?,?, 'confirmed','manual','test',?,?)",
            [(media_id, str(person), person, person, NOW, NOW) for person in (1, 2)])
    conn.commit()
    found = cooccurrence.summary(conn, 1, 2)
    assert len(found["events"]) == 200 and found.get("events_truncated")
    status, _, page = client.get("/together/1-2")
    assert status == 200
    assert "Показаны первые 200 событий." in page.decode("utf-8")


def test_a_threshold_hides_the_single_meeting(marked):
    rows = cooccurrence.pairs(marked["conn"], min_media=2)
    assert pair_of(rows, 1, 3) is None
    assert pair_of(rows, 1, 2) is not None


def test_the_timeline_is_by_year_without_smoothing(marked):
    years = cooccurrence.pair_years(marked["conn"], 1, 2)
    assert [(row["year"], row["media"]) for row in years] == [("2020", 2),
                                                              ("2021", 1)]


def test_an_undated_frame_still_counts_as_a_meeting(marked):
    """Недатированный кадр — по-прежнему встреча: пара из него не исчезает.

    Два подтверждённых человека в кадре без действующей даты обязаны дать пару,
    иначе интерфейс занижал бы покрытие разметки. Неизвестен у такого кадра
    только год: в `media_effective_dates` строка есть у каждого кадра, а
    отсутствие даты — это `effective_at IS NULL` (FINDINGS-archive 2026-09-20).
    """
    conn = marked["conn"]
    rel = r"сканы\без-даты.jpg"
    conn.execute(
        "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
        "size, state, format, first_seen_at) "
        "VALUES (5,1,?,?,1000,'indexed','jpeg',?)", (rel, rel.lower(), NOW))
    for person_id, geom in ((2, "a"), (3, "b")):
        conn.execute(
            "INSERT INTO face_assignments (media_id, geom_key, person_id, "
            "person_key, status, source, author, created_at, updated_at) "
            "VALUES (5,?,?,?,'confirmed','manual','test',?,?)",
            (geom, person_id, person_id, NOW, NOW))
    conn.commit()

    egor_olya = pair_of(cooccurrence.pairs(conn), 2, 3)
    assert egor_olya is not None, "недатированный кадр удалил саму пару"
    assert egor_olya["media"] == 1 and egor_olya["events"] == 1
    assert egor_olya["undated"] == 1

    found = cooccurrence.summary(conn, 2, 3)
    assert found["media"] == 1 and found["undated"] == 1
    assert [row["year"] for row in found["years"]] == [None]


def test_events_carry_a_key_for_the_gallery_link(marked):
    """Ключ считается тем же способом, что и во всём остальном коде: `lower()`
    SQLite работает только с ASCII и оставил бы `2020\\Лето` с заглавной."""
    from photoorg.review import folder_key                       # noqa: PLC0415

    events = cooccurrence.pair_events(marked["conn"], 1, 2)
    assert [row["rel_dir"] for row in events] == [r"2020\Лето", r"2021\Зима"]
    assert all(row["rel_dir_key"] == folder_key(row["rel_dir"])
               for row in events)


def test_coverage_is_returned_beside_the_matrix(marked):
    """Пустая матрица говорит о разметке, а не о людях — и это обязано быть видно."""
    found = cooccurrence.coverage(marked["conn"])
    assert found["indexed"] == 4
    assert found["marked"] == 4
    assert found["people"] == 3
    assert found["share"] == 1.0


def test_names_come_from_the_projection_and_unknown_ids_survive(marked):
    found = cooccurrence.names(marked["conn"], (1, 3, 99))
    assert found[1] == "Аня" and found[3] == "Оля"
    assert found[99] == "#99"


# --- страница -----------------------------------------------------------------

@pytest.fixture
def client(marked):
    marked["conn"].commit()
    for server in serve(marked["config"]):
        session = Client(server)
        session.login()
        yield session


def test_the_page_lists_pairs_and_names_the_coverage(client):
    status, _, payload = client.get("/together")
    assert status == 200
    text = payload.decode("utf-8")
    assert "Аня" in text and "Борис" in text
    assert "размечено" in text.lower()


def test_the_pair_page_shows_years_and_links_to_the_gallery(client):
    status, _, payload = client.get("/together/1-2")
    assert status == 200
    text = payload.decode("utf-8")
    assert "2020" in text and "2021" in text
    assert "/gallery?person=1" in text or "person=1" in text


def test_the_cli_prints_coverage_before_the_pairs(marked, capsys):
    """Пустая таблица говорит о разметке — увидеть это нужно до таблицы."""
    from photoorg import cli                                     # noqa: PLC0415

    marked["conn"].commit()
    assert cli.main(["--config", str(marked["root"] / "config.toml"), "--quiet",
                     "together"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert out.index("Размечено кадров") < out.index("Аня")


def test_the_page_says_undated_instead_of_hiding_the_pair(marked):
    """Кадр без даты виден на странице как «без даты», а не исчезает."""
    conn = marked["conn"]
    rel = r"сканы\без-даты.jpg"
    conn.execute(
        "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
        "size, state, format, first_seen_at) "
        "VALUES (5,1,?,?,1000,'indexed','jpeg',?)", (rel, rel.lower(), NOW))
    for person_id, geom in ((2, "a"), (3, "b")):
        conn.execute(
            "INSERT INTO face_assignments (media_id, geom_key, person_id, "
            "person_key, status, source, author, created_at, updated_at) "
            "VALUES (5,?,?,?,'confirmed','manual','test',?,?)",
            (geom, person_id, person_id, NOW, NOW))
    conn.commit()

    for server in serve(marked["config"]):
        session = Client(server)
        session.login()
        status, _, payload = session.get("/together/2-3")
        assert status == 200
        text = payload.decode("utf-8")
        assert "без даты" in text
        assert "Общих кадров: <b>1</b>" in text


def test_an_unknown_pair_is_not_an_error(client):
    status, _, payload = client.get("/together/1-99")
    assert status == 200
    assert "0" in payload.decode("utf-8")
