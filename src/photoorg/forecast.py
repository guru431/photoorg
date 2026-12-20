"""Оценки объёма производных данных — единственный источник истины.

Числа нужны в двух местах: `doctor` проверяет по ним свободное место, а
`inventory` печатает прогноз в отчёт. Держать две копии констант — гарантия
того, что через месяц они разойдутся и два ответа на один вопрос перестанут
совпадать.

Значения — оценки этапа 0 (`data/reports/inventory-*.md`), уточняются после
пилота (этап 9).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import paths

# Измерено 2026-08-03 на полном архиве: 47 814 файлов дали базу 39.4 МБ, то есть
# 824 байта на файл при заполненных media_files и media_metadata. Заложено с
# запасом на то, чего в базе ещё нет: FTS5 по путям, лица, гео, история задач.
DB_BYTES_PER_FILE = 4_000
# Измерено 2026-08-03 полным проходом этапа 3 по 47 814 файлам: миниатюры заняли
# 622 МБ, превью — 7 134 МБ. Прежние оценки (15 КБ и 120 КБ) занижали превью на
# четверть, и прогноз места на сервере был бы неверным.
THUMB_256_BYTES = 13_650          # JPEG 256px q85, замер
PREVIEW_1024_BYTES = 156_500      # JPEG 1024px q85, замер
FACE_CROP_BYTES = 10_000
EMBEDDING_BYTES = 2048            # 512 × float32
MODELS_BYTES = 260 * 1024 * 1024  # модели + ExifTool + GeoNames
FACES_PER_PHOTO = 1.5             # верхняя граница до замера на пилоте

# Порог для пустого индекса: прогноза ещё нет, но запускаться на трёх свободных
# мегабайтах бессмысленно.
MIN_FREE_BYTES = 2 * 1024 ** 3


@dataclass(frozen=True)
class Forecast:
    photos: int
    faces: int
    db: int
    thumbs: int
    crops: int
    embeddings: int
    models: int
    backups: int
    previews: int
    backup_keep: int

    def as_dict(self) -> dict:
        return {**self.__dict__, "faces_per_photo": FACES_PER_PHOTO}


@dataclass(frozen=True)
class Need:
    """Сколько места нужно на одном томе и из чего это складывается."""
    volume: str
    total: int
    artifacts: tuple[tuple[str, int], ...]


def _mount_points() -> list[str]:
    """Точки монтирования этой системы, длинные раньше коротких."""
    try:
        with open("/proc/mounts", encoding="utf-8") as handle:
            points = [line.split()[1] for line in handle if len(line.split()) >= 2]
    except OSError:
        points = ["/"]
    return sorted(set(points) | {"/"}, key=len, reverse=True)


def volume_of(path: str | os.PathLike[str]) -> str:
    r"""Том, на котором лежит путь: `C:\`, `\\fileserver\dd$\` или `/mnt/fileserver`.

    На Windows том — буква или корень шары, и буква сетевого диска
    разрешается в UNC: `S:` и `\\fileserver\dd$` — один том, и считать их за два
    значило бы требовать место дважды.

    На Linux буквы нет, и раскладка «локальный диск против CIFS-шары» видна
    только по точке монтирования. Прежний код спрашивал `os.path.splitdrive`,
    получал пустую строку и подставлял `"C:"` — то есть на сервере все пути
    схлопывались в один несуществующий том, а `doctor` вместо прогноза места
    печатал «том недоступен» (обнаружено 2026-08-09 при переносе на debian).
    """
    if os.name == "nt":
        text = paths.resolve_drive(path)
        drive, _ = os.path.splitdrive(text)
        if not drive:
            drive = os.path.splitdrive(os.path.abspath(text))[0] or "C:"
        return drive if drive.endswith("\\") else drive + "\\"

    text = paths.normalize(path)
    for point in _mount_points():
        if text == point or text.startswith(point.rstrip("/") + "/"):
            return point
    return "/"


def by_volume(estimate: Forecast, *, database: Path, cache: Path, models: Path,
              backup: Path, previews: Path | str | None = None) -> tuple[Need, ...]:
    r"""Прогноз, разложенный по фактическим корням, а не по словам «локально».

    Деление на «локально» и «сервер» описывало ту раскладку, при которой на
    сервер уезжали только превью. Сейчас на сервер выносится весь `[storage].cache`
    — миниатюры, вырезки лиц и матрица эмбеддингов вместе с ними, — и сумма
    «локально» требовала на системном диске гигабайты, которых там не нужно.
    Поэтому категория здесь одна: том, на котором путь фактически лежит.

    Превью раскладываются по своему корню. Прежний расчёт был обратным: он
    добавлял их объём к тому кэша ровно тогда, когда `[storage].previews` **не**
    задан, — то есть когда `previews_root()` возвращает `None` и превью не
    строятся вовсе. Не задан — не строятся и места не занимают.
    """
    items: list[tuple[str, int, Path]] = [
        ("База и WAL", estimate.db, Path(database).parent),
        ("Миниатюры 256px", estimate.thumbs, Path(cache)),
        ("Вырезки лиц (верхняя граница)", estimate.crops, Path(cache)),
        ("Эмбеддинги (верхняя граница)", estimate.embeddings, Path(cache)),
        ("Модели, ExifTool, GeoNames", estimate.models, Path(models)),
        (f"Бэкапы ({estimate.backup_keep} копий)", estimate.backups, Path(backup)),
    ]
    if previews:
        items.append(("Превью 1024px", estimate.previews, Path(previews)))
    if (estimate.backups > estimate.backup_keep * estimate.db
            and volume_of(database) != volume_of(backup)):
        items.append(("Подготовка копии до переноса", estimate.db, Path(database).parent))

    grouped: dict[str, list[tuple[str, int]]] = {}
    for name, size, root in items:
        grouped.setdefault(volume_of(root), []).append((name, size))

    needs = [Need(volume=volume, total=sum(size for _, size in artifacts),
                  artifacts=tuple(artifacts))
             for volume, artifacts in grouped.items()]
    # По убыванию требуемого объёма: том, которому не хватит места, обычно самый
    # нагруженный, и он должен быть первой строкой отчёта.
    return tuple(sorted(needs, key=lambda need: (-need.total, need.volume)))


def estimate(photos: int, *, backup_keep: int = 5,
             database_size: int | None = None) -> Forecast:
    faces = int(photos * FACES_PER_PHOTO)
    db_bytes = max(photos * DB_BYTES_PER_FILE, database_size or 0)
    # Старая копия удаляется только после проверки и публикации новой.
    copies = backup_keep + (database_size is not None)
    return Forecast(
        photos=photos,
        faces=faces,
        db=db_bytes,
        thumbs=photos * THUMB_256_BYTES,
        crops=faces * FACE_CROP_BYTES,
        embeddings=faces * EMBEDDING_BYTES,
        models=MODELS_BYTES,
        backups=copies * db_bytes,
        previews=photos * PREVIEW_1024_BYTES,
        backup_keep=backup_keep,
    )
