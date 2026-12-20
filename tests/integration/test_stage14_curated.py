r"""Курируемое событие: граница поверх папок, а не вместо них.

Проверяется то, ради чего слой и заведён, и то, чем он опасен:

* состав держится ключами папок, поэтому кадр, добавленный туда позже, попадает
  в событие сам — список кадров отставал бы от архива с первого импорта;
* оригиналы и сами папки не трогаются ни при создании, ни при удалении;
* событие из одной папки — отказ: это и есть папка, и слой ей ничего не даёт;
* решение записывается в журнал: через год «поездка» без объяснения не
  отличается от каталога.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import curated, db
from photoorg.config import load, writable_dirs
from photoorg.review import ReviewError

from ..conftest import Client, serve, write_config

NOW = "2026-08-09T00:00:00+00:00"
CAMERA_DIR = r"2019\Крым"
PHONE_DIR = r"2019\Крым (телефон)"


@pytest.fixture
def split_trip(tmp_path: Path):
    """Одна поездка, снятая на два аппарата и лежащая в двух папках."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n",
                                         encoding="utf-8")
    archive = tmp_path / "archive"
    archive.mkdir()
    write_config(root / "config.toml", archive, root)
    config = load(root / "config.toml", project_root=root)
    for path in writable_dirs(config):
        path.mkdir(parents=True, exist_ok=True)

    conn = db.connect(config.storage.database)
    db.apply_migrations(conn)
    conn.execute("INSERT INTO archive_roots (unc_path, read_only, created_at) "
                 "VALUES (?, 1, ?)", (str(archive), NOW))
    frames = [(1, CAMERA_DIR), (2, CAMERA_DIR), (3, PHONE_DIR),
              (4, r"2019\Дача")]
    for media_id, folder in frames:
        rel = f"{folder}\\IMG_{media_id}.jpg"
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, "
            "rel_path_key, size, state, format, first_seen_at) "
            "VALUES (?,1,?,?,1000,'indexed','jpeg',?)",
            (media_id, rel, rel.lower(), NOW))
        conn.execute(
            "INSERT INTO media_metadata (media_id, datetime_original, "
            "datetime_source, datetime_confidence, updated_at) "
            "VALUES (?,?,'exif','high',?)",
            (media_id, f"2019-08-0{media_id}T12:00:00", NOW))
    conn.commit()
    yield {"config": config, "conn": conn, "root": root}
    conn.close()


def make(conn, folders=(CAMERA_DIR, PHONE_DIR), **kwargs) -> int:
    conn.execute("BEGIN IMMEDIATE")
    event_id = curated.create(conn, kwargs.pop("title", "Крым 2019"), folders,
                              **kwargs)
    conn.commit()
    return event_id


def test_two_folders_become_one_event(split_trip):
    conn = split_trip["conn"]
    event_id = make(conn, reason="снимали на камеру и телефон")
    found = curated.event(conn, event_id)
    assert [item["rel_dir"] for item in found["members"]] == [CAMERA_DIR, PHONE_DIR]
    assert [row["id"] for row in curated.media_of(conn, event_id)] == [1, 2, 3]


def test_a_frame_added_later_joins_the_event_by_itself(split_trip):
    """Состав держится путём: список кадров отставал бы с первого импорта."""
    conn = split_trip["conn"]
    event_id = make(conn)
    rel = f"{PHONE_DIR}\\IMG_9.jpg"
    conn.execute(
        "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
        "size, state, format, first_seen_at) "
        "VALUES (9,1,?,?,1000,'indexed','jpeg',?)", (rel, rel.lower(), NOW))
    conn.execute(
        "INSERT INTO media_metadata (media_id, datetime_original, "
        "datetime_source, datetime_confidence, updated_at) "
        "VALUES (9,'2019-08-09T12:00:00','exif','high',?)", (NOW,))
    conn.commit()
    assert 9 in [row["id"] for row in curated.media_of(conn, event_id)]


def test_a_single_folder_is_refused(split_trip):
    conn = split_trip["conn"]
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(ReviewError, match="минимум"):
        curated.create(conn, "Крым", [CAMERA_DIR])
    with pytest.raises(ReviewError, match="минимум"):
        # Та же папка дважды — по-прежнему одна папка.
        curated.create(conn, "Крым", [CAMERA_DIR, CAMERA_DIR.lower()])
    conn.rollback()


def test_an_event_without_a_title_is_refused(split_trip):
    conn = split_trip["conn"]
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(ReviewError, match="название"):
        curated.create(conn, "   ", [CAMERA_DIR, PHONE_DIR])
    conn.rollback()


def test_the_decision_reaches_the_audit_log(split_trip):
    conn = split_trip["conn"]
    event_id = make(conn)
    row = conn.execute(
        "SELECT action, new_value FROM audit_log WHERE object_type = "
        "'curated_event' AND object_id = ?", (event_id,)).fetchone()
    assert row["action"] == "curated-create"
    assert "2 папок" in row["new_value"]


def test_removing_the_event_leaves_the_frames_alone(split_trip):
    conn = split_trip["conn"]
    event_id = make(conn)
    conn.execute("BEGIN IMMEDIATE")
    assert curated.drop(conn, event_id) is True
    conn.commit()
    assert curated.event(conn, event_id) is None
    assert conn.execute("SELECT COUNT(*) AS n FROM media_files "
                        "WHERE state = 'indexed'").fetchone()["n"] == 4


def test_a_sibling_folder_with_the_same_prefix_stays_out(split_trip):
    """`Крым` не захватывает `Крым (телефон)2`: ключ кончается разделителем."""
    conn = split_trip["conn"]
    rel = r"2019\Крым2\IMG_7.jpg"
    conn.execute(
        "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
        "size, state, format, first_seen_at) "
        "VALUES (7,1,?,?,1000,'indexed','jpeg',?)", (rel, rel.lower(), NOW))
    conn.commit()
    event_id = make(conn)
    assert 7 not in [row["id"] for row in curated.media_of(conn, event_id)]


def test_an_undated_frame_belongs_to_the_event(split_trip):
    """Событие — граница поверх папок, а не интервал времени.

    Кадры без даты — сканы и кадры без EXIF, то есть ровно те, ради которых
    границу и проводят, — остаются в событии и идут в конце списка. Прежнее
    объяснение «INNER JOIN выбрасывал их» неверно: в `media_effective_dates`
    строка есть у каждого кадра (FINDINGS-archive 2026-09-20).
    """
    conn = split_trip["conn"]
    rel = f"{PHONE_DIR}\\скан.jpg"
    conn.execute(
        "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
        "size, state, format, first_seen_at) "
        "VALUES (8,1,?,?,1000,'indexed','jpeg',?)", (rel, rel.lower(), NOW))
    conn.commit()
    event_id = make(conn)
    rows = curated.media_of(conn, event_id)
    assert 8 in [row["id"] for row in rows]
    assert rows[-1]["id"] == 8, "кадр без даты идёт в конце, а не в начале"


def test_a_folder_belongs_to_one_event_only(split_trip):
    """Двойное членство делало событие кадра и событие папки разными ответами."""
    conn = split_trip["conn"]
    make(conn)
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(ReviewError, match="пересекается с событием"):
        curated.create(conn, "Крым, вторая версия", [PHONE_DIR, r"2019\Дача"])
    conn.rollback()
    assert len(curated.events(conn)) == 1


def test_folders_of_one_event_may_not_nest(split_trip):
    """Состав считается по префиксу, поэтому `trip` и `trip\\day1` — одна папка.

    Проверка на точное равенство пропускала такой набор, и один кадр попадал в
    два события сразу (воспроизведение 2026-08-09).
    """
    conn = split_trip["conn"]
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(ReviewError, match="вложены одна в другую"):
        curated.create(conn, "Крым целиком",
                       [r"2019\Крым (телефон)", r"2019\Крым (телефон)\день1"])
    conn.rollback()


def test_a_nested_folder_of_another_event_is_refused(split_trip):
    """Вложенная папка занята так же, как и сама папка события."""
    conn = split_trip["conn"]
    make(conn)
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(ReviewError, match="пересекается с событием"):
        curated.create(conn, "Один день Крыма",
                       [PHONE_DIR + r"\день1", r"2019\Дача"])
    conn.rollback()
    assert len(curated.events(conn)) == 1


def test_a_folder_knows_its_curated_event(split_trip):
    conn = split_trip["conn"]
    make(conn)
    assert curated.event_of_folder(conn, PHONE_DIR)["title"] == "Крым 2019"
    assert curated.event_of_folder(conn, r"2019\Дача") is None


def test_a_nested_folder_knows_the_event_that_holds_its_frames(split_trip):
    """Состав — по префиксу, и ответ «чья это папка» обязан считать так же.

    `media_of` включает кадры `Крым (телефон)\\день1` в событие, а поиск точным
    равенством ключа отвечал для этой папки «не входит»: два ответа на один
    вопрос (FINDINGS, 2026-10-25). Соседняя `Крым (телефон)2` — не вложенная.
    """
    conn = split_trip["conn"]
    make(conn)
    assert curated.event_of_folder(conn, PHONE_DIR + r"\день1")["title"] == "Крым 2019"
    assert curated.event_of_folder(conn, PHONE_DIR + "2") is None
    assert curated.event_of_folder(conn, "2019") is None


def test_the_page_creates_and_shows_the_event(split_trip):
    split_trip["conn"].commit()
    for server in serve(split_trip["config"]):
        client = Client(server)
        client.login()
        status, headers, _ = client.post(
            "/curated/create",
            {"title": "Крым 2019", "reason": "две камеры",
             "folders": f"{CAMERA_DIR}\n{PHONE_DIR}"})
        assert status in (302, 303), status

        status, _, payload = client.get("/curated")
        assert status == 200
        assert "Крым 2019" in payload.decode("utf-8")

        status, _, payload = client.get("/curated/1")
        text = payload.decode("utf-8")
        assert status == 200
        assert CAMERA_DIR in text and PHONE_DIR in text
        assert "две камеры" in text


def test_the_page_refuses_a_single_folder(split_trip):
    split_trip["conn"].commit()
    for server in serve(split_trip["config"]):
        client = Client(server)
        client.login()
        status, _, payload = client.post(
            "/curated/create", {"title": "Крым", "folders": CAMERA_DIR})
        assert status == 409
        assert "минимум" in payload.decode("utf-8")
