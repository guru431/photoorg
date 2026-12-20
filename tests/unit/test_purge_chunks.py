"""`purge derived --deleted` при числе удалённых кадров выше предела SQLite.

Без `media_ids` очистка берёт каждый кадр, когда-либо ушедший в `deleted`, а
строки `media_files` не удаляются никогда. Список id уходил в запросы одним
IN-списком, и выше предела переменных SQLite (32 766 в сборке Python для
Windows) команда падала `too many SQL variables` (ревью 2026-10-25).

Предел воспроизводится не тридцатью тысячами строк, а `setlimit` на
соединении: те же запросы, та же ошибка, доли секунды.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from photoorg import db, purge
from photoorg.media import cache, packstore

FRAMES = 30
LIMIT = 10
NOW = "2026-10-25T00:00:00+00:00"


def catalog(path):
    conn = db.connect(path)
    db.apply_migrations(conn)
    conn.execute(
        "INSERT INTO archive_roots (unc_path, read_only, created_at) "
        "VALUES ('\\\\host\\share', 1, ?)", (NOW,))
    conn.execute(
        "INSERT INTO analysis_runs (id, stage, app_version, started_at, status) "
        "VALUES (1, 'thumbnails', '0.1.0', ?, 'completed')", (NOW,))
    for number in range(1, FRAMES + 1):
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
            "state, first_seen_at) VALUES (?, 1, ?, ?, 'deleted', ?)",
            (number, f"a\\{number}.jpg", f"a\\{number}.jpg", NOW))
        conn.execute(
            "INSERT INTO media_derivatives (media_id, analysis_run_id, "
            "pipeline_version, cache_key, preview_state, updated_at) "
            "VALUES (?, 1, 'p1', ?, 'done', ?)",
            (number, f"aa/{number:08d}.jpg", NOW))
        conn.execute(
            "INSERT INTO face_detections (id, media_id, analysis_run_id, ordinal, "
            "bbox_x, bbox_y, bbox_w, bbox_h, landmarks, det_score, quality_bin, "
            "crop_key, created_at) VALUES (?, ?, 1, 0, 0, 0, 1, 1, '[]', 0.9, "
            "'high', ?, ?)", (number, number, f"cc/{number:08d}.jpg", NOW))
        conn.execute(
            "INSERT INTO face_embeddings (face_id, vector, dim, model_name, "
            "model_sha256, preprocessing_id) VALUES (?, x'00', 1, 'm', 's', 'p')",
            (number,))
    conn.commit()
    # Предел ниже числа кадров, порция — ниже предела.
    conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, LIMIT)
    return conn


def test_dry_run_counts_every_frame_above_the_variable_limit(config, tmp_path,
                                                             monkeypatch):
    monkeypatch.setattr(purge, "CHUNK", 4)
    conn = catalog(tmp_path / "catalog.sqlite3")
    try:
        result = purge.deleted(config, conn, dry_run=True)
    finally:
        conn.close()

    assert result.media == FRAMES
    assert result.derivative_rows == FRAMES
    assert result.faces == FRAMES


@pytest.mark.parametrize("embeddings", [False, True])
def test_full_cleanup_matches_the_plan_and_releases_container_files(config, embeddings):
    conn = catalog(config.storage.database)
    conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 100)
    packed = packstore.attach(config, writable=True)
    objects = [(cache.KIND_THUMBNAILS, "aa/00000001.jpg"),
               (cache.KIND_FACE_CROPS, "cc/00000001.jpg")]
    try:
        for kind, key in objects:
            packed.add_many(kind, [(key, b"fixture")])
            assert packed.read(kind, key) == b"fixture"
        plan = purge.everything(config, conn, dry_run=True, embeddings=embeddings)
        assert plan.packed_files == plan.packed_objects == 2
        assert plan.packed_bytes > 0
        assert (plan.faces, plan.embeddings) == ((FRAMES, FRAMES) if embeddings else (0, 0))
        assert all(packed.has(kind, key) for kind, key in objects)

        result = purge.everything(config, conn, embeddings=embeddings)
        assert all(packed.has(kind, key) for kind, key in objects)
        conn.commit()
        purge.finalize(config, conn, result)
        assert not result.failed
        assert (result.packed_files, result.packed_bytes) == (plan.packed_files, plan.packed_bytes)
        assert (result.faces, result.embeddings) == (plan.faces, plan.embeddings)
        assert not list(packstore.packs_root(config.storage.cache).glob("*.pack"))
    finally:
        cache.forget_store(packed)
        packed.close()
        conn.close()
    packed = packstore.attach(config)
    try:
        assert not any(packed.has(kind, key) or packed.read(kind, key) for kind, key in objects)
    finally:
        cache.forget_store(packed)
        packed.close()


def test_deleted_frame_with_only_a_geo_candidate_is_purged_once(config, tmp_path):
    conn = catalog(tmp_path / "catalog.sqlite3")
    try:
        conn.execute("DELETE FROM media_derivatives")
        conn.execute("DELETE FROM face_detections")
        conn.execute(
            "INSERT INTO geo_candidates (media_id, analysis_run_id, latitude, longitude,"
            " uncertainty_m, method, status, created_at) "
            "VALUES (1, 1, 1, 2, 10, 'nearest', 'suggested', 'now')")
        conn.commit()
        plan = purge.deleted(config, conn, dry_run=True)
        assert plan.media == plan.geo_candidates == 1
        applied = purge.deleted(config, conn)
        conn.commit()
        assert applied.media == applied.geo_candidates == 1
        assert purge.deleted(config, conn, dry_run=True).media == 0
    finally:
        conn.close()


def test_cache_key_migration_indexes_a_populated_catalog(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:38])
        conn = catalog(tmp_path / "previous.sqlite3")
    try:
        assert db.schema_version(conn) == 38
        with monkeypatch.context() as patch:
            patch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:39])
            applied = db.apply_migrations(conn)
        assert [item.version for item in applied] == [39]
        for table, field, key in (
            ("media_derivatives", "cache_key", "aa/00000001.jpg"),
            ("face_detections", "crop_key", "cc/00000001.jpg"),
        ):
            query = f"SELECT {field} FROM {table} WHERE {field} = ?"
            assert conn.execute(query, (key,)).fetchone()[0] == key
            explain = conn.execute(f"EXPLAIN QUERY PLAN {query}", (key,)).fetchone()[-1]
            assert f"idx_{table}_{field}" in explain
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


@pytest.mark.parametrize("with_vectors", [True, False])
def test_dry_run_matches_matrix_cleanup_without_writing(config, tmp_path, monkeypatch,
                                                        with_vectors):
    monkeypatch.setattr(purge, "CHUNK", 4)
    conn = catalog(tmp_path / "catalog.sqlite3")
    if not with_vectors:
        conn.execute("DELETE FROM face_embeddings")
        conn.commit()
    root = cache.embeddings_root(config.storage.cache)
    root.mkdir(parents=True, exist_ok=True)
    matrix = root / "vectors-test.npy"
    matrix.write_bytes(b"biometrics")
    pending = root / "vectors-old.npy"
    pending.write_bytes(b"old biometrics")
    cache.enqueue_deletion(conn, cache.KIND_EMBEDDINGS, pending.name, reason="test")
    conn.commit()
    try:
        before = conn.total_changes
        preview = purge.deleted(config, conn, dry_run=True)
        assert conn.total_changes == before and not conn.in_transaction
        assert matrix.exists() and pending.exists()
        actual = purge.deleted(config, conn)
        conn.commit()
        purge.finalize(config, conn, actual)
        assert preview.embeddings == actual.embeddings == (FRAMES if with_vectors else 0)
        assert preview.embedding_cache == actual.embedding_cache == (2 if with_vectors else 1)
        assert preview.requested == actual.requested
        assert matrix.exists() is not with_vectors
        assert not pending.exists()
    finally:
        conn.close()


def test_purge_removes_the_rows_of_every_frame_above_the_variable_limit(
        config, tmp_path, monkeypatch):
    monkeypatch.setattr(purge, "CHUNK", 4)
    conn = catalog(tmp_path / "catalog.sqlite3")
    try:
        conn.execute("BEGIN IMMEDIATE")
        result = purge.deleted(config, conn)
        conn.commit()
        purge.finalize(config, conn, result)
        left = {table: conn.execute(f"SELECT COUNT(*) AS n FROM {table}")
                .fetchone()["n"] for table in
                ("media_derivatives", "face_detections", "face_embeddings")}
        frames = conn.execute("SELECT COUNT(*) AS n FROM media_files").fetchone()["n"]
    finally:
        conn.close()

    assert result.failed == []
    assert result.derivative_rows == FRAMES
    assert result.faces == FRAMES and result.embeddings == FRAMES
    assert left == {"media_derivatives": 0, "face_detections": 0,
                    "face_embeddings": 0}
    assert frames == FRAMES, "строки кадров остаются: меняется только производное"


def test_second_purge_finds_nothing_and_keeps_the_embedding_matrix(
        config, tmp_path, monkeypatch):
    """Очищенный кадр второй раз не обрабатывается (2026-10-25).

    Строки `deleted` вечны, и каждый запуск снова брал их все: отчёт считал их
    обработанными, а матрица эмбеддингов стиралась без единого удалённого
    вектора.
    """
    monkeypatch.setattr(purge, "CHUNK", 4)
    conn = catalog(tmp_path / "catalog.sqlite3")
    try:
        conn.execute("BEGIN IMMEDIATE")
        first = purge.deleted(config, conn)
        conn.commit()
        purge.finalize(config, conn, first)
        matrix = cache.embeddings_root(config.storage.cache) / "vectors.npy"
        matrix.parent.mkdir(parents=True, exist_ok=True)
        matrix.write_bytes(b"\x93NUMPY")
        again = purge.deleted(config, conn)
        conn.commit()
        purge.finalize(config, conn, again)
    finally:
        conn.close()

    assert again.media == 0
    assert matrix.is_file(), "ни один вектор не удалён — матрица остаётся"


def test_blocked_frame_loses_the_link_to_its_removed_crop(config, tmp_path,
                                                         monkeypatch):
    """Кадр, чью очистку заблокировал отказ миниатюры, не ссылается на стёртую
    вырезку: файл ушёл, а `crop_key` оставался до следующего прогона (2026-10-26).
    """
    monkeypatch.setattr(purge, "CHUNK", 4)
    conn = catalog(tmp_path / "catalog.sqlite3")
    thumbnails = cache.thumbnails_root(config.storage.cache)
    crops = cache.face_crops_root(config.storage.cache)
    stuck = cache.path_for(thumbnails, "aa/00000001.jpg")
    crop = cache.path_for(crops, "cc/00000001.jpg")
    for path in (stuck, crop):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"jpeg")
    remove = purge.remove_file
    monkeypatch.setattr(purge, "remove_file", lambda target: "занят другим процессом"
                        if Path(target) == Path(stuck) else remove(target))
    try:
        conn.execute("BEGIN IMMEDIATE")
        result = purge.deleted(config, conn)
        conn.commit()
        purge.finalize(config, conn, result)
        row = conn.execute("SELECT crop_key FROM face_detections "
                           "WHERE media_id = 1").fetchone()
    finally:
        conn.close()

    assert [Path(target) for target, _ in result.failed] == [Path(stuck)]
    assert row is not None, "строки заблокированного кадра остаются"
    assert row["crop_key"] is None
    assert not Path(crop).exists()


def test_requested_counts_the_matrix_files_it_removes(config, tmp_path,
                                                     monkeypatch):
    monkeypatch.setattr(purge, "CHUNK", 4)
    conn = catalog(tmp_path / "catalog.sqlite3")
    matrix = cache.embeddings_root(config.storage.cache) / "vectors-x.npy"
    matrix.parent.mkdir(parents=True, exist_ok=True)
    matrix.write_bytes(b"\x93NUMPY")
    try:
        conn.execute("BEGIN IMMEDIATE")
        result = purge.deleted(config, conn)
        conn.commit()
        purge.finalize(config, conn, result)
    finally:
        conn.close()

    assert result.embedding_cache == 1 and not matrix.exists()
    assert result.requested == result.removed + len(result.failed)


def test_frames_without_vectors_leave_the_matrix_alone(config, tmp_path,
                                                      monkeypatch):
    """Матрица стирается, когда удалены векторы, а не при любой очистке."""
    monkeypatch.setattr(purge, "CHUNK", 4)
    conn = catalog(tmp_path / "catalog.sqlite3")
    conn.execute("DELETE FROM face_embeddings")
    conn.execute("DELETE FROM face_detections")
    conn.commit()
    matrix = cache.embeddings_root(config.storage.cache) / "vectors-x.npy"
    matrix.parent.mkdir(parents=True, exist_ok=True)
    matrix.write_bytes(b"\x93NUMPY")
    try:
        conn.execute("BEGIN IMMEDIATE")
        result = purge.deleted(config, conn)
        conn.commit()
        purge.finalize(config, conn, result)
    finally:
        conn.close()

    assert result.derivative_rows == FRAMES
    assert result.embeddings == 0 and matrix.is_file()


def test_failed_embedding_matrix_is_reported_and_retried_without_face_rows(
        config, tmp_path, monkeypatch):
    monkeypatch.setattr(purge, "CHUNK", 4)
    conn = catalog(tmp_path / "catalog.sqlite3")
    matrix = cache.embeddings_root(config.storage.cache) / "vectors-test.npy"
    matrix.parent.mkdir(parents=True, exist_ok=True)
    matrix.write_bytes(b"biometrics")
    remove = purge.remove_file
    monkeypatch.setattr(purge, "remove_file", lambda target:
                        "нет доступа" if Path(target).name == matrix.name else remove(target))
    try:
        first = purge.deleted(config, conn)
        conn.commit()
        purge.finalize(config, conn, first)
        assert first.embeddings == FRAMES
        assert len(first.failed) == 1 and matrix.exists()
        assert first.requested == first.removed + len(first.failed)
        assert cache.pending_deletions(conn) == 1
        assert conn.execute("SELECT COUNT(*) FROM face_detections").fetchone()[0] == 0

        monkeypatch.setattr(purge, "remove_file", remove)
        again = purge.deleted(config, conn)
        conn.commit()
        purge.finalize(config, conn, again)
        assert again.media == 0 and again.embedding_cache == 1
        assert again.failed == [] and not matrix.exists()
        assert cache.pending_deletions(conn) == 0
    finally:
        conn.close()


def test_matrix_is_untouched_until_commit_and_finalization(config, tmp_path, monkeypatch):
    monkeypatch.setattr(purge, "CHUNK", 4)
    conn = catalog(tmp_path / "catalog.sqlite3")
    matrix = cache.embeddings_root(config.storage.cache) / "vectors-test.npy"
    matrix.parent.mkdir(parents=True, exist_ok=True)
    matrix.write_bytes(b"biometrics")
    try:
        result = purge.deleted(config, conn)
        assert matrix.exists() and result.embedding_cache == 0
        assert cache.pending_deletions(conn) == 1
        with pytest.raises(purge.PurgeError, match="сначала завершите транзакцию"):
            purge.finalize(config, conn, result)
        assert matrix.exists()
        conn.rollback()
        purge.finalize(config, conn, result)
        assert matrix.exists() and cache.pending_deletions(conn) == 0
        assert conn.execute("SELECT COUNT(*) FROM face_embeddings").fetchone()[0] == FRAMES

        result = purge.deleted(config, conn)
        conn.commit()
        assert matrix.exists()
        purge.finalize(config, conn, result)
        assert not matrix.exists() and result.embedding_cache == 1
    finally:
        conn.close()


def test_unreadable_matrix_directory_preserves_face_rows(config, tmp_path, monkeypatch):
    monkeypatch.setattr(purge, "CHUNK", 4)
    conn = catalog(tmp_path / "catalog.sqlite3")

    def denied(root, *, onerror):
        onerror(PermissionError("кэш не прочитан"))
        return iter(())

    monkeypatch.setattr(purge.os, "walk", denied)
    try:
        with pytest.raises(purge.PurgeError, match="Проверьте доступ"):
            purge.deleted(config, conn)
        conn.rollback()
        assert conn.execute("SELECT COUNT(*) FROM face_embeddings").fetchone()[0] == FRAMES
    finally:
        conn.close()
