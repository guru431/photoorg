"""Юнит-тесты этапа 4в: резкость областей лиц и уточнение оценки.

Фикстуры синтетические: фотоподобный кадр, у которого резкость внутри рамки и
вне её задаётся независимо. Проверяется не абсолютная величина энергии, а два
обещания этапа: замер различает «лицо резче фона» и «лицо мягче фона», а
уточнение сдвигает оценку кадра в правильную сторону.
"""

from __future__ import annotations

import numpy as np
import pytest
from PIL import ImageFilter

from photoorg.quality import faceaware, features as feat

from .test_quality_features import textured

# Рамка «лица» в нормализованных координатах: четверть кадра по каждой стороне.
FACE_BOX = (0.375, 0.3, 0.25, 0.33)


def frame_with(*, face_blur: float, background_blur: float) -> np.ndarray:
    """Кадр, у которого рамка лица и фон размыты по-разному."""
    base = textured().convert("L")
    face = base.filter(ImageFilter.GaussianBlur(face_blur)) if face_blur else base
    scene = (base.filter(ImageFilter.GaussianBlur(background_blur))
             if background_blur else base.copy())

    width, height = base.size
    left, top = int(FACE_BOX[0] * width), int(FACE_BOX[1] * height)
    right = int((FACE_BOX[0] + FACE_BOX[2]) * width)
    bottom = int((FACE_BOX[1] + FACE_BOX[3]) * height)
    scene.paste(face.crop((left, top, right, bottom)), (left, top))
    return np.asarray(scene, dtype=np.float64)


@pytest.fixture(scope="module")
def bokeh() -> faceaware.FaceFrame:
    """Портрет с боке: лицо в фокусе, фон намеренно размыт."""
    return faceaware.compute(frame_with(face_blur=0.0, background_blur=4.0),
                             [FACE_BOX])


@pytest.fixture(scope="module")
def missed_focus() -> faceaware.FaceFrame:
    """Промах фокуса: фон резкий, лицо мыльное."""
    return faceaware.compute(frame_with(face_blur=4.0, background_blur=0.0),
                             [FACE_BOX])


def test_bokeh_face_is_sharper_than_its_background(bokeh):
    assert bokeh.measured == 1
    assert bokeh.face_bg_ratio > 1.5


def test_missed_focus_face_is_softer_than_its_background(missed_focus, bokeh):
    assert missed_focus.face_bg_ratio < 1.0
    # Сравнение внутрикадровое и межкадровое, но не с кадровым порогом
    # `SHARP_BLOCK_ENERGY`: он откалиброван для блоков кадра, и область лица
    # проходит его почти всегда (миграция 024).
    assert missed_focus.main_face_energy < bokeh.main_face_energy


def test_the_two_cases_differ_by_the_face_and_not_by_the_frame(bokeh, missed_focus):
    """Кадровые признаки 4a обе ошибки не различают — в этом смысл этапа 4в."""
    bokeh_frame = feat.compute(frame_with(face_blur=0.0, background_blur=4.0))
    missed_frame = feat.compute(frame_with(face_blur=4.0, background_blur=0.0))
    face_gap = bokeh.main_face_energy / missed_focus.main_face_energy
    frame_gap = missed_frame.tenengrad / bokeh_frame.tenengrad

    assert face_gap > 5          # по лицу случаи расходятся в разы
    assert frame_gap > 1         # а по кадру целиком «промах» даже выигрывает


def test_background_excludes_the_face_blocks():
    """Фон считается вне рамок: иначе резкое лицо само себе поднимает фон."""
    sharp_face = frame_with(face_blur=0.0, background_blur=4.0)
    with_face = faceaware.compute(sharp_face, [FACE_BOX])
    without_box = faceaware.compute(sharp_face, [])
    assert with_face.background_energy < without_box.background_energy


def test_a_tiny_face_is_not_measured():
    """Рамка меньше 24 px на превью — шум, а не замер."""
    frame = frame_with(face_blur=0.0, background_blur=0.0)
    height, width = frame.shape
    tiny = (0.5, 0.5, 10.0 / width, 10.0 / height)
    result = faceaware.compute(frame, [tiny])
    assert result.faces == 1
    assert result.measured == 0
    assert result.main_face_energy is None
    assert result.background_energy is not None


def test_a_frame_without_faces_has_no_face_features():
    result = faceaware.compute(frame_with(face_blur=0.0, background_blur=0.0), [])
    assert (result.faces, result.measured) == (0, 0)
    assert result.face_bg_ratio is None


def test_flat_frame_leaves_the_background_unknown():
    """Ровный кадр не даёт ни одного информативного блока — фона нет."""
    flat = np.full((256, 256), 180.0)
    result = faceaware.compute(flat, [(0.25, 0.25, 0.5, 0.5)])
    assert result.background_energy is None
    assert result.face_bg_ratio is None


# --- уточнение сводной оценки -----------------------------------------------

def _rows(values: list[tuple[float, float, float]]) -> list[dict]:
    return [{"score": score, "main_face_energy": energy, "main_face_reblur": reblur}
            for score, energy, reblur in values]


def test_a_sharp_face_lifts_a_frame_that_looked_blurred():
    rows = _rows([(-1.0, 900.0, 0.45),    # кадр «размыт», но лицо резкое
                  (0.0, 300.0, 0.30),
                  (0.5, 250.0, 0.28),
                  (1.0, 200.0, 0.25)])    # кадр «резок», но лицо мягкое
    refined = faceaware.refine(rows)
    assert refined[0] > rows[0]["score"]
    assert refined[3] < rows[3]["score"]


def test_a_frame_without_a_measured_face_gets_no_refinement():
    """Пустое место, а не копия оценки 4a: иначе «уточнили» не отличить от «нет»."""
    rows = _rows([(-1.0, 900.0, 0.45), (0.0, 300.0, 0.30), (0.5, 250.0, 0.28)])
    rows.append({"score": 0.7, "main_face_energy": None, "main_face_reblur": None})
    refined = faceaware.refine(rows)
    assert refined[3] is None
    assert all(value is not None for value in refined[:3])


def test_refine_leaves_the_centre_of_the_subset_in_place():
    """Поправка разностная: кадры с лицами не должны съехать как класс.

    Проверяется на наборе в двести кадров, а не на четырёх: обе величины
    центрируются по медиане, и на горстке значений медиана и центр расходятся
    сами по себе, безотносительно к поправке.
    """
    rng = np.random.default_rng(7)
    scores = rng.normal(0, 1, 200)
    energy = np.exp(rng.normal(6, 0.6, 200))
    reblur = rng.normal(0.3, 0.05, 200)
    rows = _rows(list(zip(scores, energy, reblur)))

    refined = faceaware.refine(rows)
    assert abs(float(np.median(refined)) - float(np.median(scores))) < 0.2
    assert max(abs(new - old) for new, old in zip(refined, scores)) < 5.0


def test_refine_without_a_frame_score_returns_none():
    rows = [{"score": None, "main_face_energy": 500.0, "main_face_reblur": 0.4}]
    assert faceaware.refine(rows) == [None]


def test_a_partial_face_measurement_does_not_change_other_scores():
    rows = _rows([(-1.0, 900.0, 0.45), (0.0, 300.0, 0.0), (0.5, 250.0, 0.28)])
    partial = {"score": 0.7, "main_face_energy": 1000.0, "main_face_reblur": None}
    assert faceaware.refine([*rows, partial]) == [*faceaware.refine(rows), None]


def test_refine_of_an_empty_set():
    assert faceaware.refine([]) == []


def test_face_share_is_documented_as_chosen_not_fitted():
    """Вес задан, а не подобран, и это зафиксировано числом, а не только текстом."""
    assert faceaware.FACE_SHARE == 0.5
    assert sum(faceaware.FACE_WEIGHTS.values()) == pytest.approx(1.0)
