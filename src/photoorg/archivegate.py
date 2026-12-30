r"""Единственный шлюз доступа к оригиналу в архиве.

Сканер по reparse point не идёт — это давняя проверка, и она работает. Но
проиндексированный кадр живёт в базе относительным путём, и **каждая** более
поздняя операция строила абсолютный путь заново, простым `root + rel_path`:
подсчёт SHA-256, копия оригинала перед записью EXIF, сама запись, перенос в
корзину и возврат из неё. Достаточно подменить уже пройденный каталог архива
junction'ом — и все они честно уйдут по новой цели. SHA-256 при этом
доказывает содержимое, но не принадлежность файлу архивного корня: файл с тем
же содержимым по ту сторону junction'а пройдёт сверку и будет перенесён или
переписан.

Здесь эта дыра закрыта одним местом, через которое обязаны ходить все
разрушительные операции. Проверяется пять вещей, и каждая закрывает свой способ
увести путь наружу:

* **выход за корень.** Относительный путь не бывает абсолютным и не содержит
  `..`; собранный путь обязан лежать внутри корня. Это `commonpath`, обещанный
  разделом 2.4 плана и до сих пор отсутствовавший в коде;
* **альтернативный поток данных.** `IMG.jpg:hidden` — это другой поток того же
  файла; ни одна операция архива с ним не работает, и двоеточие в относительном
  пути означает подмену, а не имя;
* **короткое имя 8.3.** `PROGRA~1` разрешается файловой системой во что угодно
  и обходит любое сравнение строк. Проверяется не догадкой по виду имени
  (`~` встречается и в настоящих именах), а `GetLongPathNameW`: собранный путь
  обязан совпасть со своей длинной формой;
* **reparse point и точка подключения на любом уровне.** Компоненты проходятся
  сверху вниз с `lstat` без следования по ссылке. Junction, symlink и mount
  point внутри пути — отказ, а не «перейдём и посмотрим». На Windows все три —
  одно понятие (reparse point) и одна проверка; на POSIX точка подключения
  выглядит обычным каталогом, и её ловит отдельная `paths.is_mount_point` по
  `ismount` и `/proc/self/mountinfo`. Сам корень архива при этом точкой
  подключения быть вправе: `/mnt/fileserver` — ровно она и есть;
* **удостоверение самого файла.** Файл открывается один раз, и том с номером
  файла берутся у открытого дескриптора (`st_dev`/`st_ino` — это
  `GetFileInformationByHandle`). Дальше сумма считается из **этого же**
  дескриптора: между «проверили» и «прочитали» подменить нечего.

Полностью снять состязательность нельзя: `os.replace` и ExifTool принимают имя,
а не дескриптор, и между закрытием файла и переименованием остаётся окно.
Поэтому все каталоги проверяются ещё раз прямо перед записью
(`recheck_parent`), и окно сжимается до одного системного вызова.
"""

from __future__ import annotations

import hashlib
import ntpath
import os
import stat
import threading
from contextlib import ExitStack
from dataclasses import dataclass
from typing import BinaryIO

from . import paths

READ_CHUNK = 1024 * 1024

#: Разделитель, которым `rel_path` хранится в базе и разбирается доменным слоем.
#: Он остаётся обратным слэшем на обеих платформах: перевод базы на прямой был
#: рассмотрен и отклонён 2026-08-08 — обратный зашит в 17 модулей и 6 шаблонов
#: (`search.directory_of`, ключ события в `review.py`, SQL-выражение в
#: `web/queries.py`), и цена ошибки в любом из них — тихо неверная папка
#: события. Здесь, и только здесь, он превращается в разделитель файловой
#: системы.
DB_SEP = "\\"


def to_fs(relative: str) -> str:
    """Относительный путь базы — в форму, понятную файловой системе."""
    return relative.replace(DB_SEP, os.sep)


class UnsafePath(Exception):
    """Путь не доказан принадлежащим архивному корню: операция не выполняется."""


@dataclass(frozen=True)
class Identity:
    """Удостоверение открытого файла: том и номер файла на нём."""
    volume: int
    file_id: int


if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    FILE_ATTRIBUTE_REPARSE_POINT = 0x400

    #: Как называется подменённый каталог в сообщении об отказе. Термин разный:
    #: на Windows одно понятие покрывает junction, symlink и точку подключения,
    #: на Linux бывает только симлинк, и «reparse point» там ничего не значит.
    LINK_KIND = "reparse point (junction, symlink или точка подключения)"

    # Без явных сигнатур ctypes передаёт указатели как int, и путь длиннее 260
    # символов обрезается на 32-битной границе.
    ctypes.windll.kernel32.GetLongPathNameW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    ctypes.windll.kernel32.GetLongPathNameW.restype = wintypes.DWORD
    _final_name = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    _final_name.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    _final_name.restype = wintypes.DWORD

    def _long_name(path: str) -> str:
        """Длинная форма пути средствами Windows. Пустая строка — форму не узнать."""
        buffer = ctypes.create_unicode_buffer(32768)
        size = ctypes.windll.kernel32.GetLongPathNameW(
            ctypes.c_wchar_p(path), buffer, len(buffer))
        return buffer.value if 0 < size < len(buffer) else ""

    def _is_link(st: os.stat_result) -> bool:
        return bool(getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)

    def _open_verified(root: str, absolute: str, relative: str) -> BinaryIO:
        handle = open(paths.extended(absolute), "rb")
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            size = _final_name(msvcrt.get_osfhandle(handle.fileno()), buffer, len(buffer), 0)
            if not 0 < size < len(buffer):
                raise UnsafePath(f"не удалось проверить конечный путь: {absolute}")
            final = paths.path_key(buffer.value)
            expected = paths.path_key(paths.resolve_drive(absolute))
            if final != expected:
                raise UnsafePath(f"{relative!r}: открытый файл находится по другому пути")
            return handle
        except BaseException:
            handle.close()
            raise

else:
    #: Только ссылка: точка подключения на POSIX отдельным понятием и отдельной
    #: проверкой (`paths.is_mount_point`) — обещать её этим сообщением, пока
    #: `S_ISLNK` её не видит, значило обещать непроверяемое.
    LINK_KIND = "символическая ссылка"

    def _long_name(path: str) -> str:
        """Формы 8.3 на POSIX не существует, подменять коротким именем нечего.

        Пустая строка означает «форму не узнать», и вызывающий пропускает
        сравнение — ровно то поведение, которое здесь и требуется.
        """
        return ""

    def _is_link(st: os.stat_result) -> bool:
        return stat.S_ISLNK(st.st_mode)

    def _mount_id(fd: int) -> str | None:
        try:
            with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as info:
                for line in info:
                    if line.startswith("mnt_id:"):
                        return line.partition(":")[2].strip()
        except OSError:
            pass
        return None

    def _open_verified(root: str, absolute: str, relative: str) -> BinaryIO:
        directory_flags = (getattr(os, "O_PATH", os.O_RDONLY)
                           | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with ExitStack() as opened:
                parent = os.open(root, directory_flags)
                opened.callback(os.close, parent)
                volume = os.fstat(parent).st_dev
                mount_id = _mount_id(parent)
                pieces = relative.split(DB_SEP)
                for part in pieces[:-1]:
                    parent = os.open(part, directory_flags, dir_fd=parent)
                    opened.callback(os.close, parent)
                    if (os.fstat(parent).st_dev != volume
                            or (mount_id is not None and _mount_id(parent) != mount_id)):
                        raise UnsafePath(f"{absolute} пересекает точку подключения")
                fd = os.open(pieces[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=parent)
                try:
                    metadata = os.fstat(fd)
                    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_dev != volume
                            or (mount_id is not None and _mount_id(fd) != mount_id)):
                        raise UnsafePath(f"{absolute} не является обычным файлом архива")
                    return os.fdopen(fd, "rb")
                except BaseException:
                    os.close(fd)
                    raise
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise UnsafePath(f"{absolute} не удалось открыть внутри архива: {exc}") from exc


class Gate:
    """Проверенный доступ к файлам одного архивного корня.

    Объект живёт на время одной операции. Каталоги, проверенные по дороге,
    запоминаются: пакет из сотни кадров лежит в двух-трёх папках, а каждая
    проверка компонента — обращение к метаданным по SMB (замер 2026-08-03:
    20–76 мс на операцию с метаданными). Перед записью вся цепочка
    проверяется заново и мимо кэша.
    """

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = paths.normalize(root)
        self._verified: set[str] = set()
        # Производные строятся в пуле потоков, и кэш проверенных каталогов у них
        # общий. Блокировка держится на время одного `lstat`, то есть дешевле
        # самой проверки, которую она и защищает от гонки.
        self._lock = threading.Lock()

    # --- проверки ------------------------------------------------------------

    def _shape(self, rel_path: str) -> str:
        # Проверки идут через `ntpath`, а не через `os.path`, на обеих
        # платформах: относительный путь приходит из базы в каноне Windows, и
        # POSIX-правила не узнали бы в `\\fileserver\dd$\чужое.jpg` абсолютный путь
        # — он тихо приклеился бы к корню архива вместо отказа.
        #
        # А вот форма самого имени — правило платформы, и здесь она уже не
        # общая. Прежний `.strip()` по всему пути срезал ведущий пробел первого
        # компонента и хвостовой пробел последнего на обеих системах. На POSIX
        # это часть имени (`_paths_posix` отдельно фиксирует, что срезать их
        # нельзя), и шлюз адресовал другой файл либо сообщал, что исходника нет.
        # На Windows он срезал и ведущий пробел, который Win32 как раз сохраняет.
        # Поэтому форма компонента спрашивается у платформенного слоя.
        text = (rel_path or "").replace("/", "\\")
        if not text:
            raise UnsafePath("пустой относительный путь")
        if ntpath.isabs(text) or ntpath.splitdrive(text)[0]:
            raise UnsafePath(f"{rel_path!r} не относительный путь")
        raw = [part for part in text.split("\\") if part]
        if any(part in ("..", ".") for part in raw):
            raise UnsafePath(f"{rel_path!r} содержит переход по каталогам")
        if os.name == "nt" and ":" in text:
            # Правило Windows и только его: двоеточие там открывает
            # альтернативный поток данных (`IMG.jpg:hidden`) или букву диска. На
            # Linux это обычный символ имени, и общий запрет создавал строку
            # каталога, которую scanner заводил, а Gate потом отказывался
            # обслуживать — кадр, который нельзя ни прочитать, ни удалить.
            raise UnsafePath(f"{rel_path!r} обращается к альтернативному потоку данных")

        parts = []
        for part in raw:
            shaped = paths.shape_component(part)
            if not shaped:
                # Молча укоротить путь нельзя: получился бы другой путь, о
                # котором вызывающий не узнал бы ничего.
                raise UnsafePath(
                    f"{rel_path!r}: компонент {part!r} состоит из символов, "
                    "которые файловая система отбрасывает при открытии")
            parts.append(shaped)
        if not parts:
            raise UnsafePath("пустой относительный путь")
        return "\\".join(parts)

    def _no_reparse(self, absolute: str, *, must_exist: bool,
                    allow_mount: bool = False) -> bool:
        try:
            st = os.lstat(paths.extended(absolute))
        except FileNotFoundError:
            if must_exist:
                # Наверх уходит именно `FileNotFoundError`: «файла нет» — это
                # состояние кадра, а не подозрение на подмену, и вызывающий
                # различает их разными исходами.
                raise
            # Несуществующего каталога подменить нельзя: возврат из корзины
            # создаёт его сам, и отсутствие здесь — не отказ.
            return False
        except OSError as exc:
            raise UnsafePath(f"{absolute} недоступен: {exc}") from exc
        if _is_link(st):
            raise UnsafePath(
                f"{absolute} — {LINK_KIND}. Путь внутри архива обязан быть "
                "настоящим каталогом: иначе операция уходит за пределы корня")
        # Точка подключения выглядит обычным каталогом, и на POSIX `S_ISLNK`
        # её не видит вовсе: обходчик входил внутрь, а шлюз считал чужое дерево
        # частью архива — при том что текст отказа её называл. На Windows это
        # тот же reparse point, и второй проверки там нет (см. `is_mount_point`).
        if not allow_mount and paths.is_mount_point(absolute):
            raise UnsafePath(
                f"{absolute} — точка подключения. Сюда смонтировано чужое "
                "дерево, и операция ушла бы за пределы архивного корня")
        return True

    def _check_dir(self, rel_dir: str) -> bool:
        absolute = os.path.join(self.root, to_fs(rel_dir)) if rel_dir else self.root
        # Сам корень обязан существовать: его отсутствие — не «папку удалили»,
        # а неверная конфигурация. И он же обычно и есть точка подключения —
        # `/mnt/fileserver` это смонтированная шара, ради которой всё и затевалось.
        return self._no_reparse(absolute, must_exist=not rel_dir, allow_mount=not rel_dir)

    @staticmethod
    def _parents(relative: str):
        yield ""
        parts = relative.split(DB_SEP)
        for end in range(1, len(parts)):
            yield DB_SEP.join(parts[:end])

    def _chain(self, rel_path: str) -> str:
        """Проверяет форму, принадлежность корню и каждый каталог по дороге.

        Общая дешёвая часть: каталоги запоминаются, поэтому весь прогон по
        47 814 файлам стоит по одному `lstat` на папку, а не на файл.
        """
        relative = self._shape(rel_path)
        absolute = os.path.join(self.root, to_fs(relative))
        if not paths.is_within(absolute, self.root):
            raise UnsafePath(f"{rel_path!r} ведёт за пределы {self.root}")

        with self._lock:
            for step in self._parents(relative):
                if step in self._verified:
                    continue
                if self._check_dir(step):
                    self._verified.add(step)
        return absolute

    def _verify(self, rel_path: str, *, leaf_must_exist: bool) -> str:
        absolute = self._chain(rel_path)
        long_form = _long_name(paths.extended(absolute))
        if long_form and paths.strip_extended(long_form).lower() != absolute.lower():
            raise UnsafePath(
                f"{rel_path!r} записан коротким именем 8.3: длинная форма — "
                f"{paths.strip_extended(long_form)!r}")
        self._no_reparse(absolute, must_exist=leaf_must_exist)
        return absolute

    def path_of(self, rel_path: str) -> str:
        """Проверенный абсолютный путь к существующему файлу архива.

        Проверяются форма, принадлежность корню, длинная форма и отсутствие
        reparse point на каждом уровне — от корня до самого файла. Это путь для
        разрушительных операций: файлов там десятки, а цена ошибки — потеря.
        """
        self.recheck_parent(rel_path)
        return self._verify(rel_path, leaf_must_exist=True)

    def read_path(self, rel_path: str) -> str:
        """Путь для чтения оригинала: проверяются только каталоги по дороге.

        Отдельно от `path_of` по цене. Массовые этапы (миниатюры, лица,
        резкость) проходят по всем 47 814 файлам, и каждое лишнее обращение к
        метаданным — 20–76 мс по SMB (замер 2026-08-03): два дополнительных
        вызова на файл добавили бы к часовому этапу ещё сорок минут.

        Отбрасывается при этом ровно то, что для чтения ничего не решает:
        `lstat` самого файла (его всё равно откроет читатель — reparse point на
        файле раскроется там) и длинная форма имени (путь пришёл из обхода
        настоящих каталогов, а не от человека). Подмена каталога junction'ом —
        то, ради чего шлюз и заведён, — ловится полностью и почти бесплатно.
        """
        return self._chain(rel_path)

    def target_of(self, rel_path: str) -> str:
        """То же для файла, которого ещё нет: путь возврата из корзины.

        Отдельный метод, а не флаг у `path_of`: «файла нет» для переноса —
        отказ, а для возврата — норма, и путать эти два случая нельзя.
        """
        self.recheck_parent(rel_path)
        return self._verify(rel_path, leaf_must_exist=False)

    def recheck_parent(self, rel_path: str) -> None:
        """Проверка всех каталогов по пути — прямо перед записью.

        Мимо кэша намеренно: смысл этого вызова в том, что между проверкой и
        переименованием каталог могли подменить.
        """
        relative = self._shape(rel_path)
        for rel_dir in self._parents(relative):
            self._check_dir(rel_dir)

    # --- чтение --------------------------------------------------------------

    def open(self, rel_path: str) -> tuple[BinaryIO, Identity, os.stat_result]:
        """Открывает оригинал один раз и удостоверяет его по дескриптору.

        Возвращает открытый файл, его удостоверение и `stat` того же
        дескриптора. Вызывающий обязан закрыть файл.
        """
        absolute = self.path_of(rel_path)
        handle = _open_verified(self.root, absolute, self._shape(rel_path))
        try:
            st = os.fstat(handle.fileno())
            identity = Identity(volume=st.st_dev, file_id=st.st_ino)
            if not stat.S_ISREG(st.st_mode) or identity != identity_of(absolute):
                raise UnsafePath(f"{absolute} подменён при открытии")
        except BaseException:
            handle.close()
            raise
        return handle, identity, st

    def digest(self, rel_path: str) -> tuple[str, int, Identity, os.stat_result]:
        """SHA-256, размер и удостоверение — всё из одного открытия файла.

        Прежний порядок (посчитать сумму по имени, затем отдельно `stat` по
        имени) оставлял между двумя обращениями окно, в котором имя могло
        начать указывать на другой файл. Здесь все четыре величины описывают
        один и тот же дескриптор.
        """
        handle, identity, st = self.open(rel_path)
        sha = hashlib.sha256()
        size = 0
        try:
            while True:
                block = handle.read(READ_CHUNK)
                if not block:
                    break
                size += len(block)
                sha.update(block)
        finally:
            handle.close()
        return sha.hexdigest(), size, identity, st


def identity_of(path: str | os.PathLike[str]) -> Identity:
    """Удостоверение файла по имени. Для сверки «тот ли файл открыли снова»."""
    st = os.lstat(paths.extended(path))
    if _is_link(st):
        raise UnsafePath(f"{path} — {LINK_KIND}")
    return Identity(volume=st.st_dev, file_id=st.st_ino)
