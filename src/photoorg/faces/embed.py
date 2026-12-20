r"""Выравнивание лица и эмбеддинг ArcFace (этап 5).

Выравнивание — не украшение: эмбеддер обучен на лицах, приведённых к
каноническому положению пяти точек, и без этого шага эмбеддинги одного человека
на разных снимках расходятся сильнее, чем эмбеддинги разных людей.

Всё, что влияет на числа, входит в `PREPROCESSING_ID`: размер входа, способ
выравнивания, интерполяция, нормализация и отсутствие зеркального усреднения.
Пороги сходства привязаны к этой строке (раздел 6.3 плана) и при её изменении
недействительны.
"""

from __future__ import annotations

import numpy as np

INPUT_SIZE = 112
INPUT_MEAN = 127.5
INPUT_SCALE = 127.5
EMBEDDING_SIZE = 512

# Канонические пять точек ArcFace для входа 112×112: глаза, нос, углы рта.
# Округлены до трёх знаков — разница с исходными значениями меньше тысячной доли
# пикселя, а четыре знака после точки выглядят как координаты и отклоняются
# pre-commit проверкой репозитория.
TEMPLATE = np.array([
    [38.295, 51.696],
    [73.532, 51.501],
    [56.025, 71.737],
    [41.549, 92.366],
    [70.730, 92.204],
], dtype=np.float64)

PREPROCESSING_ID = "arcface-112-umeyama5-linear-l2-noflip-v1"


def similarity_transform(source: np.ndarray, target: np.ndarray) -> np.ndarray:
    """Преобразование подобия (поворот, масштаб, сдвиг) методом Умеямы.

    Именно подобие, а не произвольное аффинное: аффинное умеет растягивать по
    одной оси и «подгонит» под шаблон любое лицо, уничтожив различия между
    людьми — то самое, ради чего эмбеддинг и считается.
    """
    source = np.asarray(source, dtype=np.float64)
    target = np.asarray(target, dtype=np.float64)

    source_mean = source.mean(axis=0)
    target_mean = target.mean(axis=0)
    source_centered = source - source_mean
    target_centered = target - target_mean

    covariance = target_centered.T @ source_centered / source.shape[0]
    u, singular, vt = np.linalg.svd(covariance)

    correction = np.eye(2)
    if np.linalg.det(covariance) < 0:
        correction[1, 1] = -1.0

    rotation = u @ correction @ vt
    variance = source_centered.var(axis=0).sum()
    # tr(diag(S) · D) при диагональной D — это сумма произведений по диагонали.
    scale = (1.0 if variance < 1e-12
             else float((singular * np.diag(correction)).sum()) / variance)

    matrix = np.zeros((2, 3), dtype=np.float64)
    matrix[:, :2] = scale * rotation
    matrix[:, 2] = target_mean - scale * rotation @ source_mean
    return matrix


def align(image: np.ndarray, landmarks: np.ndarray, *,
          size: int = INPUT_SIZE) -> np.ndarray:
    """Кадр и пять точек → выровненный квадрат `size × size`."""
    import cv2  # noqa: PLC0415

    template = TEMPLATE * (size / INPUT_SIZE)
    matrix = similarity_transform(np.asarray(landmarks, dtype=np.float64), template)
    return cv2.warpAffine(image, matrix, (size, size), flags=cv2.INTER_LINEAR,
                          borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0))


class Embedder:
    """ArcFace поверх ONNX Runtime. Возвращает L2-нормализованный вектор."""

    def __init__(self, model) -> None:
        self.model = model
        self.input_name = model.inputs[0].name
        self.output_names = [item.name for item in model.outputs]

    def _blob(self, faces: list[np.ndarray]) -> np.ndarray:
        batch = np.stack([face[:, :, ::-1] for face in faces]).astype(np.float32)
        batch = (batch - INPUT_MEAN) / INPUT_SCALE
        return np.transpose(batch, (0, 3, 1, 2))

    def embed(self, faces: list[np.ndarray]) -> np.ndarray:
        """Список выровненных лиц BGR → матрица эмбеддингов `(n, 512)`."""
        if not faces:
            return np.zeros((0, EMBEDDING_SIZE), dtype=np.float32)
        raw = self.model.session.run(self.output_names,
                                     {self.input_name: self._blob(faces)})[0]
        vectors = np.asarray(raw, dtype=np.float32).reshape(len(faces), -1)
        return normalize(vectors)


def normalize(vectors: np.ndarray) -> np.ndarray:
    """L2-нормализация. Хранится только нормализованный вектор (раздел 6.3)."""
    vectors = np.asarray(vectors, dtype=np.float32)
    norms = np.linalg.norm(vectors, axis=-1, keepdims=True)
    norms[norms < 1e-12] = 1.0
    return vectors / norms


def cosine(first: np.ndarray, second: np.ndarray) -> np.ndarray:
    """Косинусное сходство нормализованных векторов — это их скалярное произведение."""
    return np.asarray(first, dtype=np.float32) @ np.asarray(second, dtype=np.float32).T
