"""Ctrl+C посреди записи файла не оставляет в базе его половину.

Пачка сканера пишется одной транзакцией, и откат стоял только под
`except Exception`. `KeyboardInterrupt` шёл мимо, а `finally` в `run()` коммитил
пачку вместе со статусом прогона. Опасен при этом не новый файл — его лечит
правило «без строки метаданных неизменившимся не считается», — а изменившийся:
строка файла уже несла новые размер и время, строка метаданных оставалась от
прежнего содержимого, и следующий прогон пропускал такой файл как
неизменившийся (ревизия 2026-10-12).

ExifTool здесь не нужен: дефект живёт между `_write_one` и `finally`, поэтому
пул подменён готовыми записями. Обход и проба читают настоящий временный архив.
"""

from __future__ import annotations

import os

import pytest

from photoorg import db, paths
from photoorg.media import cache
from photoorg.scanner import runner

# Время файла задаётся явно: смена содержимого обязана быть видна обходу и без
# оглядки на то, сколько прошло между двумя записями на диск.
FIRST_NS = 1_600_000_000_000_000_000
SECOND_NS = 1_600_000_100_000_000_000


class FakeTools:
    """Пул ExifTool, отвечающий записью на каждый путь."""

    restarts = timeouts = 0

    def __init__(self, *args, **kwargs) -> None:
        pass

    def __enter__(self) -> "FakeTools":
        return self

    def __exit__(self, *exc_info) -> None:
        pass

    def read(self, paths_list, **kwargs):
        return {paths.path_key(path): {"SourceFile": path}
                for path in paths_list}, []


@pytest.fixture
def conn(config):
    handle = db.connect(config.storage.database)
    db.apply_migrations(handle)
    yield handle
    handle.close()


def test_ctrl_c_inside_a_file_does_not_commit_half_of_it(
        config, conn, archive_dir, jpeg_factory, monkeypatch):
    monkeypatch.setattr(runner, "ExifToolPool", FakeTools)
    photo = jpeg_factory(archive_dir / "2020" / "a.jpg")
    os.utime(photo, ns=(FIRST_NS, FIRST_NS))

    assert runner.scan(config, conn).counters.indexed == 1
    state = "SELECT size, mtime_ns, quick_key, last_scan_run_id FROM media_files"
    before = tuple(conn.execute(state).fetchone())

    # Производное прежнего содержимого: его снятие и строка очереди удаления
    # обязаны откатиться вместе со всем остальным, что успел записать файл.
    conn.execute("INSERT INTO analysis_runs (id, stage, app_version, started_at) "
                 "VALUES (1, 'thumbs', 'test', 'now')")
    conn.execute(
        "INSERT INTO media_derivatives (media_id, analysis_run_id, pipeline_version, "
        "cache_key, preview_state, updated_at) "
        "SELECT id, 1, 'test', '00/00000001.jpg', 'deferred', 'now' FROM media_files")
    conn.commit()

    # Под тем же именем — другие байты.
    jpeg_factory(photo, size=(96, 72), color=(10, 200, 30))
    os.utime(photo, ns=(SECOND_NS, SECOND_NS))

    write_metadata = runner.write_metadata

    def interrupted(*args, **kwargs):
        # Строка файла и снятие производных уже выполнены, метаданные — нет.
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "write_metadata", interrupted)
    with pytest.raises(KeyboardInterrupt):
        runner.scan(config, conn)

    assert tuple(conn.execute(state).fetchone()) == before
    assert conn.execute("SELECT COUNT(*) FROM media_derivatives").fetchone()[0] == 1
    assert cache.pending_deletions(conn) == 0
    run = conn.execute("SELECT status, finished_at FROM scan_runs "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    assert run["status"] == "interrupted" and run["finished_at"]

    # Следующий прогон обязан увидеть файл изменившимся и дописать его целиком.
    monkeypatch.setattr(runner, "write_metadata", write_metadata)
    result = runner.scan(config, conn)
    assert result.counters.changed == 1 and result.counters.indexed == 1
    assert conn.execute("SELECT scan_run_id FROM media_metadata").fetchone()[0] \
        == result.run_id
    assert conn.execute("SELECT COUNT(*) FROM media_derivatives").fetchone()[0] == 0
