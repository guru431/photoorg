"""Дешёвый ключ содержимого, идентичность файла и определение формата.

Дешёвый ключ (размер + хеш первых и последних 64 КБ) считается на
metadata-скане; полная контрольная сумма — только внутри групп с совпавшим
ключом либо попутно с первым полным чтением пикселей (раздел 9.2).

После чтения выполняется повторный `stat`: архив синхронизируется в фоне, и
файл мог измениться прямо во время чтения. Расхождение — это
`changed-during-read` и повтор, а не `corrupt`.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass

EDGE_BYTES = 64 * 1024
QUICK_KEY_ALGO = "sha256-edges-64k"
FULL_HASH_ALGO = "sha256"

# Предел на чтение файла в память целиком. Самый крупный файл архива — 7.9 МБ,
# но при восьми воркерах даже одна панорама в сотни мегабайт заметна, поэтому
# предел общий для всех, кто пользуется `read_all`.
MAX_IN_MEMORY_BYTES = 64 * 1024 * 1024

# Допуск сравнения mtime: гранулярность времени на сетевой файловой системе
# отличается от локальной, и без допуска архив перечитывается целиком.
MTIME_TOLERANCE_NS = 2_000_000_000

SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", "JPEG"),
    (b"\x89PNG\r\n\x1a\n", "PNG"),
    (b"GIF87a", "GIF"),
    (b"GIF89a", "GIF"),
    (b"BM", "BMP"),
    (b"II*\x00", "TIFF"),
    (b"MM\x00*", "TIFF"),
)


class ChangedDuringRead(Exception):
    """Файл изменился между началом и концом чтения."""


@dataclass(frozen=True)
class Probe:
    quick_key: str
    size: int
    mtime_ns: int
    signature: str | None
    identity: str | None


def detect_format(head: bytes) -> str | None:
    for signature, name in SIGNATURES:
        if head.startswith(signature):
            return name
    if head[4:8] == b"ftyp":
        return "ISO-BMFF"
    return None


def identity_of(st: os.stat_result) -> str | None:
    """Идентичность файла — «том:индекс» в hex.

    Жёсткие ссылки на один файл дают одинаковое значение и никогда не
    предлагаются как дубликаты к удалению. Строка, а не пара чисел: индекс файла
    на SMB — 128-битный, в 64-битный INTEGER SQLite он не помещается.
    """
    serial = getattr(st, "st_dev", None) or 0
    index = getattr(st, "st_ino", None) or 0
    if not serial and not index:
        return None
    return f"{serial:x}:{index:x}"


def quick_key_bytes(head: bytes, tail: bytes, size: int) -> str:
    digest = hashlib.sha256()
    digest.update(str(size).encode("ascii"))
    digest.update(b"\x00")
    digest.update(head)
    digest.update(tail)
    return digest.hexdigest()


def indexed_digest(data: bytes, *, sha256: str | None, quick_key: str | None) -> str:
    """Сверяет уже прочитанные байты с известной сигнатурой каталога."""
    digest = hashlib.sha256(data).hexdigest()
    if sha256:
        matches = digest == sha256
    elif quick_key:
        size = len(data)
        head = data[:EDGE_BYTES]
        tail = data[max(size - EDGE_BYTES, EDGE_BYTES):] if size > EDGE_BYTES else b""
        matches = quick_key_bytes(head, tail, size) == quick_key
    else:
        raise ChangedDuringRead("сигнатуры оригинала нет; сначала выполните scan")
    if not matches:
        raise ChangedDuringRead("оригинал изменился относительно индекса; сначала выполните scan")
    return digest


def _read_exactly(handle, count: int) -> bytes:
    """Ровно `count` байт или всё до конца файла.

    Файл открыт без буферизации, и один `read(n)` на таком дескрипторе вправе
    вернуть меньше запрошенного — на сетевой файловой системе, ради которой
    написан весь модуль, это обычное дело. Короткое чтение края меняло бы
    дешёвый ключ одного и того же файла от запуска к запуску: группы копий
    перестают собираться, а кэш по ключу — попадать (FINDINGS, 2026-09-20).
    """
    parts: list[bytes] = []
    left = count
    while left > 0:
        chunk = handle.read(left)
        if not chunk:
            break
        parts.append(chunk)
        left -= len(chunk)
    return b"".join(parts)


def probe(path: str) -> Probe:
    """Читает края файла и возвращает дешёвый ключ, сигнатуру и идентичность.

    `path` должен быть в префиксной форме: файл открывается напрямую.
    """
    with open(path, "rb", buffering=0) as handle:
        st_before = os.stat(handle.fileno())
        size = st_before.st_size
        head = _read_exactly(handle, min(EDGE_BYTES, size))
        if size > EDGE_BYTES:
            handle.seek(max(size - EDGE_BYTES, EDGE_BYTES))
            tail = _read_exactly(handle, EDGE_BYTES)
        else:
            tail = b""
        st_after = os.stat(handle.fileno())

    if st_after.st_size != st_before.st_size or st_after.st_mtime_ns != st_before.st_mtime_ns:
        raise ChangedDuringRead(
            f"размер {st_before.st_size}→{st_after.st_size}, "
            f"mtime {st_before.st_mtime_ns}→{st_after.st_mtime_ns}"
        )

    return Probe(
        quick_key=quick_key_bytes(head, tail, size),
        size=size,
        mtime_ns=st_after.st_mtime_ns,
        signature=detect_format(head),
        identity=identity_of(st_after),
    )


def read_all(path: str) -> bytes:
    """Содержимое файла целиком с той же проверкой неизменности.

    Один буфер обслуживает всех потребителей одного прохода: контрольную сумму,
    перцептивный хеш и декодирование (раздел 13 плана, «байты читаются один раз»).

    Предел `MAX_IN_MEMORY_BYTES` проверяется здесь, по размеру открытого файла.
    Проверки у вызывающих сверяют размер из индекса, и пять из семи пропускали
    файл с неизвестным размером (`size and size > …`), самопроверка лиц не
    сверяла вовсе, а файл, выросший после скана, проходил у всех (FINDINGS,
    2026-09-26). Исключение то же, что у них, — `decode.MemoryBudgetExceeded`:
    общая таблица категорий уже относит его к `decode-memory`.
    """
    with open(path, "rb") as handle:
        st_before = os.stat(handle.fileno())
        if st_before.st_size > MAX_IN_MEMORY_BYTES:
            # Импорт по месту: пакет `media` при загрузке тянет этот модуль.
            from ..media.decode import MemoryBudgetExceeded  # noqa: PLC0415

            raise MemoryBudgetExceeded(
                f"файл {st_before.st_size / 1024 / 1024:.0f} МБ при пределе на "
                f"чтение в память {MAX_IN_MEMORY_BYTES / 1024 / 1024:.0f} МБ")
        # Один лишний байт обнаруживает рост, не позволяя файлу занять
        # больше памяти, пока между двумя stat меняется его размер.
        data = handle.read(st_before.st_size + 1)
        st_after = os.stat(handle.fileno())

    if (len(data) != st_before.st_size or st_after.st_size != st_before.st_size
            or st_after.st_mtime_ns != st_before.st_mtime_ns):
        raise ChangedDuringRead("файл изменился во время чтения содержимого")
    return data


def full_hash(path: str) -> tuple[str, int, int]:
    """Полная контрольная сумма с повторной проверкой неизменности файла."""
    digest = hashlib.sha256()
    with open(path, "rb", buffering=0) as handle:
        st_before = os.stat(handle.fileno())
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
        st_after = os.stat(handle.fileno())

    if st_after.st_size != st_before.st_size or st_after.st_mtime_ns != st_before.st_mtime_ns:
        raise ChangedDuringRead("файл изменился во время полного чтения")
    return digest.hexdigest(), st_after.st_size, st_after.st_mtime_ns


def unchanged(size: int, mtime_ns: int, known_size: int | None,
              known_mtime_ns: int | None) -> bool:
    """Быстрый признак состояния: совпадение — основание пропустить файл, но не
    доказательство идентичности содержимого (для этого есть `scan --rehash`)."""
    if known_size is None or known_mtime_ns is None:
        return False
    if size != known_size:
        return False
    return abs(mtime_ns - known_mtime_ns) <= MTIME_TOLERANCE_NS
