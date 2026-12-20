r"""Детектор лиц SCRFD (этап 5).

Модель отдаёт девять тензоров — по три на каждый шаг сетки (8, 16, 32):
уверенности, смещения рамки и пять точек. Порядок выходов **не предполагается**,
а определяется по последней размерности тензора (1, 4 и 10 соответственно) и по
размеру карты признаков. Порядок в файле модели — деталь конкретной сборки, и
опираться на него значит получить молча перепутанные рамки при смене версии.

Кадр приводится к квадрату с сохранением пропорций и дополняется чёрным: SCRFD
обучен на квадратном входе, а растяжение по одной оси ломает геометрию лиц.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

# Вход детектора. Больше — находятся более мелкие лица, но время растёт
# квадратично. Значение фиксируется в analysis_runs: пороги привязаны к нему.
INPUT_SIZE = 640

SCORE_THRESHOLD = 0.5
NMS_THRESHOLD = 0.4

# Нормализация входа SCRFD: (пиксель − 127.5) / 128.
INPUT_MEAN = 127.5
INPUT_SCALE = 128.0

STRIDES = (8, 16, 32)
ANCHORS_PER_CELL = 2

DETECTOR_ID = f"scrfd10g-{INPUT_SIZE}-pad-linear-v1"


@dataclass(frozen=True)
class Detection:
    """Рамка в координатах исходного кадра плюс пять точек."""
    x1: float
    y1: float
    x2: float
    y2: float
    score: float
    landmarks: np.ndarray      # (5, 2)

    @property
    def width(self) -> float:
        return self.x2 - self.x1

    @property
    def height(self) -> float:
        return self.y2 - self.y1

    @property
    def size(self) -> float:
        return max(self.width, self.height)


def letterbox(image: np.ndarray, size: int = INPUT_SIZE) -> tuple[np.ndarray, float]:
    """Кадр → квадрат `size × size` с сохранением пропорций. Возвращает масштаб."""
    import cv2  # noqa: PLC0415

    height, width = image.shape[:2]
    scale = size / max(height, width)
    resized = cv2.resize(image, (int(round(width * scale)), int(round(height * scale))),
                         interpolation=cv2.INTER_LINEAR)
    canvas = np.zeros((size, size, 3), dtype=np.uint8)
    canvas[:resized.shape[0], :resized.shape[1]] = resized
    return canvas, scale


def _anchor_centers(height: int, width: int, stride: int) -> np.ndarray:
    """Центры якорей карты признаков в пикселях входного кадра."""
    y, x = np.mgrid[:height, :width]
    centers = np.stack([x, y], axis=-1).astype(np.float32) * stride
    centers = centers.reshape(-1, 2)
    if ANCHORS_PER_CELL > 1:
        centers = np.repeat(centers, ANCHORS_PER_CELL, axis=0)
    return centers


def _distance_to_box(centers: np.ndarray, distances: np.ndarray) -> np.ndarray:
    x1 = centers[:, 0] - distances[:, 0]
    y1 = centers[:, 1] - distances[:, 1]
    x2 = centers[:, 0] + distances[:, 2]
    y2 = centers[:, 1] + distances[:, 3]
    return np.stack([x1, y1, x2, y2], axis=-1)


def _distance_to_points(centers: np.ndarray, distances: np.ndarray) -> np.ndarray:
    points = distances.reshape(distances.shape[0], -1, 2).copy()
    points[:, :, 0] += centers[:, 0:1]
    points[:, :, 1] += centers[:, 1:2]
    return points


def group_outputs(values: list[np.ndarray]) -> dict[int, dict[str, np.ndarray]]:
    """Девять тензоров → по шагу сетки, по смыслу.

    Смысл определяется последней размерностью (1 — уверенность, 4 — рамка,
    10 — точки), шаг — размером карты признаков: чем меньше карта, тем крупнее
    шаг. Ни то ни другое не зависит от порядка выходов в файле модели.
    """
    by_kind: dict[str, list[np.ndarray]] = {"score": [], "bbox": [], "kps": []}
    for value in values:
        # Сборка с пакетной осью отдаёт (1, N, k). Сплющивать надо до (N, k), а
        # не до (1, N·k): иначе последняя размерность перестаёт означать смысл
        # выхода, а сортировка по шагу ниже сравнивает пакетную ось. Нынешний
        # det_10g отдаёт (N, k) — проверено по его выходам 2026-10-04.
        flat = value.reshape(-1, value.shape[-1]) if value.ndim > 2 else value
        last = flat.shape[-1]
        kind = {1: "score", 4: "bbox", 10: "kps"}.get(last)
        if kind is None:
            raise ValueError(f"неожиданный выход модели с размерностью {last}")
        by_kind[kind].append(flat)

    for kind, items in by_kind.items():
        if len(items) != len(STRIDES):
            raise ValueError(f"ожидалось {len(STRIDES)} выходов «{kind}», "
                             f"получено {len(items)}")
        # Крупная карта признаков — мелкий шаг сетки.
        items.sort(key=lambda item: -item.shape[0])

    return {stride: {kind: by_kind[kind][index] for kind in by_kind}
            for index, stride in enumerate(STRIDES)}


def nms(boxes: np.ndarray, scores: np.ndarray, threshold: float) -> list[int]:
    """Подавление перекрытий. Без OpenCV: их NMS работает с целыми рамками."""
    order = scores.argsort()[::-1]
    areas = ((boxes[:, 2] - boxes[:, 0] + 1) * (boxes[:, 3] - boxes[:, 1] + 1))
    keep: list[int] = []
    while order.size:
        best = order[0]
        keep.append(int(best))
        if order.size == 1:
            break
        rest = order[1:]
        x1 = np.maximum(boxes[best, 0], boxes[rest, 0])
        y1 = np.maximum(boxes[best, 1], boxes[rest, 1])
        x2 = np.minimum(boxes[best, 2], boxes[rest, 2])
        y2 = np.minimum(boxes[best, 3], boxes[rest, 3])
        overlap = np.maximum(0.0, x2 - x1 + 1) * np.maximum(0.0, y2 - y1 + 1)
        iou = overlap / (areas[best] + areas[rest] - overlap)
        order = rest[iou <= threshold]
    return keep


class Detector:
    """SCRFD поверх ONNX Runtime. Один экземпляр — одна сессия."""

    def __init__(self, model, *, size: int = INPUT_SIZE,
                 score_threshold: float = SCORE_THRESHOLD,
                 nms_threshold: float = NMS_THRESHOLD) -> None:
        self.model = model
        self.size = size
        self.score_threshold = score_threshold
        self.nms_threshold = nms_threshold
        self.input_name = model.inputs[0].name
        self.output_names = [item.name for item in model.outputs]

    def detect(self, image: np.ndarray) -> list[Detection]:
        """`image` — кадр BGR (как отдаёт OpenCV). Возвращает лица в его координатах."""
        canvas, scale = letterbox(image, self.size)
        blob = ((canvas[:, :, ::-1].astype(np.float32) - INPUT_MEAN) / INPUT_SCALE)
        blob = np.transpose(blob, (2, 0, 1))[np.newaxis]

        raw = self.model.session.run(self.output_names, {self.input_name: blob})
        grouped = group_outputs([np.asarray(value) for value in raw])

        boxes: list[np.ndarray] = []
        points: list[np.ndarray] = []
        scores: list[np.ndarray] = []

        for stride in STRIDES:
            part = grouped[stride]
            score = part["score"].reshape(-1)
            chosen = np.nonzero(score >= self.score_threshold)[0]
            if chosen.size == 0:
                continue

            side = self.size // stride
            centers = _anchor_centers(side, side, stride)
            if centers.shape[0] != score.shape[0]:
                raise ValueError(
                    f"шаг {stride}: якорей {centers.shape[0]}, выходов {score.shape[0]}")

            boxes.append(_distance_to_box(centers[chosen],
                                          part["bbox"][chosen] * stride))
            points.append(_distance_to_points(centers[chosen],
                                              part["kps"][chosen] * stride))
            scores.append(score[chosen])

        if not boxes:
            return []

        boxes = np.concatenate(boxes) / scale
        points = np.concatenate(points) / scale
        scores = np.concatenate(scores)

        height, width = image.shape[:2]
        boxes[:, 0::2] = boxes[:, 0::2].clip(0, width - 1)
        boxes[:, 1::2] = boxes[:, 1::2].clip(0, height - 1)

        keep = nms(boxes, scores, self.nms_threshold)
        return [Detection(x1=float(boxes[i, 0]), y1=float(boxes[i, 1]),
                          x2=float(boxes[i, 2]), y2=float(boxes[i, 3]),
                          score=float(scores[i]), landmarks=points[i])
                for i in keep]
