r"""Производный кэш в контейнерах вместо десятков тысяч мелких файлов.

Замер на реальной шаре (`scripts/bench_cache_pack.py`) показал то, ради чего это
и делалось: создание одного объекта пофайлово стоит десятки миллисекунд, в
контейнере — единицы; случайное чтение сотни объектов и очистка отличаются на
порядок и больше. На 160 тысячах объектов кэша разница перестаёт быть
академической: перенос, резервирование и очистка считаются часами.

Устройство ровно то, что описано в правилах работы с этой шарой:

* **контейнеры на сервере** — `<cache>/packs/<вид>-NNNN.pack`, дописываются
  последовательно и режутся по `PACK_MAX_BYTES`;
* **индекс на локальном диске** — SQLite `(вид, ключ) → пакет, смещение,
  длина`. На CIFS SQLite теряет блокировки и повреждается, поэтому индекс живёт
  рядом с базой каталога, в единственном месте, про которое `doctor` уже
  проверил, что оно локальное.

Три решения, каждое против очевидной альтернативы.

**Запись новых производных остаётся пофайловой.** Соблазн — писать сразу в
контейнер; тогда конвейер миниатюр должен держать монопольный доступ к концу
файла, а параллельность этапа падает до одного потока. Вместо этого этап пишет
как писал, а упаковка — отдельная команда, которая забирает накопленное. Кэш
восстановим целиком, и такой порядок ничем не рискует.

**Удаление не переписывает контейнер.** Оно убирает строку индекса, и объект
становится недостижим; место возвращает компактирование, переписывающее живое в
новый пакет. Иначе одна удалённая миниатюра стоила бы перезаписи гигабайта.

Отсюда же и то, что запрет `read_only` относится к **контейнерам, а не к
индексу**. Дописывать пакеты и компактировать имеет право один процесс — тот,
что держит `catalog.lock`. А удаление строки индекса — короткая транзакция в
локальном SQLite, и её обязан уметь веб: подтверждение лица убирает вырезку, это
обещание раздела о приватности, и выполнить его больше некому. Пока `drop`
отказывал всем, кто открыл хранилище на чтение, подтверждение лица в интерфейсе
завершалось пятисоткой каждый раз, когда вырезка успела попасть в контейнер
(обнаружено 2026-08-09 на рабочем сервере).

**Чтение сперва смотрит в локальный индекс контейнеров.** Упаковка — состояние, в которое
архив переходит постепенно, и промежуточное состояние «часть объектов ещё
россыпью» обязано работать: при промахе индекса чтение ищет файл на шаре.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from .. import db, paths

#: Потолок одного контейнера. Полтора гигабайта — компромисс: меньше даёт много
#: файлов обратно, больше делает компактирование одного пакета долгим.
PACK_MAX_BYTES = 1536 * 1024 * 1024
FACE_PACK_MAX_BYTES = 32 * 1024 * 1024
MAX_OBJECT_BYTES = 16 * 1024 * 1024
HANDLE_CAPACITY = 16
HANDLE_TTL = 15.0

#: Ниже какой доли живого объёма пакет имеет смысл переписывать. Половина: при
#: 0.9 компактирование не окупает чтения и записи гигабайта.
COMPACT_BELOW = 0.5

KIND_THUMBNAILS = "thumbnails"
KIND_PREVIEWS = "previews"
KIND_FACE_CROPS = "face-crops"

SCHEMA = """
CREATE TABLE IF NOT EXISTS pack_objects (
    kind   TEXT    NOT NULL,
    key    TEXT    NOT NULL,
    pack   INTEGER NOT NULL,
    offset INTEGER NOT NULL,
    length INTEGER NOT NULL,
    PRIMARY KEY (kind, key)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS pack_files (
    kind    TEXT    NOT NULL,
    number  INTEGER NOT NULL,
    bytes   INTEGER NOT NULL DEFAULT 0,
    live    INTEGER NOT NULL DEFAULT 0,
    objects INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, number)
);
CREATE INDEX IF NOT EXISTS idx_pack_objects_pack ON pack_objects(kind, pack);
"""

#: Монотонный счётчик номеров контейнеров. Номер брался как `MAX(number)+1` по
#: живым строкам `pack_files`, и когда компактирование удаляло последние пакеты
#: вида, нумерация начиналась заново с единицы: новый файл получал имя старого.
#: Веб при этом держит дескриптор прежнего файла (на CIFS это unlinked inode) и
#: продолжает читать по нему чужие смещения — при несовпадении длины отдаёт
#: `None`, при совпадении чужие байты под правильным ключом, включая вырезки лиц
#: (FINDINGS, 2026-08-30). Несуществующий номер после этого даёт честный отказ
#: открытия, а не тихую подмену содержимого.
#: Одним выражением, а не скриптом: `executescript` в обычном режиме сперва
#: коммитит открытую транзакцию, а счётчик выдавался в том числе изнутри
#: `add_many`, посреди её транзакции (до 2026-10-12; теперь строку нового
#: контейнера сразу фиксирует `_start_pack`).
SEQUENCE = (
    "CREATE TABLE IF NOT EXISTS pack_sequence ("
    " kind TEXT NOT NULL, last INTEGER NOT NULL, PRIMARY KEY (kind)"
    ") WITHOUT ROWID"
)

#: Надгробия удалённых объектов. Заводится и в режиме чтения: `drop` разрешён
#: тому, кто открыл хранилище на чтение (см. шапку модуля), а без надгробия его
#: удаление не переживает гонку с упаковкой.
#:
#: Причина в порядке шагов `pack_loose`: он проверяет отсутствие ключа, читает
#: файл россыпью и уже потом безусловно пишет строку индекса. Подтверждение
#: лица, попавшее в это окно, не находит строки (её ещё нет), удаляет только
#: россыпь — и упаковщик публикует в контейнере вырезку, которую человек велел
#: стереть (FINDINGS, 2026-08-12). Защита `moving_from` закрывала то же самое для
#: компактирования, но не для первой упаковки.
#:
#: Надгробие снимает гонку в обе стороны: удаление, успевшее раньше, запрещает
#: индексацию; успевшее позже — находит строку и убирает её обычным путём.
#:
#: Живут надгробия до публикации того же ключа и по времени не истекают. Срок
#: жизни здесь был бы предположением о том, как долго идёт упаковка, а она идёт
#: часами; цена вечного хранения известна и мала — строка около сотни байт в
#: локальном SQLite, то есть единицы мегабайт даже после очистки всего кэша.
TOMBSTONES = """
CREATE TABLE IF NOT EXISTS pack_tombstones (
    kind       TEXT NOT NULL,
    key        TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (kind, key)
) WITHOUT ROWID;
"""


class PackError(Exception):
    """Контейнер или индекс непригодны. Кэш восстановим, но молчать нельзя."""


def index_path(config) -> Path:
    """Индекс контейнеров — рядом с базой каталога, то есть на локальном диске.

    Не рядом с контейнерами: те лежат на сетевой шаре, а SQLite на CIFS теряет
    блокировки и повреждается. Каталог базы — единственное место, про которое
    `doctor` уже проверил, что оно локальное.
    """
    return config.storage.database.with_name("cache-index.sqlite3")


def _pack_limit(kind: str) -> int:
    return FACE_PACK_MAX_BYTES if kind == KIND_FACE_CROPS else PACK_MAX_BYTES


def _by_pack_size(rows: list[dict], maximum: int) -> list[list[dict]]:
    """Режет перенос на порции по `PACK_MAX_BYTES` — по одной на контейнер.

    Считается по длинам из индекса, то есть по верхней оценке: часть объектов до
    записи успеет уйти (удаление во время переноса), и порция окажется меньше
    потолка, но никогда больше. Объект крупнее потолка уезжает один в свой
    контейнер — резать его пополам нельзя, а отказ переносить сделал бы
    компактирование невозможным навсегда.
    """
    groups: list[list[dict]] = []
    current: list[dict] = []
    size = 0
    for row in rows:
        length = int(row["length"])
        if current and size + length > maximum:
            groups.append(current)
            current, size = [], 0
        current.append(row)
        size += length
    if current:
        groups.append(current)
    return groups


def packs_root(cache_root) -> Path:
    """Каталог контейнеров. Функция, а не только метод хранилища: карту мест
    хранения (`privacy.py`) строит тот, у кого открытого `PackStore` нет и быть
    не должно — он перечисляет пути, а не читает их."""
    return Path(cache_root) / "packs"


def attach(config, *, writable: bool = False) -> "PackStore | None":
    """Подключает контейнеры к процессу, если они заведены.

    Отсутствие индекса — не ошибка, а обычное состояние: контейнеров нет, кэш
    лежит россыпью, всё работает как раньше. Индекс появляется только явной
    командой `photoorg cache pack build`.
    """
    from . import cache  # noqa: PLC0415 — обратная сторона той же пары

    path = index_path(config)
    if not writable and not path.is_file():
        return None
    store = PackStore(config.storage.cache, path, read_only=not writable)
    cache.set_store(store)
    return store


@dataclass(frozen=True)
class Stats:
    kind: str
    packs: int
    objects: int
    bytes: int
    live: int

    @property
    def waste(self) -> int:
        return max(0, self.bytes - self.live)


def ranged_object(offset, length, maximum: int) -> bool:
    return (isinstance(offset, int) and offset >= 0 and isinstance(length, int)
            and 0 < length <= maximum)


if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _create_file = _kernel.CreateFileW
    _create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _create_file.restype = wintypes.HANDLE
    _close_handle = _kernel.CloseHandle
    _close_handle.argtypes = [wintypes.HANDLE]
    _close_handle.restype = wintypes.BOOL

    def _open_reader(path: str) -> int:
        # GENERIC_READ, FILE_SHARE_READ | WRITE | DELETE, OPEN_EXISTING.
        handle = _create_file(path, 0x80000000, 0x7, None, 3, 0, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _close_handle(handle)
            raise
else:
    def _open_reader(path: str) -> int:
        return os.open(path, os.O_RDONLY)


@dataclass
class _Reader:
    descriptor: int
    position_lock: threading.Lock
    last_use: float


class PackStore:
    """Контейнеры кэша и индекс к ним. Один экземпляр на процесс.

    Обычные контейнеры читаются через небольшой пул. У вырезок лиц отдельное
    чтение без долгоживущего дескриптора, чтобы переупаковка освобождала место.
    SQLite-чтение идёт отдельным соединением и видит завершённые записи.

    Замков два, и путать их нельзя. `_lock` защищает словарь дескрипторов;
    `_writes` — транзакции индекса. Соединение с индексом одно на процесс и
    общее для всех нитей веба, а `sqlite3` в обычном режиме открывает неявную
    транзакцию на первом же изменении: без второго замка `commit` одной нити
    фиксировал полтранзакции другой, а `BEGIN IMMEDIATE` падал с «cannot start a
    transaction within a transaction» (FINDINGS, 2026-08-30). Замок
    реентрантный: `compact` вызывает `add_many`, который берёт его сам.
    """

    def __init__(self, cache_root: Path, index_path: Path, *,
                 read_only: bool = False) -> None:
        self.cache_root = Path(cache_root)
        self.index_path = Path(index_path)
        self.read_only = read_only
        self._lock = threading.Lock()
        self._writes = threading.RLock()
        self._handles: OrderedDict[tuple[str, int], _Reader] = OrderedDict()
        self._handle_timer: threading.Timer | None = None
        self._read_lock = threading.Lock()

        # Индекс открывается на запись в обоих режимах: `read_only` запрещает
        # трогать контейнеры, а не строку индекса (см. шапку модуля). Схема и
        # WAL создаются только владельцем контейнеров — процессу, который лишь
        # читает, несуществующий индекс означает «контейнеров нет».
        if read_only and not self.index_path.is_file():
            raise PackError(f"индекса кэша нет: {self.index_path}")
        if not read_only:
            self.index_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.index_path, check_same_thread=False)
        if not read_only:
            # WAL — не украшение: упаковка идёт десятками минут, и всё это время
            # веб читает тот же индекс. В журнале по умолчанию его SELECT падал
            # бы `database is locked` на каждом commit писателя, то есть
            # пятисоткой на месте миниатюры.
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            self._conn.commit()
        # Тот же тайм-аут, что у баз каталога (`db.connect`). Пять секунд здесь
        # были втрое короче любого разумного ожидания: упаковщик держит длинные
        # транзакции, а веб пишет в тот же индекс короткие `drop`/`untomb`, и
        # `OperationalError` прилетал в свод очереди удалений (FINDINGS,
        # 2026-08-30).
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.row_factory = sqlite3.Row
        # Надгробия — единственное, что читающий обязан уметь создать: без них
        # его `drop` проигрывает гонку упаковщику. Индекс, созданный прежней
        # версией, этой таблицы не имеет, поэтому её наличие проверяется при
        # каждом открытии. Проверка — чтением `sqlite_master`, а не безусловным
        # `CREATE TABLE IF NOT EXISTS`: упаковка держит замок записи десятками
        # минут, и DDL на каждом открытии сделал бы старание веба ждать её.
        if self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'pack_tombstones'").fetchone() is None:
            self._conn.executescript(TOMBSTONES)
            self._conn.commit()
        self._read_conn = sqlite3.connect(db.file_uri(self.index_path, "mode=ro"), uri=True,
                                          check_same_thread=False, timeout=30)
        self._read_conn.row_factory = sqlite3.Row

    # --- пути ---------------------------------------------------------------

    def packs_root(self) -> Path:
        return packs_root(self.cache_root)

    def pack_path(self, kind: str, number: int) -> Path:
        return self.packs_root() / f"{kind}-{number:04d}.pack"

    # --- чтение -------------------------------------------------------------

    def _query(self, query: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._read_lock:
            return self._read_conn.execute(query, params).fetchall()

    def locate(self, kind: str, key: str) -> tuple[int, int, int] | None:
        rows = self._query(
            "SELECT o.pack, o.offset, o.length FROM pack_objects o "
            "JOIN pack_files p ON p.kind = o.kind AND p.number = o.pack "
            "WHERE o.kind = ? AND o.key = ? AND o.offset + o.length <= p.bytes",
            (kind, key))
        if not rows:
            return None
        number, offset, length = rows[0]
        if not ranged_object(offset, length, MAX_OBJECT_BYTES):
            return None
        return number, offset, length

    def has(self, kind: str, key: str) -> bool:
        return self.locate(kind, key) is not None

    def read(self, kind: str, key: str) -> bytes | None:
        entry = self.locate(kind, key)
        if entry is None:
            return None
        number, offset, length = entry
        pack = (kind, number)
        target = paths.extended(str(self.pack_path(*pack)))
        for _ in range(2):
            reader = None
            try:
                descriptor, reader = self._borrow(pack, target)
                try:
                    if hasattr(os, "pread"):
                        data = os.pread(descriptor, length, offset)
                    else:
                        with reader.position_lock:
                            os.lseek(descriptor, offset, os.SEEK_SET)
                            data = os.read(descriptor, length)
                finally:
                    os.close(descriptor)
                if len(data) != length:
                    return None
                if kind == KIND_FACE_CROPS and self.locate(kind, key) != entry:
                    return None
                return data
            except OSError:
                self._forget_handle(pack, reader)
        return None

    def _borrow(self, pack: tuple[str, int], target: str) -> tuple[int, _Reader]:
        if pack[0] == KIND_FACE_CROPS:
            reader = _Reader(_open_reader(target), threading.Lock(), time.monotonic())
            return reader.descriptor, reader
        with self._lock:
            reader = self._handles.get(pack)
            if reader is not None:
                reader.last_use = time.monotonic()
                self._handles.move_to_end(pack)
                return os.dup(reader.descriptor), reader
        opened = _open_reader(target)
        with self._lock:
            reader = self._handles.get(pack)
            if reader is None:
                reader = _Reader(opened, threading.Lock(), time.monotonic())
                self._handles[pack] = reader
                if len(self._handles) > HANDLE_CAPACITY:
                    _, oldest = self._handles.popitem(last=False)
                    os.close(oldest.descriptor)
                if self._handle_timer is None:
                    self._schedule_expiry(HANDLE_TTL)
            else:
                os.close(opened)
                reader.last_use = time.monotonic()
                self._handles.move_to_end(pack)
            return os.dup(reader.descriptor), reader

    def _schedule_expiry(self, delay: float) -> None:
        timer = threading.Timer(delay, self._expire_handles)
        timer.daemon = True
        self._handle_timer = timer
        timer.start()

    def _expire_handles(self) -> None:
        with self._lock:
            now = time.monotonic()
            self._handle_timer = None
            while self._handles:
                key, reader = next(iter(self._handles.items()))
                remaining = reader.last_use + HANDLE_TTL - now
                if remaining > 0:
                    self._schedule_expiry(remaining)
                    break
                self._handles.pop(key)
                os.close(reader.descriptor)

    def _forget_handle(self, pack: tuple[str, int], reader: _Reader | None = None) -> None:
        with self._lock:
            current = self._handles.get(pack)
            if current is not None and (reader is None or reader is current):
                self._handles.pop(pack)
                os.close(current.descriptor)

    # --- запись -------------------------------------------------------------

    def _next_number(self, kind: str) -> int:
        """Номер, который у этого вида ещё не встречался. Счётчик не убывает.

        Максимум берётся и по счётчику, и по живым строкам: индекс, созданный
        прежней версией, счётчика не имеет вовсе, и начать с единицы значило бы
        выдать номер существующего контейнера. Таблица досоздаётся здесь, а не
        при каждом открытии: новый контейнер заводится раз на полтора гигабайта,
        а открытие индекса делает и веб — DDL там ждал бы упаковку.
        """
        self._conn.execute(SEQUENCE)
        row = self._conn.execute(
            "SELECT last FROM pack_sequence WHERE kind = ?", (kind,)).fetchone()
        peak = int(self._conn.execute(
            "SELECT COALESCE(MAX(number), 0) AS n FROM pack_files WHERE kind = ?",
            (kind,)).fetchone()["n"])
        number = max(int(row["last"]) if row else 0, peak) + 1
        self._conn.execute(
            "INSERT INTO pack_sequence (kind, last) VALUES (?,?) "
            "ON CONFLICT(kind) DO UPDATE SET last = excluded.last", (kind, number))
        return number

    def _start_pack(self, kind: str) -> int:
        """Заводит строку нового, ещё пустого контейнера и фиксирует её.

        Отказ посреди — откат, а не открытая транзакция: счётчик к этому
        моменту уже записан, и без отката соединение оставалось в его
        транзакции, а следующий `drop` падал на `BEGIN IMMEDIATE` внутри неё
        (воспроизведение 2026-10-12 подменой, отказывающей на строке
        контейнера). Откат здесь ничего не теряет: файла на шаре ещё нет.

        А если файл с этим именем уже лежит — он не наш, и строка под него не
        заводится. Свежий индекс рядом с контейнерами другого индекса выдаёт
        номер 1, и строка `bytes=0` превратила бы чужой контейнер в «свой с
        хвостом»: `compact --diverged` удалил бы его целиком, а отказ переноса
        убирал такой файл и без флага — как «пустой контейнер неудавшейся
        попытки» (оба воспроизведены 2026-10-12). Проверка стоит одного `stat`
        на полтора гигабайта записи.
        """
        with self._writes:
            try:
                number = self._next_number(kind)
                path = self.pack_path(kind, number)
                if os.path.lexists(paths.extended(str(path))):
                    raise PackError(
                        f"файл {path} уже лежит на шаре, а индекс о нём не "
                        "знает: это контейнер другого индекса или остаток "
                        "сборки, оборванной до записи строки. Новый контейнер "
                        "под этим именем не заводится, и ни одна команда такой "
                        "файл не берёт и не удаляет — photoorg cache pack "
                        f"compact --diverged тоже. Упаковка вида {kind} "
                        "остановлена, пока человек не решит, что с ним делать; "
                        "новые объекты остаются россыпью и читаются оттуда. "
                        "Файлы без строк индекса перечислит photoorg cache "
                        "fsck.")
                self._conn.execute(
                    "INSERT INTO pack_files (kind, number, bytes, live, objects) "
                    "VALUES (?,?,0,0,0)", (kind, number))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return number

    def _open_pack(self, kind: str) -> tuple[int, int]:
        """Номер текущего контейнера и его размер. Полный — начинается новый.

        Строка нового контейнера фиксируется сразу, до первого байта в файле.
        Пока она жила в открытой транзакции до конца дописки, отказ записи
        (обрыв шары, нехватка места, `fsync`) уносил `add_many` мимо и `commit`,
        и `rollback`: соединение оставалось в транзакции, и следующий `drop`
        того же процесса падал на `BEGIN IMMEDIATE` внутри неё (воспроизведение
        2026-10-12). Откат вместо фиксации закрыл бы транзакцию, но обратным
        порядком: файл на шаре к этому моменту уже создан, без строки о нём не
        помнит никто, а счётчик номеров, откатившись вместе с ней, выдаёт имя
        этого файла заново. Заодно индекс не заперт на запись, пока байты
        минутами идут на шару: `drop` веба — другой процесс — такой замок
        ждал бы свои 30 с `busy_timeout` и отказывал.
        """
        row = self._conn.execute(
            "SELECT number, bytes FROM pack_files WHERE kind = ? "
            "ORDER BY number DESC LIMIT 1", (kind,)).fetchone()
        if row is not None and row["bytes"] < _pack_limit(kind):
            return int(row["number"]), int(row["bytes"])
        return self._start_pack(kind), 0

    def add_many(self, kind: str, items, *, progress=None,
                 moving_from: set[int] | None = None) -> int:
        """Дописывает объекты в контейнер. `items` — пары `(ключ, данные)`.

        Индекс обновляется **после** успешной записи в контейнер и одной
        транзакцией: строка индекса, указывающая в ещё не записанный кусок, —
        это чужие байты под правильным ключом.

        `moving_from` — номера контейнеров, из которых объект переносится. Строка
        индекса тогда только **обновляется** и только если всё ещё указывает на
        один из них; отсутствующая строка не создаётся заново. Без этого условия
        компактирование воскрешало объект, который во время переноса удалил веб:
        подтверждение лица убирает вырезку строкой индекса, а UPSERT возвращал её
        обратно — и биометрия, которую человек велел стереть, снова оказывалась
        в кэше (воспроизведение 2026-08-09).
        """
        if self.read_only:
            raise PackError("хранилище открыто только на чтение")
        # Замок транзакций индекса берётся на всю дописку, хотя транзакций в ней
        # две и обе короткие: строка нового контейнера (`_open_pack`) и строки
        # объектов в конце. Между ними байты идут в файл, а смещения считаются
        # от размера, прочитанного в начале: вторая дописка того же процесса
        # увидела бы файл длиннее индекса и отказала бы ложным расхождением.
        with self._writes:
            if kind == KIND_FACE_CROPS and moving_from is None:
                indexed = 0
                batch = []
                _, size = self._open_pack(kind)
                for key, data in items:
                    if size and size + len(data) > _pack_limit(kind):
                        if batch:
                            indexed += self._append(kind, batch, progress=progress,
                                                    moving_from=None)
                            batch = []
                        self._start_pack(kind)
                        size = 0
                    batch.append((key, data))
                    size += len(data)
                if batch:
                    indexed += self._append(kind, batch, progress=progress, moving_from=None)
                return indexed
            return self._append(kind, items, progress=progress,
                                moving_from=moving_from)

    def _append(self, kind: str, items, *, progress,
                moving_from: set[int] | None) -> int:
        """Тело `add_many` под уже взятым замком транзакций индекса."""
        number, size = self._open_pack(kind)
        self.packs_root().mkdir(parents=True, exist_ok=True)
        target = paths.extended(str(self.pack_path(kind, number)))

        added: list[tuple] = []
        written = 0
        with open(target, "ab") as out:
            out.seek(0, os.SEEK_END)
            offset = out.tell()
            if offset != size:
                # Контейнер и индекс разошлись: дописывать в него нельзя, иначе
                # прежние смещения перестанут значить что-либо.
                #
                # Выход называется по `compactable`, а не одной фразой на все
                # случаи. Прежний текст отсылал к `cache pack rebuild`, которой
                # в CLI нет, а `build` упирается в этот же отказ. Разрежённый
                # контейнер берёт обычный `compact`; плотный и только что
                # заведённый с лишним хвостом — только `compact --diverged`
                # (опыт 2026-10-12: без флага их не берёт ничто). Контейнер
                # короче индекса не лечит и флаг, а живой объект за концом
                # файла останавливает и обычный `compact`: прочитать его
                # нечем. Обещать команду, которая ответит «переписано пакетов
                # 0» или откажет сама, хуже, чем честно сказать, что её нет.
                beyond = int(self._conn.execute(
                    "SELECT COUNT(*) AS n FROM pack_objects WHERE kind = ? "
                    "AND pack = ? AND offset + length > ?",
                    (kind, number, offset)).fetchone()["n"])
                if number in self.compactable(kind) and not beyond:
                    way_out = (
                        "Живого в нём меньше половины, поэтому его заменит "
                        "photoorg cache pack compact: живое переедет в новый "
                        "контейнер, и упаковка продолжится.")
                elif offset > size:
                    way_out = (
                        f"Хвост в {offset - size} байт индексу неизвестен — так "
                        "выглядит оборванная запись. Контейнер заменит "
                        "photoorg cache pack compact --diverged: объекты, "
                        "известные индексу, переедут в новый контейнер, "
                        "прежний файл будет удалён вместе с хвостом, и "
                        "упаковка продолжится.")
                else:
                    lost = (f", и {beyond} живых объектов за его концом "
                            "прочитать нечем" if beyond else "")
                    way_out = (
                        "Выхода командой нет: контейнер короче, чем помнит "
                        f"индекс{lost}. photoorg cache pack compact --diverged "
                        "берёт только контейнеры с лишним хвостом, а обычный "
                        "compact — только разрежённые, где читается всё живое.")
                raise PackError(
                    f"контейнер {self.pack_path(kind, number)} длиной {offset} "
                    f"байт, а индекс помнит {size}. Дописывать в него нельзя, "
                    f"поэтому упаковка вида {kind} остановлена; новые объекты "
                    f"остаются россыпью и читаются оттуда. {way_out} Все "
                    "расхождения покажет photoorg cache fsck.")
            for count, (key, data) in enumerate(items, start=1):
                if not 0 < len(data) <= MAX_OBJECT_BYTES:
                    raise PackError(f"Недопустимый размер объекта: {len(data)} байт")
                out.write(data)
                added.append((kind, key, number, offset, len(data)))
                offset += len(data)
                written += len(data)
                if progress and count % 500 == 0:
                    progress(count, 0)
            out.flush()
            os.fsync(out.fileno())

        indexed = 0
        live = 0
        # Проверка надгробия и запись строки — одна транзакция. Разнести их
        # значит вернуть ту же гонку на шаг позже: удаление, случившееся между
        # проверкой и записью, снова осталось бы неисполненным.
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if moving_from is None:
                for _, key, pack, offset, length in added:
                    if self._conn.execute(
                            "SELECT 1 FROM pack_tombstones WHERE kind = ? AND key = ?",
                            (kind, key)).fetchone() is not None:
                        # Ключ удалён человеком, пока байты шли в контейнер.
                        # Строку не создаём: объект остаётся недостижимым, его
                        # байты вернёт компактирование.
                        continue
                    self._conn.execute(
                        "INSERT INTO pack_objects (kind, key, pack, offset, length) "
                        "VALUES (?,?,?,?,?) ON CONFLICT(kind, key) DO UPDATE SET "
                        "pack = excluded.pack, offset = excluded.offset, "
                        "length = excluded.length", (kind, key, pack, offset, length))
                    indexed += 1
                    live += length
            else:
                marks = ",".join("?" * len(moving_from))
                sources = sorted(moving_from)
                for _, key, pack, offset, length in added:
                    # Прежний контейнер отдаёт объект в той же транзакции, что
                    # его принимает новый, и до переноса строки — пока по ней
                    # ещё видно, откуда объект уходит. Счётчики прежних
                    # контейнеров обнулялись разом уже после сверки, и отказ
                    # сверки оставлял их завышенными: объект уже значился в
                    # новом контейнере, прежний всё ещё считал его своим, и
                    # `fsck` находил расхождение, созданное самой командой
                    # (воспроизведение 2026-10-12).
                    self._conn.execute(
                        f"UPDATE pack_files SET live = MAX(0, live - ?), "
                        f"objects = MAX(0, objects - 1) WHERE kind = ? AND "
                        f"number = (SELECT pack FROM pack_objects WHERE kind = ? "
                        f"AND key = ? AND pack IN ({marks}))",
                        (length, kind, kind, key, *sources))
                    changed = self._conn.execute(
                        f"UPDATE pack_objects SET pack = ?, offset = ?, length = ? "
                        f"WHERE kind = ? AND key = ? AND pack IN ({marks})",
                        (pack, offset, length, kind, key, *sources)
                    ).rowcount
                    if changed:
                        indexed += 1
                        live += length
            # `bytes` растёт на всё записанное, `live` — только на
            # проиндексированное: байты объекта, удалённого во время переноса, в
            # контейнере остались, но живыми они не считаются и место вернёт
            # следующее компактирование.
            self._conn.execute(
                "UPDATE pack_files SET bytes = bytes + ?, live = live + ?, "
                "objects = objects + ? WHERE kind = ? AND number = ?",
                (written, live, indexed, kind, number))
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return indexed

    def drop(self, kind: str, key: str, *, tombstone: bool = True) -> bool:
        """Убирает объект из индекса. Место возвращает компактирование.

        Разрешено и тому, кто открыл хранилище на чтение: контейнер при этом не
        трогается вовсе, меняется одна строка локального SQLite. Запрет здесь
        ломал подтверждение лица в интерфейсе — единственное место, где вырезка
        и обязана исчезать.

        Расположение объекта берётся у самого удаления (`RETURNING`), а не
        отдельным `locate` перед ним. Разница не теоретическая: между двумя
        запросами компактирование успевает перенести объект в новый контейнер, и
        уменьшались счётчики **прежнего** пакета — новый оставался с
        недостижимыми байтами и завышенными `live`/`objects`, а fsck этого не
        замечал (воспроизведение 2026-08-09 чередованием locate → compact →
        delete). Обе строки меняются одной транзакцией, поэтому счётчики всегда
        относятся к тому пакету, из которого объект и удалён.

        Надгробие ставится в той же транзакции и **до** проверки того, нашлась
        ли строка: отсутствие строки не означает, что объекта нет, — он может
        именно сейчас читаться упаковщиком с шары. Снимает надгробие публикация
        того же ключа (`untomb`), то есть новая, ещё нужная вырезка.
        """
        with self._writes:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if tombstone:
                    self._conn.execute(
                        "INSERT INTO pack_tombstones (kind, key, created_at) "
                        "VALUES (?,?,datetime('now')) ON CONFLICT(kind, key) DO NOTHING",
                        (kind, key))
                else:
                    self._conn.execute(
                        "DELETE FROM pack_tombstones WHERE kind = ? AND key = ?", (kind, key))
                cursor = self._conn.execute(
                    "DELETE FROM pack_objects WHERE kind = ? AND key = ? "
                    "RETURNING pack, length", (kind, key))
                rows = cursor.fetchall()
                cursor.close()
                for row in rows:
                    self._conn.execute(
                        "UPDATE pack_files SET live = MAX(0, live - ?), "
                        "objects = MAX(0, objects - 1) WHERE kind = ? AND number = ?",
                        (int(row["length"]), kind, int(row["pack"])))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return bool(rows)

    def untomb(self, kind: str, key: str) -> None:
        """Снимает надгробие: по этому ключу опубликован новый объект.

        Коммит безусловный. `DELETE`, не нашедший строки, всё равно открывает
        неявную транзакцию, а надгробия нет в подавляющем большинстве вызовов —
        и соединение оставалось в транзакции навсегда: следующий `drop` или
        `add_many` падал на `BEGIN IMMEDIATE` внутри неё. Детерминированно это
        ловилось на `faces detect` по уже упакованному архиву (FINDINGS,
        2026-08-30).
        """
        with self._writes:
            self._conn.execute(
                "DELETE FROM pack_tombstones WHERE kind = ? AND key = ?",
                (kind, key))
            self._conn.commit()

    def tombstone_at(self, kind: str, key: str) -> str | None:
        """Когда поставлено надгробие ключа, если оно есть (UTC, `datetime('now')`)."""
        rows = self._query(
            "SELECT created_at FROM pack_tombstones WHERE kind = ? AND key = ?",
            (kind, key))
        return str(rows[0]["created_at"]) if rows else None

    def buried(self, kind: str, key: str) -> bool:
        return bool(self._query(
            "SELECT 1 FROM pack_tombstones WHERE kind = ? AND key = ?",
            (kind, key)))

    # --- обслуживание -------------------------------------------------------

    def stats(self, kind: str | None = None) -> list[Stats]:
        query = ("SELECT kind, COUNT(*) AS packs, SUM(objects) AS objects, "
                 "SUM(bytes) AS bytes, SUM(live) AS live FROM pack_files ")
        params: tuple = ()
        if kind:
            query += "WHERE kind = ? "
            params = (kind,)
        query += "GROUP BY kind ORDER BY kind"
        return [Stats(kind=row["kind"], packs=int(row["packs"] or 0),
                      objects=int(row["objects"] or 0),
                      bytes=int(row["bytes"] or 0), live=int(row["live"] or 0))
                for row in self._query(query, params)]

    def compactable(self, kind: str) -> list[int]:
        """Контейнеры, где живого меньше `COMPACT_BELOW` от объёма."""
        return [int(row["number"]) for row in self._query(
            "SELECT number, bytes, live FROM pack_files WHERE kind = ? AND bytes > 0",
            (kind,)) if row["live"] < row["bytes"] * COMPACT_BELOW]

    def has_dead_space(self, kind: str) -> bool:
        return bool(self._query(
            "SELECT 1 FROM pack_files WHERE kind = ? AND bytes > live LIMIT 1", (kind,))
            or self.overlong(kind))

    def overlong(self, kind: str) -> list[int]:
        """Контейнеры, у которых файл длиннее, чем помнит индекс.

        Перебираются строки `pack_files`, а не файлы на шаре, и это существо
        дела, а не способ: файл без строки — чужой контейнер или остаток, о
        котором индекс не знает ничего, и решать за человека, что его можно
        удалить, команда не вправе. Файл короче индекса сюда тоже не входит:
        у него нет лишнего, у него не хватает своего.
        """
        found = []
        for row in self._query(
                "SELECT number, bytes FROM pack_files WHERE kind = ? "
                "ORDER BY number", (kind,)):
            target = paths.extended(str(self.pack_path(kind, int(row["number"]))))
            try:
                size = os.path.getsize(target)
            except OSError:
                continue
            if size > int(row["bytes"]):
                found.append(int(row["number"]))
        return found

    def compact(self, kind: str, *, progress=None, diverged: bool = False,
                all_waste: bool = False) -> dict:
        """Переписывает разрежённые контейнеры в новый и удаляет прежние.

        Порядок: сперва живое переносится и индекс обновляется, и только после
        этого удаляются старые файлы. Обратный порядок при обрыве оставил бы
        индекс, указывающий на удалённые контейнеры, то есть кэш без картинок и
        без признака того, что их нет.

        Обещание это выполняется только вместе со сверкой. Пока непрочитанный
        объект молча пропускался (`continue`), старые контейнеры удалялись без
        проверки перенесённого: команда отчитывалась `moved=0, freed=500`,
        строка объекта продолжала указывать на удалённый пакет, а чтение
        возвращало `None` — ровно то состояние, которого этот docstring обещает
        не создавать (воспроизведение 2026-08-09). Поэтому здесь три условия, и
        каждое обязано выполниться до первого `os.remove`: прочитан каждый живой
        объект, длина нового контейнера совпала с индексом, ни одна строка не
        осталась указывать на переписываемые пакеты.

        Удаление, пришедшее во время переноса, — не отказ, а решение человека, и
        оно сильнее переноса: снимок строк снят заранее, поэтому живость каждого
        ключа перепроверяется дважды — перед чтением и в самой записи индекса
        (`moving_from`). Без этого подтверждение лица в интерфейсе убирало
        вырезку, а компактирование возвращало её и в индекс, и в контейнер.

        `freed` считается по факту удаления: контейнер, который не удалился,
        места не вернул, и записывать его размер в отчёт значит отчитаться о
        работе, которой не было.

        Строка `pack_files` живёт **до** успешного `os.remove`, а не убирается
        всем скопом заранее. Прежний порядок при отказе удаления оставлял файл на
        шаре, о котором в индексе не помнил уже никто: повторный compact его не
        видел, а `fsck` — тем более, если это был последний контейнер своего
        вида. Теперь неудалённый контейнер остаётся строкой с нулём живого: он
        виден, `compactable` вернёт его снова, и следующая попытка доведёт
        удаление до конца.

        `diverged` добавляет к разрежённым контейнеры с хвостом, которого индекс
        не знает (`overlong`), — при любой доле живого. Оборванная запись
        оставляет файл длиннее индекса, дописывать в него нельзя, а плотный или
        только что заведённый контейнер обычный отбор не берёт: упаковка вида
        останавливалась без выхода командой (опыт 2026-10-12). Механизм тот же,
        отдельного пути нет: известное индексу переносится и сверяется, файл
        удаляется, строка — после него. Усечения до длины из индекса нет
        намеренно (решение владельца, 2026-10-12): так прежний контейнер до
        самого удаления остаётся целым, и отказ на любом шаге ничего не портит.

        Это флаг, а не поведение по умолчанию, потому что хвост пропадает
        вместе с файлом, и что в нём было, индекс не знает по определению.
        Поэтому же `diverged` и `tail` в отчёте считаются для любого удалённого
        контейнера, а не только взятого по флагу: человек обязан видеть, что
        именно исчезло.
        """
        if self.read_only:
            raise PackError("хранилище открыто только на чтение")
        numbers = self.compactable(kind)
        # Нулевой контейнер после отказа уборки можно безопасно выбросить.
        # Ненулевой хвост в контейнере с bytes=0 требует разрешения diverged.
        for row in self._query(
                "SELECT number FROM pack_files WHERE kind = ? AND bytes = 0", (kind,)):
            number = row["number"]
            try:
                size = self.pack_path(kind, number).stat().st_size
            except FileNotFoundError:
                size = 0
            except OSError:
                continue
            if size == 0:
                numbers.append(number)
        if all_waste:
            numbers = sorted({*numbers, *(row["number"] for row in self._query(
                "SELECT number FROM pack_files WHERE kind = ? AND bytes > live", (kind,)))})
        if diverged or all_waste:
            numbers = sorted({*numbers, *self.overlong(kind)})
        if not numbers:
            return {"packs": 0, "moved": 0, "freed": 0, "dropped": 0,
                    "diverged": 0, "tail": 0, "failed": []}

        marks = ",".join("?" * len(numbers))
        known = {int(row["number"]): int(row["bytes"]) for row in self._conn.execute(
            f"SELECT number, bytes FROM pack_files WHERE kind = ? "
            f"AND number IN ({marks})", (kind, *numbers))}
        rows = [dict(row) for row in self._conn.execute(
            f"SELECT key, pack, offset, length FROM pack_objects "
            f"WHERE kind = ? AND pack IN ({marks}) ORDER BY pack, offset",
            (kind, *numbers))]

        unreadable: list[str] = []
        dropped: list[str] = []
        # Счёт сквозной по всему переносу, а не по порции: контейнеров теперь
        # несколько, и счётчик, начинающийся заново в каждом, показывал бы
        # человеку прогресс, идущий назад.
        seen = 0

        def payload(subset):
            nonlocal seen
            for row in subset:
                seen += 1
                count = seen
                if self.locate(kind, row["key"]) is None:
                    # Объект удалён после снятия снимка: переносить его — значит
                    # переписать в новый контейнер байты, которые человек велел
                    # стереть. Это не пропуск и не отказ, а выполненное решение.
                    dropped.append(row["key"])
                    continue
                data = self.read(kind, row["key"])
                if data is None:
                    if self.locate(kind, row["key"]) is None and self.buried(kind, row["key"]):
                        dropped.append(row["key"])
                    else:
                        unreadable.append(row["key"])
                    continue
                if progress and count % 500 == 0:
                    progress(count, len(rows))
                yield row["key"], data

        moved = 0
        fresh: list[int] = []
        if rows:
            try:
                # Каждый новый контейнер обязан быть новым: дописывание в один из
                # переписываемых означало бы читать и писать один файл
                # одновременно. И их несколько: пока весь перенос шёл одним
                # `add_many`, живое из N полуторагигабайтных пакетов складывалось
                # в один файл произвольного размера, и `PACK_MAX_BYTES` —
                # обещание шапки модуля — не соблюдался вовсе; следующее
                # компактирование читало и писало весь объём разом (FINDINGS,
                # 2026-08-30).
                for group in _by_pack_size(rows, _pack_limit(kind)):
                    number = self._start_pack(kind)
                    fresh.append(number)
                    placed = self.add_many(kind, payload(group),
                                           moving_from=set(numbers))
                    if not placed:
                        # Вся порция удалена человеком, пока шёл перенос, и в
                        # контейнер не вошло ни одного живого объекта. Пустой
                        # файл со строкой `bytes=0` не берут ни `compactable`, ни
                        # `overlong`, а `fsck` не считает его расхождением: такие
                        # пакеты копились бы на шаре навсегда (ревью 2026-10-25).
                        # Байты без живых объектов следующий compact и сам бы
                        # подобрал, но переписывать их ради этого незачем.
                        self._discard_empty_pack(kind, number)
                        fresh.remove(number)
                    moved += placed
                self._verify_moved(kind, fresh, numbers, unreadable=unreadable)
            except BaseException as exc:
                for number in fresh:
                    try:
                        self._discard_empty_pack(kind, number)
                    except (OSError, sqlite3.Error) as cleanup:
                        exc.add_note(str(cleanup))
                raise
        else:
            # Переносить нечего: либо контейнеры пусты, либо это повторная
            # попытка удалить те, что не удалились в прошлый раз. Пустой пакет
            # ради такого прохода заводить незачем.
            self._verify_moved(kind, [], numbers, unreadable=unreadable)

        # Живого в переписанных контейнерах больше нет — это проверено выше, — и
        # счётчики обязаны это признать до того, как файл будет удалён. Иначе
        # контейнер, который не удалился, остался бы в индексе со старым `live`,
        # то есть врал бы о себе ровно в том состоянии, ради видимости которого
        # строка и сохраняется.
        with self._writes:
            self._conn.execute(
                f"UPDATE pack_files SET live = 0, objects = 0 "
                f"WHERE kind = ? AND number IN ({marks})", (kind, *numbers))
            self._conn.commit()

        for number in numbers:
            self._forget_handle((kind, number))

        freed = 0
        tailed = 0
        tail = 0
        failed: list[str] = []
        removed: list[int] = []
        for number in numbers:
            path = self.pack_path(kind, number)
            target = paths.extended(str(path))
            try:
                size = os.path.getsize(target)
            except OSError:
                size = 0
            try:
                os.remove(target)
            except FileNotFoundError:
                # Файла нет вовсе: удалять нечего, строку убираем — иначе `fsck`
                # вечно жаловался бы на контейнер, которого не существует.
                removed.append(number)
            except OSError as exc:
                failed.append(f"{path}: {exc}")
                continue
            else:
                removed.append(number)
                freed += size
                # Хвост — по факту удаления, как и `freed`: байты контейнера,
                # который не удалился, никуда не исчезли.
                surplus = size - known[number]
                if surplus > 0:
                    tailed += 1
                    tail += surplus
        if removed:
            gone = ",".join("?" * len(removed))
            with self._writes:
                self._conn.execute(
                    f"DELETE FROM pack_files WHERE kind = ? AND number IN ({gone})",
                    (kind, *removed))
                self._conn.commit()
        return {"packs": len(removed), "moved": moved, "freed": freed,
                "dropped": len(dropped), "diverged": tailed, "tail": tail,
                "failed": failed}

    def _discard_empty_pack(self, kind: str, number: int) -> None:
        """Убирает контейнер неудавшейся попытки, если в него ничего не вошло.

        Именно «если ничего»: при частичном переносе строки индекса уже указывают
        в новый пакет, и удалять его — то самое состояние, которого избегает весь
        порядок операций. А вот пустой пакет от каждой отклонённой попытки
        накапливался бы в `pack_files` и на шаре без всякой пользы.
        """
        row = self._conn.execute(
            "SELECT objects FROM pack_files WHERE kind = ? AND number = ?",
            (kind, number)).fetchone()
        if row is None or int(row["objects"]):
            return
        self._forget_handle((kind, number))
        try:
            os.remove(paths.extended(str(self.pack_path(kind, number))))
        except FileNotFoundError:
            pass
        except OSError:
            return
        with self._writes:
            self._conn.execute(
                "DELETE FROM pack_files WHERE kind = ? AND number = ?",
                (kind, number))
            self._conn.commit()

    def _verify_moved(self, kind: str, fresh: list[int], numbers: list[int], *,
                      unreadable: list[str]) -> None:
        """Всё ли живое доехало. Отказ здесь оставляет прежние контейнеры целыми.

        Переписанное уже в индексе и читается из нового пакета, старые файлы ещё
        на месте — состояние избыточное, но целое. Это и есть цена отказа, и она
        несравнима с ценой удалённого контейнера, на который указывает живая
        строка индекса.

        Счёта «перенесено столько же, сколько было живого» здесь нет намеренно:
        параллельное удаление уменьшает число законно, и такой счёт объявлял бы
        выполненное решение человека сбоем. Проверяется то, что сильнее и не
        зависит от одновременности, — ни одна строка индекса не осталась
        указывать на контейнер, который сейчас будет удалён.
        """
        if unreadable:
            raise PackError(
                f"компактирование прервано: {len(unreadable)} объектов вида "
                f"{kind} не удалось прочитать из прежних контейнеров "
                f"(например, {unreadable[0]}). Прежние контейнеры оставлены на "
                "месте. Если чтение сорвалось из-за недоступной шары, "
                "повторите photoorg cache pack compact. Объекты, чей диапазон "
                "вышел за конец контейнера, и пропавшие файлы назовёт "
                "photoorg cache fsck; команды, которая убирает такой объект из "
                "индекса, нет, и пока он значится живым, его контейнер не "
                "компактируется.")

        for number in fresh:
            row = self._conn.execute(
                "SELECT bytes FROM pack_files WHERE kind = ? AND number = ?",
                (kind, number)).fetchone()
            expected = int(row["bytes"]) if row else -1
            try:
                actual = os.path.getsize(
                    paths.extended(str(self.pack_path(kind, number))))
            except OSError:
                actual = -1 if expected else 0
            if actual != expected:
                raise PackError(
                    f"новый контейнер {self.pack_path(kind, number)} длиной "
                    f"{actual} байт, а индекс помнит {expected}. Прежние "
                    "контейнеры оставлены на месте.")

        marks = ",".join("?" * len(numbers))
        left = int(self._conn.execute(
            f"SELECT COUNT(*) AS n FROM pack_objects WHERE kind = ? "
            f"AND pack IN ({marks})", (kind, *numbers)).fetchone()["n"])
        if left:
            raise PackError(
                f"после переноса {left} строк индекса всё ещё указывают на "
                "переписываемые контейнеры. Прежние контейнеры оставлены на "
                "месте.")

    def _kinds_on_disk(self) -> set[str]:
        """Виды, у которых на шаре лежит хотя бы один контейнер.

        Имя устроено как `<вид>-NNNN.pack`, а вид сам содержит дефис
        (`face-crops`), поэтому номер отделяется справа — и только он.
        """
        root = self.packs_root()
        if not root.is_dir():
            return set()
        found = set()
        for path in root.glob("*.pack"):
            name, _, number = path.stem.rpartition("-")
            if name and number.isdigit():
                found.add(name)
        return found

    def fsck(self, kind: str | None = None) -> dict:
        """Проверка индекса и контейнеров. Только чтение, ничего не чинит.

        `cache pack` и `compact` обслуживают контейнеры, но ни одна из команд не
        отвечает на вопрос «а согласован ли кэш сейчас»: обнаруженные гонки и
        частичные отказы видны только следствием — серым прямоугольником на
        месте миниатюры.

        Проверяется шесть вещей, и каждая — свой род расхождения: длина
        контейнера против индекса, выход диапазона за конец файла, наложение
        диапазонов внутри одного пакета, строки без контейнера, файлы без строк
        и счётчики `live`/`objects` против самих строк объектов. Отдельно
        считается место, которое вернуло бы компактирование.

        Список видов берётся **из индекса и с диска сразу**. Пока он строился
        только из базы, единственный физический orphan оставался невидимым: если
        compact не смог удалить последний контейнер вида, вид исчезал из обеих
        таблиц вместе со строкой, и проверять было уже некому — файл лежал на
        шаре и не значился нигде (воспроизведение 2026-08-09).

        Чтение самих объектов сюда не входит: это отдельная цена (весь кэш по
        сети), и её платит `photoorg scrub`, у которого такая проверка уже есть.
        """
        kinds = [kind] if kind else sorted(
            {row["kind"] for row in self._conn.execute(
                "SELECT DISTINCT kind FROM pack_files")}
            | {row["kind"] for row in self._conn.execute(
                "SELECT DISTINCT kind FROM pack_objects")}
            | self._kinds_on_disk())

        found = {"kinds": [], "problems": [], "reclaim": 0, "objects": 0}
        for item in kinds:
            packs = {int(row["number"]): dict(row) for row in self._conn.execute(
                "SELECT number, bytes, live, objects FROM pack_files "
                "WHERE kind = ?", (item,))}
            sizes: dict[int, int] = {}
            for number in packs:
                target = paths.extended(str(self.pack_path(item, number)))
                try:
                    sizes[number] = os.path.getsize(target)
                except OSError:
                    found["problems"].append(
                        f"{item}-{number:04d}.pack: файла нет, а индекс о нём помнит")
                    continue
                if sizes[number] != int(packs[number]["bytes"]):
                    found["problems"].append(
                        f"{item}-{number:04d}.pack: длина {sizes[number]} байт, "
                        f"индекс помнит {packs[number]['bytes']}")

            # Файлы без строк: остаток прерванной сборки либо чужой файл.
            root = self.packs_root()
            if root.is_dir():
                for path in sorted(root.glob(f"{item}-*.pack")):
                    try:
                        number = int(path.stem.rsplit("-", 1)[1])
                    except (IndexError, ValueError):
                        found["problems"].append(f"{path.name}: имя не разбирается")
                        continue
                    if number not in packs:
                        found["problems"].append(
                            f"{path.name}: файл есть, строки в индексе нет")

            ranges: dict[int, list[tuple[int, int, str]]] = {}
            objects = 0
            for row in self._conn.execute(
                    "SELECT key, pack, offset, length FROM pack_objects "
                    "WHERE kind = ?", (item,)):
                objects += 1
                number = int(row["pack"])
                if number not in packs:
                    found["problems"].append(
                        f"{item}/{row['key']}: указывает на пакет {number}, "
                        "которого в индексе нет")
                    continue
                if not ranged_object(row["offset"], row["length"], MAX_OBJECT_BYTES):
                    found["problems"].append(
                        f"{item}/{row['key']}: недопустимый диапазон "
                        f"{row['offset']}+{row['length']}")
                    continue
                end = row["offset"] + row["length"]
                if number in sizes and end > sizes[number]:
                    found["problems"].append(
                        f"{item}/{row['key']}: диапазон {row['offset']}+"
                        f"{row['length']} выходит за конец контейнера "
                        f"({sizes[number]})")
                ranges.setdefault(number, []).append(
                    (int(row["offset"]), end, row["key"]))

            for number, items in ranges.items():
                previous_end, previous_key = -1, ""
                for start, end, key in sorted(items):
                    if start < previous_end:
                        found["problems"].append(
                            f"{item}-{number:04d}.pack: диапазоны {previous_key} "
                            f"и {key} накладываются")
                    previous_end, previous_key = end, key

            # Счётчики против самих строк. Расхождение здесь означает, что
            # `live`/`objects` считались по одному пакету, а строка ушла в
            # другой: место не вернётся ни компактированием, ни удалением,
            # потому что о нём никто не знает верно.
            for number, row in sorted(packs.items()):
                actual = self._conn.execute(
                    "SELECT COUNT(*) AS n, COALESCE(SUM(length), 0) AS live "
                    "FROM pack_objects WHERE kind = ? AND pack = ?",
                    (item, number)).fetchone()
                if int(actual["n"]) != int(row["objects"]) \
                        or int(actual["live"]) != int(row["live"]):
                    found["problems"].append(
                        f"{item}-{number:04d}.pack: счётчики индекса "
                        f"{row['objects']} объектов / {row['live']} байт живого, "
                        f"а строк объектов {actual['n']} на {actual['live']} байт")

            waste = sum(max(0, int(row["bytes"]) - int(row["live"]))
                        for row in packs.values())
            found["reclaim"] += waste
            found["objects"] += objects
            found["kinds"].append({
                "kind": item, "packs": len(packs), "objects": objects,
                "bytes": sum(int(row["bytes"]) for row in packs.values()),
                "live": sum(int(row["live"]) for row in packs.values()),
                "waste": waste,
                "compactable": len(self.compactable(item)),
            })
        found["ok"] = not found["problems"]
        return found

    def _matches_packed(self, kind: str, key: str, path: Path) -> bool:
        """Совпадает ли пофайловая копия с уже упакованным объектом побайтово."""
        try:
            loose = path.read_bytes()
        except OSError:
            return False
        return loose == self.read(kind, key)

    def pack_loose(self, kind: str, root: Path, *, limit: int | None = None,
                   delete: bool = True, batch: int = 500,
                   progress=None) -> dict:
        """Забирает пофайловые объекты в контейнеры и убирает их с шары.

        Файл удаляется только после того, как его содержимое уже записано в
        контейнер и индекс это зафиксировал: обратный порядок при обрыве
        оставлял бы объект нигде. Порядок «в контейнере, но ещё и россыпью»
        безвреден, пока эта копия совпадает с опубликованным контейнером.

        Между чтением файла и записью его в контейнер проходит целая порция, и
        всё это время файл живёт своей жизнью: `cache.write` переписывает его
        новой вырезкой, `cache.remove` — удаляет. Поэтому перед упаковкой время
        изменения сверяется с тем, что было при чтении: иначе в контейнер уехали
        бы прежние байты, а источник был бы удалён — то есть подмена содержимого
        ключа на устаревшее (FINDINGS, 2026-08-30).
        """
        if self.read_only:
            raise PackError("хранилище открыто только на чтение")
        root = Path(root)
        target = paths.extended(str(root))
        if not os.path.isdir(target):
            return {"packed": 0, "bytes": 0, "removed": 0, "skipped": 0}

        packed = removed = skipped = total = 0
        chunk: list[tuple[str, bytes]] = []
        sources: list[tuple[Path, int]] = []

        def flush() -> None:
            nonlocal packed, removed, skipped, total
            if not chunk:
                return
            fresh: list[tuple[str, bytes]] = []
            keep: list[Path] = []
            for (key, data), (path, seen_ns) in zip(chunk, sources):
                try:
                    now_ns = os.stat(paths.extended(str(path))).st_mtime_ns
                except OSError:
                    # Файла больше нет: его удалили, пока шла порция. Упаковывать
                    # прочитанные байты значит вернуть удалённое.
                    skipped += 1
                    continue
                if now_ns != seen_ns:
                    skipped += 1
                    continue
                fresh.append((key, data))
                keep.append(path)
            if fresh:
                packed += self.add_many(kind, fresh)
                # Объём — по тому, что ушло в контейнер, а не по прочитанному:
                # файл, исчезнувший или переписанный за время порции, выше
                # отброшен, и считать его байты значило бы завысить отчёт.
                total += sum(len(data) for _, data in fresh)
                if delete:
                    for path in keep:
                        try:
                            os.remove(paths.extended(str(path)))
                            removed += 1
                        except OSError:
                            pass
            chunk.clear()
            sources.clear()

        for path in sorted(Path(target).rglob("*.*")):
            if not path.is_file() or path.suffix == ".tmp":
                continue
            key = path.relative_to(target).as_posix()
            if self.has(kind, key):
                # Ключ уже в контейнере, а файл всё ещё лежит россыпью. Такой
                # остаток не убирался никогда: удаление шло только по объектам,
                # упакованным этим же прогоном, — и пофайловая копия оставалась
                # на шаре бессрочно, удваивая объём кэша, ради экономии которого
                # контейнеры и заведены (FINDINGS, 2026-09-20).
                #
                # Удаляется только побайтово совпавшая копия: расходящийся
                # файл может быть результатом аварийной публикации.
                if delete and self._matches_packed(kind, key, path):
                    try:
                        os.remove(paths.extended(str(path)))
                        removed += 1
                        continue
                    except OSError:
                        pass
                skipped += 1
                continue
            try:
                seen_ns = os.stat(paths.extended(str(path))).st_mtime_ns
            except OSError:
                skipped += 1
                continue
            if self.buried(kind, key):
                # Файл, который человек велел удалить, а удаление не довелось до
                # конца: упаковать его — значит вернуть биометрию в кэш. Здесь и
                # единственное место, где такой остаток вообще виден, поэтому
                # удаление доводится до конца тут же.
                try:
                    os.remove(paths.extended(str(path)))
                except OSError:
                    pass
                skipped += 1
                continue
            try:
                data = path.read_bytes()
            except OSError:
                skipped += 1
                continue
            chunk.append((key, data))
            sources.append((path, seen_ns))
            if len(chunk) >= batch:
                flush()
                if progress:
                    progress(packed, limit or 0)
            if limit and packed + len(chunk) >= limit:
                break
        flush()
        return {"packed": packed, "bytes": total, "removed": removed,
                "skipped": skipped}

    def release_handles(self) -> None:
        with self._lock:
            if self._handle_timer is not None:
                self._handle_timer.cancel()
                self._handle_timer = None
            for reader in self._handles.values():
                os.close(reader.descriptor)
            self._handles.clear()

    def close(self) -> None:
        self.release_handles()
        with self._read_lock:
            self._read_conn.close()
        self._conn.close()
