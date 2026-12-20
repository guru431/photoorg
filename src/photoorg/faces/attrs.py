r"""Оценка возраста и пола по изображению лица (этап 6в).

Это **оценка**, а не факт, и всё в модуле построено вокруг одного следствия из
этого: числа отсюда сортируют список кандидатов, но никого из него не удаляют и
ничего не подтверждают. Ошибка модели на десять лет стоит человеку одного
лишнего просмотра; ошибка, из-за которой правильный человек исчез из списка,
стоит ему потерянного лица, и заметить её нечем.

Модель — `genderage.onnx` из того же пакета `buffalo_l`, что детектор и
эмбеддер. До 2026-08-07 она сознательно не устанавливалась (раздел 4 плана
исключал атрибуты); решение отменено явно.

**Выравнивание идёт по пяти точкам, а не по рамке.** `insightface` в своём
`model_zoo/attribute.py` строит квадрат вокруг bbox, расширенный в полтора
раза, — и на этом архиве такой кроп даёт систематическую чушь: ребёнок семи лет
оценивается в тридцать. Замер на подтверждённых лицах с известным годом
рождения (см. `docs/decisions.md`): по рамке средняя ошибка около 14 лет, по
пяти точкам — втрое меньше. Пять точек уже посчитаны этапом 6 и хранятся в
`face_detections.landmarks`, поэтому это ещё и дешевле.

Нижняя граница по размеру рамки обязательна. Лицо в 40 px, растянутое до 96,
даёт модели придуманные пиксели, а на выходе — такое же придуманное число.
`MIN_FACE_PX` отсекает такие лица: у них строка есть, а оценки нет — «посмотрели
и мерить было нечего» отличается от «не смотрели».
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from . import embed

ATTRS_VERSION = "genderage-umeyama5-96-v1"

#: Вход модели: квадрат 96×96.
INPUT_SIZE = 96

#: Минимальная сторона рамки в кадре анализа. Замер по архиву: порог оставляет
#: 93 638 лиц из 113 117 (83%), медиана размера рамки — 123 px.
MIN_FACE_PX = 60.0

GENDER_FEMALE = "female"
GENDER_MALE = "male"


@dataclass(frozen=True)
class Estimate:
    """Оценка одного лица. `gender is None` означает «мерить было нечего»."""

    gender: str | None
    gender_score: float | None
    age: float | None
    face_px: float


def aligned(frame: np.ndarray, landmarks: np.ndarray) -> np.ndarray:
    """Кадр BGR и пять точек в пикселях → выровненный квадрат 96×96.

    Тот же шаблон ArcFace и то же преобразование подобия, что у эмбеддера, —
    только приведённые к стороне 96. Аффинное преобразование, а не вырезка со
    срезом: лицо у края кадра иначе оказывалось бы не по центру, то есть в
    другой геометрии, чем та, на которой модель обучалась.
    """
    return embed.align(frame, landmarks, size=INPUT_SIZE)


def _softmax(values: np.ndarray) -> np.ndarray:
    shifted = values - float(np.max(values))
    exponent = np.exp(shifted)
    return exponent / float(np.sum(exponent))


class Estimator:
    """Сессия модели. Один объект на процесс — как и остальные модели лиц."""

    def __init__(self, model) -> None:
        self.model = model
        self.input_name = model.inputs[0].name
        self.output_name = model.outputs[0].name

    def estimate(self, frame: np.ndarray, landmarks: np.ndarray, *,
                 face_px: float) -> Estimate:
        if face_px < MIN_FACE_PX:
            return Estimate(gender=None, gender_score=None, age=None, face_px=face_px)

        patch = aligned(frame, landmarks)
        # BGR → RGB и NCHW. Ни вычитания среднего, ни деления: у genderage они
        # единичные, и «на всякий случай» делённый на 255 вход даёт одно и то же
        # число около 35 для любого лица — проверено.
        blob = np.ascontiguousarray(
            patch[:, :, ::-1].astype(np.float32).transpose(2, 0, 1)[None])
        raw = self.model.session.run([self.output_name],
                                     {self.input_name: blob})[0][0]

        scores = _softmax(np.asarray(raw[:2], dtype=np.float64))
        index = int(np.argmax(scores))
        return Estimate(
            gender=GENDER_MALE if index == 1 else GENDER_FEMALE,
            gender_score=float(scores[index]),
            age=float(raw[2]) * 100.0,
            face_px=face_px,
        )

    def describe(self) -> dict:
        return {"attrs_version": ATTRS_VERSION, "attrs_model": self.model.name,
                "attrs_sha256": self.model.sha256, "input_size": INPUT_SIZE,
                "alignment": embed.PREPROCESSING_ID, "min_face_px": MIN_FACE_PX,
                "provider": self.model.provider}
