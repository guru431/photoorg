"""Серия — кадры одной камеры. Неизвестная камера одной не является.

`None == None` в Python истинно, и два кадра без модели камеры — сканы, файлы
без метаданных разных источников — при близких времени и хеше склеивались в
серию. Свёрнутая серия прячет из ленты всё, кроме лучшего кадра
(FINDINGS, 2026-10-17).
"""

from __future__ import annotations

import pytest

from photoorg import db
from photoorg import quality

PHASH = "f0f0f0f0f0f0f0f0"


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "catalog.sqlite3")
    db.apply_migrations(connection)
    connection.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                       "VALUES (1, 'X:\\архив', '2026-10-17')")
    yield connection
    connection.close()


def add(conn, media_id: int, camera: str | None, taken_at: str) -> None:
    rel_path = f"скан\\{media_id}.jpg"
    conn.execute(
        "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
        "state, first_seen_at, phash) VALUES (?, 1, ?, ?, 'indexed', "
        "'2026-10-17', ?)", (media_id, rel_path, rel_path.lower(), PHASH))
    conn.execute(
        "INSERT INTO media_metadata (media_id, camera_model, datetime_original, "
        "datetime_confidence, updated_at) VALUES (?, ?, ?, 'high', '2026-10-17')",
        (media_id, camera, taken_at))


def test_two_frames_without_a_camera_are_not_a_series(conn):
    add(conn, 1, None, "2005-07-01T10:00:00")
    add(conn, 2, None, "2005-07-01T10:00:02")
    conn.commit()

    assert quality.find_series(conn, window=60) == []


def test_the_same_known_camera_still_makes_a_series(conn):
    add(conn, 1, "Canon EOS 5D", "2005-07-01T10:00:00")
    add(conn, 2, "Canon EOS 5D", "2005-07-01T10:00:02")
    conn.commit()

    groups = quality.find_series(conn, window=60)
    assert [[row["id"] for row in group] for group in groups] == [[1, 2]]
