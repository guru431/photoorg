"""Журнал распознавания отличает прерывание записи от отказа измерения."""

from __future__ import annotations

import pytest

from photoorg import db
from photoorg.faces import suggest


@pytest.fixture
def conn(monkeypatch):
    handle = db.connect(":memory:")
    db.apply_migrations(handle)
    handle.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                   "VALUES (1, 'x', 'fixed')")
    handle.execute("INSERT INTO media_files (id, archive_root_id, rel_path, "
                   "rel_path_key, size, state, first_seen_at) "
                   "VALUES (1, 1, 'a.jpg', 'a.jpg', 1, 'indexed', 'fixed')")
    handle.execute("INSERT INTO analysis_runs (id, stage, app_version, started_at, "
                   "status) VALUES (1, 'faces', 'test', 'fixed', 'completed')")
    handle.execute("INSERT INTO face_detections (id, media_id, analysis_run_id, "
                   "ordinal, bbox_x, bbox_y, bbox_w, bbox_h, landmarks, det_score, "
                   "quality_bin, created_at) VALUES (1, 1, 1, 0, 0.1, 0.1, 0.5, "
                   "0.5, '[]', 0.9, 'high', 'fixed')")
    handle.execute("INSERT INTO face_suggestions (face_id, analysis_run_id, zone, "
                   "created_at) VALUES (1, 1, 'unknown', 'fixed')")
    handle.commit()
    monkeypatch.setattr(suggest, "sync_directory", lambda *args, **kwargs: None)
    yield handle
    handle.close()


def _suggestions(conn, run_id, counters, **kwargs):
    return [(1, run_id, None, None, None, 0, "unknown", None, None, "fixed", 0)]


def test_ctrl_c_rolls_back_the_partial_suggestions(config, conn, monkeypatch):
    store = suggest._store_suggestions

    def interrupted(handle, rows):
        store(handle, rows)
        raise KeyboardInterrupt

    monkeypatch.setattr(suggest, "_suggestion_rows", _suggestions)
    monkeypatch.setattr(suggest, "_store_suggestions", interrupted)
    with pytest.raises(KeyboardInterrupt):
        suggest.run(config, conn)

    run = conn.execute("SELECT status, finished_at FROM analysis_runs "
                       "WHERE stage = ? ORDER BY id DESC LIMIT 1",
                       (suggest.STAGE,)).fetchone()
    assert run["status"] == "interrupted" and run["finished_at"]
    assert conn.execute("SELECT analysis_run_id FROM face_suggestions").fetchone()[0] == 1


def test_validation_failure_preserves_the_completed_write(config, conn, monkeypatch):
    def failed_validation(handle):
        raise RuntimeError("measurement failed")

    monkeypatch.setattr(suggest, "_suggestion_rows", _suggestions)
    monkeypatch.setattr(suggest, "validate", failed_validation)
    with pytest.raises(RuntimeError, match="measurement failed"):
        suggest.run(config, conn)

    run = conn.execute("SELECT id, status, finished_at FROM analysis_runs "
                       "WHERE stage = ? ORDER BY id DESC LIMIT 1",
                       (suggest.STAGE,)).fetchone()
    assert run["status"] == "completed" and run["finished_at"]
    assert conn.execute("SELECT analysis_run_id FROM face_suggestions").fetchone()[0] == run["id"]
