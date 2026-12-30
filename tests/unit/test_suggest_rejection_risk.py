"""Риск «отрицание попало бы в пакетное подтверждение» считается действующими порогами.

`_rejections_in_batch` звал `identity.decide` без переопределений, то есть по
умолчаниям `identity`, а предложения строятся по порогам из `faces/lab.py`.
После решения в лаборатории отчёт описывал не ту зону, в которой работает
система (ревью 2026-10-26).
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from photoorg import db
from photoorg.faces import identity, suggest
from photoorg.faces import people as people_mod

NOW = "2026-10-26T00:00:00+00:00"


def rejected_face(path):
    conn = db.connect(path)
    db.apply_migrations(conn)
    conn.execute("INSERT INTO archive_roots (unc_path, read_only, created_at) "
                 "VALUES ('\\\\host\\share', 1, ?)", (NOW,))
    conn.execute("INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                 "state, first_seen_at) VALUES (1, 1, 'a\\1.jpg', 'a\\1.jpg', "
                 "'indexed', ?)", (NOW,))
    conn.execute("INSERT INTO analysis_runs (id, stage, app_version, started_at, status) "
                 "VALUES (1, 'faces', '0.1.0', ?, 'completed')", (NOW,))
    conn.execute(
        "INSERT INTO face_detections (id, media_id, analysis_run_id, ordinal, bbox_x, "
        "bbox_y, bbox_w, bbox_h, landmarks, det_score, quality_bin, created_at) "
        "VALUES (1, 1, 1, 0, 0, 0, 1, 1, '[]', 0.9, 'high', ?)", (NOW,))
    conn.execute(
        "INSERT INTO face_embeddings (face_id, vector, dim, model_name, model_sha256, "
        "preprocessing_id) VALUES (1, ?, 2, 'm', 's', 'p')",
        (np.array([1.0, 0.0], dtype=np.float32).tobytes(),))
    person_id = people_mod.add_person(conn, "Анна")
    people_mod.reject(conn, 1, person_id)
    conn.commit()
    return conn, person_id


def matcher_for(person_id, *, high):
    """Сходство 0.56 и два голоса: в зоне пакета при умолчании 0.52, вне её при 0.60."""
    return SimpleNamespace(
        scores_of=lambda rows, vectors: (np.array([[0.56, 0.0]], dtype=np.float32),
                                        np.array([[2, 0]], dtype=np.int32)),
        index={person_id: 0, person_id + 1: 1}, deltas={},
        thresholds=SimpleNamespace(similarity_high=high,
                                   margin_min=identity.MARGIN_MIN))


def test_the_risk_follows_the_active_thresholds(tmp_path):
    conn, person_id = rejected_face(tmp_path / "catalog.sqlite3")
    try:
        default = suggest._rejections_in_batch(
            conn, matcher_for(person_id, high=identity.SIMILARITY_HIGH))
        raised = suggest._rejections_in_batch(conn, matcher_for(person_id, high=0.60))
    finally:
        conn.close()

    assert default == 1
    assert raised == 0, "порог из лаборатории выше сходства — пакета нет"
