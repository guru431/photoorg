"""Единственный писатель в БД (раздел 6.1 плана).

Право записи принадлежит процессу, удерживающему `catalog.lock`. Блокировка
берётся средствами ОС — на Windows `msvcrt.locking` на байт вне области данных,
на POSIX `fcntl.flock` на файл целиком. В обоих случаях при падении процесса
ядро снимает блокировку само, и зависший lock-файл не превращается в вечную
преграду. Содержимое файла — JSON с PID, хостом и временем захвата — служит
диагностикой, а не механизмом.

Почему на POSIX именно `flock`, а не `fcntl.lockf`: блокировки записей
снимаются при закрытии **любого** дескриптора этого файла в процессе, а
`is_locked` открывает файл повторно, чтобы попробовать захват. На `lockf`
закрытие пробного дескриптора сняло бы настоящую блокировку держателя, и
следующий писатель получил бы базу, которую уже пишут. `flock` привязан к
описанию открытого файла: повторный `open` даёт независимое описание, захват из
того же процесса честно отказывает — ровно как `msvcrt.locking` на Windows.

`flock` блокирует файл целиком, а не один байт, и смещение `LOCK_OFFSET` там не
используется. Читателю это не мешает: `flock` рекомендательная, и `read_owner`
видит владельца в любом случае.
"""

from __future__ import annotations

import json
import os
import socket
from datetime import datetime, timezone
from pathlib import Path
from types import TracebackType

# Байт, на котором берётся блокировка: вне области, куда пишется JSON, чтобы
# читатель мог посмотреть владельца, не упираясь в блокировку.
LOCK_OFFSET = 1 << 20

if os.name == "nt":
    import msvcrt

    def _take(handle) -> None:
        handle.seek(LOCK_OFFSET)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _drop(handle) -> None:
        handle.seek(LOCK_OFFSET)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _take(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _drop(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class LockBusy(Exception):
    """Записывающий процесс уже работает."""

    def __init__(self, owner: dict | None, path: Path) -> None:
        self.owner = owner
        self.path = path
        if owner:
            super().__init__(
                f"База уже используется процессом PID {owner.get('pid')} "
                f"на {owner.get('host')} с {owner.get('acquired_at')}"
            )
        else:
            super().__init__(f"База уже используется другим процессом ({path})")


class WriterLock:
    def __init__(self, path: str | os.PathLike[str], *, purpose: str = "") -> None:
        self.path = Path(path)
        self.purpose = purpose
        self._handle = None

    def acquire(self, *, record_owner: bool = True) -> "WriterLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            _take(handle)
        except OSError as exc:
            handle.close()
            raise LockBusy(read_owner(self.path), self.path) from exc

        # Проба проверяет только замок ОС: диагностика последнего писателя
        # нужна после аварии и не должна превращаться в запись о самой пробе.
        if not record_owner:
            self._handle = handle
            return self

        payload = json.dumps({
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "purpose": self.purpose,
            "acquired_at": datetime.now(tz=timezone.utc).isoformat(timespec="seconds"),
        }, ensure_ascii=False)
        # Отказ записи (нет места, отвалившаяся шара) после успешного захвата
        # оставлял замок за процессом: `self._handle` не присвоен, `release`
        # ничего не закрывает, и блокировка держится до сборки мусора — а
        # файл остаётся с обрезанным содержимым, по которому не прочитать
        # владельца (FINDINGS, 2026-09-20).
        try:
            handle.seek(0)
            handle.truncate(0)
            handle.write(payload.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        except OSError:
            try:
                _drop(handle)
            except OSError:
                pass
            handle.close()
            raise
        self._handle = handle
        return self

    def release(self) -> None:
        if self._handle is None:
            return
        handle, self._handle = self._handle, None
        try:
            _drop(handle)
        except OSError:
            pass
        finally:
            handle.close()

    def __enter__(self) -> "WriterLock":
        return self.acquire()

    def __exit__(self, exc_type: type[BaseException] | None,
                 exc: BaseException | None, tb: TracebackType | None) -> None:
        self.release()


def read_owner(path: str | os.PathLike[str]) -> dict | None:
    """Кто удерживает lock-файл, по его содержимому. None — файла нет или он пуст."""
    path = Path(path)
    if not path.is_file():
        return None
    try:
        with open(path, "rb") as handle:
            raw = handle.read(4096).split(b"\x00")[0].strip()
        return json.loads(raw.decode("utf-8")) if raw else None
    except (OSError, ValueError):
        return None


def is_locked(path: str | os.PathLike[str]) -> bool:
    """Пробуем замок ОС без изменения диагностики и сразу отпускаем."""
    probe = WriterLock(path, purpose="probe")
    try:
        probe.acquire(record_owner=False)
    except LockBusy:
        return True
    probe.release()
    return False
