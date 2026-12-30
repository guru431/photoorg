"""Регрессии очереди, несовместимых моделей и калибровочных метрик на синтетике."""

import numpy as np
import pytest
from types import SimpleNamespace

from photoorg import crossref, db, errors, workspace
from photoorg.faces import active, cluster, identity, lab, people, runner, suggest, tasks, validation
from photoorg.review import ReviewError
from photoorg.web import queries, session
from photoorg.web.routes import actions
from photoorg.web.render import Denied

NOW = "2026-11-06T00:00:00+00:00"


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "utcnow", lambda: NOW)
    monkeypatch.setattr(db, "utcnow", lambda: NOW)
    conn = db.connect(tmp_path / "catalog.sqlite3")
    db.apply_migrations(conn)
    conn.execute("INSERT INTO archive_roots (id,unc_path,read_only,created_at) "
                 "VALUES (1,'synthetic',1,?)", (NOW,))
    conn.execute("INSERT INTO analysis_runs (id,stage,app_version,started_at,status) "
                 "VALUES (1,'faces','test',?,'completed')", (NOW,))
    for media_id in range(1, 7):
        conn.execute("INSERT INTO media_files (id,archive_root_id,rel_path,rel_path_key,"
                     "state,first_seen_at) VALUES (?,1,?,?,'indexed',?)",
                     (media_id, f"event{media_id}/a.jpg", f"event{media_id}/a.jpg", NOW))
        conn.execute("INSERT INTO media_metadata (media_id,datetime_original,updated_at) "
                     "VALUES (?,'2020-06-01T12:00:00',?)", (media_id, NOW))
        conn.execute("INSERT INTO face_detections (id,media_id,analysis_run_id,ordinal,"
                     "bbox_x,bbox_y,bbox_w,bbox_h,landmarks,det_score,quality_bin,quality,created_at) "
                     "VALUES (?,?,1,0,0.1,0.1,0.2,0.2,'[]',0.9,'high',0.9,?)",
                     (media_id, media_id, NOW))
        conn.execute("INSERT INTO face_embeddings (face_id,vector,dim,model_name,model_sha256,"
                     "preprocessing_id) VALUES (?,?,2,'m','A','p')",
                     (media_id, np.array([1., 0.], dtype=np.float32).tobytes()))
    validation.freeze(conn)
    conn.execute("UPDATE validation_manifest SET held=(media_id IN (3,4))")
    person_id = people.add_person(conn, "Синтетический человек")
    for face_id in (1, 2, 3):
        people.confirm(conn, face_id, person_id)
    people.mark_not_in_directory(conn, 4)
    suggest.rebuild_prototypes(conn, 1, suggest.SuggestCounters())
    conn.commit()
    yield conn, person_id
    conn.close()


def test_incompatible_candidate_refuses_before_old_suggestions_are_removed(catalog):
    conn, person_id = catalog
    suggest.suggest_faces(conn, 1, suggest.SuggestCounters())
    old = list(conn.execute("SELECT * FROM face_suggestions"))
    conn.execute("UPDATE face_embeddings SET model_sha256='B' WHERE face_id=5")
    with pytest.raises(ReviewError, match="несовместим"):
        suggest.suggest_faces(conn, 1, suggest.SuggestCounters())
    assert list(conn.execute("SELECT * FROM face_suggestions")) == old
    with pytest.raises(ReviewError, match="несовместим"):
        lab.measure(conn)


def test_both_reports_count_distractors_and_refuse_independent_acceptance(catalog):
    conn, _ = catalog
    measured = lab.measure(conn)
    reported = suggest.validate(conn)
    assert measured["precision"] == .5
    assert measured["batch"] == 2
    for key in ("precision", "batch", "correct", "auto_confirm_allowed", "evaluation_role"):
        assert reported[key] == measured[key]
    assert measured["evaluation_role"] == "calibration"
    assert measured["independent"] is False
    assert measured["auto_confirm_allowed"] is False
    decision = lab.decide(conn, similarity_high=.6, margin_min=.06)
    assert decision["after"]["independent"] is False


def test_evaluation_does_not_consume_previous_rejections(catalog):
    conn, person_id = catalog
    before = lab.measure(conn)
    people.reject(conn, 4, person_id)
    after = lab.measure(conn)
    assert after["batch"] == before["batch"] == 2
    assert after["far"] == before["far"] == 1.0
    assert suggest.validate(conn)["precision"] == before["precision"]


def test_person_lab_only_counts_mistakes_predicting_the_selected_person(catalog):
    conn, first = catalog
    second = people.add_person(conn, "Другой синтетический человек")
    conn.execute("UPDATE validation_manifest SET held = (media_id IN (3,4,6))")
    conn.execute("UPDATE face_embeddings SET vector = ? WHERE face_id IN (4,5)",
                 (np.array([0., 1.], dtype=np.float32).tobytes(),))
    people.confirm(conn, 5, second)
    people.confirm(conn, 6, second)
    suggest.rebuild_prototypes(conn, 1, suggest.SuggestCounters())
    found = lab.measure(conn, person_id=first)
    assert found["holdout"] == 1
    assert found["batch"] == 2
    assert found["precision"] == .5
    assert found["far"] == 0.0
    assert [row["face_id"] for row in found["false_accept"]] == [6]


def test_a_threshold_decision_cannot_publish_after_model_revision_changes(catalog):
    conn, _ = catalog
    decision = lab.prepare_decision(conn, similarity_high=.6, margin_min=.06)
    conn.execute("UPDATE face_detections SET det_score = .8 WHERE id = 1")
    with pytest.raises(ReviewError, match="изменились"):
        lab.record_decision(conn, decision)
    assert lab.history(conn) == []


def test_reject_replaces_confirmation_after_box_drift(catalog):
    conn, person_id = catalog
    conn.execute("UPDATE face_detections SET bbox_x = .11 WHERE id = 1")
    batch = "reject-after-relink"
    people.reject(conn, 1, person_id, batch_id=batch)
    statuses = conn.execute("SELECT status FROM face_assignments WHERE face_id = 1")
    assert [row[0] for row in statuses] == ["rejected"]
    people.undo_batch(conn, batch)
    statuses = conn.execute("SELECT status FROM face_assignments WHERE face_id = 1")
    assert [row[0] for row in statuses] == ["confirmed"]


def test_person_coverage_does_not_load_embedding_blobs(catalog):
    from sqlite3 import SQLITE_DENY, SQLITE_OK, SQLITE_READ

    conn, person_id = catalog
    conn.execute("DELETE FROM person_prototypes WHERE person_id = ?", (person_id,))

    def authorizer(action, table, column, _database, _trigger):
        if (action, table, column) == (SQLITE_READ, "face_embeddings", "vector"):
            return SQLITE_DENY
        return SQLITE_OK

    conn.set_authorizer(authorizer)
    try:
        assert queries.coverage_gaps_of(conn, person_id) == [(2019, 2021)]
    finally:
        conn.set_authorizer(None)


def test_unknown_suggestions_do_not_consume_active_scan_budget(catalog):
    conn, first = catalog
    second = people.add_person(conn, "Второй синтетический человек")
    conn.executemany("INSERT INTO face_suggestions (face_id, analysis_run_id, person_id, "
                     "runner_up_id, margin, zone, created_at) VALUES (?,1,?,?,?, ?,?)",
                     [(5, None, first, .01, "unknown", NOW),
                      (6, first, second, .04, "suggested", NOW)])
    assert [task.face_id for task in active.tasks(conn, scan=1)["tasks"]] == [6]


def test_mixed_cluster_ignores_a_stale_wide_margin_and_previews_its_bridge(catalog):
    conn, first = catalog
    second = people.add_person(conn, "Ещё один синтетический человек")
    people.confirm(conn, 4, second)
    conn.execute("INSERT INTO face_clusters (id, analysis_run_id, label, size, core_size, "
                 "eps, min_samples, people_inside, created_at) VALUES (1,1,1,3,3,.4,3,2,?)", (NOW,))
    conn.executemany("INSERT INTO face_cluster_members (cluster_id, face_id, is_core) VALUES (1,?,0)",
                     [(1,), (4,), (5,)])
    conn.execute("INSERT INTO face_suggestions (face_id, analysis_run_id, person_id, runner_up_id, "
                 "margin, zone, created_at) VALUES (5,1,?,?,.2,'batch',?)", (first, second, NOW))
    chosen = active.tasks(conn, scan=1)["tasks"]
    assert [(task.face_id, task.origin) for task in chosen] == [(5, "cluster")]
    conn.execute("UPDATE face_cluster_members SET is_core=1")
    assert cluster.bridge_preview(conn, 1) == {"faces": [{"id": 5, "media_id": 5}], "sizes": [1, 1]}
    chosen = active.tasks(conn, scan=1)["tasks"]
    assert [(task.face_id, task.origin) for task in chosen] == [(5, "bridge")]


def test_clustering_collapses_burst_members_without_crossing_manual_constraints(catalog):
    conn, _ = catalog
    conn.execute("INSERT INTO series (id, analysis_run_id, started_at, finished_at, member_count, "
                 "best_media_id, best_source, created_at) VALUES (1,1,?,?,3,1,'score',?)",
                 (NOW, NOW, NOW))
    conn.executemany("INSERT INTO series_members (series_id, media_id, rank) VALUES (1,?,?)",
                     [(1, 1), (2, 2), (3, 3)])
    vectors = np.array([[1., 0.]] * 4, dtype=np.float32)
    view = cluster._series_groups(conn, vectors, np.array([1, 2, 3, 4]),
                                  np.ones(4, dtype=bool), lambda a, b: {a, b} == {0, 2})
    assert view.groups == [[0, 1], [2], [3]]
    assert view.forbidden(0, 1)
    expanded = view.expand(cluster.Partition([0, 1, 0], core=[True, False, True]))
    assert expanded.labels == [0, 0, 1, 0]
    assert expanded.representatives == {0: [0, 3], 1: [2]}


def test_bridge_preview_cut_requires_both_parallel_bridges():
    graph = [[1, 2], [0, 3], [0, 3], [1, 2]]
    assert cluster.bridge_cut(graph, {0: 1, 3: 2}) == [1, 2]
    assert cluster.bridge_cut(graph, {0: 1, 3: 2}, limit=1) == []
    assert cluster.bridge_cut(graph, {0: 1, 1: 1, 3: 2}) == []


def test_age_context_improves_synthetic_holdout_ranking_only_with_a_matching_interval(catalog):
    conn, first = catalog
    second = people.add_person(conn, "Другой синтетический человек")
    people.confirm(conn, 3, second)
    people.confirm(conn, 5, second)
    suggest.rebuild_prototypes(conn, 1, suggest.SuggestCounters())
    conn.execute("UPDATE person_prototypes SET interval_start=1998, interval_end=2000 "
                 "WHERE face_id=1")
    conn.execute("UPDATE face_embeddings SET vector = ? WHERE face_id=2",
                 (np.array([0., 1.], dtype=np.float32).tobytes(),))
    conn.execute("UPDATE face_embeddings SET vector = ? WHERE face_id=5",
                 (np.array([.98, .199], dtype=np.float32).tobytes(),))
    plain = lab.score_samples(conn, age_context=False)
    contextual = lab.score_samples(conn)
    assert plain.matcher.people[int(plain.genuine[0][0].argmax())] == first
    assert contextual.matcher.people[int(contextual.genuine[0][0].argmax())] == second
    scores, _ = contextual.matcher.scores(np.array([[1., 0.]]), years=[2040])
    assert scores[0, contextual.matcher.index[first]] == pytest.approx(1.0)
    assert contextual.matcher.interval_match(second, 2020, None)


def test_terminal_answers_and_candidate_rejections_hide_person_suggestions(catalog):
    conn, person_id = catalog
    suggest.suggest_faces(conn, 1, suggest.SuggestCounters())
    assert 5 in [row["face_id"] for row in queries.person_zone(conn, person_id, identity.ZONE_BATCH)]
    people.reject(conn, 5, person_id)
    assert 5 not in [row["face_id"] for row in queries.person_zone(conn, person_id, identity.ZONE_BATCH)]
    assert 5 in [row["face_id"] for row in queries.unresolved_faces(conn)]
    task = next(row for row in session.items(conn, 'faces') if row['face_id'] == 5)
    assert person_id not in [person['id'] for person in task['candidates']]
    before = session.remaining(conn, "faces")
    batch_id, _ = people.confirm_batch(conn, [5], person_id)
    assert session.remaining(conn, "faces") == before - 1
    people.undo_batch(conn, batch_id)
    assert 5 in [row["face_id"] for row in queries.unresolved_faces(conn)]
    people.mark_not_in_directory(conn, 5)
    assert 5 not in [row["face_id"] for row in queries.person_zone(conn, person_id, identity.ZONE_BATCH)]
    assert 5 not in [row["face_id"] for row in queries.unresolved_faces(conn)]


def test_old_page_snapshot_does_not_label_reused_face_id(catalog):
    conn, _ = catalog
    original = conn.execute("SELECT * FROM face_detections WHERE id=5").fetchone()
    stamp = tasks.snapshot(original)
    actions.guard_faces(conn, {5: stamp})
    conn.execute("UPDATE face_detections SET media_id=6, ordinal=1 WHERE id=5")
    with pytest.raises(Denied) as error:
        actions.guard_faces(conn, {5: stamp})
    assert error.value.status == 409
    with pytest.raises(Denied):
        actions.guard_faces(conn, {5: ""})


def test_deferral_persists_relinks_expires_and_preserves_answers(catalog, monkeypatch):
    conn, _ = catalog
    original_answers = [tuple(row) for row in conn.execute("SELECT * FROM face_assignments")]
    held = [tuple(row) for row in conn.execute("SELECT * FROM validation_manifest")]
    deferred_id = tasks.defer(conn, 5, reason="проверить позже", until="2026-11-07")
    conn.commit()
    assert 5 not in [row["face_id"] for row in queries.unresolved_faces(conn)]
    row = dict(conn.execute("SELECT * FROM face_detections WHERE id=5").fetchone())
    conn.execute("DELETE FROM face_detections WHERE id=5")
    assert tasks.listing(conn)[0]["face_id"] is None
    row["id"] = 50
    conn.execute("INSERT INTO face_detections (" + ",".join(row) + ") VALUES (" +
                 ",".join("?" * len(row)) + ")", list(row.values()))
    row["geom_key"] = identity.geom_key(.1, .1, .2, .2)
    tasks.relink(conn, 5, [row])
    assert tasks.listing(conn)[0]["face_id"] == 50
    assert 50 not in [item["face_id"] for item in queries.unresolved_faces(conn)]
    monkeypatch.setattr(db, "utcnow", lambda: "2026-11-08T00:00:00+00:00")
    assert 50 in [item["face_id"] for item in queries.unresolved_faces(conn)]
    tasks.cancel(conn, deferred_id)
    assert tasks.listing(conn) == []
    assert [tuple(item) for item in conn.execute("SELECT * FROM face_assignments")] == original_answers
    assert [tuple(item) for item in conn.execute("SELECT * FROM validation_manifest")] == held
    assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action IN ('face-defer','face-resume')").fetchone()[0] == 2


def test_detection_closes_crop_errors_only_after_all_required_crops_land(catalog, tmp_path):
    conn, _ = catalog
    conn.execute("UPDATE face_detections SET media_id=5, ordinal=1 WHERE id=6")
    runner.record_error(conn, media_id=5, run_id=None, rel_path="event5/a.jpg",
                        stage=runner.CROP_STAGE,
                        classified=errors.Classified(errors.CROP_MISSING, True, None, "old failure"))
    conn.commit()
    root = tmp_path / "crops"
    counters = runner.FaceCounters()
    keys = [runner.cache.face_crop_key(5, ordinal, runner.CROP_VERSION) for ordinal in range(2)]
    unresolved = "SELECT COUNT(*) FROM file_errors WHERE stage = ? AND resolved_at IS NULL"

    assert runner.publish_crops(conn, root, [(5, keys[0], b"first")], counters=counters) == 1
    assert conn.execute(unresolved, (runner.CROP_STAGE,)).fetchone()[0] == 1

    assert runner.publish_crops(conn, root, [(6, keys[1], b"second")], counters=counters) == 1
    assert conn.execute(unresolved, (runner.CROP_STAGE,)).fetchone()[0] == 0


def test_undo_never_restores_a_reused_detection_id_from_another_media(catalog):
    conn, person_id = catalog
    people.reject(conn, 5, person_id)
    batch, _ = people.confirm_batch(conn, [5], person_id)
    old = dict(conn.execute("SELECT * FROM face_detections WHERE id=5").fetchone())
    conn.execute("DELETE FROM face_detections WHERE id=5")
    old["media_id"], old["ordinal"] = 6, 1
    conn.execute("INSERT INTO face_detections (" + ",".join(old) + ") VALUES (" +
                 ",".join("?" * len(old)) + ")", list(old.values()))
    people.undo_batch(conn, batch)
    restored = conn.execute("SELECT media_id, face_id, status FROM face_assignments "
                            "WHERE media_id=5").fetchone()
    assert tuple(restored) == (5, None, 'rejected')


def test_new_archive_overlap_is_checked_before_rebuilding_frozen_prototypes(catalog, monkeypatch):
    conn, _ = catalog
    conn.execute("UPDATE media_files SET content_hash='same', content_hash_algo='sha256', size=100")
    before = [tuple(row) for row in conn.execute("SELECT * FROM person_prototypes")]
    space = SimpleNamespace(root=None, archives=[SimpleNamespace(id='main'), SimpleNamespace(id='new')])
    monkeypatch.setattr(workspace, "of_config", lambda config: space)
    monkeypatch.setattr(crossref, "_read", lambda *args: [
        {"id": 1, "content_hash": "same", "content_hash_algo": "sha256", "size": 100}])
    with pytest.raises(ReviewError, match="подключён архив"):
        suggest.run(SimpleNamespace(archive_id='main'), conn)
    assert [tuple(row) for row in conn.execute("SELECT * FROM person_prototypes")] == before
