"""Ctrl+C посреди записи блока миниатюр не оставляет в базе его половину.

Блок производных пишется одной транзакцией, и откат стоял только под
`except Exception`. `KeyboardInterrupt` — штатный способ прервать этап — шёл
мимо, транзакция оставалась открытой, а `finally` в `run()` коммитил её вместе
со статусом прогона (FINDINGS, 2026-10-10).

Ни архив, ни декодер здесь не нужны: дефект живёт между `_store_block` и
`finally`, поэтому чтение и отрисовка подменены готовыми результатами.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from photoorg import db
from photoorg.media import runner
from photoorg.scanner import runner as scanner_runner

ITEMS = [(1, "2020\\a.jpg", 10, None, True), (2, "2020\\b.jpg", 10, None, True)]


def rendered(media_id: int, rel_path: str) -> runner.Rendered:
    return runner.Rendered(
        media_id=media_id, rel_path=rel_path, cache_key=f"00/{media_id:08d}.jpg",
        content_hash="ab" * 32, content_hash_new=True, phash=None, phash_new=True,
        preview_state=runner.PREVIEW_DEFERRED, thumbnail_bytes=100, preview_bytes=0,
        width=64, height=48, color_mode="RGB", oversized=False, seconds=0.0)


@pytest.fixture
def conn(config):
    handle = db.connect(config.storage.database)
    db.apply_migrations(handle)
    handle.execute(
        "INSERT INTO archive_roots (id, unc_path, created_at) VALUES (1, 'x', 'now')")
    for media_id, rel_path, size, _, _ in ITEMS:
        handle.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
            "size, state, first_seen_at) VALUES (?, 1, ?, ?, ?, 'indexed', 'now')",
            (media_id, rel_path, rel_path.lower(), size))
    handle.commit()
    yield handle
    handle.close()


def test_ctrl_c_inside_a_block_does_not_commit_half_of_it(config, conn, monkeypatch):
    builder = runner.ThumbnailBuilder(config, conn)
    monkeypatch.setattr(builder, "pending", lambda *, restart: list(ITEMS))
    monkeypatch.setattr(
        builder, "_render_block",
        lambda pool, block: [rendered(item[0], item[1]) for item in block])

    store_one = builder._store_one

    def interrupted(handle, run_id, item):
        # Первый кадр записан целиком, прерывание приходит на втором.
        if item.media_id == 2:
            raise KeyboardInterrupt
        store_one(handle, run_id, item)

    monkeypatch.setattr(builder, "_store_one", interrupted)

    with pytest.raises(KeyboardInterrupt):
        builder.run()

    assert conn.execute("SELECT COUNT(*) FROM media_derivatives").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM media_files WHERE content_hash IS NOT NULL "
        "OR phash_algo IS NOT NULL").fetchone()[0] == 0
    run = conn.execute(
        "SELECT status, finished_at FROM analysis_runs WHERE stage = ?",
        (runner.STAGE,)).fetchone()
    assert run["status"] == "interrupted" and run["finished_at"]


def test_oversized_count_matches_rendered_derivatives(config, conn, monkeypatch):
    builder = runner.ThumbnailBuilder(config, conn)
    monkeypatch.setattr(builder, "pending", lambda *, restart: list(ITEMS))

    def render_block(pool, block):
        results = []
        for media_id, rel_path, *_ in block:
            oversized = media_id == 1
            payload = runner.decode.Derivatives(b"thumb", b"preview", 64, 48, "RGB",
                                                oversized, 0.0)
            results.append(replace(rendered(media_id, rel_path), oversized=oversized,
                                   payload=payload))
        return results

    monkeypatch.setattr(builder, "_render_block", render_block)

    result = builder.run()

    assert result.counters.rendered == 2
    assert result.counters.oversized == conn.execute(
        "SELECT SUM(oversized) FROM media_derivatives").fetchone()[0] == 1


def test_thumb_errors_are_tracked_and_resolved_separately_in_each_root(config, conn):
    rel_path = ITEMS[0][1]
    conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) VALUES (2, 'y', 'now')")
    conn.execute(
        "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, state, first_seen_at) "
        "VALUES (3, 2, ?, ?, 'indexed', 'now')", (rel_path, rel_path.lower()))
    run_id = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, started_at, status) "
        "VALUES (?, 'test', 'now', 'running')", (runner.STAGE,)).lastrowid
    conn.commit()
    builder = runner.ThumbnailBuilder(config, conn)

    builder._store_block(run_id, [(1, rel_path, OSError("first root")),
                                  (3, rel_path, OSError("second root"))])
    builder._store_block(run_id, [rendered(1, rel_path)])

    status = ("SELECT media_id, attempts, resolved_at IS NOT NULL FROM file_errors "
              "WHERE stage = ? ORDER BY media_id")
    expected = [(1, 1, 1), (3, 1, 0)]
    assert [tuple(row) for row in conn.execute(status, (runner.STAGE,))] == expected
    scanner_runner.resolve_errors(conn, 1, 1, rel_path)
    assert [tuple(row) for row in conn.execute(status, (runner.STAGE,))] == expected
