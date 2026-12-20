"""Правила распознавания: пороги, прототипы, зоны, статистика (этап 6).

Проверяется именно то, из-за чего человеку может быть показано чужое имя:
граница зон, ограничение самоподтверждения и поведение метрик на малых выборках.
"""

from __future__ import annotations

import numpy as np
import pytest

from photoorg import db
from photoorg.faces import identity, validation
from photoorg.review import ReviewError


# --- геометрия и якорь разметки ---------------------------------------------

def test_geom_key_stable_and_distinct():
    first = identity.geom_key(0.1, 0.2, 0.3, 0.4)
    assert first == identity.geom_key(0.1, 0.2, 0.3, 0.4)
    # Разница меньше кванта не меняет ключ, различимая — меняет.
    assert first == identity.geom_key(0.1 + 1e-8, 0.2, 0.3, 0.4)
    assert first != identity.geom_key(0.11, 0.2, 0.3, 0.4)


def test_iou_basic():
    assert identity.iou((0, 0, 1, 1), (0, 0, 1, 1)) == pytest.approx(1.0)
    assert identity.iou((0, 0, 1, 1), (2, 2, 1, 1)) == 0.0
    assert identity.iou((0, 0, 2, 2), (1, 1, 2, 2)) == pytest.approx(1 / 7)


def test_relink_prefers_exact_key_then_iou():
    labels = [
        {"id": 1, "geom_key": identity.geom_key(0.1, 0.1, 0.2, 0.2),
         "bbox_x": 0.1, "bbox_y": 0.1, "bbox_w": 0.2, "bbox_h": 0.2},
        {"id": 2, "geom_key": identity.geom_key(0.5, 0.5, 0.2, 0.2),
         "bbox_x": 0.5, "bbox_y": 0.5, "bbox_w": 0.2, "bbox_h": 0.2},
    ]
    detections = [
        # Первая рамка совпадает точно, вторая сдвинулась на несколько процентов.
        {"id": 11, "geom_key": identity.geom_key(0.1, 0.1, 0.2, 0.2),
         "bbox_x": 0.1, "bbox_y": 0.1, "bbox_w": 0.2, "bbox_h": 0.2},
        {"id": 12, "geom_key": identity.geom_key(0.51, 0.51, 0.2, 0.2),
         "bbox_x": 0.51, "bbox_y": 0.51, "bbox_w": 0.2, "bbox_h": 0.2},
    ]
    assert identity.relink(labels, detections) == {1: 11, 2: 12}


def test_relink_leaves_orphan_when_face_disappeared():
    labels = [{"id": 1, "geom_key": "x", "bbox_x": 0.1, "bbox_y": 0.1,
               "bbox_w": 0.05, "bbox_h": 0.05}]
    detections = [{"id": 11, "geom_key": "y", "bbox_x": 0.8, "bbox_y": 0.8,
                   "bbox_w": 0.05, "bbox_h": 0.05}]
    assert identity.relink(labels, detections) == {1: None}


def test_relink_never_gives_one_detection_to_two_labels():
    labels = [
        {"id": 1, "geom_key": "a", "bbox_x": 0.10, "bbox_y": 0.1,
         "bbox_w": 0.2, "bbox_h": 0.2},
        {"id": 2, "geom_key": "b", "bbox_x": 0.11, "bbox_y": 0.1,
         "bbox_w": 0.2, "bbox_h": 0.2},
    ]
    detections = [{"id": 11, "geom_key": "c", "bbox_x": 0.10, "bbox_y": 0.1,
                   "bbox_w": 0.2, "bbox_h": 0.2}]
    mapping = identity.relink(labels, detections)
    assert sorted(mapping.values(), key=lambda value: (value is None, value)) \
        == [11, None]


# --- пригодность лица -------------------------------------------------------

def test_frontality_full_face_and_profile():
    straight = np.array([[0, 0], [10, 0], [5, 5], [2, 10], [8, 10]], dtype=float)
    assert identity.frontality(straight) == pytest.approx(1.0)
    turned = np.array([[0, 0], [10, 0], [9.5, 5], [2, 10], [8, 10]], dtype=float)
    assert identity.frontality(turned) < 0.3


def test_quality_bins():
    _, big = identity.quality(face_px=300, sharpness=200, front=1.0, truncated=False)
    assert big == identity.BIN_HIGH
    _, tiny = identity.quality(face_px=20, sharpness=200, front=1.0, truncated=False)
    assert tiny == identity.BIN_LOW
    # Обрезанное краем лицо не поднимается выше среднего бина.
    _, cut = identity.quality(face_px=300, sharpness=200, front=1.0, truncated=True)
    assert cut == identity.BIN_MID


def test_quality_grows_with_size():
    small, _ = identity.quality(face_px=60, sharpness=100, front=1.0, truncated=False)
    large, _ = identity.quality(face_px=200, sharpness=100, front=1.0, truncated=False)
    assert large > small


# --- возрастные интервалы ---------------------------------------------------

def test_interval_is_shorter_for_children():
    child = identity.interval_of(2015, birth_year=2010)
    assert child[1] - child[0] == identity.INTERVAL_CHILD_YEARS - 1
    adult = identity.interval_of(2015, birth_year=1980)
    assert adult[1] - adult[0] == identity.INTERVAL_ADULT_YEARS - 1


def test_interval_without_birth_year_is_adult():
    interval = identity.interval_of(2015, birth_year=None)
    assert interval[1] - interval[0] == identity.INTERVAL_ADULT_YEARS - 1
    assert interval[0] <= 2015 <= interval[1]


# --- прототипы --------------------------------------------------------------

def _unit(values: list[float]) -> np.ndarray:
    vector = np.array(values, dtype=np.float32)
    return vector / np.linalg.norm(vector)


def test_medoids_are_deterministic_and_diverse():
    vectors = np.stack([_unit([1, 0, 0]), _unit([0.99, 0.1, 0]), _unit([0, 1, 0]),
                        _unit([0, 0, 1])])
    first = identity.medoids(vectors, 3)
    assert first == identity.medoids(vectors, 3)
    assert len(set(first)) == 3
    # Три представителя не могут оказаться двумя почти одинаковыми векторами.
    assert not ({0, 1} <= set(first) and len(first) == 2)


def test_medoids_handle_fewer_points_than_asked():
    vectors = np.stack([_unit([1, 0]), _unit([0, 1])])
    assert len(identity.medoids(vectors, 5)) == 2
    assert identity.medoids(np.zeros((0, 4), dtype=np.float32), 3) == []


def test_auto_prototypes_never_exceed_manual():
    vectors = np.stack([_unit([1, 0, 0])] * 12)
    manual, auto = [0], list(range(1, 12))
    chosen = identity.select_prototypes(manual, auto, vectors)
    picked_auto = [index for index in chosen if index in auto]
    picked_manual = [index for index in chosen if index in manual]
    assert len(picked_auto) <= len(picked_manual)


def test_interval_without_manual_references_gets_no_prototypes():
    """Интервал, подтверждённый только автоматикой, остаётся пробелом покрытия."""
    vectors = np.stack([_unit([1, 0, 0])] * 8)
    assert identity.select_prototypes([], list(range(8)), vectors) == []


def test_all_manual_fills_whole_budget():
    vectors = np.stack([_unit([1, 0, 0]), _unit([0, 1, 0]), _unit([0, 0, 1]),
                        _unit([1, 1, 0]), _unit([1, 0, 1])])
    chosen = identity.select_prototypes([0, 1, 2, 3, 4], [], vectors)
    assert len(chosen) == 5


# --- ранжирование и зоны ----------------------------------------------------

def test_rank_aggregates_inside_person_then_between_people():
    people, best, votes = identity.aggregate({
        7: np.array([0.4, 0.8, 0.1], dtype=np.float32),
        9: np.array([0.6], dtype=np.float32),
    })
    person, similarity, count, runner, runner_score = identity.rank_reduced(
        people, best, votes)
    assert person == 7
    assert similarity == pytest.approx(0.8)
    assert runner == 9 and runner_score == pytest.approx(0.6)
    # Голоса считают прототипы этого человека выше нижнего порога, а не все.
    assert count == 2


def test_rejected_person_is_removed_from_ranking_entirely():
    people, best, votes = identity.aggregate({
        7: np.array([0.9], dtype=np.float32),
        9: np.array([0.6], dtype=np.float32),
    })
    person, similarity, _, runner, _ = identity.rank_reduced(
        people, best, votes, excluded={7})
    assert person == 9 and similarity == pytest.approx(0.6)
    assert runner is None


def test_ranking_returns_nothing_when_every_person_is_rejected():
    people, best, votes = identity.aggregate({7: np.array([0.9], dtype=np.float32)})
    assert identity.rank_reduced(people, best, votes, excluded={7})[0] is None


@pytest.mark.parametrize("scores, excluded, expected", [
    ([-0.3, -0.8], set(), (7, -0.3, 9, -0.8)),
    ([0.5, -0.8], set(), (7, 0.5, 9, -0.8)),
    ([-1.0, -0.8], {9}, (7, -1.0, None, 0.0)),
])
def test_negative_similarity_is_distinct_from_rejection(scores, excluded, expected):
    person, similarity, _, runner, runner_score = identity.rank_reduced(
        [7, 9], np.array(scores, dtype=np.float32), np.zeros(2, dtype=np.int32),
        excluded=excluded)
    assert (person, runner) == (expected[0], expected[2])
    assert similarity == pytest.approx(expected[1])
    assert runner_score == pytest.approx(expected[3])


def test_low_quality_never_reaches_batch_zone():
    verdict = identity.decide(person_id=1, similarity=0.9, margin=0.5, votes=5,
                              quality_bin=identity.BIN_LOW)
    assert verdict.zone == identity.ZONE_SUGGESTED


def test_single_prototype_hit_is_not_enough_for_batch():
    verdict = identity.decide(person_id=1, similarity=0.9, margin=0.5, votes=1,
                              quality_bin=identity.BIN_HIGH)
    assert verdict.zone == identity.ZONE_SUGGESTED


def test_small_margin_keeps_face_in_review():
    verdict = identity.decide(person_id=1, similarity=0.9, margin=0.01, votes=4,
                              quality_bin=identity.BIN_HIGH)
    assert verdict.zone == identity.ZONE_SUGGESTED


def test_zones_by_similarity():
    low = identity.decide(person_id=1, similarity=0.1, margin=0.5, votes=4,
                          quality_bin=identity.BIN_HIGH)
    assert low.zone == identity.ZONE_UNKNOWN and low.person_id is None

    high = identity.decide(person_id=1, similarity=0.9, margin=0.5, votes=4,
                           quality_bin=identity.BIN_HIGH)
    assert high.zone == identity.ZONE_BATCH


def test_personal_delta_raises_both_thresholds():
    strict = identity.decide(person_id=1, similarity=0.55, margin=0.5, votes=4,
                             quality_bin=identity.BIN_HIGH, delta=0.1)
    assert strict.zone == identity.ZONE_SUGGESTED
    plain = identity.decide(person_id=1, similarity=0.55, margin=0.5, votes=4,
                            quality_bin=identity.BIN_HIGH)
    assert plain.zone == identity.ZONE_BATCH


# --- статистика -------------------------------------------------------------

def test_wilson_is_conservative_on_small_samples():
    low_small, _ = identity.wilson(10, 10)
    low_large, _ = identity.wilson(1000, 1000)
    assert low_small < low_large < 1.0


def test_auto_confirm_requires_sample_size_not_just_share():
    # Десять из десяти — «100% precision», но объёма недостаточно.
    assert not identity.auto_confirm_allowed(10, 10)
    assert identity.auto_confirm_allowed(200, 200)
    assert not identity.auto_confirm_allowed(190, 200)


def test_far_curve_requires_distractors():
    assert identity.far_curve([(True, 0.9)], []) == []


def test_rate_at_far_picks_best_point_within_budget():
    curve = identity.far_curve(
        [(True, 0.9), (True, 0.8), (False, 0.4)],
        [0.35, 0.30, 0.20, 0.10])
    point = identity.rate_at_far(curve, 0.25)
    assert point is not None and point["far"] <= 0.25
    assert point["rate"] == pytest.approx(2 / 3)


def test_validation_split_keeps_a_series_on_one_side():
    """Разделение по кадру клало near-duplicate кадр серии в проверочную выборку.

    Кадры одной серии почти идентичны, а `geom_key` у них разные. Прежний отбор —
    хеш геометрии рамки — разводил их по разные стороны, и измеренная precision
    оказывалась завышена на неизвестную величину (раздел 12.4 плана).
    """
    conn = db.connect(":memory:")
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (unc_path, read_only, created_at) "
                     "VALUES ('\\\\\\\\host\\\\share', 1, '2026-08-03T00:00:00+00:00')")
        for index in range(20):
            conn.execute(
                "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, "
                "size, state, format, first_seen_at) "
                "VALUES (1, ?, ?, 1, 'indexed', 'jpeg', '2020-05-01T10:00:00')",
                (f"2020\\event-{index:02d}\\IMG.jpg",
                 f"2020\\event-{index:02d}\\img.jpg"))
        # Серия, пересекающая границу папок: обе папки обязаны стать одной группой.
        conn.execute("INSERT INTO analysis_runs (stage, app_version, started_at, "
                     "status) VALUES ('quality', '0', '2026-08-03T00:00:00+00:00', "
                     "'completed')")
        conn.execute("INSERT INTO series (analysis_run_id, member_count, created_at) "
                     "VALUES (1, 2, '2026-08-03T00:00:00+00:00')")
        conn.execute("INSERT INTO series_members (series_id, media_id, rank) "
                     "VALUES (1, 1, 1), (1, 2, 2)")
        conn.commit()

        result = validation.freeze(conn)
        assert result.merged_by_series == 1
        assert result.notes == ["групп слито сериями: 1"]
        assert result.groups == 19
        assert 0 < result.held_media < result.media

        groups = {row["media_id"]: row["group_key"] for row in conn.execute(
            "SELECT media_id, group_key FROM validation_manifest")}
        assert groups[1] == groups[2], "серия обязана остаться в одной группе"
        assert validation.is_held(conn, 1) == validation.is_held(conn, 2)
        assert validation.manifest_hash(conn) == result.manifest_hash
    finally:
        conn.close()


def test_validation_freeze_is_refused_after_labelling_started():
    conn = db.connect(":memory:")
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (unc_path, read_only, created_at) "
                     "VALUES ('\\\\\\\\host\\\\share', 1, '2026-08-03T00:00:00+00:00')")
        conn.execute(
            "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
            "state, format, first_seen_at) VALUES "
            "(1, '2020\\a\\IMG.jpg', '2020\\a\\img.jpg', 1, 'indexed', 'jpeg', 'x')")
        conn.execute(
            "INSERT INTO face_assignments (media_id, geom_key, person_key, status, "
            "source, author, created_at, updated_at) "
            "VALUES (1, 'k', 0, 'confirmed', 'manual', 'local', 'x', 'x')")
        conn.commit()
        with pytest.raises(ReviewError, match="до первой разметки"):
            validation.freeze(conn)
    finally:
        conn.close()


def test_validation_freeze_is_refused_while_archives_share_content():
    """Копия кадра в соседнем архиве соединяет два разбиения в одно.

    Справочник людей и прототипы общие: подтверждение лица во втором архиве
    попадёт в прототип, а копия того же кадра — в проверочную выборку первого.
    Метрика вырастет, качество — нет, и заметить это будет нечем.
    """
    conn = db.connect(":memory:")
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (unc_path, read_only, created_at) "
                     "VALUES ('\\\\\\\\host\\\\share', 1, '2026-08-03T00:00:00+00:00')")
        conn.execute(
            "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
            "state, format, first_seen_at) VALUES "
            "(1, '2020\\a\\IMG.jpg', '2020\\a\\img.jpg', 1, 'indexed', 'jpeg', 'x')")
        conn.commit()
        with pytest.raises(ReviewError, match="другом архиве"):
            validation.freeze(conn, shared=[1])
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM validation_manifest").fetchone()["n"] == 0
    finally:
        conn.close()
