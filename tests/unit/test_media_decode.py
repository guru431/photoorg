"""Юнит-тесты этапа 3: ориентация, цветовые режимы, пределы и запись кэша.

Фикстуры синтетические: персональные фотографии в тестах не используются
(раздел 12.4 плана).
"""

from __future__ import annotations

import io
import os

import numpy as np
import pytest
from PIL import Image

from photoorg.media import cache, decode


def base_image() -> Image.Image:
    """Асимметричный кадр: на симметричном проверка ориентации ничего не значит."""
    image = Image.new("RGB", (128, 96), (30, 30, 30))
    image.paste(Image.new("RGB", (64, 48), (220, 40, 40)), (0, 0))
    image.paste(Image.new("RGB", (64, 48), (40, 220, 40)), (64, 0))
    image.paste(Image.new("RGB", (32, 24), (250, 250, 40)), (0, 72))
    return image


def as_jpeg(image: Image.Image, *, orientation: int | None = None,
            quality: int = 95) -> bytes:
    buffer = io.BytesIO()
    if orientation is None:
        image.save(buffer, format="JPEG", quality=quality)
    else:
        exif = Image.Exif()
        exif[0x0112] = orientation
        image.save(buffer, format="JPEG", quality=quality, exif=exif.tobytes())
    return buffer.getvalue()


def pixels(data: bytes) -> np.ndarray:
    with Image.open(io.BytesIO(data)) as image:
        return np.asarray(image.convert("RGB"), dtype=np.int16)


def difference(first: bytes, second: bytes) -> float:
    """Средняя разница яркости по каналам: JPEG лоссовый, побайтового равенства нет."""
    left, right = pixels(first), pixels(second)
    assert left.shape == right.shape, f"{left.shape} против {right.shape}"
    return float(np.mean(np.abs(left - right)))


# Что должно лежать в файле, чтобы после применения ориентации получился базовый
# кадр. Для 6 и 8 обратное преобразование не совпадает с прямым.
STORED_TRANSFORM = {
    1: None,
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_90,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_270,
}


# --- ориентация -------------------------------------------------------------

@pytest.mark.parametrize("orientation", sorted(STORED_TRANSFORM))
def test_every_exif_orientation_gives_the_same_picture(orientation):
    base = base_image()
    upright = decode.render(as_jpeg(base)).thumbnail

    method = STORED_TRANSFORM[orientation]
    stored = base if method is None else base.transpose(method)
    result = decode.render(as_jpeg(stored, orientation=orientation)).thumbnail

    assert difference(result, upright) < 8


def test_orientation_check_has_teeth():
    """Проверка выше обязана падать на неповёрнутом кадре, иначе она пустая."""
    base = base_image()
    upright = decode.render(as_jpeg(base)).thumbnail
    wrong = decode.render(as_jpeg(base.transpose(Image.Transpose.ROTATE_180))).thumbnail
    assert difference(wrong, upright) > 20


# --- повреждения и форматы --------------------------------------------------

def test_truncated_jpeg_is_corrupt_not_a_blurry_frame():
    """Усечённый файл не должен превращаться в картинку с серым хвостом."""
    data = as_jpeg(base_image())
    with pytest.raises(decode.CorruptImage):
        decode.render(data[: int(len(data) * 0.6)])


def test_non_jpeg_content_is_unsupported_not_corrupt():
    """Появление в архиве нового формата — это сигнал, а не ошибка чтения."""
    buffer = io.BytesIO()
    base_image().save(buffer, format="PNG")
    with pytest.raises(decode.UnsupportedFormat):
        decode.render(buffer.getvalue())


# --- цветовые режимы --------------------------------------------------------

def test_cmyk_frame_is_not_inverted():
    base = base_image()
    buffer = io.BytesIO()
    base.convert("CMYK").save(buffer, format="JPEG", quality=95)

    result = decode.render(buffer.getvalue())
    assert result.color_mode == "CMYK"
    assert difference(result.thumbnail, as_jpeg(base)) < 40


def test_grayscale_frame_becomes_rgb():
    buffer = io.BytesIO()
    base_image().convert("L").save(buffer, format="JPEG", quality=95)
    result = decode.render(buffer.getvalue())
    assert result.color_mode == "L"
    with Image.open(io.BytesIO(result.thumbnail)) as thumbnail:
        assert thumbnail.mode == "RGB"


# --- пределы ----------------------------------------------------------------

def test_large_frame_is_marked_oversized(monkeypatch):
    monkeypatch.setattr(decode, "OVERSIZED_PIXELS", 1000)
    result = decode.render(as_jpeg(base_image()))
    assert result.oversized
    assert (result.width, result.height) == (128, 96)   # размеры источника


def test_memory_budget_stops_before_decoding(monkeypatch):
    monkeypatch.setattr(decode, "DECODE_MEMORY_BUDGET", 100)
    with pytest.raises(decode.MemoryBudgetExceeded):
        decode.render(as_jpeg(base_image()))


def test_small_frame_is_not_upscaled():
    result = decode.render(as_jpeg(base_image()))
    with Image.open(io.BytesIO(result.preview)) as preview:
        assert preview.size == (128, 96)
    with Image.open(io.BytesIO(result.thumbnail)) as thumbnail:
        assert max(thumbnail.size) <= decode.THUMBNAIL_SIZE


# --- кэш --------------------------------------------------------------------

def test_cache_key_depends_on_content_id_and_pipeline():
    first = cache.cache_key(7, "a" * 64)
    assert first == cache.cache_key(7, "A" * 64)      # регистр сигнатуры не важен
    assert first != cache.cache_key(7, "b" * 64)      # другое содержимое
    assert first != cache.cache_key(8, "a" * 64)      # другая запись
    assert decode.PIPELINE_VERSION in first
    assert first.startswith("aa/")


def test_write_is_atomic_and_leaves_no_partial_file(tmp_path, monkeypatch):
    key = cache.cache_key(1, "cd" * 32)
    first = "первая версия".encode()
    cache.write(tmp_path, key, first)

    def failing_replace(*args, **kwargs):
        raise OSError("сеть отвалилась при переименовании")

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(OSError):
        cache.write(tmp_path, key, "вторая версия".encode())

    target = tmp_path / "cd" / os.path.basename(key)
    assert target.read_bytes() == first
    assert not list(tmp_path.rglob("*.tmp"))


def test_remove_reports_absence(tmp_path):
    key = cache.cache_key(2, "ef" * 32)
    assert cache.remove(tmp_path, key) is False
    cache.write(tmp_path, key, b"x")
    assert cache.remove(tmp_path, key) is True
