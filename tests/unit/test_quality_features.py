"""Юнит-тесты этапа 4a: признаки резкости и сводный порядок.

Фикстуры синтетические: кадр, похожий на фотографию, и он же, размытый на
несколько уровней. Смысл проверок — не абсолютные значения признаков (их не с
чем сравнивать без размеченной выборки), а **порядок**: этап 4a обещает именно
его.
"""

from __future__ import annotations

import io

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter

from photoorg.quality import features as feat
from photoorg.quality.runner import gray_of, jpeg_quality

from .test_dedup import photo_like


def textured(seed: int = 3) -> Image.Image:
    """Фотоподобный кадр с мелкой фактурой: без неё терять при размытии нечего."""
    base = photo_like(seed=seed)
    draw = ImageDraw.Draw(base)
    rng = np.random.default_rng(seed + 2)
    for _ in range(400):
        x, y = rng.uniform(0, 800), rng.uniform(0, 600)
        draw.line([x, y, x + rng.uniform(-25, 25), y + rng.uniform(-25, 25)],
                  fill=(240, 230, 210), width=1)
    return base


def as_jpeg(image: Image.Image, quality: int = 92) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def noisy(image: Image.Image, sigma: float) -> Image.Image:
    rng = np.random.default_rng(11)
    data = np.asarray(image, dtype=float) + rng.normal(
        0, sigma, (image.size[1], image.size[0], 3))
    return Image.fromarray(np.clip(data, 0, 255).astype("uint8"))


@pytest.fixture(scope="module")
def ladder() -> dict:
    """Один кадр в четырёх степенях размытия."""
    base = textured()
    levels = {"sharp": 0.0, "blur1": 1.2, "blur2": 2.5, "blur3": 5.0}
    return {name: feat.compute(gray_of(as_jpeg(
        base if sigma == 0 else base.filter(ImageFilter.GaussianBlur(sigma)))))
        for name, sigma in levels.items()}


ORDER = ("sharp", "blur1", "blur2", "blur3")


@pytest.mark.parametrize("name", ["laplacian_var", "laplacian_half", "tenengrad",
                                  "reblur_ratio", "sharp_blocks"])
def test_feature_falls_monotonically_with_blur(ladder, name):
    values = [getattr(ladder[key], name) for key in ORDER]
    assert all(first > second for first, second in zip(values, values[1:])), values


def test_hf_mf_ratio_is_stored_but_not_trusted(ladder):
    """Признак немонотонен — он сохраняется для этапа 4б, но вес в оценке нулевой."""
    values = [ladder[key].hf_mf_ratio for key in ORDER]
    assert not all(first > second for first, second in zip(values, values[1:]))
    assert feat.WEIGHTS["hf_mf_ratio"] == 0.0


def test_score_orders_frames_from_sharp_to_blurred(ladder):
    values = feat.scores([ladder[key].as_dict() for key in ORDER])
    assert values == sorted(values, reverse=True), dict(zip(ORDER, values))


def test_noise_does_not_make_a_blurred_frame_look_sharp():
    """Шум высоких ISO живёт на той же частоте, что и резкость: главная ловушка."""
    base = textured()
    sharp = feat.compute(gray_of(as_jpeg(base)))
    blurred_noisy = feat.compute(gray_of(as_jpeg(
        noisy(base.filter(ImageFilter.GaussianBlur(3)), 12))))

    assert blurred_noisy.reblur_ratio < sharp.reblur_ratio
    values = feat.scores([sharp.as_dict(), blurred_noisy.as_dict()])
    assert values[0] > values[1]


def test_compression_does_not_reverse_the_order():
    """Сильно сжатый резкий кадр не должен оказаться ниже размытого."""
    base = textured()
    compressed = feat.compute(gray_of(as_jpeg(base, quality=40)))
    blurred = feat.compute(gray_of(as_jpeg(base.filter(ImageFilter.GaussianBlur(2.5)))))
    values = feat.scores([compressed.as_dict(), blurred.as_dict()])
    assert values[0] > values[1]


# --- информативные области --------------------------------------------------

def test_flat_sky_is_not_informative():
    """Ровное небо не бывает резким: у него нет границ, и мерить нечего."""
    sky = np.full((256, 256), 180.0)
    assert feat.informative_mask(sky).sum() == 0

    frame = feat.compute(sky)
    assert frame.informative == 0.0
    assert frame.tenengrad == 0.0
    assert frame.reblur_ratio == 0.0


def test_blown_highlights_are_excluded():
    blown = np.full((256, 256), 253.0)
    blown[::4] = 255.0
    assert feat.informative_mask(blown).sum() == 0


def test_sky_does_not_drag_down_a_sharp_frame():
    """Кадр с большим небом не должен выглядеть размытее того же кадра без неба."""
    base = np.asarray(textured().convert("L"), dtype=np.float64)
    with_sky = base.copy()
    with_sky[:300, :] = 200.0            # верхняя половина — ровное небо

    full = feat.compute(base)
    half = feat.compute(with_sky)
    assert half.informative < full.informative        # блоков стало меньше
    assert abs(half.tenengrad - full.tenengrad) / full.tenengrad < 0.35


# --- сводная оценка ---------------------------------------------------------

def test_robust_z_survives_a_long_tail():
    values = np.array([1.0, 1.1, 0.9, 1.05, 500.0])
    result = feat.robust_z(values)
    assert abs(result[0]) < 2                  # типичное значение осталось типичным
    assert result[4] > 10                      # выброс остался выбросом


def test_robust_z_on_identical_values():
    assert list(feat.robust_z(np.array([3.0, 3.0, 3.0]))) == [0.0, 0.0, 0.0]


def test_scores_of_an_empty_set():
    assert feat.scores([]) == []


# --- ковариаты --------------------------------------------------------------

def test_jpeg_quality_estimate_falls_with_compression():
    base = textured()
    high = jpeg_quality(as_jpeg(base, quality=95))
    low = jpeg_quality(as_jpeg(base, quality=30))
    assert high is not None and low is not None
    assert high > low


def test_jpeg_quality_of_a_non_jpeg_is_none():
    buffer = io.BytesIO()
    textured().save(buffer, format="PNG")
    assert jpeg_quality(buffer.getvalue()) is None


def test_analysis_side_is_capped():
    """Кадр приводится к фиксированной длинной стороне: иначе кадры несравнимы."""
    big = Image.new("RGB", (4000, 3000), (120, 120, 120))
    gray = gray_of(as_jpeg(big))
    assert max(gray.shape) <= feat.ANALYSIS_SIDE
