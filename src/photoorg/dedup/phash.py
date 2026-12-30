"""Перцептивный хеш и поиск близких пар.

Хеш классический DCT-64: кадр приводится к полутоновому 32×32, берётся
низкочастотный блок 8×8 дискретного косинусного преобразования, биты — это
сравнение коэффициентов с медианой. Такой хеш переживает пересохранение,
изменение размера и умеренную ретушь — то есть ровно те превращения, которые
порождают близкие копии в архиве (этап 2б).

DCT считается матричным умножением на NumPy: отдельная зависимость ради него не
нужна, а результат воспроизводим на любой машине.
"""

from __future__ import annotations

import functools
import io

import numpy as np

DCT_SIZE = 32
HASH_SIDE = 8
HEX_LENGTH = 16
PHASH_ALGO = "phash-dct32-8x8-v1"

# У однотонного кадра высокочастотных коэффициентов нет, и сравнение с медианой
# превращается в шум округления: два разных однотонных кадра дали бы одинаковый
# или случайный хеш. Такие кадры хеша не получают вовсе.
FLAT_AC_THRESHOLD = 1.0

# Верхняя граница временной матрицы расстояний: 8 млн элементов uint8 плюс
# промежуточный uint64 — около 72 МБ независимо от размера архива.
PAIR_BLOCK_ELEMENTS = 8_000_000


@functools.lru_cache(maxsize=4)
def dct_matrix(n: int) -> np.ndarray:
    """Ортонормированная матрица DCT-II: `M @ x @ M.T` — двумерное преобразование."""
    k = np.arange(n)
    matrix = np.cos(np.pi * (2 * k[None, :] + 1) * k[:, None] / (2 * n))
    matrix *= np.sqrt(2.0 / n)
    matrix[0] *= 1 / np.sqrt(2)
    return matrix


def image_hash(gray: np.ndarray) -> str | None:
    """Хеш полутонового кадра `DCT_SIZE × DCT_SIZE`."""
    matrix = dct_matrix(DCT_SIZE)
    coefficients = matrix @ gray.astype(np.float64) @ matrix.T
    block = coefficients[:HASH_SIDE, :HASH_SIDE].flatten()

    alternating = block[1:]
    if np.max(np.abs(alternating)) < FLAT_AC_THRESHOLD:
        return None

    bits = block > np.median(alternating)
    # Постоянная составляющая — это средняя яркость, а не структура кадра:
    # её бит одинаков у любых двух изображений и только съедает разрядность.
    bits[0] = False
    return np.packbits(bits).tobytes().hex()


def to_gray_matrix(image) -> np.ndarray:
    """Кадр → полутоновая матрица `DCT_SIZE × DCT_SIZE` с учётом ориентации."""
    from PIL import Image, ImageOps  # noqa: PLC0415

    image = ImageOps.exif_transpose(image) or image
    small = image.convert("L").resize((DCT_SIZE, DCT_SIZE), Image.Resampling.LANCZOS)
    return np.asarray(small, dtype=np.float64)


def hash_bytes(data: bytes) -> str | None:
    """Хеш содержимого файла изображения.

    `draft` просит декодер отдать уменьшенный кадр прямо из DCT-коэффициентов
    JPEG: полноразмерное изображение для хеша не нужно, а на архиве в 47 тысяч
    файлов разница в скорости декодирования — часы.
    """
    from PIL import Image  # noqa: PLC0415

    with Image.open(io.BytesIO(data)) as image:
        image.draft("L", (DCT_SIZE, DCT_SIZE))
        return image_hash(to_gray_matrix(image))


def _as_int(value: str) -> int:
    if len(value) != HEX_LENGTH:
        raise ValueError(f"перцептивный хеш должен быть из {HEX_LENGTH} hex-символов: {value!r}")
    return int(value, 16)


def hamming(first: str, second: str) -> int:
    return (_as_int(first) ^ _as_int(second)).bit_count()


def _indexed_pairs(values: list[int], max_distance: int):
    """Four blocks suffice for an exact search within seven differing bits."""
    shifts = (0, 16, 32, 48)
    masks = (0,) if max_distance < 4 else (0, *(1 << bit for bit in range(16)))
    indexes: list[dict[int, list[int]]] = [{} for _ in shifts]
    pairs = []
    for right, value in enumerate(values):
        candidates: set[int] = set()
        for shift, index in zip(shifts, indexes):
            part = (value >> shift) & 0xFFFF
            for mask in masks:
                candidates.update(index.get(part ^ mask, ()))
            index.setdefault(part, []).append(right)
        for left in candidates:
            distance = (values[left] ^ value).bit_count()
            if distance <= max_distance:
                pairs.append((left, right, distance))
    pairs.sort()
    return pairs


def near_pairs(hashes, max_distance: int, block: int | None = None):
    """Пары индексов, чьи хеши отличаются не больше чем на `max_distance` бит.

    При пороге до семи бит один из четырёх 16-битных блоков обязательно
    отличается не более чем на один бит. Кандидаты проверяются точным
    расстоянием. Для больших порогов выгоднее попарное сравнение NumPy.
    """
    codes = [_as_int(value) for value in hashes]
    if block is None and 0 <= max_distance <= 7:
        return _indexed_pairs(codes, max_distance)
    values = np.array(codes, dtype=np.uint64)
    count = len(values)
    if count < 2:
        return []

    if block is None:
        block = max(1, PAIR_BLOCK_ELEMENTS // count)

    pairs: list[tuple[int, int, int]] = []
    for start in range(0, count, block):
        stop = min(start + block, count)
        distances = np.bitwise_count(values[start:stop, None] ^ values[None, :])
        rows, columns = np.nonzero(distances <= max_distance)
        for row, column in zip(rows.tolist(), columns.tolist()):
            left = start + row
            if left < column:
                pairs.append((left, column, int(distances[row, column])))
    return pairs
