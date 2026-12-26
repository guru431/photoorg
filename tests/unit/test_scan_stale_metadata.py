"""Изменившийся файл не сохраняет метаданные прежнего содержимого.

Смена `quick_key` снимала производные, хеши и координаты из файла, но строку
`media_metadata` оставляла. Если ExifTool на новых байтах не отвечал (таймаут,
отказ), файл записывался `indexed` с новыми размером и временем при прежних
дате, камере и GPS, а следующий прогон пропускал его как неизменившийся:
строка метаданных есть, размер и время совпадают (ревью 2026-10-25).

ExifTool подменён: дефект живёт между сменой `quick_key` и условием пропуска.
"""

from __future__ import annotations

import errno
import os
from dataclasses import replace

import pytest

from photoorg import db, errors, paths, review
from photoorg.media import cache, runner as thumbnails
from photoorg.scanner import runner

FIRST_NS = 1_600_000_000_000_000_000
SECOND_NS = 1_600_000_100_000_000_000


class FakeTools:
    """Пул ExifTool: отвечает записью с датой, пока `answer` взведён."""

    restarts = timeouts = 0
    answer = True
    date = "2001:02:03 04:05:06"

    def __init__(self, *args, **kwargs) -> None:
        pass

    def __enter__(self) -> "FakeTools":
        return self

    def __exit__(self, *exc_info) -> None:
        pass

    def read(self, paths_list, **kwargs):
        if not FakeTools.answer:
            return {}, list(paths_list)
        return {paths.path_key(path): {"SourceFile": path,
                                       "EXIF:DateTimeOriginal": FakeTools.date}
                for path in paths_list}, []


@pytest.fixture
def conn(config):
    handle = db.connect(config.storage.database)
    db.apply_migrations(handle)
    yield handle
    handle.close()


def test_changed_file_with_failed_metadata_is_not_skipped_next_time(
        config, conn, archive_dir, jpeg_factory, monkeypatch):
    monkeypatch.setattr(runner, "ExifToolPool", FakeTools)
    monkeypatch.setattr(FakeTools, "answer", True)
    photo = jpeg_factory(archive_dir / "2020" / "a.jpg")
    os.utime(photo, ns=(FIRST_NS, FIRST_NS))
    assert runner.scan(config, conn).counters.indexed == 1
    assert conn.execute("SELECT datetime_original FROM media_metadata"
                        ).fetchone()[0] is not None

    # Под тем же именем — другие байты, и ExifTool на них не отвечает.
    jpeg_factory(photo, size=(96, 72), color=(10, 200, 30))
    os.utime(photo, ns=(SECOND_NS, SECOND_NS))
    monkeypatch.setattr(FakeTools, "answer", False)
    result = runner.scan(config, conn)
    assert result.counters.changed == 1 and result.counters.errors == 1
    # Дата прежнего содержимого новым байтам не принадлежит.
    assert conn.execute("SELECT COUNT(*) FROM media_metadata").fetchone()[0] == 0

    # Следующий прогон обязан перечитать файл, а не пропустить его.
    monkeypatch.setattr(FakeTools, "answer", True)
    result = runner.scan(config, conn)
    assert result.counters.unchanged == 0 and result.counters.indexed == 1
    assert conn.execute("SELECT scan_run_id FROM media_metadata").fetchone()[0] \
        == result.run_id


def test_refresh_preserves_existing_raw_metadata(
        config, conn, archive_dir, jpeg_factory, monkeypatch):
    jpeg_factory(archive_dir / "a.jpg")
    monkeypatch.setattr(runner, "ExifToolPool", FakeTools)
    result = runner.scan(config, conn)
    media_id = conn.execute("SELECT id FROM media_files").fetchone()[0]
    raw = '{"stored": true}'
    conn.execute("UPDATE media_metadata SET raw_json = ?", (raw,))

    values = runner.normalize({"EXIF:DateTimeOriginal": "2025:02:03 04:05:06"})
    runner.write_metadata(conn, media_id, result.run_id, values)

    row = conn.execute("SELECT datetime_original, raw_json FROM media_metadata").fetchone()
    assert tuple(row) == ("2025-02-03T04:05:06", raw)


def test_metadata_read_loss_pauses_and_files_are_retried(
        config, conn, archive_dir, jpeg_factory, monkeypatch):
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        jpeg_factory(archive_dir / name)
    monkeypatch.setattr(runner, "ExifToolPool", FakeTools)
    monkeypatch.setattr(FakeTools, "answer", False)
    monkeypatch.setattr(runner, "NETWORK_ERROR_LIMIT", 2)

    def unavailable(*args):
        assert not conn.in_transaction
        raise OSError(errno.ENETUNREACH, "связь оборвалась после чтения сигнатуры")

    def pause(scanner):
        assert not conn.in_transaction
        raise runner.NetworkPaused("архив недоступен")

    with monkeypatch.context() as outage:
        outage.setattr(runner, "open", unavailable, raising=False)
        outage.setattr(runner.Scanner, "_wait_for_root", pause)
        stopped = runner.scan(config, conn)
    assert stopped.status == "paused-network"
    assert stopped.counters.pending_after_pause == 1
    assert [tuple(row) for row in conn.execute(
        "SELECT stage, category, os_error_code, transient FROM file_errors ORDER BY id"
    )] == [("metadata", errors.ACCESS, errno.ENETUNREACH, 1)] * 2

    monkeypatch.setattr(FakeTools, "answer", True)
    recovered = runner.scan(config, conn)
    assert recovered.status == "completed" and recovered.counters.indexed == 3
    assert conn.execute("SELECT COUNT(*) FROM file_errors WHERE resolved_at IS NULL"
                        ).fetchone()[0] == 0


def test_repeated_access_error_keeps_latest_posix_classification(conn):
    conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                 "VALUES (1, 'test', 'fixed')")
    conn.execute("INSERT INTO media_files (id, archive_root_id, rel_path, "
                 "rel_path_key, state, first_seen_at) "
                 "VALUES (1, 1, 'a.jpg', 'a.jpg', 'indexed', 'fixed')")

    for code, transient, attempts in ((errno.EDOM, 0, 1), (errno.ETIMEDOUT, 1, 2)):
        runner.record_error(conn, media_id=1, run_id=None, rel_path="a.jpg", stage="metadata",
                            classified=errors.classify(OSError(code, "ошибка")))
        row = conn.execute("SELECT category, os_error_code, transient, attempts "
                           "FROM file_errors").fetchone()
        assert tuple(row) == (errors.ACCESS, code, transient, attempts)


def test_exiftool_error_record_does_not_supply_metadata(
        config, conn, archive_dir, jpeg_factory, monkeypatch):
    jpeg_factory(archive_dir / "a.jpg")
    monkeypatch.setattr(runner, "ExifToolPool", FakeTools)

    def read_with_error(self, paths_list, **kwargs):
        return {paths.path_key(path): {"ExifTool:Error": "Invalid JPEG"}
                for path in paths_list}, []

    monkeypatch.setattr(FakeTools, "read", read_with_error)
    assert runner.scan(config, conn).counters.errors == 1
    assert conn.execute("SELECT COUNT(*) FROM media_metadata").fetchone()[0] == 0
    row = conn.execute("SELECT stage, category FROM file_errors").fetchone()
    assert tuple(row) == ("metadata", errors.METADATA_ERROR)


def test_resume_revisits_a_file_changed_after_its_block_committed(
        config, conn, archive_dir, jpeg_factory, monkeypatch):
    monkeypatch.setattr(runner, "ExifToolPool", FakeTools)
    photo = jpeg_factory(archive_dir / "a.jpg")
    os.utime(photo, ns=(FIRST_NS, FIRST_NS))
    result = runner.scan(config, conn)
    conn.execute("UPDATE scan_runs SET status = 'running' WHERE id = ?", (result.run_id,))
    conn.commit()

    jpeg_factory(photo, size=(96, 72))
    os.utime(photo, ns=(SECOND_NS, SECOND_NS))
    monkeypatch.setattr(FakeTools, "date", "2002:03:04 05:06:07")
    restarted = runner.scan(config, conn)
    assert restarted.run_id == result.run_id
    assert restarted.counters.changed == 1
    assert conn.execute("SELECT datetime_original FROM media_metadata"
                        ).fetchone()[0] == "2002-03-04T05:06:07"


@pytest.mark.parametrize(("mode", "expected"), [
    ("revoked", "2025-02-03T04:05:06"),
    ("shift", "2025-02-03T05:05:06"),
    ("replace", "2010-03-04T05:06:07"),
])
def test_replacement_updates_dates_and_invalidates_old_quality_and_geo(
        config, conn, archive_dir, jpeg_factory, monkeypatch, tmp_path, mode, expected):
    preview_root = tmp_path / "previews"
    preview_root.mkdir()
    config = replace(config, storage=replace(config.storage, previews=str(preview_root)))
    monkeypatch.setattr(runner, "ExifToolPool", FakeTools)
    monkeypatch.setattr(FakeTools, "date", "2001:02:03 04:05:06")
    photo = jpeg_factory(archive_dir / "a.jpg")
    initial_time = 1_000_000_000_000_000_000
    os.utime(photo, ns=(initial_time, initial_time))
    runner.scan(config, conn)
    media_id = conn.execute("SELECT id FROM media_files").fetchone()[0]
    correction, _ = review.add_override(
        conn, scope_type=review.SCOPE_MEDIA, scope_value=str(media_id),
        kind=review.KIND_REPLACE if mode == "replace" else review.KIND_SHIFT,
        value="2010-03-04T05:06:07" if mode == "replace" else None,
        seconds=None if mode == "replace" else 3600)
    if mode == "revoked":
        review.revoke_override(conn, correction)
    conn.commit()
    result = thumbnails.ThumbnailBuilder(config, conn).run()
    assert result.counters.rendered == 1
    key = conn.execute("SELECT cache_key FROM media_derivatives").fetchone()[0]
    assert cache.read(preview_root, key)
    conn.execute(
        "INSERT INTO quality_face_results (media_id, analysis_run_id, faces, measured_faces,"
        " score, updated_at) VALUES (?, ?, 1, 1, 0.97, 'now')", (media_id, result.run_id))
    conn.execute(
        "INSERT INTO geo_candidates (media_id, analysis_run_id, latitude, longitude,"
        " uncertainty_m, method, status, created_at) "
        "VALUES (?, ?, 1, 2, 10, 'nearest', 'suggested', 'now')", (media_id, result.run_id))
    conn.commit()

    offline = preview_root.with_name("off")
    preview_root.rename(offline)
    jpeg_factory(photo, size=(96, 72), color=(10, 200, 30))
    replacement_time = 1_750_000_000_000_000_000
    os.utime(photo, ns=(replacement_time, replacement_time))
    monkeypatch.setattr(FakeTools, "date", "2025:02:03 04:05:06")
    runner.scan(config, conn)
    assert conn.execute("SELECT effective_at FROM media_effective_dates").fetchone()[0].startswith(
        expected)
    assert conn.execute("SELECT COUNT(*) FROM quality_face_results").fetchone()[0] == 0
    assert conn.execute("SELECT date_stale FROM geo_candidates").fetchone()[0] == 1
    assert cache.pending_deletions(conn) == 1 and cache.read(offline, key)

    offline.rename(preview_root)
    assert runner.scan(config, conn).counters.unchanged == 1
    assert cache.pending_deletions(conn) == 0
    assert cache.read(preview_root, key) is None


def test_thumbnail_verifies_the_version_chosen_during_pending(
        config, conn, archive_dir, jpeg_factory, monkeypatch):
    monkeypatch.setattr(runner, "ExifToolPool", FakeTools)
    photo = jpeg_factory(archive_dir / "2020" / "a.jpg")
    runner.scan(config, conn)
    builder = thumbnails.ThumbnailBuilder(config, conn)
    pending = builder.pending(restart=False)
    jpeg_factory(photo, size=(96, 72), color=(10, 200, 30))
    monkeypatch.setattr(builder, "pending", lambda *, restart: pending)
    result = builder.run()
    assert result.counters.errors == 1 and result.counters.rendered == 0
    assert conn.execute("SELECT COUNT(*) FROM media_derivatives").fetchone()[0] == 0
    assert conn.execute("SELECT content_hash FROM media_files").fetchone()[0] is None


def test_republishing_a_thumbnail_cancels_the_old_failed_deletion(
        config, conn, archive_dir, jpeg_factory, monkeypatch):
    monkeypatch.setattr(runner, "ExifToolPool", FakeTools)
    jpeg_factory(archive_dir / "2020" / "a.jpg")
    runner.scan(config, conn)
    builder = thumbnails.ThumbnailBuilder(config, conn)
    assert builder.run().counters.rendered == 1
    key = conn.execute("SELECT cache_key FROM media_derivatives").fetchone()[0]
    root = cache.thumbnails_root(config.storage.cache)
    conn.execute("DELETE FROM media_derivatives")
    cache.enqueue_deletion(conn, cache.KIND_THUMBNAILS, key, reason="rescan")
    conn.commit()

    def deny(*args):
        raise PermissionError("миниатюра занята")

    with monkeypatch.context() as patch:
        patch.setattr(cache, "remove", deny)
        assert cache.sweep_deletions(conn, config.storage.cache)["failed"] == 1
    assert cache.pending_deletions(conn) == 1
    assert thumbnails.ThumbnailBuilder(config, conn).run().counters.rendered == 1
    assert cache.pending_deletions(conn) == 0
    assert cache.sweep_deletions(conn, config.storage.cache)["done"] == 0
    assert conn.execute("SELECT cache_key FROM media_derivatives").fetchone()[0] == key
    assert cache.read(root, key)
