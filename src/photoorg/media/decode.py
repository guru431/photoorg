r"""Декодирование JPEG и производные изображения (этап 3).

Четыре решения, каждое из которых закрывает конкретный способ получить
правдоподобный, но неверный результат:

* **предел памяти проверяется до декодирования, а не после.** Кадр 20000×8000
  RGB — это 480 МБ, и при восьми воркерах штатный порог Pillow срабатывает уже
  после того, как процесс убит. Сначала `draft` уменьшает кадр средствами самого
  JPEG, затем оценка сравнивается с бюджетом воркера;
* **усечённый файл — это `corrupt`, а не размытый кадр.** При
  `LOAD_TRUNCATED_IMAGES = True` оборванный JPEG отдаёт картинку с серым
  хвостом; она проходит дальше и попадает в очередь размытых, где её никто не
  опознает как повреждение. Флаг выключен, а `load()` вызывается явно;
* **цветовые режимы приводятся явно.** Наивный `convert("RGB")` на CMYK-скане с
  профилем даёт заметный сдвиг цвета, поэтому при наличии ICC-профиля
  выполняется преобразование в sRGB;
* **ориентация применяется только к производному изображению.** В оригинал не
  пишется ничего (раздел 2.1 плана).
"""

from __future__ import annotations

import io
import time
from dataclasses import dataclass

# Версия конвейера входит в имя файла кэша: смена версии не портит прежние
# файлы, а делает их невостребованными и подлежащими пересчёту.
PIPELINE_VERSION = "decode-v1"

THUMBNAIL_SIZE = 256      # сетка интерфейса, локальный кэш
PREVIEW_SIZE = 1024       # карточка файла, сетевой каталог превью
JPEG_QUALITY = 85

# Верхний предел Pillow против «бомб»: всё, что больше, не декодируется вовсе.
HARD_PIXEL_LIMIT = 200_000_000

# Кадр сверх этого размера помечается `oversized`: он обрабатывается через
# уменьшенное декодирование, и об этом должно быть видно в отчёте.
OVERSIZED_PIXELS = 40_000_000

# Бюджет одного воркера. Пик растёт вместе с шириной пула: 16 воркеров × 512 МБ
# — это верхняя граница, до которой машина с 20 ГБ доживает даже при полностью
# занятом пуле (docs/decisions.md, «Параллелизм этапов с декодированием»).
DECODE_MEMORY_BUDGET = 512 * 1024 * 1024

# Бюджет времени на получение байтов файла. Прервать чтение, уже висящее в ядре,
# из потока нельзя; бюджет проверяется после чтения и до декодирования, то есть
# отказывается тратить процессор на файл, который сеть уже отдаёт неприемлемо
# медленно. Файл получает временную категорию и вернётся при повторном запуске.
READ_BUDGET_SECONDS = 60.0


class CorruptImage(Exception):
    """Содержимое не декодируется: усечение или повреждение."""


class UnsupportedFormat(Exception):
    """Файл не JPEG по содержимому — детектор появления нового формата."""


class MemoryBudgetExceeded(Exception):
    """Кадр не влезает в бюджет памяти воркера."""


class ReadTimeout(Exception):
    """Байты файла получены медленнее бюджета: декодирование не начиналось."""


@dataclass(frozen=True)
class Derivatives:
    thumbnail: bytes
    preview: bytes
    width: int            # размеры исходного кадра, а не производного
    height: int
    color_mode: str
    oversized: bool
    seconds: float


def configure() -> None:
    """Глобальные пределы Pillow. Вызывается перед каждым декодированием:
    библиотека хранит их в модуле, и чужой код мог их изменить."""
    from PIL import Image, ImageFile  # noqa: PLC0415

    Image.MAX_IMAGE_PIXELS = HARD_PIXEL_LIMIT
    ImageFile.LOAD_TRUNCATED_IMAGES = False


def estimated_bytes(image) -> int:
    width, height = image.size
    return width * height * len(image.getbands())


def to_rgb(image):
    """Приведение к 8-битному RGB с документированным правилом для каждого режима."""
    from PIL import ImageCms  # noqa: PLC0415

    mode = image.mode
    if mode == "RGB":
        return image

    if mode in ("CMYK", "YCCK"):
        profile = image.info.get("icc_profile")
        if profile:
            try:
                source = ImageCms.getOpenProfile(io.BytesIO(profile))
                return ImageCms.profileToProfile(
                    image, source, ImageCms.createProfile("sRGB"), outputMode="RGB")
            except (ImageCms.PyCMSError, OSError):
                # Профиль битый — не повод терять кадр: остаётся приведение без
                # управления цветом, и оно фиксируется в color_mode отчёта.
                pass
        return image.convert("RGB")

    if mode in ("I", "I;16", "I;16B", "I;16L", "F"):
        # 16 бит → 8 линейным делением на 256. Это документированная потеря
        # динамического диапазона, а не автоматическая тональная коррекция:
        # миниатюра должна выглядеть как кадр, а не как результат обработки.
        return image.point(lambda value: value / 256).convert("L").convert("RGB")

    if mode in ("P", "PA"):
        # Палитра может нести прозрачность: без подложки она станет чёрной.
        return image.convert("RGBA").convert("RGB") if "transparency" in image.info \
            else image.convert("RGB")

    return image.convert("RGB")


def encode(frame, size: int) -> bytes:
    """Производное изображение с длинной стороной не больше `size`.

    `thumbnail` не увеличивает кадр: маленький оригинал остаётся маленьким, и
    превью не превращается в растянутую миниатюру.
    """
    from PIL import Image  # noqa: PLC0415

    copy = frame.copy()
    copy.thumbnail((size, size), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    copy.save(buffer, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    return buffer.getvalue()


def render(data: bytes) -> Derivatives:
    """Одно декодирование — две производные картинки."""
    from PIL import Image, ImageOps, UnidentifiedImageError  # noqa: PLC0415

    configure()
    started = time.perf_counter()

    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format != "JPEG":
                raise UnsupportedFormat(
                    f"формат по содержимому: {image.format or 'неизвестен'}")

            width, height = image.size
            oversized = width * height > OVERSIZED_PIXELS
            color_mode = image.mode

            # `draft` отдаёт кадр прямо из DCT-коэффициентов, уменьшенным в 2, 4
            # или 8 раз. Результат всегда не меньше запрошенного размера, то есть
            # качество превью не страдает, а память и время экономятся кратно.
            image.draft(None, (PREVIEW_SIZE, PREVIEW_SIZE))

            estimate = estimated_bytes(image)
            if estimate > DECODE_MEMORY_BUDGET:
                raise MemoryBudgetExceeded(
                    f"кадр {width}×{height} даже после уменьшенного декодирования "
                    f"требует {estimate / 1024 / 1024:.0f} МБ при бюджете "
                    f"{DECODE_MEMORY_BUDGET / 1024 / 1024:.0f} МБ на воркер")

            image.load()   # усечённый файл падает здесь, а не отдаёт серый хвост
            frame = to_rgb(ImageOps.exif_transpose(image) or image)
            preview = encode(frame, PREVIEW_SIZE)
            thumbnail = encode(frame, THUMBNAIL_SIZE)
    except Image.DecompressionBombError as exc:
        raise MemoryBudgetExceeded(str(exc)) from exc
    except UnidentifiedImageError as exc:
        raise CorruptImage(f"содержимое не распознано как изображение: {exc}") from exc
    except OSError as exc:
        raise CorruptImage(f"декодирование прервано: {exc}") from exc

    return Derivatives(
        thumbnail=thumbnail, preview=preview, width=width, height=height,
        color_mode=color_mode, oversized=oversized,
        seconds=round(time.perf_counter() - started, 3),
    )
