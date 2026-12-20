r"""Face-aware уточнение резкости (этап 4в).

Этап 4a оценивает кадр целиком и на портретах систематически ошибается в обе
стороны:

* **портрет с боке** объявляется размытым — большая часть информативных блоков
  принадлежит намеренно размытому фону, и кадровые признаки падают, хотя лицо
  в фокусе;
* **промах фокуса** остаётся незамеченным — резкий фон держит кадровые признаки
  высоко, а лицо при этом мыльное. Для семейного архива это худшая из двух
  ошибок: кадр с резким забором и размытым ребёнком ценности не имеет.

Обе ошибки исправляются одним измерением: энергия градиента **внутри рамок лиц**
против энергии **информативного фона вне рамок**, посчитанная на одном и том же
кадре. Сравнение внутрикадровое, поэтому оно не зависит ни от масштаба, ни от
сцены, ни от абсолютного уровня энергии — а значит, не требует калибровочной
выборки, которой у первой версии нет (этап 4б исключён).

Пиксели берутся из превью 1024 px — тех же, на которых считался этап 4a. Иначе
числа двух этапов оказались бы в разных шкалах, и смешивать их было бы нельзя.
Плата за это — нижняя граница по размеру лица: рамка меньше `MIN_FACE_PX` на
превью содержит слишком мало пикселей, чтобы отличить резкость от шума, и такое
лицо в замер не входит.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np

from . import features as feat

FACE_FEATURES_VERSION = "face-sharpness-v1"

# Минимальная сторона рамки на кадре анализа. Ниже — область меньше 24×24 px,
# в ней десятки градиентов, и разброс замера превышает сам эффект.
MIN_FACE_PX = 24.0

# Доля уточнения в итоговой оценке. Задана, а не подобрана — как и веса этапа
# 4a: подбор требует размеченной выборки. Половина означает «резкость главного
# лица и резкость кадра равноправны»; при 1.0 кадр с одним резким лицом на фоне
# полностью смазанной сцены оказывался бы среди лучших в архиве.
FACE_SHARE = 0.5

# Веса внутри face-части. Энергия весит больше: `reblur_ratio` на маленькой
# области шумит сильнее, чем на кадре целиком, — блоков мало, и одна яркая
# граница на краю рамки меняет отношение заметно.
FACE_WEIGHTS = {"main_face_energy": 0.6, "main_face_reblur": 0.4}


@dataclass(frozen=True)
class FaceFrame:
    """Face-aware признаки одного кадра."""

    faces: int
    measured: int
    main_face_energy: float | None
    main_face_reblur: float | None
    main_face_px: float | None
    faces_energy: float | None
    background_energy: float | None
    face_bg_ratio: float | None
    analysis_side: int

    def as_dict(self) -> dict:
        return asdict(self)


def _pixel_box(box: tuple[float, float, float, float], width: int,
               height: int) -> tuple[int, int, int, int] | None:
    """Нормализованная рамка → целые координаты внутри кадра."""
    x, y, w, h = box
    left = int(round(x * width))
    top = int(round(y * height))
    right = int(round((x + w) * width))
    bottom = int(round((y + h) * height))
    left, top = max(0, left), max(0, top)
    right, bottom = min(width, right), min(height, bottom)
    if right - left < 2 or bottom - top < 2:
        return None
    return left, top, right, bottom


def _background_mask(smoothed: np.ndarray, boxes: list[tuple[int, int, int, int]],
                     block: int) -> np.ndarray:
    """Информативные блоки, не задетые ни одной рамкой лица.

    Блок исключается целиком при любом пересечении с рамкой: лицо, занявшее
    четверть блока, поднимает энергию всего блока, и такой блок фоном уже не
    является.
    """
    mask = feat.informative_mask(smoothed, block)
    for left, top, right, bottom in boxes:
        first_row, last_row = top // block, (bottom - 1) // block
        first_col, last_col = left // block, (right - 1) // block
        mask[first_row:last_row + 1, first_col:last_col + 1] = False
    return mask


def compute(gray: np.ndarray, boxes: list[tuple[float, float, float, float]], *,
            block: int = feat.BLOCK) -> FaceFrame:
    """Полутоновый кадр и нормализованные рамки лиц → face-aware признаки.

    Предварительное сглаживание — то же, что в этапе 4a, и по той же причине:
    пиксельный шум высоких ISO живёт ровно на измеряемой частоте. Без него
    шумное лицо выглядело бы резче настоящего.
    """
    gray = np.asarray(gray, dtype=np.float32)
    height, width = gray.shape[:2]
    side = int(max(gray.shape))

    smoothed = feat.blur(gray)
    twice = feat.blur(smoothed)
    energy = feat.energy(smoothed)
    energy_blurred = feat.energy(twice)

    pixel_boxes: list[tuple[int, int, int, int]] = []
    measured: list[dict] = []
    for box in boxes:
        rectangle = _pixel_box(box, width, height)
        if rectangle is None:
            continue
        pixel_boxes.append(rectangle)
        left, top, right, bottom = rectangle
        face_px = float(max(right - left, bottom - top))
        if min(right - left, bottom - top) < MIN_FACE_PX:
            continue
        patch = float(energy[top:bottom, left:right].mean())
        patch_blurred = float(energy_blurred[top:bottom, left:right].mean())
        measured.append({
            "px": face_px,
            "energy": patch,
            "reblur": (patch - patch_blurred) / patch if patch > 0 else 0.0,
        })

    background_mask = _background_mask(smoothed, pixel_boxes, block)
    background_blocks = feat.masked_blocks(energy, background_mask, block)
    background = (float(background_blocks.mean()) if background_blocks.size else None)

    if not measured:
        return FaceFrame(faces=len(boxes), measured=0,
                         main_face_energy=None, main_face_reblur=None,
                         main_face_px=None, faces_energy=None,
                         background_energy=background, face_bg_ratio=None,
                         analysis_side=side)

    main = max(measured, key=lambda item: item["px"])
    faces_energy = float(np.mean([item["energy"] for item in measured]))
    ratio = (faces_energy / background
             if background is not None and background > 1e-9 else None)

    return FaceFrame(
        faces=len(boxes), measured=len(measured),
        main_face_energy=main["energy"], main_face_reblur=main["reblur"],
        main_face_px=main["px"], faces_energy=faces_energy,
        background_energy=background, face_bg_ratio=ratio, analysis_side=side,
    )


# --- уточнение сводной оценки -----------------------------------------------

def refine(rows: list[dict]) -> list[float | None]:
    """Оценка 4a + поправка по главному лицу. Больше — резче.

    `None` на месте кадра означает «уточнения нет»: либо ни одно лицо не
    измерено, либо у кадра ещё нет оценки 4a.

    Поправка **разностная**, а не смесь двух оценок, и это принципиально.
    Смесь `0.5·кадр + 0.5·лицо` сжала бы все кадры с лицами к центру шкалы:
    face-часть нормируется внутри подмножества и по медиане равна нулю, поэтому
    портреты систематически сдвинулись бы к нулю относительно пейзажей, никогда
    face-части не получающих. Разность `лицо − кадр` центрирована на самом
    подмножестве, и класс «кадры с лицами» она как целое не двигает: она
    поднимает кадр, где лицо резче, чем можно судить по кадру целиком (боке), и
    опускает тот, где лицо мягче резкого фона (промах фокуса).

    Обе величины — z-оценки внутри подмножества кадров с лицами, поэтому
    складываются со `score` этапа 4a напрямую: тот тоже собран из z-оценок с
    суммой весов, равной единице.
    """
    if not rows:
        return []

    # Кадр, у которого мерить было нечего, уточнения не получает: пустое место
    # честнее копии оценки 4a — иначе в базе лежали бы два одинаковых числа, и
    # по ним нельзя было бы отличить «уточнили и вышло то же» от «не уточняли».
    usable = [index for index, row in enumerate(rows)
              if row.get("main_face_energy") is not None
              and row.get("main_face_reblur") is not None
              and row.get("score") is not None]
    result: list[float | None] = [None] * len(rows)
    if not usable:
        return result

    def column(name: str, log: bool = False) -> np.ndarray:
        raw = np.array([float(rows[index][name]) for index in usable])
        if log:
            raw = np.log1p(np.maximum(raw, 0.0))
        return np.clip(feat.robust_z(raw), -5.0, 5.0)

    face = (FACE_WEIGHTS["main_face_energy"] * column("main_face_energy", log=True)
            + FACE_WEIGHTS["main_face_reblur"] * column("main_face_reblur"))
    frame = column("score")

    for position, index in enumerate(usable):
        delta = float(face[position] - frame[position])
        result[index] = float(rows[index]["score"]) + FACE_SHARE * delta
    return result
