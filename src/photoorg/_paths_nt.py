r"""Пути Windows: префиксная форма, буквы сетевых дисков, серийные номера томов.

Три отдельные задачи, которые нельзя смешивать:

1. приведение пути к канонической форме без `.`, `..`, завершающих точек и
   пробелов — иначе проверка «внутри архива» обходится тривиально;
2. расширенная префиксная форма `\\?\` и `\\?\UNC\` — на целевой машине
   `LongPathsEnabled = 0`, и без префикса длинные пути выглядят как «нет доступа»;
3. разрешение буквы подключённого диска в UNC — на машине смонтированы три шары
   с одинаковым именем `dd$` у разных хостов, по букве источник не восстановим.

Модуль работает через `ntpath`, а не через `os.path`, и обращается к Win32
только внутри функций. Так правила Windows проверяются тестами на любой машине,
а расхождение платформ ловится на машине разработчика, а не на сервере.
"""

from __future__ import annotations

import ctypes
import ntpath
import os
from pathlib import PureWindowsPath

EXTENDED_PREFIX = "\\\\?\\"
UNC_PREFIX = "\\\\?\\UNC\\"

ERROR_MORE_DATA = 234


def strip_extended(path: str) -> str:
    """Убирает префиксную форму, возвращая обычный путь."""
    if path.startswith(UNC_PREFIX):
        return "\\\\" + path[len(UNC_PREFIX):]
    if path.startswith(EXTENDED_PREFIX):
        return path[len(EXTENDED_PREFIX):]
    return path


def normalize(path: str | os.PathLike[str]) -> str:
    """Канонический абсолютный путь без `.`, `..` и мусорных хвостов.

    Завершающие точки и пробелы Win32 молча отбрасывает при открытии файла, но
    строковое сравнение их различает — их нужно убрать до любых проверок.

    Компонент, от которого после среза ничего не осталось (`.`, `...`, `. `),
    выбрасывается целиком. На Windows такого компонента здесь и не бывает:
    `ntpath.abspath` уходит в `GetFullPathNameW`, и тот убирает его сам. Но на
    Linux `ntpath.abspath` — чистый `normpath`, мусор до сюда доезжает, и без
    этой строки правила Windows на машине разработчика проверялись бы не те.
    """
    text = strip_extended(os.fspath(path))
    text = ntpath.abspath(text)
    head, tail = ntpath.splitdrive(text)
    parts = [p for p in tail.replace("/", "\\").split("\\") if p]
    cleaned = [stripped for stripped in (p.rstrip(". ") for p in parts) if stripped]
    if head.startswith("\\\\"):
        return head + "\\" + "\\".join(cleaned) if cleaned else head
    return head + "\\" + "\\".join(cleaned)


def shape_component(part: str) -> str:
    """Один компонент имени в той форме, в которой его увидит Win32.

    Хвостовые точки и пробелы отбрасываются при открытии файла: `IMG.jpg ` и
    `IMG.jpg` здесь — один и тот же файл, и различать их строковым сравнением
    значило бы проверять не то имя, которое откроется. Ведущий пробел, в
    отличие от хвостового, часть имени и остаётся на месте — прежний `.strip()`
    по всему пути срезал и его тоже.

    Пустая строка на выходе означает компонент, от которого Win32 не оставит
    ничего; вызывающий обязан отказать, а не молча укоротить путь.
    """
    return part.rstrip(". ")


def extended(path: str | os.PathLike[str]) -> str:
    """Расширенная префиксная форма. Для сетевой буквы `S:` неприменима — путь
    сначала разрешается в UNC вызывающей стороной."""
    text = os.fspath(path)
    if text.startswith(EXTENDED_PREFIX):
        return text
    text = normalize(text)
    if text.startswith("\\\\"):
        return UNC_PREFIX + text[2:]
    return EXTENDED_PREFIX + text


def is_mount_point(path: str | os.PathLike[str]) -> bool:
    """На Windows точка подключения — это reparse point, и она уже проверена
    атрибутом `FILE_ATTRIBUTE_REPARSE_POINT`. Отдельного понятия здесь нет, и
    отвечать «да» второй раз значило бы отказывать дважды по одному поводу."""
    return False


def is_unc(path: str) -> bool:
    return normalize(path).startswith("\\\\")


def resolve_drive(path: str | os.PathLike[str]) -> str:
    """Разрешает букву сетевого диска в UNC. Локальные пути возвращает как есть."""
    from ctypes import wintypes  # noqa: PLC0415 — на Linux этого модуля не существует

    text = normalize(path)
    drive, rest = ntpath.splitdrive(text)
    if not drive or drive.startswith("\\\\") or len(drive) != 2:
        return text

    buffer_size = wintypes.DWORD(1024)
    buffer = ctypes.create_unicode_buffer(buffer_size.value)
    result = ctypes.windll.mpr.WNetGetConnectionW(
        drive, buffer, ctypes.byref(buffer_size)
    )
    if result == ERROR_MORE_DATA:
        buffer = ctypes.create_unicode_buffer(buffer_size.value)
        result = ctypes.windll.mpr.WNetGetConnectionW(
            drive, buffer, ctypes.byref(buffer_size)
        )
    if result != 0 or not buffer.value:
        return text
    return normalize(buffer.value + rest)


def volume_id(path: str | os.PathLike[str]) -> dict[str, str | int | None]:
    """Серийный номер и метка тома для корня пути.

    Для UNC берётся корень шары: `\\\\host\\share\\`. Именно эта пара
    (host+share, серийный номер) отличает `\\\\fileserver\\dd$` от `\\\\debian\\dd$`.
    """
    from ctypes import wintypes  # noqa: PLC0415 — на Linux этого модуля не существует

    text = normalize(path)
    drive, _ = ntpath.splitdrive(text)
    root = drive if drive.endswith("\\") else drive + "\\"

    label = ctypes.create_unicode_buffer(261)
    fs_name = ctypes.create_unicode_buffer(261)
    serial = wintypes.DWORD()
    max_component = wintypes.DWORD()
    flags = wintypes.DWORD()
    ok = ctypes.windll.kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(root), label, ctypes.sizeof(label) // 2,
        ctypes.byref(serial), ctypes.byref(max_component), ctypes.byref(flags),
        fs_name, ctypes.sizeof(fs_name) // 2,
    )
    if not ok:
        return {"root": root, "serial": None, "label": None, "filesystem": None}
    return {
        "root": root,
        "serial": serial.value,
        "label": label.value or None,
        "filesystem": fs_name.value or None,
    }


def same_source(stored: dict, current: dict) -> bool:
    """Тот ли это источник, по которому построен индекс.

    Отвечает серийный номер: он записан на носителе и переживает переподключение
    шары. Метка тома признаком не является — её меняет человек, и у двух разных
    дисков она может совпасть. Незнание ответом не считается: неизвестный
    серийный номер (`GetVolumeInformationW` отказал) не превращается в отказ
    сканирования.
    """
    one, two = stored.get("serial"), current.get("serial")
    return one is None or two is None or one == two


def host_of(path: str) -> str | None:
    """Имя хоста UNC-пути; для локального пути — None."""
    text = normalize(path)
    if not text.startswith("\\\\"):
        return None
    parts = [p for p in text[2:].split("\\") if p]
    return parts[0] if parts else None


def is_within(child: str | os.PathLike[str], parent: str | os.PathLike[str]) -> bool:
    """Лежит ли `child` внутри `parent`.

    Сравниваются канонизированные пути покомпонентно, а не префиксом строки:
    иначе `...PhotoArchivePRIVATE` считается «внутри» `...PhotoArchive`.
    """
    child_parts = PureWindowsPath(normalize(child)).parts
    parent_parts = PureWindowsPath(normalize(parent)).parts
    if len(child_parts) < len(parent_parts):
        return False
    return [p.lower() for p in child_parts[:len(parent_parts)]] == \
           [p.lower() for p in parent_parts]


def same_path(left: str | os.PathLike[str], right: str | os.PathLike[str]) -> bool:
    return normalize(left).lower() == normalize(right).lower()


def case_sensitive(path: str | os.PathLike[str]) -> bool:
    """На Windows имена по регистру не различаются.

    Не свойство NTFS, а политика Win32: том умеет хранить `A.jpg` и `a.jpg`
    рядом, но открывает их одинаково. Пофайловый флаг каталога
    (`fsutil file setCaseSensitiveInfo`) существует с Windows 10, по умолчанию
    выключен и включается вручную под WSL — здесь он не поддерживается, и
    честнее сказать это прямо, чем пробовать каталог и получить ответ, от
    которого зависит целостность индекса.
    """
    return False


def network_filesystem(path: str | os.PathLike[str]) -> str | None:
    """Сетевой ли это путь. На Windows вопрос решает форма пути.

    Буква сетевого диска раскрывается в UNC (`resolve_drive`): `S:\\...` — такой
    же чужой хост, как `\\\\fileserver\\dd$`, и по букве это не видно.
    """
    resolved = resolve_drive(path)
    return "SMB" if is_unc(resolved) else None


def path_key(path: str | os.PathLike[str]) -> str:
    """Ключ пути для словарей и множеств: на NTFS регистр имени не значим.

    То же сравнение, что и в `same_path`, но пригодное как ключ. Отдельной
    функцией — потому что на POSIX ответ другой, а `.lower()` по месту вызова
    молча превращал бы `/data/A` и `/data/a` в один каталог.
    """
    return normalize(path).lower()
