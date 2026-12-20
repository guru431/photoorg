"""Приёмка этапа 3: декодирование и кэш миниатюр.

Проверки взяты из плана: восемь значений ориентации (юнит-тест), идемпотентность
повторной генерации, отсутствие валидного частичного файла, усечённый JPEG в
`corrupt`, а не в очереди размытых, и удаление кэша, которое не трогает ни ручные
метки, ни базу.
"""

from __future__ import annotations

import io
import shutil
from pathlib import Path

import pytest
from PIL import Image

from photoorg import cli, db, dedup, media
from photoorg.config import load


def run(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


def do_build(config, **kwargs):
    conn = db.connect(config.storage.database)
    try:
        return media.build(config, conn, **kwargs)
    finally:
        conn.close()


def query(config, sql, params=()):
    conn = db.connect(config.storage.database, read_only=True)
    try:
        return [dict(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


@pytest.fixture
def project_with_previews(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    """Проект, у которого каталог превью — отдельный каталог, а не локальный кэш."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    (tmp_path / "previews").mkdir()
    make_config(root / "config.toml", archive_dir, root,
                previews=tmp_path / "previews")
    return root


@pytest.fixture
def indexed(archive_dir: Path, project_with_previews: Path, exiftool_path,
            jpeg_factory):
    jpeg_factory(archive_dir / "2020" / "a.jpg", size=(320, 240), color=(200, 60, 60),
                 datetime_original="2020:05:01 10:00:00")
    jpeg_factory(archive_dir / "2020" / "b.jpg", size=(240, 320), color=(60, 200, 60),
                 orientation=6)
    jpeg_factory(archive_dir / "2021" / "c.jpg", size=(64, 48), color=(60, 60, 200))

    assert run(project_with_previews, "init") == cli.EXIT_OK
    assert run(project_with_previews, "scan") == cli.EXIT_OK
    return load(project_with_previews / "config.toml",
                project_root=project_with_previews)


def thumbnails_dir(config) -> Path:
    return Path(config.storage.cache) / "thumbnails"


def derivatives(config) -> list[dict]:
    return query(config, "SELECT d.*, f.rel_path FROM media_derivatives d "
                         "JOIN media_files f ON f.id = d.media_id ORDER BY f.rel_path")


# --- построение -------------------------------------------------------------

def test_build_creates_thumbnail_and_preview_for_every_file(indexed):
    result = do_build(indexed)
    assert result.status == "completed"
    assert result.counters.rendered == 3
    assert result.counters.thumbnails == 3
    assert result.counters.previews == 3
    assert result.counters.deferred == 0

    for row in derivatives(indexed):
        assert row["preview_state"] == media.PREVIEW_DONE
        assert media.cache.exists(thumbnails_dir(indexed), row["cache_key"])
        assert media.cache.exists(indexed.storage.previews, row["cache_key"])


def test_second_run_renders_nothing(indexed):
    do_build(indexed)
    again = do_build(indexed)
    assert again.counters.pending == 0
    assert again.counters.rendered == 0
    assert len(derivatives(indexed)) == 3


def test_repeated_generation_is_idempotent(indexed):
    do_build(indexed)
    before = {row["cache_key"]: (thumbnails_dir(indexed) / row["cache_key"]).read_bytes()
              for row in derivatives(indexed)}

    do_build(indexed, restart=True)
    after = {row["cache_key"]: (thumbnails_dir(indexed) / row["cache_key"]).read_bytes()
             for row in derivatives(indexed)}
    assert after == before


def test_deleted_cache_is_rebuilt_from_db_and_originals(indexed):
    """Кэш разрешено удалять: ручные метки живут в БД и не страдают."""
    do_build(indexed)
    keys = {row["cache_key"] for row in derivatives(indexed)}
    metadata_before = query(indexed, "SELECT COUNT(*) AS n FROM media_metadata")

    shutil.rmtree(thumbnails_dir(indexed))

    rebuilt = do_build(indexed)
    assert rebuilt.counters.rendered == 3
    assert {row["cache_key"] for row in derivatives(indexed)} == keys
    assert query(indexed, "SELECT COUNT(*) AS n FROM media_metadata") == metadata_before


def test_orientation_is_applied_to_the_derivative_only(indexed):
    """Кадр с ориентацией 6 разворачивается в превью, а оригинал не меняется."""
    original = Path(indexed.archive.path) / "2020" / "b.jpg"
    before = (original.read_bytes(), original.stat().st_mtime_ns)

    do_build(indexed)
    row = [item for item in derivatives(indexed) if item["rel_path"].endswith("b.jpg")][0]
    with Image.open(io.BytesIO(
            (thumbnails_dir(indexed) / row["cache_key"]).read_bytes())) as thumbnail:
        assert thumbnail.width > thumbnail.height          # был портрет, стал ландшафт
    assert (row["source_width"], row["source_height"]) == (240, 320)
    assert (original.read_bytes(), original.stat().st_mtime_ns) == before


# --- один проход по сети ----------------------------------------------------

def test_hash_and_phash_are_computed_on_the_way(indexed):
    """Байты читаются один раз: этапу 2б перечитывать архив уже незачем."""
    do_build(indexed)
    missing = query(indexed, "SELECT rel_path FROM media_files WHERE state = 'indexed' "
                             "AND (content_hash IS NULL OR phash_algo IS NULL)")
    assert missing == []

    conn = db.connect(indexed.storage.database)
    try:
        dups = dedup.scan(indexed, conn, near=True)
    finally:
        conn.close()
    assert dups.counters.signatures == 0
    assert dups.counters.hashed_candidates == 0


# --- отложенные превью ------------------------------------------------------

def test_unavailable_previews_do_not_stop_the_stage(indexed, tmp_path):
    shutil.rmtree(tmp_path / "previews")

    result = do_build(indexed)
    assert result.status == "completed"
    assert result.counters.thumbnails == 3
    assert result.counters.deferred == 3
    assert result.previews_root is None
    assert all(row["preview_state"] == media.PREVIEW_DEFERRED
               for row in derivatives(indexed))

    (tmp_path / "previews").mkdir()
    later = do_build(indexed)
    assert later.counters.previews == 3
    for row in derivatives(indexed):
        assert row["preview_state"] == media.PREVIEW_DONE
        assert media.cache.exists(indexed.storage.previews, row["cache_key"])


# --- повреждения ------------------------------------------------------------

@pytest.fixture
def archive_with_a_truncated_file(indexed):
    source = Path(indexed.archive.path) / "2020" / "a.jpg"
    data = source.read_bytes()
    (Path(indexed.archive.path) / "2021" / "cut.jpg").write_bytes(
        data[: int(len(data) * 0.6)])
    assert run(Path(indexed.project_root), "scan") == cli.EXIT_OK
    return indexed


def test_truncated_file_lands_in_corrupt_not_in_the_cache(archive_with_a_truncated_file):
    config = archive_with_a_truncated_file
    result = do_build(config)
    assert result.status == "completed"
    assert result.counters.corrupt == 1
    assert result.counters.rendered == 3          # остальные файлы обработаны

    assert not [row for row in derivatives(config) if row["rel_path"].endswith("cut.jpg")]
    errors = query(config, "SELECT rel_path, category, transient FROM file_errors "
                           "WHERE stage = ? AND resolved_at IS NULL", (media.STAGE,))
    assert len(errors) == 1
    assert errors[0]["rel_path"].endswith("cut.jpg")
    assert errors[0]["category"] == "corrupt"
    assert errors[0]["transient"] == 0


def test_permanent_failure_is_not_read_again(archive_with_a_truncated_file):
    """Усечённый файл не станет целым: тянуть его по сети каждый запуск незачем."""
    config = archive_with_a_truncated_file
    do_build(config)

    again = do_build(config)
    assert again.counters.pending == 0
    assert again.counters.skipped_permanent == 1
    assert again.counters.errors == 0

    forced = do_build(config, restart=True)
    assert forced.counters.skipped_permanent == 0
    assert forced.counters.corrupt == 1     # --restart возвращает его в очередь


def test_oversized_file_is_refused_before_reading(indexed, monkeypatch):
    """Восемь воркеров, читающих в память по сотне мегабайт, кончаются не ошибкой."""
    monkeypatch.setattr(media.runner, "MAX_IN_MEMORY_BYTES", 100)

    result = do_build(indexed)
    assert result.status == "completed"
    assert result.counters.rendered == 0
    assert result.counters.errors == 3

    categories = {row["category"] for row in query(
        indexed, "SELECT category FROM file_errors WHERE stage = ?", (media.STAGE,))}
    assert categories == {"decode-memory"}


# --- CLI --------------------------------------------------------------------

def test_cli_build_writes_a_report(indexed):
    project = Path(indexed.project_root)
    assert run(project, "thumbnails", "build") == cli.EXIT_OK
    reports = list(Path(indexed.storage.reports).glob("thumbs-*.md"))
    assert reports
    text = reports[0].read_text(encoding="utf-8")
    assert "Цветовые режимы источника" in text
    assert media.PIPELINE_VERSION in text


def test_interrupted_run_is_closed_by_the_next_one(indexed):
    conn = db.connect(indexed.storage.database)
    try:
        abandoned = media.runner.open_run(conn, previews=None)
        conn.commit()
    finally:
        conn.close()

    do_build(indexed)
    statuses = {row["id"]: row["status"] for row in query(
        indexed, "SELECT id, status FROM analysis_runs")}
    assert statuses[abandoned] == "interrupted"
    assert "running" not in statuses.values()
