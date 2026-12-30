r"""Операции над самими файлами архива.

До этапа 2 приложение файлов не трогало вовсе, и весь код работы с ними жил в
`geo/writejob.py` — там, где формировалось задание для ExifTool. Теперь удаление
в корзину переносит файлы своими руками, и три вещи стали общими:

* **контрольная сумма перед действием.** Архив синхронизируется Syncthing и
  Resilio, и «этот файл» — проверяемое утверждение, а не допущение. Одна функция
  на весь проект, чтобы «сумма посчитана» означало везде одно и то же;

* **перенос обязан быть переименованием.** В пределах тома он стоит
  миллисекунды; между томами он не работает вовсе, и попытка «умного» отката на
  копирование превратила бы удаление десяти гигабайт в получасовое ожидание по
  SMB. Поэтому отказ, а не fallback;

* **префиксная форма пути.** На целевой машине `LongPathsEnabled = 0`, и без
  `\\?\` длинный путь выглядит как «файла нет».
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import os
import sys
import tempfile
from pathlib import Path

from . import paths

READ_CHUNK = 1024 * 1024


class FileOpError(Exception):
    """Операция над файлом невозможна: вызывающий отказывается, а не продолжает."""


@contextlib.contextmanager
def publishing(target, *, encoding: str | None = None,
               newline: str | None = None, binary: bool = False,
               before_replace=None, publish=None, durable: bool = False):
    """Пишет файл через **уникального** временного соседа и публикует заменой.

    Прежде каждый выпуск строил имя предсказуемо — `<цель>.tmp` — и открывал его
    на запись без единой проверки. `check_output_target` защищает только конечный
    путь, поэтому `--output отчёт.csv` рядом с чужим `отчёт.csv.tmp` уничтожал
    этот файл молча и даже тогда, когда самой цели не существовало
    (воспроизведение 2026-08-09). Здесь имя выдаёт `mkstemp`: создание идёт с
    `O_EXCL`, то есть существующий файл — любой, включая символическую ссылку в
    чужой каталог — под руку не попадает вовсе.

    Временный сосед живёт в каталоге цели, а не в системном `%TEMP%`: публикация
    обязана быть переименованием в пределах тома, иначе она перестаёт быть
    атомарной, а на сетевой шаре ещё и становится копированием.
    Права временного файла сохраняются при публикации: на POSIX отчёты и
    артефакты кэша могут содержать личные данные и доступны только владельцу.

    Оборванная запись убирает за собой: наполовину записанный выпуск не должен
    ни заменить прежний, ни остаться мусором рядом с ним.

    `publish` получает уже закрытого временного соседа, когда выпуск сам
    выбирает конечное имя и сохраняет существующие файлы.
    """
    target = Path(target)
    parents_to_sync = []
    if durable:
        parent = target.parent
        while parent != parent.parent and not parent.exists():
            parents_to_sync.append(parent.parent)
            parent = parent.parent
    target.parent.mkdir(parents=True, exist_ok=True)
    handle_id, temporary = tempfile.mkstemp(
        dir=paths.extended(str(target.parent)),
        prefix=f".{target.name}.", suffix=".part")
    try:
        handle = open(handle_id, "wb" if binary else "w", encoding=encoding,
                      newline=newline)
    except BaseException as exc:
        os.close(handle_id)
        _discard(temporary, exc)
        raise
    try:
        with handle:
            yield handle
            if durable:
                handle.flush()
                os.fsync(handle.fileno())
        if before_replace is not None:
            before_replace(temporary)
        if publish is None:
            os.replace(temporary, paths.extended(str(target)))
        else:
            publish(temporary)
        if durable:
            sync_directory(target.parent)
            for parent in parents_to_sync:
                sync_directory(parent)
    except BaseException as exc:
        _discard(temporary, exc)
        raise


def spreadsheet_text(value: str) -> str:
    """Keep operator-supplied CSV text inert when opened in a spreadsheet."""
    first = value.lstrip()
    if value.startswith(("\t", "\r", "\n")) or first.startswith(("=", "+", "-", "@",
                                                                     "＝", "＋", "－", "＠")):
        return "'" + value
    return value


def publish_text(target, text: str, *, encoding: str = "utf-8",
                 newline: str = "\n", durable: bool = False) -> Path:
    """Тот же протокол для готовой строки: короче, чем контекст на две строки."""
    with publishing(target, encoding=encoding, newline=newline, durable=durable) as handle:
        handle.write(text)
    return Path(target)


def sync_directory(path: str | os.PathLike[str]) -> None:
    """Подтвердить изменение каталога после публикации, где ОС это допускает."""
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _discard(path: str, original: BaseException) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as cleanup:
        original.add_note(f"Не удалось убрать временный файл {path}: {cleanup}")


def sha256_of(path: str) -> tuple[str, int]:
    """Контрольная сумма и размер файла архива — через префиксную форму пути.

    Общая для файловых операций над оригиналами (корзина, запись EXIF и
    координат). Единственной на проект она не является: у моделей и справочника
    GeoNames свои короткие копии для локальных файлов, а скрипты загрузки в
    `scripts/` держат свою намеренно — они запускаются до установки пакета.
    """
    digest = hashlib.sha256()
    size = 0
    with open(paths.extended(path), "rb") as handle:
        while True:
            block = handle.read(READ_CHUNK)
            if not block:
                break
            size += len(block)
            digest.update(block)
    return digest.hexdigest(), size


def same_volume(left: str | os.PathLike[str], right: str | os.PathLike[str]) -> bool:
    """Один ли том у двух путей: корень шары и серийный номер обязаны совпасть.

    Неизвестный серийный номер не считается совпадением. Разрешать по незнанию
    значило бы узнать о копировании во время удаления, а не до него.
    """
    first = paths.volume_id(left)
    second = paths.volume_id(right)
    if first["serial"] is None or second["serial"] is None:
        return False
    return (str(first["root"]).lower() == str(second["root"]).lower()
            and first["serial"] == second["serial"])


def rename_noreplace(source, target) -> None:
    """Условие отсутствия приёмника проверяется самим переименованием."""
    source_path = paths.extended(source)
    target_path = paths.extended(target)
    if os.name == "nt":
        os.rename(source_path, target_path)
        return
    if sys.platform == "linux":
        renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
        if renameat2 is not None:
            renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                                  ctypes.c_char_p, ctypes.c_uint]
            renameat2.restype = ctypes.c_int
            at_fdcwd, rename_noreplace = -100, 1
            if renameat2(at_fdcwd, os.fsencode(source_path), at_fdcwd,
                         os.fsencode(target_path), rename_noreplace) == 0:
                return
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), target_path)
    raise OSError(errno.ENOTSUP, "Переименование без замены недоступно", target_path)


def move(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
    """Атомарно переносит файл без замены на Windows и Linux с `renameat2`."""
    source_path = paths.extended(source)
    target_path = paths.extended(target)
    if os.path.exists(target_path):
        raise FileOpError(f"Приёмник уже существует: {target}")
    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    try:
        rename_noreplace(source_path, target_path)
    except OSError as exc:
        # winerror 17 — «система не может переместить файл на другой диск».
        # Именно этот отказ проверка тома и обязана была предотвратить.
        raise FileOpError(f"{source} → {target}: {exc}") from exc


def remove_empty_parents(path: str | os.PathLike[str], stop: str | os.PathLike[str]) -> int:
    """Убирает опустевшие каталоги вверх до `stop`, сам `stop` не трогая.

    Удаление последнего файла папки-события оставляет пустой каталог внутри
    синхронизируемого архива, и он разъезжается по репликам как новый объект.
    Каталог с чем угодно внутри остаётся на месте: `os.rmdir` на непустом
    каталоге отказывает, и это здесь ожидаемый исход, а не ошибка.
    """
    removed = 0
    boundary = paths.path_key(stop)
    current = os.path.dirname(paths.normalize(path))
    while paths.path_key(current) != boundary and paths.is_within(current, stop):
        try:
            os.rmdir(paths.extended(current))
        except OSError:
            break
        removed += 1
        current = os.path.dirname(current)
    return removed
