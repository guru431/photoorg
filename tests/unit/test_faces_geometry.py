"""Юнит-тесты этапа 5: геометрия детектора и выравнивания.

Модели здесь не нужны: проверяется всё, что живёт вокруг инференса — разбор
выходов, подавление перекрытий, приведение кадра к квадрату и выравнивание лица
по пяти точкам. Именно в этих местах ошибка не падает, а тихо портит результат.
"""

from __future__ import annotations

import numpy as np
import pytest

from photoorg.faces import detect, embed, models


# --- разбор выходов детектора -----------------------------------------------

def fake_outputs(size: int = 640) -> list[np.ndarray]:
    """Девять тензоров SCRFD в перепутанном порядке."""
    values = []
    for stride in detect.STRIDES:
        cells = (size // stride) ** 2 * detect.ANCHORS_PER_CELL
        values.append(("score", np.zeros((cells, 1), dtype=np.float32)))
        values.append(("bbox", np.zeros((cells, 4), dtype=np.float32)))
        values.append(("kps", np.zeros((cells, 10), dtype=np.float32)))
    # Порядок в файле модели — деталь сборки; тасуем намеренно.
    order = [4, 0, 8, 3, 7, 1, 6, 2, 5]
    return [values[index][1] for index in order]


def test_outputs_are_grouped_by_meaning_not_by_order():
    grouped = detect.group_outputs(fake_outputs())
    assert set(grouped) == set(detect.STRIDES)
    for stride, part in grouped.items():
        cells = (detect.INPUT_SIZE // stride) ** 2 * detect.ANCHORS_PER_CELL
        assert part["score"].shape == (cells, 1)
        assert part["bbox"].shape == (cells, 4)
        assert part["kps"].shape == (cells, 10)


def test_outputs_with_a_batch_axis_are_grouped_the_same_way():
    """Сборка с пакетной осью (1, N, k) раскладывается так же, как (N, k).

    Прежде такой выход сплющивался в (1, N·k), и разбор падал на «неожиданной
    размерности 4N» вместо того, чтобы прочитать рамки.
    """
    batched = [value[np.newaxis] for value in fake_outputs()]
    grouped = detect.group_outputs(batched)
    for stride, part in grouped.items():
        cells = (detect.INPUT_SIZE // stride) ** 2 * detect.ANCHORS_PER_CELL
        assert part["score"].shape == (cells, 1)
        assert part["bbox"].shape == (cells, 4)
        assert part["kps"].shape == (cells, 10)


def test_unknown_output_shape_is_refused():
    values = fake_outputs()
    values[0] = np.zeros((100, 7), dtype=np.float32)
    with pytest.raises(ValueError):
        detect.group_outputs(values)


def test_missing_output_is_refused():
    with pytest.raises(ValueError):
        detect.group_outputs(fake_outputs()[:-1])


# --- якоря и рамки ----------------------------------------------------------

def test_anchor_centers_cover_the_grid():
    centers = detect._anchor_centers(4, 4, 8)
    assert centers.shape == (4 * 4 * detect.ANCHORS_PER_CELL, 2)
    assert centers[0].tolist() == [0.0, 0.0]
    # Два якоря на клетку идут подряд, поэтому вторая клетка — третья строка.
    assert centers[detect.ANCHORS_PER_CELL].tolist() == [8.0, 0.0]


def test_distance_to_box():
    centers = np.array([[100.0, 100.0]])
    distances = np.array([[10.0, 20.0, 30.0, 40.0]])
    assert detect._distance_to_box(centers, distances).tolist() == \
        [[90.0, 80.0, 130.0, 140.0]]


def test_distance_to_points():
    centers = np.array([[50.0, 60.0]])
    distances = np.arange(10, dtype=np.float64).reshape(1, 10)
    points = detect._distance_to_points(centers, distances)
    assert points.shape == (1, 5, 2)
    assert points[0, 0].tolist() == [50.0, 61.0]
    assert points[0, 4].tolist() == [58.0, 69.0]


# --- подавление перекрытий --------------------------------------------------

def test_nms_keeps_the_best_of_overlapping_boxes():
    boxes = np.array([[0.0, 0.0, 100.0, 100.0],
                      [5.0, 5.0, 105.0, 105.0],
                      [300.0, 300.0, 400.0, 400.0]])
    scores = np.array([0.9, 0.95, 0.8])
    keep = detect.nms(boxes, scores, 0.4)
    assert keep == [1, 2]


def test_nms_keeps_distant_boxes():
    boxes = np.array([[0.0, 0.0, 10.0, 10.0], [100.0, 100.0, 110.0, 110.0]])
    keep = detect.nms(boxes, np.array([0.5, 0.6]), 0.4)
    assert sorted(keep) == [0, 1]


def test_nms_on_a_single_box():
    assert detect.nms(np.array([[0.0, 0.0, 10.0, 10.0]]), np.array([0.5]), 0.4) == [0]


# --- приведение кадра -------------------------------------------------------

def test_letterbox_keeps_proportions():
    image = np.zeros((300, 600, 3), dtype=np.uint8)
    canvas, scale = detect.letterbox(image, 640)
    assert canvas.shape == (640, 640, 3)
    assert scale == pytest.approx(640 / 600)
    # Нижняя часть — дополнение, а не растянутый кадр.
    assert canvas[400:, :].max() == 0


def test_letterbox_scale_restores_coordinates():
    image = np.zeros((1000, 2000, 3), dtype=np.uint8)
    _, scale = detect.letterbox(image, 640)
    assert 320 / scale == pytest.approx(1000.0, rel=1e-3)


# --- выравнивание -----------------------------------------------------------

def test_similarity_transform_recovers_rotation_and_scale():
    angle = np.deg2rad(30)
    rotation = np.array([[np.cos(angle), -np.sin(angle)],
                         [np.sin(angle), np.cos(angle)]])
    source = embed.TEMPLATE @ rotation.T * 2.0 + np.array([17.0, -9.0])

    matrix = embed.similarity_transform(source, embed.TEMPLATE)
    restored = source @ matrix[:, :2].T + matrix[:, 2]
    assert np.allclose(restored, embed.TEMPLATE, atol=1e-6)


def test_similarity_transform_does_not_stretch_one_axis():
    """Аффинное преобразование «подогнало» бы любое лицо под шаблон."""
    stretched = embed.TEMPLATE * np.array([1.0, 2.0])
    matrix = embed.similarity_transform(stretched, embed.TEMPLATE)
    restored = stretched @ matrix[:, :2].T + matrix[:, 2]
    assert not np.allclose(restored, embed.TEMPLATE, atol=1.0)

    # Матрица подобия: масштаб по обеим осям одинаков, углы сохранены.
    linear = matrix[:, :2]
    assert np.allclose(linear @ linear.T, np.eye(2) * (linear[0, 0] ** 2
                                                       + linear[0, 1] ** 2), atol=1e-6)


def test_align_puts_landmarks_on_the_template():
    image = np.zeros((480, 640, 3), dtype=np.uint8)
    landmarks = embed.TEMPLATE * 2.0 + np.array([100.0, 80.0])
    matrix = embed.similarity_transform(landmarks, embed.TEMPLATE)
    moved = landmarks @ matrix[:, :2].T + matrix[:, 2]
    assert np.allclose(moved, embed.TEMPLATE, atol=1e-6)
    assert embed.align(image, landmarks).shape == (112, 112, 3)


# --- эмбеддинги -------------------------------------------------------------

def test_normalize_gives_unit_vectors():
    vectors = np.array([[3.0, 4.0], [0.0, 0.0], [-1.0, 0.0]])
    result = embed.normalize(vectors)
    assert np.allclose(np.linalg.norm(result[[0, 2]], axis=1), 1.0)
    assert np.allclose(result[1], 0.0)          # нулевой вектор остаётся нулевым


def test_cosine_of_normalized_vectors():
    first = embed.normalize(np.array([[1.0, 0.0]]))
    second = embed.normalize(np.array([[1.0, 0.0], [0.0, 1.0], [-1.0, 0.0]]))
    assert np.allclose(embed.cosine(first, second), [[1.0, 0.0, -1.0]])


def test_preprocessing_id_names_everything_that_changes_numbers():
    for part in ("112", "umeyama5", "linear", "l2", "noflip"):
        assert part in embed.PREPROCESSING_ID


# --- загрузка моделей -------------------------------------------------------

def test_missing_model_names_the_fetch_command(tmp_path):
    with pytest.raises(models.ModelError) as error:
        models.load(tmp_path, models.DETECTOR_FILE)
    assert "fetch_models.py" in str(error.value)


def test_wrong_checksum_is_refused(tmp_path):
    (tmp_path / models.DETECTOR_FILE).write_bytes(b"not a model")
    with pytest.raises(models.ModelError) as error:
        models.load(tmp_path, models.DETECTOR_FILE)
    assert "сумма не совпала" in str(error.value)


def test_only_cpu_provider_is_allowed():
    assert models.PROVIDERS == ("CPUExecutionProvider",)
