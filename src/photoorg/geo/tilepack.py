r"""Офлайн-пакет подложки карты: один контейнер вместо тысяч мелких PNG.

Тайл-прокси решил задачу CSP и ограничил утечку первым просмотром, но не убрал
её: сервер тайлов по-прежнему узнаёт, какие области человек открывал впервые.
Второе неудобство тише и заметно только на этой машине — пофайловый кэш держит
десятки тысяч мелких файлов, а создание файла на SMB стоит 20–76 мс (замер
2026-08-03, проект `crm`): перенос и резервирование такого кэша считаются
часами.

Пакет решает обе задачи одним приёмом:

* **контейнер** — один файл на сервере, внутри которого PNG лежат подряд.
  Чтение куска из середины по `pread` стоит те же доли миллисекунды, что и
  чтение отдельного файла, а обход метаданных не стоит ничего, потому что
  метаданных нет;
* **индекс — локальная SQLite**, `(z, x, y) → смещение, длина`. На сетевой
  файловой системе SQLite повреждается, поэтому индекс живёт рядом с базой
  каталога, на локальном диске, а на сервере остаётся только контейнер.

Пакет **read-only**: он собирается из уже накопленного кэша и после этого не
меняется. Массовой загрузки с публичного тайл-сервера здесь нет и не будет —
usage policy OSM её запрещает прямо, и обходить это, называя «подготовкой
офлайн-пакета», значит просто нарушать её медленнее.

Соответствие индекса контейнеру проверяется отпечатком: индекс хранит размер
контейнера и SHA-256 его первых мегабайт вместе с числом тайлов. Разошлись —
пакет считается недоступным целиком, потому что «частично правильный индекс»
означает чужие картинки под правильными координатами.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

from .. import db, paths
from .tiles import MAX_TILE_BYTES, PNG_MAGIC

#: Сколько байт контейнера участвует в отпечатке. Читать целиком нельзя — это
#: гигабайты по сети при каждом запуске; первый мегабайт вместе с размером
#: отличает пересобранный пакет от прежнего надёжнее, чем время изменения.
FINGERPRINT_BYTES = 1 << 20

SOURCE_PACK = "pack"


class PackError(Exception):
    """Пакет непригоден. Текст уходит человеку, а не в трассировку."""


@dataclass(frozen=True)
class PackInfo:
    container: Path
    index: Path
    tiles: int
    bytes: int
    zooms: tuple[int, ...]


def fingerprint(container: Path) -> str:
    """Отпечаток контейнера: размер плюс SHA-256 его начала."""
    with open(container, "rb") as handle:
        return _fingerprint(handle)


def _fingerprint(handle) -> str:
    size = os.fstat(handle.fileno()).st_size
    digest = hashlib.sha256(handle.read(FINGERPRINT_BYTES))
    return f"{size}:{digest.hexdigest()}"


def _open_index(index: Path, *, read_only: bool = False) -> sqlite3.Connection:
    if read_only:
        if not Path(index).is_file():
            raise PackError(f"индекс пакета не создан: {index}")
        conn = sqlite3.connect(db.file_uri(index, "mode=ro"), uri=True)
    else:
        Path(index).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(index)
    conn.row_factory = sqlite3.Row
    return conn


def _index_metadata(index: Path) -> dict:
    if index.is_symlink():
        return {}
    try:
        conn = _open_index(index, read_only=True)
    except (PackError, sqlite3.DatabaseError):
        return {}
    try:
        conn.execute("SELECT z, x, y, offset, length FROM pack_tiles LIMIT 0")
        return {row["key"]: row["value"] for row in
                conn.execute("SELECT key, value FROM pack_meta")}
    except sqlite3.DatabaseError:
        return {}
    finally:
        conn.close()


def recognized(container: Path, index: Path) -> bool:
    """Существующий контейнер принадлежит индексу с тем же путём и отпечатком."""
    container, index = Path(container), Path(index)
    meta = _index_metadata(index)
    if meta.get("container") != str(container):
        return False
    try:
        return meta.get("fingerprint") == fingerprint(
            Path(paths.extended(str(container))))
    except OSError:
        return False


def _coverage(container: Path, index: Path) -> set[tuple[int, int, int]]:
    """Какие тайлы уже есть в собранном пакете. Пустое множество — пакета нет.

    Нужно ровно для одного: пересборка не должна молча заменить полный пакет
    неполным. Читается индекс, а не контейнер: смысл покрытия задаёт он.
    """
    if not recognized(container, index):
        return set()
    try:
        conn = _open_index(index, read_only=True)
    except (PackError, sqlite3.DatabaseError):
        return set()
    try:
        return {(int(row["z"]), int(row["x"]), int(row["y"]))
                for row in conn.execute("SELECT z, x, y FROM pack_tiles")}
    except sqlite3.DatabaseError:
        return set()
    finally:
        conn.close()


def staging_index(index: Path) -> Path:
    """Индекс собираемого пакета. Публикуется переименованием после контейнера."""
    return Path(str(index) + ".part")


def _resume_publication(container: Path, index: Path) -> bool:
    """Достраивает пару, если прошлая сборка оборвалась между двумя заменами.

    Пара «контейнер + индекс» живёт в двух файлах, и атомарной замены на два
    файла не бывает. Раньше это и не пытались закрыть: индекс перестраивался
    **после** `os.replace`, поэтому любая ошибка SQLite оставляла новый контейнер
    со старым индексом — то есть уничтожала прежнюю согласованную пару и не
    создавала новой (воспроизведение 2026-08-09).

    Теперь индекс собирается целиком рядом, под именем `<индекс>.part`, и
    публикация — это две замены подряд, из которых вторая местная и мгновенная.
    Единственное оставшееся окно (обрыв между ними) самоизлечимо: здесь
    проверяется, что отложенный индекс описывает **лежащий сейчас** контейнер, и
    тогда публикация просто доводится до конца.
    """
    staging = staging_index(index)
    if not staging.is_file():
        return False
    if not recognized(container, staging):
        return False
    if os.path.lexists(paths.extended(str(index))):
        previous = _index_metadata(index)
        # На этом шаге новый контейнер уже опубликован, поэтому его отпечаток
        # отличается от отпечатка старого индекса той же пары.
        if previous.get("container") != str(container) or not previous.get("fingerprint"):
            raise PackError(f"{index} уже существует и не является индексом пакета {container}")
    os.replace(paths.extended(str(staging)), paths.extended(str(index)))
    return True


def _guard_target(container: Path, partial: Path, index: Path, *,
                  replace: bool) -> None:
    """Отказ до первой записи, если по этим путям лежит не наш файл.

    Сборка заканчивается безусловным `os.replace(partial, container)`, то есть
    заменяет цель целиком. Пока проверки не было, `--container` с опечаткой
    (или `[map].pack`, указывающий в архив) стирал существующий кадр четырьмя
    байтами тайла — молча и необратимо. Проверено воспроизведением 2026-08-09.
    """
    target = paths.extended(str(container))
    if os.path.lexists(target):
        if not recognized(container, index):
            raise PackError(
                f"{container} уже существует и не является пакетом индекса "
                f"{index}. Сборка заменила бы этот файл целиком — проверьте "
                "путь в --container или [map].pack и укажите другой.")
        if not replace:
            raise PackError(
                f"{container} — пакет, собранный прежде. Пересборка стирает его "
                "вместе с индексом: повторите с --replace, если это и нужно.")
    elif os.path.lexists(paths.extended(str(index))):
        raise PackError(f"{index} уже существует и не является индексом пакета {container}")

    staging = staging_index(index)
    if os.path.lexists(paths.extended(str(staging))):
        raise PackError(f"отложенный индекс пакета {staging} уже существует; проверьте его вручную")

    leftover = paths.extended(str(partial))
    if os.path.lexists(leftover):
        raise PackError(
            f"рядом лежит {partial} — временный файл прерванной сборки либо "
            "чужой файл под тем же именем. Сборка перезаписала бы его: "
            "проверьте, что это, и уберите вручную.")


def build(cache_root: Path, container: Path, index: Path, *,
          zooms: tuple[int, ...] | None = None, replace: bool = False,
          progress=None) -> PackInfo:
    """Собирает контейнер и индекс из уже накопленного кэша тайлов.

    Источник — только локально накопленный кэш. Ни одного обращения в сеть
    отсюда не происходит: пакет содержит ровно то, что человек и так уже
    просмотрел, и не расширяет утечку задним числом.

    `replace` разрешает пересобрать **свой** пакет. Разрешением стирать
    произвольный файл он не является: чужую цель отвергает `_guard_target` до
    того, как флаг вообще рассматривается.
    """
    cache_root = Path(cache_root)
    if not cache_root.is_dir():
        raise PackError(f"кэша тайлов нет: {cache_root}")
    container = Path(container)
    index = Path(index)
    partial = container.with_suffix(container.suffix + ".part")
    staging = staging_index(index)
    targets = (container, index, partial, staging)
    try:
        resolved = {path.resolve() for path in targets}
    except (OSError, RuntimeError) as exc:
        raise PackError(f"не удалось проверить пути пакета: {exc}") from exc
    if len(resolved) != len(targets):
        raise PackError("для контейнера, индекса пакета и временных файлов нужны разные пути")
    # После первой замены `.part` контейнера уже нет, а прежний индекс ещё
    # не соответствует новому контейнеру: сперва завершаем публикацию.
    resumed = (not os.path.lexists(paths.extended(str(partial)))
               and _resume_publication(container, index))
    if resumed and not replace:
        # Повтор завершает прежнюю сборку. Кэш мог измениться с тех пор,
        # поэтому итог берётся из только что опубликованного индекса.
        coverage = _coverage(container, index)
        return PackInfo(container, index, len(coverage),
                        os.path.getsize(paths.extended(str(container))),
                        tuple(sorted({z for z, _, _ in coverage})))
    _guard_target(container, partial, index, replace=replace)
    container.parent.mkdir(parents=True, exist_ok=True)

    found: list[tuple[int, int, int, Path]] = []
    for path in sorted(cache_root.rglob("*.png")):
        try:
            y = int(path.stem)
            x = int(path.parent.name)
            z = int(path.parent.parent.name)
        except ValueError:
            continue
        if zooms and z not in zooms:
            continue
        found.append((z, x, y, path))
    if not found:
        raise PackError(f"в {cache_root} нет ни одного тайла подходящего зума")

    # Контейнер пишется во временный файл и переименовывается: прерванная сборка
    # не должна оставить наполовину записанный пакет под рабочим именем — его
    # индекс укажет на смещения, которых в файле нет.
    entries: list[tuple[int, int, int, int, int]] = []
    unreadable: list[Path] = []
    offset = 0
    with open(partial, "xb") as out:
        for number, (z, x, y, path) in enumerate(found, start=1):
            try:
                with path.open("rb") as tile:
                    data = tile.read(MAX_TILE_BYTES + 1)
            except OSError:
                # Пропуск фиксируется, а не проглатывается: при пересборке он
                # означает, что новый пакет беднее прежнего, а `os.replace`
                # заменяет прежний целиком.
                unreadable.append(path)
                continue
            if len(data) > MAX_TILE_BYTES or not data.startswith(PNG_MAGIC):
                unreadable.append(path)
                continue
            out.write(data)
            entries.append((z, x, y, offset, len(data)))
            offset += len(data)
            if progress and number % 500 == 0:
                progress(number, len(found))

    if unreadable:
        # Прежний пакет остаётся на месте: неполный пакет молча вместо полного —
        # это потеря подложки там, где карта работала (воспроизведение
        # 2026-08-09). Сборка первого пакета отказывается по той же причине:
        # «собрали, но не всё» человек должен узнать до, а не по серым клеткам.
        os.remove(paths.extended(str(partial)))
        raise PackError(
            f"не прочитано {len(unreadable)} тайлов кэша (например, "
            f"{unreadable[0]}). Пакет не собран, прежний оставлен на месте: "
            "проверьте кэш тайлов и повторите.")

    previous = _coverage(container, index)
    fresh = {(z, x, y) for z, x, y, _, _ in entries}
    lost = previous - fresh
    if lost:
        os.remove(paths.extended(str(partial)))
        raise PackError(
            f"новый пакет беднее прежнего: пропало {len(lost)} тайлов "
            f"(например, {sorted(lost)[0]}). Прежний пакет оставлен на месте — "
            "проверьте, не удалён ли кэш тайлов, из которого он собирался.")

    # Индекс собирается **до** замены контейнера и рядом с будущим местом.
    # Отпечаток снимается с собранного временного файла: он описывает те же
    # байты, что через мгновение станут контейнером, и переименование их не
    # меняет. Любая ошибка SQLite на этом шаге оставляет прежнюю пару целой.
    try:
        _write_index(staging, container, partial, entries)
    except PackError:
        # Незавершённый контейнер убирается за собой: иначе следующая сборка
        # упрётся в «рядом лежит .part» и потребует ручной уборки после отказа,
        # который сам по себе ничего не испортил.
        with contextlib.suppress(OSError):
            os.remove(paths.extended(str(partial)))
        raise

    # Две замены подряд, контейнер первым. Обрыв между ними оставляет отложенный
    # индекс рядом, и следующая сборка доводит публикацию до конца
    # (`_resume_publication`).
    os.replace(paths.extended(str(partial)), paths.extended(str(container)))
    os.replace(paths.extended(str(staging)), paths.extended(str(index)))

    return PackInfo(container=container, index=index, tiles=len(entries),
                    bytes=offset,
                    zooms=tuple(sorted({entry[0] for entry in entries})))


def _write_index(target: Path, container: Path, source: Path, entries) -> None:
    """Пишет индекс пакета отдельным файлом. Ошибки SQLite — `PackError`.

    Отдельной функцией, потому что здесь единственное место, где сборка трогает
    базу: сырая `sqlite3.DatabaseError` выходила из CLI трассировкой, а команда
    обязана отвечать сообщением и ненулевым кодом.
    """
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch(exist_ok=False)
    except OSError as exc:
        raise PackError(f"индекс пакета {target} не создаётся: {exc}") from exc
    try:
        conn = _open_index(target)
    except (sqlite3.DatabaseError, OSError) as exc:
        with contextlib.suppress(OSError):
            os.remove(paths.extended(str(target)))
        raise PackError(f"индекс пакета {target} не открывается: {exc}") from exc
    try:
        conn.executescript(
            "CREATE TABLE pack_tiles (z INTEGER NOT NULL, x INTEGER NOT NULL, "
            "  y INTEGER NOT NULL, offset INTEGER NOT NULL, "
            "  length INTEGER NOT NULL, PRIMARY KEY (z, x, y)) WITHOUT ROWID;"
            "CREATE TABLE pack_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);")
        conn.executemany("INSERT INTO pack_tiles (z,x,y,offset,length) "
                         "VALUES (?,?,?,?,?)", entries)
        conn.executemany("INSERT INTO pack_meta (key, value) VALUES (?,?)", [
            ("container", str(container)),
            ("fingerprint", fingerprint(Path(paths.extended(str(source))))),
            ("tiles", str(len(entries))),
        ])
        conn.commit()
    except (sqlite3.DatabaseError, OSError) as exc:
        conn.close()
        with contextlib.suppress(OSError):
            os.remove(paths.extended(str(target)))
        raise PackError(
            f"индекс пакета {target} не собран: {exc}. Контейнер не заменён, "
            "прежняя пара оставлена на месте.") from exc
    finally:
        with contextlib.suppress(sqlite3.DatabaseError):
            conn.close()


class Pack:
    """Открытый пакет: индекс в памяти процесса, контейнер — один дескриптор.

    Чтение идёт `seek + read` под замком. `os.pread`, который не двигает позицию
    и обошёлся бы без замка, на Windows отсутствует, а проект Windows-only;
    открывать файл заново на каждый тайл значило бы платить сетевым открытием
    файла за каждую картинку подложки — то самое, от чего пакет и избавляет.
    Замок держится на время одного чтения в килобайты, и очередь из вкладок на
    нём не образуется.
    """

    def __init__(self, container: Path, index: Path) -> None:
        self.container = Path(container)
        self.index = Path(index)
        conn = _open_index(self.index, read_only=True)
        try:
            meta = {row["key"]: row["value"] for row in
                    conn.execute("SELECT key, value FROM pack_meta")}
            self._tiles = {(row["z"], row["x"], row["y"]):
                           (row["offset"], row["length"])
                           for row in conn.execute(
                               "SELECT z, x, y, offset, length FROM pack_tiles")}
        except sqlite3.DatabaseError as exc:
            raise PackError(f"индекс пакета непригоден: {exc}") from exc
        finally:
            conn.close()

        target = paths.extended(str(self.container))
        if not os.path.isfile(target):
            raise PackError(f"контейнера пакета нет: {self.container}")
        self._lock = threading.Lock()
        self._closed = False
        self._expected = meta.get("fingerprint")
        self._handle = self._reopen(target)
        size = os.fstat(self._handle.fileno()).st_size
        if any(not isinstance(offset, int) or not isinstance(length, int)
               or offset < 0 or not 0 < length <= MAX_TILE_BYTES
               or offset + length > size for offset, length in self._tiles.values()):
            self.close()
            raise PackError("индекс пакета содержит недопустимый диапазон тайла")

    def _reopen(self, target: str):
        handle = open(target, "rb")
        try:
            actual = _fingerprint(handle)
            if self._expected != actual:
                raise PackError(
                    f"индекс {self.index} собран для другого контейнера: в нём "
                    f"{self._expected}, у файла {actual}. Пересоберите пакет.")
            return handle
        except BaseException:
            handle.close()
            raise

    def __len__(self) -> int:
        return len(self._tiles)

    @property
    def zooms(self) -> tuple[int, ...]:
        return tuple(sorted({key[0] for key in self._tiles}))

    def get(self, z: int, x: int, y: int) -> bytes | None:
        entry = self._tiles.get((z, x, y))
        if entry is None:
            return None
        offset, length = entry
        with self._lock:
            if self._closed:
                return None
            for _ in range(2):
                try:
                    if self._handle is None:
                        self._handle = self._reopen(paths.extended(str(self.container)))
                    self._handle.seek(offset)
                    data = self._handle.read(length)
                    if len(data) == length and data.startswith(PNG_MAGIC):
                        return data
                    return None
                except (OSError, ValueError, PackError):
                    self._reset_handle()
            return None

    def _reset_handle(self) -> None:
        if self._handle is not None:
            with contextlib.suppress(OSError):
                self._handle.close()
            self._handle = None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._reset_handle()


def open_pack(map_config, index: Path) -> Pack | None:
    """Пакет, если он настроен и пригоден. Иначе `None` — но молча только здесь.

    Молча, потому что вызывающий обязан сказать человеку, что подложка идёт из
    сети: происхождение печатается рядом с картой, а не выясняется по журналу.
    """
    container = getattr(map_config, "pack", None)
    if not container:
        return None
    return Pack(Path(container), Path(index))
