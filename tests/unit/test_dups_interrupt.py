"""Ctrl+C посреди замены групп копий оставляет прежние группы на месте.

Группы — производный результат и заменяются целиком: прежние удаляются, новые
пишутся той же транзакцией. Откат стоял только под `except Exception`, поэтому
`KeyboardInterrupt` шёл мимо, а `finally` в `run()` коммитил вместе со статусом
прогона удаление прежних групп и ту часть новых, до которой дошла запись
(ревизия 2026-10-12). По этим группам корзина отказывает, когда в неё уходят
все копии кадра, — на недописанной группе отказа не было бы.

Архив здесь не читается: у всех файлов контрольная сумма уже есть, и точной
фазе остаётся только сгруппировать строки.
"""

from __future__ import annotations

import pytest

from photoorg import db
from photoorg.dedup import groups as gr
from photoorg.dedup import runner

# Две пары точных копий.
FILES = [(1, "2020\\a.jpg", "aa"), (2, "2021\\a.jpg", "aa"),
         (3, "2020\\b.jpg", "bb"), (4, "2021\\b.jpg", "bb")]


class Interrupting:
    """Группа, на которой запись обрывается: первая уже записана целиком."""

    @property
    def signature(self):
        raise KeyboardInterrupt


@pytest.fixture
def conn(config):
    handle = db.connect(config.storage.database)
    db.apply_migrations(handle)
    handle.execute(
        "INSERT INTO archive_roots (id, unc_path, created_at) VALUES (1, 'x', 'now')")
    for media_id, rel_path, digest in FILES:
        handle.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
            "size, state, quick_key, content_hash, first_seen_at) "
            "VALUES (?, 1, ?, ?, 10, 'indexed', ?, ?, 'now')",
            (media_id, rel_path, rel_path.lower(), digest, digest * 32))
    handle.commit()
    yield handle
    handle.close()


def stored(conn) -> list[tuple]:
    return [tuple(row) for row in conn.execute(
        "SELECT g.analysis_run_id, g.signature, m.media_id FROM duplicate_groups g "
        "JOIN duplicate_members m ON m.group_id = g.id ORDER BY m.media_id")]


def test_ctrl_c_inside_the_replacement_keeps_previous_groups(config, conn, monkeypatch):
    first = runner.scan(config, conn)
    before = stored(conn)
    assert first.counters.exact_groups == 2 and len(before) == 4

    dedup = runner.Deduplicator(config, conn)
    exact_phase = dedup.exact_phase
    monkeypatch.setattr(
        dedup, "exact_phase",
        lambda run_id: [exact_phase(run_id)[0], Interrupting()])

    with pytest.raises(KeyboardInterrupt):
        dedup.run(near=False, near_distance=gr.DEFAULT_NEAR_DISTANCE, restart=False)

    assert stored(conn) == before
    assert conn.execute("SELECT COUNT(*) FROM duplicate_groups").fetchone()[0] == 2
    run = conn.execute("SELECT status, finished_at FROM analysis_runs "
                       "WHERE stage = ? ORDER BY id DESC LIMIT 1",
                       (runner.STAGE,)).fetchone()
    assert run["status"] == "interrupted" and run["finished_at"]
