r"""Кэш матрицы эмбеддингов на диске (этап 1b).

Кластеризация и поиск по образцу читают все векторы архива сразу. Для 113 117
лиц это 232 МБ, и достаются они из SQLite построчно: сборка матрицы из базы
занимает секунды и повторяется при каждом `--sweep`, а сам перебор соседей —
три минуты. Матрица и идентификаторы кладутся рядом одним файлом `.npy`.

**Это биометрия, а не кэш миниатюр.** Из эмбеддинга частично восстановимо
изображение лица (раздел 2.5 PLAN.md), поэтому файл живёт там же, где вырезки
лиц, чистится вместе с ними (`purge derived`), числится отдельным местом
хранения в `privacy audit` и уносится при `person forget --purge`. Удобство
здесь не даёт права завести ещё одну копию биометрии, о которой человек не
знает.

Файл называется отпечатком набора: идентификаторы лиц и прогонов детектора,
размерность, препроцессинг и хеш модели. Любое расхождение — это другой набор, и он
пересобирается заново, а не досчитывается: досчёт по изменившейся базе дал бы
матрицу, часть которой относится к прежней модели.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .. import paths
from ..fileops import publishing
from ..media import cache as cache_mod


def root(cache: Path) -> Path:
    """Каталог матрицы. Путь объявлен в `media/cache.py`: о нём обязаны знать
    `purge derived` и `privacy audit`, а тянуть ради этого NumPy незачем."""
    return cache_mod.embeddings_root(cache)


FINGERPRINT_QUERY = """
SELECT e.face_id, d.analysis_run_id, e.dim, e.preprocessing_id, e.model_sha256
FROM face_embeddings e JOIN face_detections d ON d.id = e.face_id
ORDER BY e.face_id
"""


@dataclass(frozen=True)
class Matrix:
    """Векторы архива и их `face_id`. Строки упорядочены по `face_id`."""
    vectors: np.ndarray
    face_ids: np.ndarray
    fingerprint: str
    from_cache: bool

    def __len__(self) -> int:
        return int(self.vectors.shape[0])

    def position_of(self) -> dict[int, int]:
        return {int(value): index for index, value in enumerate(self.face_ids)}


def fingerprint(conn) -> str:
    """Отпечаток состава и поколения векторов без чтения биометрических BLOB."""
    digest = hashlib.sha256()
    # COUNT/MAX не различали замену последних детекций: SQLite повторно выдаёт
    # их id, и при той же модели кэш возвращал прежние векторы. Эмбеддинги
    # создаются вместе с детекцией; новый analysis_run_id различает поколения.
    for row in conn.execute(FINGERPRINT_QUERY):
        digest.update((repr(tuple(row)) + "\n").encode())
    return digest.hexdigest()[:16]


def read_database(conn) -> tuple[np.ndarray, np.ndarray]:
    """Все эмбеддинги архива в порядке `face_id`.

    Матрица выделяется один раз по известному числу строк: наращивание списком
    с последующим `np.stack` держало бы в памяти две копии двухсот мегабайт.
    """
    rows = conn.execute(
        "SELECT face_id, dim FROM face_embeddings ORDER BY face_id LIMIT 1").fetchone()
    total = conn.execute("SELECT COUNT(*) AS n FROM face_embeddings").fetchone()["n"]
    if not total or rows is None:
        return np.zeros((0, 0), dtype=np.float32), np.zeros(0, dtype=np.int64)

    # Смешение моделей проверяется по их контрольным суммам, а не по длине
    # вектора: две сборки эмбеддера с совпавшей размерностью проходили проверку
    # ниже, и матрица молча складывала векторы разных моделей — сходство между
    # ними не значит ничего. Отпечаток такой набор тоже принимал за законный
    # (FINDINGS, 2026-09-20).
    mixed = conn.execute(
        "SELECT COUNT(DISTINCT model_sha256) AS models, "
        "COUNT(DISTINCT preprocessing_id) AS preprocessings "
        "FROM face_embeddings").fetchone()
    if int(mixed["models"] or 0) > 1 or int(mixed["preprocessings"] or 0) > 1:
        raise ValueError(
            f"в архиве {mixed['models']} версии модели лиц и "
            f"{mixed['preprocessings']} версии подготовки вырезки: сравнивать "
            "такие векторы между собой нельзя, пересчитайте лица одной "
            "(`photoorg faces detect --restart`)")

    dim = int(rows["dim"])
    vectors = np.empty((total, dim), dtype=np.float32)
    face_ids = np.empty(total, dtype=np.int64)
    position = 0
    for row in conn.execute(
            "SELECT face_id, vector FROM face_embeddings ORDER BY face_id"):
        vector = np.frombuffer(row["vector"], dtype=np.float32)
        if vector.shape[0] != dim:
            # Векторы разной длины в одной матрице означали бы, что архив
            # посчитан двумя моделями. Отбрасывать молча нельзя: соседство
            # считалось бы по неполному набору, а отчёт называл бы его полным.
            raise ValueError(
                f"эмбеддинг лица {row['face_id']} имеет длину {vector.shape[0]} "
                f"при ожидаемой {dim}: в архиве векторы разных моделей, "
                "пересчитайте лица одной")
        vectors[position] = vector
        face_ids[position] = int(row["face_id"])
        position += 1
    return vectors[:position], face_ids[:position]


def load(conn, cache: Path, *, rebuild: bool = False) -> Matrix:
    """Матрица эмбеддингов: из кэша, если он совпадает по отпечатку, иначе из базы."""
    mark = fingerprint(conn)
    base = Path(paths.extended(root(cache)))
    matrix_file = base / f"vectors-{mark}.npy"

    if not rebuild and matrix_file.is_file():
        try:
            # Именно чтение в память, а не `mmap`. Отображённый файл остаётся
            # открытым на всё время жизни массива, и на Windows его нельзя
            # удалить: `purge derived` и `person forget` получали бы отказ на
            # файле с биометрией — то есть команда уничтожения данных не
            # выполнялась бы, пока где-то жива ссылка.
            # Два массива в одном файле публикуются одной заменой: отдельные
            # `.npy` могли смешать поколения даже при одинаковом числе строк.
            with matrix_file.open("rb") as handle:
                vectors = np.load(handle, allow_pickle=False)
                face_ids = np.load(handle, allow_pickle=False)
            if (vectors.ndim != 2 or face_ids.ndim != 1
                    or vectors.dtype != np.float32 or face_ids.dtype != np.int64
                    or vectors.shape[0] != face_ids.shape[0]
                    or not np.all(face_ids[1:] > face_ids[:-1])):
                raise ValueError("неверная форма матрицы эмбеддингов")
            return Matrix(vectors=vectors, face_ids=face_ids, fingerprint=mark,
                          from_cache=True)
        except (OSError, ValueError, EOFError):
            # Оборванный или чужой файл — повод пересобрать, а не отказать:
            # содержимое полностью восстановимо из базы.
            pass

    vectors, face_ids = read_database(conn)
    if len(face_ids):
        base.mkdir(parents=True, exist_ok=True)
        _write(matrix_file, vectors, face_ids)
        clear_stale(cache, keep=mark)
    return Matrix(vectors=vectors, face_ids=face_ids, fingerprint=mark,
                  from_cache=False)


def _write(target: Path, vectors: np.ndarray, face_ids: np.ndarray) -> None:
    """Оба массива записываются до публикации; прерывание сохраняет прежний файл."""
    with publishing(target, binary=True) as handle:
        np.save(handle, vectors, allow_pickle=False)
        np.save(handle, face_ids, allow_pickle=False)


def clear_stale(cache: Path, *, keep: str | None = None) -> int:
    """Удаляет матрицы прежних отпечатков. Возвращает число удалённых файлов."""
    base = Path(paths.extended(root(cache)))
    try:
        items = list(base.iterdir())
    except FileNotFoundError:
        return 0
    removed = 0
    for item in items:
        if item.suffix != ".npy":
            continue
        if keep is not None and item.name == f"vectors-{keep}.npy":
            continue
        try:
            os.remove(item)
            removed += 1
        except FileNotFoundError:
            # Другой очиститель мог уже убрать файл; отказ доступа сюда не
            # относится: биометрия осталась, и успех объявлять нельзя.
            continue
    return removed


def clear(cache: Path) -> int:
    """Полное удаление кэша: биометрия, а не миниатюры."""
    return clear_stale(cache, keep=None)
