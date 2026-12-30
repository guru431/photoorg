r"""Признаки резкости кадра (этап 4a).

Главная мысль плана, из-за которой этот файл устроен именно так: **дисперсия
лапласиана — мера высокочастотной энергии, а не резкости**. Её поднимает шум
высоких ISO, её занижают JPEG-компрессия и апскейл, а на сканах её задаёт зерно
плёнки. Поэтому:

* признаки считаются на полутоновом кадре, приведённом к фиксированной длинной
  стороне — иначе 24-мегапиксельный кадр и снимок мыльницы несравнимы;
* только по **информативным** блокам: небо, ровный фон и засветки не содержат
  границ, и их доля в кадре сдвигает любую метрику;
* признаков несколько, и они по-разному ломаются. `reblur_ratio` не зависит от
  абсолютного уровня энергии: он сравнивает кадр с ним же, размытым ещё раз, и
  у уже размытого кадра эта разница мала. Именно он устойчив к шуму ISO,
  который «дисперсию лапласиана» обманывает.

Классов и порогов здесь нет: этап 4a даёт **порядок**, а не приговор.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict

import numpy as np

FEATURES_VERSION = "sharpness-v2"

# Длинная сторона кадра анализа. Совпадает с размером превью этапа 3: тогда
# анализ читает готовый файл в 110 КБ вместо оригинала в 1.24 МБ.
ANALYSIS_SIDE = 1024

BLOCK = 64                 # сторона блока в пикселях
INFORMATIVE_STD = 6.0      # ниже — ровный фон: небо, стена, засветка
BLOWN_MEAN = 247.0         # блок из белого: пересвет, границ в нём нет
DARK_MEAN = 6.0            # блок из чёрного: ночь или закрытая крышка
# Абсолютный порог энергии градиента, выше которого блок считается резким.
# Значение подобрано на синтетике: у резкого кадра доля таких блоков падает
# монотонно с ростом размытия, у относительного порога — нет.
SHARP_BLOCK_ENERGY = 300.0

_LAPLACIAN = np.array([[0.0, 1.0, 0.0],
                       [1.0, -4.0, 1.0],
                       [0.0, 1.0, 0.0]], dtype=np.float32)
_SOBEL_X = np.array([[-1.0, 0.0, 1.0],
                     [-2.0, 0.0, 2.0],
                     [-1.0, 0.0, 1.0]], dtype=np.float32)
_SOBEL_Y = _SOBEL_X.T.copy()


@dataclass(frozen=True)
class Features:
    laplacian_var: float
    laplacian_half: float
    tenengrad: float
    reblur_ratio: float
    hf_mf_ratio: float
    sharp_blocks: float
    informative: float
    analysis_side: int
    clipped_fraction: float
    gradient_anisotropy: float

    def as_dict(self) -> dict:
        return asdict(self)


# --- свёртки ----------------------------------------------------------------

def _convolve2d(image: np.ndarray, kernel: np.ndarray) -> np.ndarray:
    """Двумерная свёртка 3×3.

    Через OpenCV, а не поэлементно на NumPy: замер на кадре 1024×768 дал 11.7 мс
    против 32.8, размытие — 7.2 против 47.5, и весь набор признаков ускорился
    вчетверо. Результаты совпадают побитово (для размытия — до 3e-14). Важнее
    скорости то, что OpenCV отпускает GIL целиком, и восемь воркеров наконец
    работают параллельно: на чистом NumPy проход по архиву занимал 3.5 часа.
    """
    import cv2  # noqa: PLC0415

    return cv2.filter2D(image, -1, kernel, borderType=cv2.BORDER_REPLICATE)


def blur(image: np.ndarray) -> np.ndarray:
    """Гауссово размытие 3×3 — то же ядро [1 2 1]/4, разделимое."""
    import cv2  # noqa: PLC0415

    return cv2.GaussianBlur(image, (3, 3), 0, borderType=cv2.BORDER_REPLICATE)


def _halve(image: np.ndarray) -> np.ndarray:
    """Уменьшение вдвое усреднением 2×2 — второй масштаб для multi-scale."""
    height = image.shape[0] - image.shape[0] % 2
    width = image.shape[1] - image.shape[1] % 2
    trimmed = image[:height, :width]
    return trimmed.reshape(height // 2, 2, width // 2, 2).mean(axis=(1, 3))


# --- информативные области --------------------------------------------------

def block_view(image: np.ndarray, block: int = BLOCK) -> np.ndarray:
    """Кадр → массив блоков `(строк, столбцов, block, block)`."""
    height = image.shape[0] - image.shape[0] % block
    width = image.shape[1] - image.shape[1] % block
    if height < block or width < block:
        return image[np.newaxis, np.newaxis, :, :]
    trimmed = image[:height, :width]
    return trimmed.reshape(height // block, block, width // block, block
                           ).swapaxes(1, 2)


def informative_mask(gray: np.ndarray, block: int = BLOCK) -> np.ndarray:
    """Блоки, в которых вообще есть что оценивать.

    Ровное небо не бывает резким или размытым: у него нет границ. Если не
    исключить такие блоки, метрика начнёт измерять композицию кадра, а не
    резкость — снимок с большим небом всегда окажется «размытее».
    """
    blocks = block_view(gray, block)
    means = blocks.mean(axis=(2, 3))
    stds = blocks.std(axis=(2, 3))
    return (stds >= INFORMATIVE_STD) & (means < BLOWN_MEAN) & (means > DARK_MEAN)


# --- признаки ---------------------------------------------------------------

def masked_blocks(values: np.ndarray, mask: np.ndarray, block: int) -> np.ndarray:
    """Значения по блокам, оставшиеся после маски информативности."""
    blocks = block_view(values, block)
    if blocks.shape[:2] != mask.shape:
        mask = np.ones(blocks.shape[:2], dtype=bool)
    if not mask.any():
        return np.empty(0)
    return blocks[mask]


def energy(image: np.ndarray) -> np.ndarray:
    return (_convolve2d(image, _SOBEL_X) ** 2 + _convolve2d(image, _SOBEL_Y) ** 2)


def compute(gray: np.ndarray, *, block: int = BLOCK) -> Features:
    """Полутоновый кадр (float, 0..255) → признаки резкости.

    Все признаки считаются на **предварительно сглаженном** кадре, и это не
    мелочь: пиксельный шум высоких ISO живёт ровно на той частоте, которую
    измеряют признаки резкости. Замер на синтетике показал, что без этого шага
    размытый шумный кадр обгоняет резкий по «повторному размытию» (0.387 против
    0.429 — обратный порядок), а после сглаживания порядок восстанавливается.
    Одно сглаживание убирает шум и почти не трогает настоящие границы.
    """
    # float32 вместо float64: вдвое меньше трафика памяти при той же точности —
    # признаки здесь статистики по сотням тысяч пикселей, седьмой знак в них
    # ничего не решает.
    gray = np.asarray(gray, dtype=np.float32)
    side = int(max(gray.shape))

    smoothed = blur(gray)
    twice = blur(smoothed)
    thrice = blur(twice)

    mask = informative_mask(smoothed, block)
    informative = float(mask.mean()) if mask.size else 0.0

    selected = masked_blocks(_convolve2d(smoothed, _LAPLACIAN), mask, block)
    laplacian_var = float(selected.var()) if selected.size else 0.0

    half = _halve(smoothed)
    half_mask = informative_mask(half, block)
    half_selected = masked_blocks(_convolve2d(half, _LAPLACIAN), half_mask, block)
    laplacian_half = float(half_selected.var()) if half_selected.size else 0.0

    gx = _convolve2d(smoothed, _SOBEL_X)
    gy = _convolve2d(smoothed, _SOBEL_Y)
    xx, yy = gx ** 2, gy ** 2
    gradient = xx + yy
    energy_blocks = masked_blocks(gradient, mask, block)
    tenengrad = float(energy_blocks.mean()) if energy_blocks.size else 0.0

    # Повторное размытие: у резкого кадра энергия падает сильно, у уже размытого
    # почти не меняется. Признак не зависит от абсолютного уровня энергии в
    # сцене — только от того, осталось ли ещё что размывать.
    blurred_energy = masked_blocks(energy(twice), mask, block)
    blurred_mean = float(blurred_energy.mean()) if blurred_energy.size else 0.0
    reblur_ratio = (tenengrad - blurred_mean) / tenengrad if tenengrad > 0 else 0.0

    # Отношение энергии высоких частот к средним. Считается по тем же
    # информативным блокам; в сводную оценку **не входит** — см. WEIGHTS.
    high_blocks = masked_blocks(np.abs(smoothed - twice), mask, block)
    mid_blocks = masked_blocks(np.abs(twice - thrice), mask, block)
    if high_blocks.size and mid_blocks.size:
        mid = float(mid_blocks.mean())
        hf_mf_ratio = float(high_blocks.mean()) / mid if mid > 1e-9 else 0.0
    else:
        hf_mf_ratio = 0.0

    # Доля резких блоков — по абсолютному порогу энергии, а не по доле от
    # максимума в этом же кадре: относительный порог измеряет неравномерность
    # резкости внутри кадра, а не резкость, и с размытием не убывает.
    if energy_blocks.size:
        per_block = block_view(gradient, block).mean(axis=(2, 3))
        values = per_block[mask] if per_block.shape == mask.shape else per_block.ravel()
        sharp_blocks = float((values >= SHARP_BLOCK_ENERGY).mean())
        axes = (-2, -1)
        a = masked_blocks(xx, mask, block).mean(axis=axes)
        b = masked_blocks(yy, mask, block).mean(axis=axes)
        c = masked_blocks(gx * gy, mask, block).mean(axis=axes)
        contrast = np.hypot(a - b, 2 * c)
        total = a + b
        anisotropy = float(np.mean(np.clip(contrast / np.maximum(total, 1e-9), 0, 1)))
    else:
        sharp_blocks = 0.0
        anisotropy = 0.0

    return Features(
        laplacian_var=laplacian_var, laplacian_half=laplacian_half,
        tenengrad=tenengrad, reblur_ratio=reblur_ratio, hf_mf_ratio=hf_mf_ratio,
        sharp_blocks=sharp_blocks, informative=informative, analysis_side=side,
        clipped_fraction=float(((smoothed <= 3) | (smoothed >= 252)).mean()),
        gradient_anisotropy=anisotropy,
    )


# --- сводная оценка ---------------------------------------------------------

# Веса заданы, а не подобраны: подбор требует размеченной выборки, а этап 4б
# исключён. `reblur_ratio` весит больше остальных, потому что не зависит от
# абсолютного уровня энергии в сцене — только от того, осталось ли что размывать.
#
# `hf_mf_ratio` вычисляется и сохраняется (план требует этого признака), но в
# сводную оценку **не входит с весом 0**: на синтетическом ряду размытий он
# немонотонен — 1.67 → 1.31 → 1.22 → 1.46, то есть при сильном размытии снова
# растёт. Причина в том, что у почти гладкого кадра обе полосы малы, и отношение
# начинает измерять артефакты сжатия. Признак остаётся в базе для этапа 4б, где
# его поведение можно оценить на размеченной выборке, а не на глаз.
WEIGHTS = {
    "reblur_ratio": 0.35,
    "tenengrad": 0.25,
    "sharp_blocks": 0.20,
    "laplacian_var": 0.20,
    "hf_mf_ratio": 0.0,
}


# Перевод медианного абсолютного отклонения в шкалу стандартного: 1/Φ⁻¹(0.75).
# Значение округлено до трёх знаков — оценка относительная, и следующий знак на
# порядок кадров не влияет.
MAD_TO_SIGMA = 1.483


def robust_z(values: np.ndarray) -> np.ndarray:
    """Нормировка по медиане и MAD: среднее и дисперсия здесь бесполезны.

    Признаки резкости распределены с длинным правым хвостом (кадр с мелкой
    фактурой даёт значения в десятки раз выше типичных), и обычный z-score
    сжал бы весь архив в узкую полосу вокруг нуля.
    """
    values = np.asarray(values, dtype=np.float64)
    median = np.median(values)
    deviation = np.median(np.abs(values - median))
    if deviation < 1e-12:
        spread = values.std()
        if spread < 1e-12:
            return np.zeros_like(values)
        return (values - values.mean()) / spread
    return (values - median) / (MAD_TO_SIGMA * deviation)


def scores(rows: list[dict]) -> list[float]:
    """Сводная оценка по набору кадров. Больше — резче.

    Оценка **относительная**: она получает смысл только внутри сравниваемого
    набора. Поэтому нормировка идёт по всему переданному набору, а сравнивать
    кадры интерфейс предлагает внутри папки, дня или серии.
    """
    if not rows:
        return []
    normalized = {}
    for name in WEIGHTS:
        raw = np.array([float(row.get(name) or 0.0) for row in rows])
        # Энергетические признаки живут в логарифмическом масштабе: между
        # размытым и резким кадром разница в разы, а не в единицы.
        if name in ("tenengrad", "laplacian_var"):
            raw = np.log1p(np.maximum(raw, 0.0))
        normalized[name] = np.clip(robust_z(raw), -5.0, 5.0)

    total = np.zeros(len(rows))
    for name, weight in WEIGHTS.items():
        total += weight * normalized[name]
    return [float(value) for value in total]


def peer_scores(rows: list[dict], global_scores: list[float]) -> list[float]:
    cameras: dict[tuple, list[int]] = {}
    eras: dict[tuple, list[int]] = {}
    for index, row in enumerate(rows):
        scans = row["is_scan"]
        if camera := row["camera_model"]:
            cameras.setdefault((scans, camera.casefold().strip()), []).append(index)
        year = row["year"]
        if year and year.isascii() and year.isdecimal():
            eras.setdefault((scans, int(year) // 10), []).append(index)

    scores_by_peer = list(global_scores)
    for groups in (eras, cameras):
        for indices in groups.values():
            if len(indices) >= 50:
                for index, score in zip(indices, scores([rows[i] for i in indices])):
                    scores_by_peer[index] = score
    return scores_by_peer
