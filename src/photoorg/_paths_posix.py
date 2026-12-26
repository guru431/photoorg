r"""Пути POSIX.

Большая часть работы Windows-варианта здесь не нужна вовсе, и это не упущение,
а разница платформ: префиксной формы `\\?\` не существует, потому что длина
пути не ограничена; букв сетевых дисков нет, потому что шара монтируется в
дерево; хвостовые точки и пробелы в имени — часть имени, а не мусор, который
Win32 молча отбрасывает при открытии.

Модуль работает через `posixpath`, а не через `os.path`: тогда правила
проверяются тестами на любой машине, включая Windows разработчика.
"""

from __future__ import annotations

import os
import posixpath
from pathlib import PurePosixPath

# Оставлены ради единой формы фасада: код, импортирующий `paths.UNC_PREFIX`,
# не должен знать, на какой платформе он выполняется.
EXTENDED_PREFIX = "\\\\?\\"
UNC_PREFIX = "\\\\?\\UNC\\"


def strip_extended(path: str) -> str:
    return path


def normalize(path: str | os.PathLike[str]) -> str:
    """Канонический абсолютный путь без `.` и `..`.

    Хвостовые точки и пробелы, в отличие от Windows, не срезаются: `b.` и `b` —
    два разных файла, и срез превратил бы проверку принадлежности корню в
    источник ложных совпадений.
    """
    text = os.fspath(path)
    if not posixpath.isabs(text):
        text = posixpath.join(os.getcwd(), text)
    return posixpath.normpath(text)


def shape_component(part: str) -> str:
    """Один компонент имени — как есть.

    Ведущий и хвостовой пробел, а также хвостовая точка на POSIX часть имени, а
    не мусор: ` a.jpg`, `a.jpg ` и `a.jpg` — три разных файла. Срезать их значит
    адресовать не тот файл либо сообщить, что исходника нет, — и особенно опасно,
    когда рядом существуют обе формы.
    """
    return part


def extended(path: str | os.PathLike[str]) -> str:
    return normalize(path)


MOUNTINFO = "/proc/self/mountinfo"


def mount_points(source: str = MOUNTINFO) -> frozenset[str]:
    """Точки подключения этой системы, как их видит ядро.

    Читается `/proc/self/mountinfo`, а не `/proc/mounts`: нужен именно список
    точек **этого** пространства имён, и bind mount там перечислен наравне с
    остальными. Пятое поле строки — точка подключения; пробелы, табуляции и
    переводы строк ядро экранирует восьмеричными последовательностями.

    Недоступный файл даёт пустое множество: это не «монтирований нет», а «этим
    способом их не узнать», и вызывающий обязан иметь второй (`os.path.ismount`).
    """
    found: set[str] = set()
    try:
        with open(source, encoding="utf-8") as handle:
            for line in handle:
                parts = line.split(" ")
                if len(parts) > 4:
                    found.add(parts[4]
                              .replace("\\040", " ").replace("\\011", "\t")
                              .replace("\\012", "\n").replace("\\134", "\\"))
    except OSError:
        pass
    return frozenset(found)


#: Типы файловых систем, на которых SQLite теряет блокировки. Проверяется тип,
#: а не синтаксис пути: на Linux шара смонтирована в дерево и по виду `/mnt/x`
#: неотличима от локального каталога, поэтому `is_unc` там всегда false — и база
#: на CIFS показывалась как локальная вопреки ключевому инварианту проекта.
NETWORK_FILESYSTEMS = frozenset({
    "cifs", "smb3", "smbfs", "nfs", "nfs4", "afs", "ncpfs", "9p", "ceph",
    "glusterfs", "lustre", "beegfs", "davfs", "fuse.sshfs", "fuse.rclone",
    "fuse.davfs", "fuse.s3fs", "fuse.glusterfs",
})


def _unescape(field: str) -> str:
    return (field.replace("\\040", " ").replace("\\011", "\t")
            .replace("\\012", "\n").replace("\\134", "\\"))


def mount_of(path: str | os.PathLike[str],
             source: str = MOUNTINFO) -> dict[str, str] | None:
    """Точка подключения, которой принадлежит путь, с её устройством и типом.

    Нужна там, где вопрос звучит «тот ли это источник», а не «один ли это том
    прямо сейчас». Устройство монтирования (`//fileserver/dd$` у шары, `/dev/sda1` у
    диска) записано в `mountinfo` вторым полем после разделителя ` - ` и
    переживает перемонтирование — в отличие от `st_dev`, который ядро выдаёт
    заново при каждом монтировании.

    Берётся самая длинная подходящая точка, как и в `network_filesystem`.
    Недоступный `mountinfo` даёт `None` — «узнать нечем».
    """
    text = normalize(path)
    best: dict[str, str] | None = None
    try:
        with open(source, encoding="utf-8") as handle:
            for line in handle:
                head, separator, tail = line.partition(" - ")
                parts = head.split(" ")
                rest = tail.split()
                if not separator or len(parts) < 5 or len(rest) < 2:
                    continue
                point = _unescape(parts[4])
                if text != point and not text.startswith(point.rstrip("/") + "/"):
                    continue
                if best is None or len(point) > len(best["point"]):
                    best = {"point": point, "filesystem": rest[0],
                            "device": _unescape(rest[1])}
    except OSError:
        return None
    return best


def mounts(source: str = MOUNTINFO) -> dict[str, str]:
    """Точка подключения → тип файловой системы, как их видит ядро.

    Тип лежит после разделителя ` - ` в той же строке `mountinfo`. Читается тот
    же файл, что и в `mount_points`, но отдельной функцией: там нужен только
    набор точек, и смешивать два ответа в одном значении неудобно обоим.
    """
    found: dict[str, str] = {}
    try:
        with open(source, encoding="utf-8") as handle:
            for line in handle:
                head, separator, tail = line.partition(" - ")
                parts = head.split(" ")
                kind = tail.split(" ")
                if not separator or len(parts) < 5 or not kind:
                    continue
                point = (parts[4].replace("\\040", " ").replace("\\011", "\t")
                         .replace("\\012", "\n").replace("\\134", "\\"))
                found[point] = kind[0].strip()
    except OSError:
        pass
    return found


def network_filesystem(path: str | os.PathLike[str],
                       source: str = MOUNTINFO) -> str | None:
    """Тип сетевой файловой системы под этим путём. `None` — локальная.

    Берётся самая длинная подходящая точка подключения: `/mnt/fileserver/photos`
    внутри примонтированного `/mnt/fileserver` обязан отвечать про эту шару, а не
    про корень. Пустой `mountinfo` (контейнер без `/proc`) даёт `None` — это
    «узнать нечем», и вызывающий обязан иметь второй довод.
    """
    text = normalize(path)
    table = mounts(source)
    best = ""
    for point in table:
        if (text == point or text.startswith(point.rstrip("/") + "/")) \
                and len(point) > len(best):
            best = point
    kind = table.get(best, "")
    return kind if kind in NETWORK_FILESYSTEMS else None


def is_mount_point(path: str | os.PathLike[str]) -> bool:
    """Точка подключения — сюда смонтировано чужое дерево.

    Два источника, потому что ни одного не хватает. `os.path.ismount` сравнивает
    `st_dev` с родительским каталогом и ловит обычное монтирование, но bind mount
    внутри той же файловой системы для него неотличим от каталога. Список ядра
    ловит и его, но доступен не всегда (контейнер без `/proc`).
    """
    text = normalize(path)
    try:
        if posixpath.ismount(text):
            return True
    except OSError:
        return False
    return text in mount_points()


def case_sensitive(path: str | os.PathLike[str]) -> bool | None:
    """Различает ли эта файловая система имена по регистру. `None` — не узнать.

    Проба **только на чтение**: берётся существующее имя из каталога и
    проверяется, откроется ли оно со сменённым регистром. Создавать файл ради
    ответа нельзя — каталог бывает архивом, а туда приложение не пишет.

    Ответ зависит не от платформы, а от конкретного дерева: на том же Linux
    ext4 регистр значим, а примонтированная шара Windows его не различает.
    Именно поэтому вопрос задаётся про путь, а не про систему.

    `None` — «узнать нечем»: пустой каталог, имена без букв, отказ доступа. Это
    не «нечувствительна»: вызывающий обязан различать незнание и ответ.
    """
    text = normalize(path)
    try:
        names = set(os.listdir(text))
    except OSError:
        return None
    for name in names:
        swapped = name.swapcase()
        if swapped == name or swapped.swapcase() != name:
            continue                       # нужна обратимая смена регистра
        if swapped in names:
            return True                    # два отдельных имени, даже у одного inode
        try:
            os.lstat(posixpath.join(text, swapped))
        except FileNotFoundError:
            return True
        except OSError:
            return None
        return False
    return None


def is_unc(path: str) -> bool:
    return False


def resolve_drive(path: str | os.PathLike[str]) -> str:
    return normalize(path)


def volume_id(path: str | os.PathLike[str]) -> dict[str, str | int | None]:
    """Том пути: `st_dev` для сравнения живых значений плюс устройство монтирования.

    Два разных вопроса, и здесь они разведены по разным полям. «Один ли это том
    прямо сейчас» (`fileops.same_volume`, корзина) честно решает `serial` =
    `st_dev`. «Тот ли это источник, по которому построен индекс» им не решается:
    на Windows серийный номер записан на носителе и живёт годами, а `st_dev` у
    CIFS/NFS — анонимный номер устройства, который ядро выдаёт при монтировании
    и вправе переназначить при следующем (FINDINGS, 2026-08-09). На этот вопрос
    отвечает `label` — источник монтирования из `mountinfo` (`//fileserver/dd$`),
    переживающий перемонтирование.

    Писать `serial = None` нельзя: `host_of` на POSIX всегда `None`, и `st_dev`
    остаётся единственным признаком, отличающим примонтированную шару от пустого
    каталога на её месте.

    `root` — всегда `/`, и это делает существующее сравнение в
    `fileops.same_volume` (корень плюс серийный номер) равносильным сравнению
    `st_dev`, то есть ровно тому, что на POSIX и означает «один том».

    Если самого пути ещё нет, берётся ближайший существующий предок. Это не
    послабление, а то же самое, что делает Windows-реализация: там
    `GetVolumeInformationW` спрашивают про **корень** пути, и для несозданного
    каталога он отвечает так же исправно, как для созданного. Без подъёма вверх
    проверка корзины отказывала бы на каждой чистой установке: `[trash].path`
    появляется при первом удалении, а том у него обязан быть известен до того
    (замер 2026-08-09: 153 теста на debian падали именно на этом).

    Недостижимый корень даёт `serial = None`. Разрешать перенос по незнанию
    значило бы узнать о копировании между томами во время удаления, а не до него.
    """
    current = normalize(path)
    while True:
        try:
            st = os.stat(current)
        except OSError:
            parent = posixpath.dirname(current)
            if parent == current:
                return {"root": "/", "serial": None,
                        "label": None, "filesystem": None}
            current = parent
            continue
        mount = mount_of(current)
        return {"root": "/", "serial": st.st_dev,
                "label": mount["device"] if mount else None,
                "filesystem": mount["filesystem"] if mount else None}


def same_source(stored: dict, current: dict) -> bool:
    """Тот ли это источник, по которому построен индекс.

    Отвечает устройство монтирования, если оно известно обеим сторонам:
    `//fileserver/dd$` живёт столько же, сколько сама шара. `st_dev` берётся только
    запасом — ядро выдаёт его при монтировании и вправе переназначить при
    следующем, поэтому на POSIX его неравенство означает «возможно, просто
    перемонтировали», а не «чужой источник». Записи, сделанные до появления
    устройства в `archive_roots`, получают его при первом же `scan`.

    Незнание ответом не считается: без обоих признаков источник признаётся тем
    же — иначе машина без `/proc` отказывала бы на каждом прогоне.
    """
    one, two = stored.get("label"), current.get("label")
    if one is not None and two is not None:
        return one == two
    one, two = stored.get("serial"), current.get("serial")
    return one is None or two is None or one == two


def host_of(path: str) -> str | None:
    """Хоста у пути POSIX нет: шара смонтирована в дерево, и по пути не видно,
    какому серверу она принадлежит. Различает тома `volume_id`."""
    return None


def is_within(child: str | os.PathLike[str], parent: str | os.PathLike[str]) -> bool:
    """Лежит ли `child` внутри `parent`.

    Покомпонентно, а не префиксом строки: иначе `...PhotoArchivePRIVATE`
    считался бы «внутри» `...PhotoArchive`. Регистр значим.
    """
    child_parts = PurePosixPath(normalize(child)).parts
    parent_parts = PurePosixPath(normalize(parent)).parts
    if len(child_parts) < len(parent_parts):
        return False
    return child_parts[:len(parent_parts)] == parent_parts


def same_path(left: str | os.PathLike[str], right: str | os.PathLike[str]) -> bool:
    return normalize(left) == normalize(right)


def path_key(path: str | os.PathLike[str]) -> str:
    """Ключ пути для словарей и множеств. Регистр значим — он часть имени.

    `/data/A` и `/data/a` на ext4 — два разных каталога, и приведение к нижнему
    регистру склеивало их в один: инвентаризация приватности считала два места
    одним, wipe обходил только первое и сообщал об успехе при оставшейся
    биометрии; два кэша разных архивов получали один экземпляр хранилища.
    """
    return normalize(path)
