"""Ctrl+C посреди записи съёмки не коммитит её кандидатов наполовину.

`_build_group` откатывал транзакцию только на `Exception`, прерывание уходило
наружу с открытой транзакцией, а `close_run` в `build_candidates` коммитил
соединение вместе со статусом `interrupted` (ревью 2026-10-26).

Треки и кадры не нужны: дефект живёт в обработке прерывания, поэтому подбор
подменён готовым кандидатом, а запись — строкой, которую должен снять откат.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from photoorg import db
from photoorg.geo import candidates, offsets, trackruns

FRAME = {"id": 1, "taken_at": "2020-07-04T12:00:00", "rel_path": "a\\1.jpg"}


@pytest.fixture
def conn(config):
    handle = db.connect(config.storage.database)
    db.apply_migrations(handle)
    yield handle
    handle.close()


def test_ctrl_c_inside_a_group_rolls_the_group_back(config, conn, monkeypatch):
    def stored_then_interrupted(handle, run_id, items):
        handle.execute("INSERT INTO app_state (key, value, updated_at) "
                       "VALUES ('half-written', '1', 'now')")
        raise KeyboardInterrupt

    monkeypatch.setattr(candidates, "time_bounds", lambda handle: (None, None))
    monkeypatch.setattr(offsets, "active", lambda handle: {})
    monkeypatch.setattr(candidates, "group_frames",
                        lambda handle, counters: {"2020|a": [dict(FRAME)]})
    monkeypatch.setattr(candidates, "current_frames",
                        lambda handle, ids: {1: dict(FRAME)})
    monkeypatch.setattr(candidates, "resolve_offset", lambda active, frame: (0, "none"))
    monkeypatch.setattr(trackruns.TrackIndex, "load",
                        classmethod(lambda cls, handle, start, end: [object()]))
    monkeypatch.setattr(candidates, "match_frame", lambda *a, **k: (
        SimpleNamespace(media_id=1, method=candidates.METHOD_NEAREST), None))
    monkeypatch.setattr(candidates, "collapse_static", lambda found, radius: found)
    monkeypatch.setattr(candidates, "store", stored_then_interrupted)

    result = trackruns.build_candidates(config, conn)

    assert result.status == "interrupted"
    assert not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM app_state WHERE key = 'half-written'"
                        ).fetchone()[0] == 0
    run = conn.execute("SELECT status FROM analysis_runs WHERE stage = ?",
                       (trackruns.STAGE_CANDIDATES,)).fetchone()
    assert run["status"] == "interrupted"
