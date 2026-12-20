"""Публикация прототипов в справочник: ключ идемпотентности.

Ключ строился из одной геометрии рамки. Два кадра одного человека с той же
квантованной рамкой — копия файла, штатив, серия — давали один ключ, и
`ON CONFLICT DO UPDATE` молча заменял первый эталон вторым.
"""

from __future__ import annotations

from contextlib import closing

import numpy as np
import pytest

from photoorg import db, directory
from photoorg.faces import identity, suggest

BOX = (0.1, 0.1, 0.15, 0.15)
NOW = "2026-10-25T00:00:00+00:00"


def test_blank_alias_uses_the_next_available_alias(tmp_path):
    with closing(directory.connect(tmp_path / "directory.sqlite3")) as conn:
        first = directory.add_person(conn, " Анна ", alias=" \t ")
        second = directory.add_person(conn, "Борис", alias="\t")
        assert directory.person(conn, first)["name"] == "Анна"
        assert directory.person(conn, first)["alias"] == "P01"
        assert directory.person(conn, second)["alias"] == "P02"


@pytest.fixture
def archive():
    conn = db.connect(":memory:")
    db.apply_migrations(conn)
    conn.execute("INSERT INTO archive_roots (unc_path, created_at) VALUES ('\\\\h\\s', ?)",
                 (NOW,))
    conn.execute("INSERT INTO analysis_runs (stage, app_version, started_at) "
                 "VALUES ('faces', '0', ?)", (NOW,))
    conn.execute("INSERT INTO people (id, name, alias, created_at, updated_at) "
                 "VALUES (1, 'Анна', 'P01', ?, ?)", (NOW, NOW))
    yield conn
    conn.close()


def add_prototype(conn, rel_path: str, seed: int) -> int:
    media_id = conn.execute(
        "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, state, "
        "first_seen_at) VALUES (1, ?, ?, 'indexed', ?)",
        (rel_path, rel_path.lower(), NOW)).lastrowid
    face_id = conn.execute(
        "INSERT INTO face_detections (media_id, analysis_run_id, ordinal, bbox_x, "
        "bbox_y, bbox_w, bbox_h, landmarks, det_score, quality_bin, created_at) "
        "VALUES (?, 1, 0, ?, ?, ?, ?, '[]', 0.9, ?, ?)",
        (media_id, *BOX, identity.BIN_HIGH, NOW)).lastrowid
    vector = np.zeros(8, dtype=np.float32)
    vector[seed] = 1.0
    conn.execute(
        "INSERT INTO face_embeddings (face_id, vector, dim, model_name, model_sha256, "
        "preprocessing_id) VALUES (?, ?, 8, 'm.onnx', ?, 'p')",
        (face_id, vector.tobytes(), "0" * 64))
    conn.execute(
        "INSERT INTO person_prototypes (person_id, face_id, interval_start, "
        "interval_end, origin, analysis_run_id, created_at) "
        "VALUES (1, ?, 2020, 2022, 'manual', 1, ?)", (face_id, NOW))
    return media_id


def published(handle) -> list:
    return [(row["source_key"], row["vector"]) for row in handle.execute(
        "SELECT source_key, vector FROM directory_prototypes ORDER BY source_key")]


def test_reassigning_the_same_box_removes_the_old_person_from_publication(tmp_path, archive):
    add_prototype(archive, "frame.jpg", 1)
    handle = directory.connect(tmp_path / "directory.sqlite3")
    try:
        assert directory.add_person(handle, "Анна") == 1
        assert directory.add_person(handle, "Борис") == 2
        handle.execute("UPDATE directory_people SET created_at = ? WHERE id = 1", (NOW,))
        directory.project(handle, archive)
        assert directory.publish(handle, archive, "main") == 1
        assert directory.publish(handle, archive, "other") == 1
        archive.execute("UPDATE person_prototypes SET person_id = 2")
        for _ in range(2):
            assert directory.publish(handle, archive, "main") == 1
            rows = handle.execute("SELECT origin_archive, person_id FROM directory_prototypes "
                                  "ORDER BY origin_archive").fetchall()
            assert [tuple(row) for row in rows] == [("main", 2), ("other", 1)]
    finally:
        handle.close()


@pytest.mark.parametrize("stage", ["publish", "project", "refresh_cache"])
def test_sync_failure_releases_both_transactions(tmp_path, archive, monkeypatch, stage):
    add_prototype(archive, "2020\\a.jpg", 1)
    archive.commit()
    location = tmp_path / "people.sqlite3"
    handle = directory.connect(location)
    author = directory.add_person(handle, "Анна", alias="P01")
    handle.execute("UPDATE directory_people SET created_at = ? WHERE id = ?", (NOW, author))
    handle.commit()
    operation = getattr(directory, stage)

    def failed(*args, **kwargs):
        operation(*args, **kwargs)
        raise RuntimeError("sync failed")

    monkeypatch.setattr(directory, stage, failed)
    try:
        with pytest.raises(RuntimeError, match="sync failed"):
            suggest.sync_directory(archive, archive_id="main", directory=handle)
        assert not handle.in_transaction
        assert not archive.in_transaction
        assert published(handle) == []
        other = directory.connect(location)
        try:
            other.execute("PRAGMA busy_timeout = 50")
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        finally:
            other.close()
        monkeypatch.setattr(directory, stage, operation)
        assert suggest.sync_directory(archive, archive_id="main", directory=handle) == (1, 0)
        assert len(published(handle)) == 1
    finally:
        handle.close()


def test_two_frames_with_one_box_stay_two_prototypes(tmp_path, archive):
    add_prototype(archive, "2020\\a\\1.jpg", 1)
    add_prototype(archive, "2020\\a\\2.jpg", 2)
    handle = directory.connect(tmp_path / "people.sqlite3")
    try:
        directory.add_person(handle, "Анна")
        assert directory.publish(handle, archive, "main") == 2
        rows = published(handle)
        assert len(rows) == 2
        assert len({vector for _, vector in rows}) == 2, "эталон заменён другим"
        # Повтор идемпотентен: те же два, а не четыре.
        directory.publish(handle, archive, "main")
        assert published(handle) == rows
    finally:
        handle.close()


def test_keys_of_the_old_format_are_replaced_without_duplicates(tmp_path, archive):
    """В рабочем справочнике лежат ключи прежнего формата — без `media_id`.
    Первая же публикация после обновления обязана заменить их, а не оставить
    рядом с новыми второй копией той же биометрии."""
    add_prototype(archive, "2020\\a\\1.jpg", 1)
    handle = directory.connect(tmp_path / "people.sqlite3")
    try:
        directory.add_person(handle, "Анна")
        handle.execute(
            "INSERT INTO directory_prototypes (person_id, vector, dim, model_name, "
            "model_sha256, preprocessing_id, interval_start, interval_end, origin, "
            "origin_archive, source_key, created_at) "
            "VALUES (1, x'00', 8, 'm.onnx', ?, 'p', 2020, 2022, 'manual', 'main', ?, ?)",
            ("0" * 64, identity.geom_key(*BOX), NOW))
        directory.publish(handle, archive, "main")
        keys = [key for key, _ in published(handle)]
        assert keys == [f"1:{identity.geom_key(*BOX)}"]
    finally:
        handle.close()


def test_publishing_more_keys_than_the_sqlite_variable_limit(tmp_path, archive):
    import sqlite3

    for index in range(18):
        add_prototype(archive, f"2020\\a\\{index}.jpg", index % 8)
    handle = directory.connect(tmp_path / "people.sqlite3")
    try:
        directory.add_person(handle, "Анна")
        handle.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 16)
        assert directory.publish(handle, archive, "main") == 18
        assert len(published(handle)) == 18
        archive.execute("DELETE FROM person_prototypes WHERE id > 16")
        assert directory.publish(handle, archive, "main") == 16
        assert len(published(handle)) == 16
    finally:
        handle.close()
