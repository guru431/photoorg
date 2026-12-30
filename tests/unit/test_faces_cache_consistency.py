"""Матрица связывает каждый вектор с лицом даже после оборванной публикации."""

from __future__ import annotations

import numpy as np
import pytest

from photoorg import db
from photoorg.faces import embcache


@pytest.fixture
def conn():
    handle = db.connect(":memory:")
    db.apply_migrations(handle)
    handle.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                   "VALUES (1, 'x', 'fixed')")
    handle.execute("INSERT INTO media_files (id, archive_root_id, rel_path, "
                   "rel_path_key, size, state, first_seen_at) "
                   "VALUES (1, 1, 'a.jpg', 'a.jpg', 1, 'indexed', 'fixed')")
    for run in (1, 2):
        handle.execute("INSERT INTO analysis_runs (id, stage, app_version, "
                       "started_at, status) VALUES (?, 'faces', 'test', "
                       "'fixed', 'completed')", (run,))
    for face_id, vector in ((1, [1.0, 0.0]), (3, [0.0, 1.0])):
        handle.execute("INSERT INTO face_detections (id, media_id, "
                       "analysis_run_id, ordinal, bbox_x, bbox_y, bbox_w, bbox_h, "
                       "landmarks, det_score, quality_bin, created_at) "
                       "VALUES (?, 1, 1, ?, 0.1, 0.1, 0.5, 0.5, '[]', 0.9, "
                       "'high', 'fixed')", (face_id, face_id))
        handle.execute("INSERT INTO face_embeddings (face_id, vector, dim, "
                       "model_name, model_sha256, preprocessing_id) "
                       "VALUES (?, ?, 2, 'test', 'same-model', 'same-prep')",
                       (face_id, np.array(vector, dtype=np.float32).tobytes()))
    handle.commit()
    yield handle
    handle.close()


@pytest.mark.parametrize("stale_ids", [[1], [2, 3]])
def test_legacy_pairs_are_rebuilt_even_when_their_lengths_match(
        conn, tmp_path, stale_ids):
    mark = embcache.fingerprint(conn)
    base = embcache.root(tmp_path)
    base.mkdir(parents=True)
    vectors, face_ids = embcache.read_database(conn)
    np.save(base / f"vectors-{mark}.npy", vectors)
    np.save(base / f"faces-{mark}.npy", np.array(stale_ids, dtype=np.int64))

    result = embcache.load(conn, tmp_path)

    assert not result.from_cache
    np.testing.assert_array_equal(result.vectors, vectors)
    np.testing.assert_array_equal(result.face_ids, face_ids)
    assert not (base / f"faces-{mark}.npy").exists()


def test_interrupt_while_writing_ids_keeps_the_previous_matrix(
        conn, tmp_path, monkeypatch):
    initial = embcache.load(conn, tmp_path)
    target = embcache.root(tmp_path) / f"vectors-{initial.fingerprint}.npy"
    before = target.read_bytes()
    save = np.save
    calls = 0

    def interrupted(handle, values, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt
        return save(handle, values, **kwargs)

    monkeypatch.setattr(embcache, "read_database", lambda handle: (
        np.array([[0.5, 0.5], [0.0, 1.0]], dtype=np.float32),
        np.array([2, 3], dtype=np.int64)))
    monkeypatch.setattr(np, "save", interrupted)
    with pytest.raises(KeyboardInterrupt):
        embcache.load(conn, tmp_path, rebuild=True)

    assert target.read_bytes() == before
    assert not list(target.parent.glob("*.part"))
    assert not list(target.parent.glob("*.tmp.npy"))
    again = embcache.load(conn, tmp_path)
    assert again.from_cache
    np.testing.assert_array_equal(again.vectors, initial.vectors)
    np.testing.assert_array_equal(again.face_ids, initial.face_ids)


@pytest.mark.parametrize("vectors, face_ids", [
    (np.eye(2, dtype=np.float32), np.array([1], dtype=np.int64)),
    (np.eye(2, dtype=np.float64), np.array([1, 3], dtype=np.int64)),
    (np.ones(2, dtype=np.float32), np.array([1, 3], dtype=np.int64)),
])
def test_malformed_combined_cache_is_rebuilt(conn, tmp_path, vectors, face_ids):
    initial = embcache.load(conn, tmp_path)
    target = embcache.root(tmp_path) / f"vectors-{initial.fingerprint}.npy"
    with target.open("wb") as handle:
        np.save(handle, vectors, allow_pickle=False)
        np.save(handle, face_ids, allow_pickle=False)

    result = embcache.load(conn, tmp_path)

    assert not result.from_cache
    np.testing.assert_array_equal(result.vectors, initial.vectors)
    np.testing.assert_array_equal(result.face_ids, initial.face_ids)


def test_replacing_faces_in_a_new_run_invalidates_the_same_count_and_ids(
        conn, tmp_path):
    initial = embcache.load(conn, tmp_path)
    # SQLite вправе повторно выдать id последней удалённой детекции. Размер,
    # максимум id и модель прежние, а вектор уже принадлежит новому прогону.
    conn.execute("DELETE FROM face_detections WHERE id = 3")
    conn.execute("INSERT INTO face_detections (id, media_id, analysis_run_id, "
                 "ordinal, bbox_x, bbox_y, bbox_w, bbox_h, landmarks, det_score, "
                 "quality_bin, created_at) VALUES (3, 1, 2, 3, 0.1, 0.1, 0.5, "
                 "0.5, '[]', 0.9, 'high', 'fixed')")
    changed = np.array([-1.0, 0.0], dtype=np.float32)
    conn.execute("INSERT INTO face_embeddings (face_id, vector, dim, model_name, "
                 "model_sha256, preprocessing_id) "
                 "VALUES (3, ?, 2, 'test', 'same-model', 'same-prep')",
                 (changed.tobytes(),))
    conn.commit()

    result = embcache.load(conn, tmp_path)

    assert result.fingerprint != initial.fingerprint
    assert not result.from_cache
    np.testing.assert_array_equal(result.face_ids, initial.face_ids)
    np.testing.assert_array_equal(result.vectors[1], changed)
    assert embcache.load(conn, tmp_path).from_cache


def test_clear_reports_access_denied_and_can_be_retried(tmp_path, monkeypatch):
    target = embcache.root(tmp_path) / "vectors-test.npy"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"biometrics")
    remove = embcache.os.remove

    def denied(item):
        if item.name == target.name:
            raise PermissionError("нет доступа")
        return remove(item)

    monkeypatch.setattr(embcache.os, "remove", denied)
    with pytest.raises(PermissionError):
        embcache.clear(tmp_path)
    assert target.exists()
    monkeypatch.setattr(embcache.os, "remove", remove)
    assert embcache.clear(tmp_path) == 1
    assert not target.exists()


def test_current_matrix_mapping_is_closed_and_stale_revisions_are_ignored(conn, tmp_path, monkeypatch):
    original = embcache.load(conn, tmp_path)
    probe = np.array([1., 0.], dtype=np.float32)
    conn.execute("BEGIN")
    try:
        assert embcache.cached_top(conn, tmp_path, probe, exclude=1, limit=1) == [(0., -3)]
        with monkeypatch.context() as patch:
            patch.setattr(embcache.paths, "network_filesystem", lambda _path: "SMB")
            assert embcache.cached_top(conn, tmp_path, probe, exclude=None, limit=2) is None
    finally:
        conn.rollback()

    conn.execute("UPDATE face_embeddings SET vector = ? WHERE face_id = 3", (probe.tobytes(),))
    conn.commit()
    conn.execute("BEGIN")
    try:
        assert embcache.cached_top(conn, tmp_path, probe, exclude=None, limit=2) is None
    finally:
        conn.rollback()
    (embcache.root(tmp_path) / f"vectors-{original.fingerprint}.npy").unlink()


def test_clear_removes_an_interrupted_matrix_publication(tmp_path):
    base = embcache.root(tmp_path)
    base.mkdir()
    interrupted = base / ".vectors-test.npy.unfinished.part"
    interrupted.write_bytes(b"synthetic matrix")
    assert embcache.clear(tmp_path) == 1
    assert not interrupted.exists()
