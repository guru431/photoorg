"""Ctrl+C посреди записи кластеров лиц оставляет прежние кластеры на месте.

Кластеры — производное целиком: прежние удаляются, новые пишутся той же
транзакцией. Откат и смена статуса стояли только под `except Exception`,
поэтому `KeyboardInterrupt` шёл мимо обоих, а `finally` коммитил соединение:
часть новых кластеров вместо прежних, и прогон при этом `completed`
(воспроизведение 2026-10-12). То же со статусом у развёртки — а по завершённым
развёрткам решается, разрешён ли порог полному прогону.

Эмбеддинги и поиск соседей здесь не нужны: дефект живёт между `_store` и
`finally`, поэтому матрица и разбиение подменены готовыми.
"""

from __future__ import annotations

import numpy as np
import pytest

from photoorg import db
from photoorg.faces import cluster

EPS = 0.5


class Matrix:
    """Четыре лица, два кластера по два."""

    vectors = np.eye(4, dtype=np.float32)
    face_ids = np.array([1, 2, 3, 4])

    def __len__(self) -> int:
        return 4


@pytest.fixture
def conn(config, monkeypatch):
    handle = db.connect(config.storage.database)
    db.apply_migrations(handle)
    handle.execute(
        "INSERT INTO archive_roots (id, unc_path, created_at) VALUES (1, 'x', 'now')")
    handle.execute("INSERT INTO analysis_runs (id, stage, app_version, started_at, "
                   "status) VALUES (1, 'faces', 'test', 'now', 'completed')")
    for face in (1, 2, 3, 4):
        handle.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
            "size, state, first_seen_at) VALUES (?, 1, ?, ?, 10, 'indexed', 'now')",
            (face, f"{face}.jpg", f"{face}.jpg"))
        handle.execute(
            "INSERT INTO face_detections (id, media_id, analysis_run_id, ordinal, "
            "bbox_x, bbox_y, bbox_w, bbox_h, landmarks, det_score, quality_bin, "
            "created_at) VALUES (?, ?, 1, 0, 0.1, 0.1, 0.5, 0.5, '[]', 0.9, 'high', "
            "'now')", (face, face))
    handle.commit()
    monkeypatch.setattr(cluster.embcache, "load", lambda *args, **kwargs: Matrix())
    yield handle
    handle.close()


def last_run(conn, stage: str):
    return conn.execute("SELECT status, finished_at FROM analysis_runs "
                        "WHERE stage = ? ORDER BY id DESC LIMIT 1", (stage,)).fetchone()


def test_ctrl_c_inside_the_store_keeps_previous_clusters(config, conn, monkeypatch):
    monkeypatch.setattr(cluster, "calibrated_eps", lambda handle: [EPS])
    monkeypatch.setattr(
        cluster, "partition",
        lambda *args, **kwargs: cluster.Partition(
            labels=[0, 0, 1, 1], clusters={0: [0, 1], 1: [2, 3]}, core=[True] * 4))

    cluster.run(config, conn, eps=EPS)
    stored = ("SELECT c.analysis_run_id, c.label, m.face_id FROM face_clusters c "
              "JOIN face_cluster_members m ON m.cluster_id = c.id ORDER BY m.face_id")
    before = [tuple(row) for row in conn.execute(stored)]
    assert len(before) == 4

    medoid_of = cluster.medoid_of
    calls: list[int] = []

    def interrupted(vectors, members, **kwargs):
        # Первый кластер записан целиком, прерывание приходит на втором.
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return medoid_of(vectors, members, **kwargs)

    monkeypatch.setattr(cluster, "medoid_of", interrupted)
    with pytest.raises(KeyboardInterrupt):
        cluster.run(config, conn, eps=EPS)

    assert [tuple(row) for row in conn.execute(stored)] == before
    run = last_run(conn, cluster.STAGE)
    assert run["status"] == "interrupted" and run["finished_at"]


def test_interrupted_sweep_does_not_calibrate_its_eps(config, conn, monkeypatch):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cluster, "neighbors", interrupted)
    with pytest.raises(KeyboardInterrupt):
        cluster.sweep(config, conn, eps_values=[EPS])

    run = last_run(conn, cluster.SWEEP_STAGE)
    assert run["status"] == "interrupted" and run["finished_at"]
    assert cluster.calibrated_eps(conn) == []
