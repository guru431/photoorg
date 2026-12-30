r"""Инвентаризация мест хранения личных данных и подготовка машины к передаче.

Модуль отвечает на два вопроса, на которые `purge derived` не отвечает и
отвечать не должен.

* **Где вообще лежат личные данные.** `privacy audit` перечисляет все известные
  места по типам данных и измеряет каждое. Это не очистка: команда ничего не
  удаляет и годится для проверки как до, так и после уничтожения.

* **Что уничтожается при передаче машины.** `privacy wipe --machine` удаляет и
  производные, и **активную базу**. Это принципиальное отличие от
  `purge derived --all --embeddings`: та команда базу не трогает, а в базе
  остаются пути, координаты, имена, аудит и связи людей с кадрами. Процедура,
  требовавшая после purge «убедиться, что catalog.sqlite3 отсутствует», просила
  проверить то, чего ни одна команда не делала.

* **Где лежат данные одного человека.** `privacy person` считает то же самое, но
  в разрезе человека, а не типа данных. Вопрос «удалите обо мне всё» задаётся
  про человека, и ответить на него картой по типам нельзя: она говорит, что
  вырезки лиц лежат в таком-то каталоге, но не говорит, сколько там его вырезок
  и где ещё он есть. Карта раздельно называет места, откуда человека можно
  убрать точечно, и места, где он присутствует, но выделить его нельзя —
  например матрицу эмбеддингов, которая собирается целиком.

* **Чем подтверждается выполненное удаление.** `person forget` выпускает
  **квитанцию** — файл со счётчиками удалённого, состоянием каждого места и
  собственным отпечатком. `privacy verify` перечитывает её и пересчитывает те же
  места заново: архив под синхронизаторами, и остаток, вернувшийся с реплики
  через час после удаления, иначе не обнаружился бы никогда. В квитанцию не
  попадают ни лица, ни координаты, ни настоящее имя — только счётчики,
  идентификаторы мест и отпечатки.

Два ограничения названы прямо, а не подразумеваются:

* удаление подтверждается **повторной проверкой** каждого пути. Пока хоть один
  файл остался, операция считается невыполненной;

* копии `data/` на других хостах отсюда недостижимы. Команда их не имитирует:
  она печатает чек-лист из `[privacy].replicas`, и подтверждает его человек.
  Ручное подтверждение помечается как `подтверждено человеком`, а не как
  техническая проверка.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from . import config as config_mod
from . import db
from . import directory as directory_mod
from . import logging as applog
from . import fileops, paths, purge
from .config import ConfigError
from .media import cache, packstore

#: Что содержит каждое место хранения. Формулировки согласованы с docs/privacy.md.
DATABASE_CONTENTS = ("пути, имена папок-событий, даты, координаты, имена людей, "
                     "эмбеддинги лиц и аудит")


@dataclass
class Location:
    """Одно место хранения: чем является, что содержит и сколько там сейчас."""
    name: str
    path: str
    #: "file" — один файл, "tree" — каталог целиком, "sqlite" — база вместе с
    #: `-wal` и `-shm`. Третий вид заведён отдельно потому, что закоммиченные
    #: страницы живут в `-wal`: удалить только сам файл значит оставить рядом
    #: читаемый кусок того же содержимого.
    kind: str
    contains: str
    personal: bool
    exists: bool = False
    files: int = 0
    bytes: int = 0
    #: Уничтожает ли это место `privacy wipe --machine`. Ложь означает не
    #: «неважно», а «удаляется отдельным решением»: единственное такое место —
    #: корзина, где лежат оригиналы фотографий, которых больше нигде нет.
    wipeable: bool = True
    failures: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class WipeResult:
    dry_run: bool
    requested: int = 0
    removed: int = 0
    failed: list = field(default_factory=list)
    leftovers: list = field(default_factory=list)
    checklist: list = field(default_factory=list)
    scratch_ids: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.failed and not self.leftovers


def _files_of(location: Location) -> list[str]:
    """Все файлы одного места хранения вида `file`/`sqlite`.

    У базы это она сама, её WAL и shm: закоммиченные, но не checkpoint-нутые
    страницы лежат в `-wal`, и файл, оставшийся рядом с удалённой базой, — это
    читаемый кусок того же содержимого.

    Файл блокировки сюда не входит: в нём PID, хост и время захвата, личных
    данных нет, а удалять его нельзя — команда сама его и удерживает.
    """
    if location.kind != "sqlite":
        return [location.path]
    return [location.path, *(f"{location.path}{suffix}"
                             for suffix in ("-wal", "-shm", "-journal"))]


def personal_locations(config) -> list[Location]:
    """Места, где лежат личные данные **одного архива**.

    Модели и справочник GeoNames сюда не входят: это публичные данные, и их
    удаление ничего не защищает. Общий справочник людей — наоборот, входит, но
    не сюда, а в карту рабочего пространства (`space_locations`): он один на
    все архивы, и перечислять его в каждом значило бы считать биометрию по
    числу архивов.

    Контейнеры производного кэша перечислены отдельно от пофайловых деревьев.
    Пока их тут не было, карта описывала раскладку, в которой байты уже не
    лежат: `cache pack` перенёс 47 814 миниатюр и 111 717 вырезок лиц внутрь
    `<cache>/packs`, а сами каталоги оставил пустыми.
    """
    previews = config.storage.previews
    items = [
        Location("[storage].database", str(config.storage.database), "sqlite",
                 DATABASE_CONTENTS, True),
        Location("[storage].cache/thumbnails",
                 str(cache.thumbnails_root(config.storage.cache)), "tree",
                 "уменьшенные копии личных фотографий", True),
        Location("[storage].cache/face-crops",
                 str(cache.face_crops_root(config.storage.cache)), "tree",
                 "вырезки лиц — биометрия", True),
        # Контейнеры и индекс к ним. Индекс сам по себе картинок не хранит, но
        # без него контейнер — безымянные байты, и оставлять его «потому что там
        # только смещения» значит оставлять оглавление к биометрии.
        Location("[storage].cache/packs",
                 str(packstore.packs_root(config.storage.cache)), "tree",
                 "контейнеры миниатюр и вырезок лиц — та же биометрия, плотнее "
                 "уложенная", True),
        Location("cache-index.sqlite3", str(packstore.index_path(config)),
                 "sqlite",
                 "оглавление контейнеров кэша: вид, ключ, пакет, смещение", True),
        # Матрица эмбеддингов на диске — та же биометрия, что в базе, только
        # плотнее уложенная. Место хранения отдельное, и молчать о нём нельзя.
        Location("[storage].cache/embeddings",
                 str(cache.embeddings_root(config.storage.cache)), "tree",
                 "матрица эмбеддингов лиц — биометрия", True),
        Location("[storage].exports", str(config.storage.exports), "tree",
                 "выгруженные метки, люди, места и точные координаты", True),
        Location("[storage].reports", str(config.storage.reports), "tree",
                 "реальные пути и имена папок", True),
        Location("[storage].logs", str(config.storage.logs), "tree",
                 "идентификаторы кадров и людей; пути — на уровне DEBUG", True),
        Location("[backup].path", str(config.backup.path), "tree",
                 "полные копии базы, включая биометрию", True),
        Location("stoplist.txt", str(config.storage.root / "stoplist.txt"), "file",
                 "имена для барьера приватности Git", True),
    ]
    if previews:
        items.insert(3, Location(
            "[storage].previews", str(previews), "tree",
            "крупные превью личных фотографий, обычно на сервере", True))

    # При межтомном копировании диагностический и временный файлы остаются
    # у рабочей базы. Учения по восстановлению используют локальный каталог.
    pending = re.compile(
        r"catalog-\d{8}-\d{6}(?:-\d{6}(?:-[a-f0-9]{32})?)?(?:\.people)?"
        r"(?:\.sqlite3\.staging|\.rejected)(?:-wal|-shm|-journal)?\Z")
    drill = re.compile(r"restore-drill(?:-[a-z0-9_]{8})?\.sqlite3(?:-wal|-shm|-journal)?\Z")
    for parent, names in ((config.storage.database.parent, pending),
                          (config.storage.root / "drill", drill)):
        try:
            with os.scandir(paths.extended(parent)) as entries:
                for entry in entries:
                    if names.fullmatch(entry.name):
                        items.append(Location("рабочая копия каталога", str(parent / entry.name),
                                              "file", DATABASE_CONTENTS, True))
        except FileNotFoundError:
            continue
        except OSError as exc:
            items.append(Location("поиск рабочих копий", str(parent), "file",
                                  DATABASE_CONTENTS, True, wipeable=False,
                                  failures=[(str(parent), str(exc))]))

    # Карта. Ни тайл, ни контейнер не содержат фотографий, но их набор — это
    # перечень областей, которые человек открывал; для передачи машины это тот
    # же личный след, что и список папок.
    if config.map.cache is not None:
        items.append(Location(
            "[map].cache", str(config.map.cache), "tree",
            "тайлы просмотренных областей карты", True))
    if config.map.pack is not None:
        items.append(Location(
            "[map].pack", str(config.map.pack), "file",
            "офлайн-пакет подложки: те же просмотренные области одним файлом",
            True))
        items.append(Location(
            "[map].pack.part", str(config.map.pack) + ".part", "file",
            "незавершённый контейнер просмотренных областей карты", True))
    index = config_mod.pack_index(config)
    items.append(Location(
        "map-pack.sqlite3", str(index), "sqlite",
        "оглавление офлайн-пакета карты: координаты тайлов и смещения", True))
    items.append(Location(
        "map-pack.sqlite3.part", str(index) + ".part", "sqlite",
        "рабочий индекс офлайн-пакета карты и его журналы", True))

    if config.trash.enabled:
        # Корзина появилась вместе с удалением файлов (этап 2) и стала новым
        # местом хранения личных данных — причём единственным, где лежат сами
        # оригиналы, а не производные от них.
        items.append(Location(
            "[trash].path", str(config.trash.path / config.archive_id), "tree",
            "оригиналы удалённых фотографий целиком, до photoorg trash purge",
            True, wipeable=False))
        # Копии, снятые перед записью метаданных (этап 4). Второе место, где
        # лежат сами фотографии, и по той же причине неуничтожаемое походя:
        # откат записи без исходного файла обратимостью не является.
        items.append(Location(
            "[trash].path/exif-backup",
            str(config.trash.path / config.archive_id / "exif-backup"), "tree",
            "копии оригиналов до записи EXIF, нужны для photoorg exif rollback",
            True, wipeable=False))

    # Временные архивы чужих папок (этап 6): их индексы лежат в проекте и
    # содержат чужие пути, а после детекции — чужую биометрию.
    from . import scratch  # noqa: PLC0415 — цикл импорта

    for entry in scratch.entries(config.project_root):
        items.append(Location(
            f"scratch/{entry.id}", str(entry.root), "tree",
            f"индекс временного архива папки {entry.folder}", True))
    return items


def measure(location: Location, *, exclude: frozenset[str] = frozenset()) -> Location:
    """Заполняет фактическое состояние места хранения. Ничего не меняет."""
    target = paths.extended(location.path)
    if location.kind in ("file", "sqlite"):
        for name in _files_of(location):
            path = paths.extended(name)
            if exclude and paths.path_key(path) in exclude:
                continue
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                location.failures.append((name, str(exc)))
                continue
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                continue
            location.exists = True
            location.files += 1
            location.bytes += info.st_size
        return location

    for directory, files in purge.walk_tree(target, location.failures):
        location.exists = True
        for name in files:
            child = os.path.join(directory, name)
            if exclude and paths.path_key(child) in exclude:
                continue
            location.files += 1
            try:
                location.bytes += os.lstat(child).st_size
            except OSError as exc:
                location.failures.append((child, str(exc)))
    return location


def inventory(config) -> list[Location]:
    """Карта мест хранения с измеренным состоянием каждого."""
    return [measure(item) for item in personal_locations(config)]


def _wipe_file(target: str, result: WipeResult, *, dry_run: bool) -> None:
    try:
        os.lstat(paths.extended(target))
    except FileNotFoundError:
        return
    except OSError as exc:
        result.failed.append((target, str(exc)))
        return
    result.requested += 1
    if dry_run:
        return
    reason = purge.remove_file(paths.extended(target))
    if reason is None:
        result.removed += 1
    else:
        result.failed.append((target, reason))


def archive_configs(space, *, current=None) -> list:
    """Конфигурации всех архивов пространства.

    Нечитаемый архив — отказ, а не пропуск. «Не смогли посмотреть» и «там
    ничего нет» дают одинаковый вид отчёта и противоположный смысл, а команда
    про передачу машины обязана либо уничтожить всё, либо сказать, чего она не
    видела.
    """
    found = []
    for entry in space.archives:
        try:
            found.append(current if current and current.archive_id == entry.id
                         else entry.load(space.root))
        except (ConfigError, OSError, ValueError) as exc:
            raise purge.PurgeError(
                f"архив {entry.id!r} прочитать не удалось: {exc}. Пока хотя бы "
                "один архив не прочитан, машина не может считаться очищенной — "
                "исправьте конфигурацию и повторите.") from exc
    return found


def space_locations(space, configs=None) -> list[Location]:
    """Карта хранения всего рабочего пространства, а не одного архива.

    Область команды называется `--machine`, и строить её от одного `Config`
    значило бы обещать машину, а уничтожать архив. Сюда входит общий справочник
    людей — единственный владелец имён, годов рождения и эталонов лиц, — и
    каждый архив пространства со своими контейнерами.

    Совпавшие пути схлопываются: временные архивы (`scratch`) перечисляются и
    как места хранения внутри проекта, и как отдельные архивы пространства, и
    считать их дважды означало бы удваивать объём в отчёте.
    """
    items = [Location(
        "photoorg.directory", str(space.directory), "sqlite",
        "имена, псевдонимы, годы рождения и эталоны лиц — биометрия", True)]
    items.append(Location("stoplist.txt", str(space.root / "data" / "stoplist.txt"),
                          "file", "имена для барьера приватности Git", True))
    items.append(Location("web-sessions.sqlite3", str(space.sessions), "sqlite",
                          "сроки и обезличенные идентификаторы входов", True))
    settings = [space.root / "config.toml", space.root / "photoorg.toml",
                *sorted(space.root.glob("config-*.toml")),
                *(entry.config_path for entry in space.archives if entry.config_path)]
    items += [Location("локальная конфигурация", str(path), "file",
                       "рабочие пути, имена хостов и настройки доступа",
                       True, wipeable=False) for path in settings]
    for config in (configs if configs is not None else archive_configs(space)):
        for item in personal_locations(config):
            items.append(replace(item, name=f"архив {config.archive_id}: {item.name}"))

    return dedupe_locations(items)


def dedupe_locations(items: list[Location]) -> list[Location]:
    """Схлопывает места, совпавшие по пути. Правило совпадения — платформенное.

    Отдельной функцией, потому что это и есть проверяемое утверждение: на Linux
    `/data/A` и `/data/a` — два каталога, а безусловный `.lower()` объявлял их
    одним. Wipe тогда обходил только первый и сообщал об успехе при оставшейся
    во втором биометрии.
    """
    unique: list[Location] = []
    seen: set[str] = set()
    for item in items:
        key = paths.path_key(item.path)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def space_inventory(space, configs=None) -> list[Location]:
    """Карта пространства с измеренным состоянием каждого места."""
    return [measure(item) for item in space_locations(space, configs)]


def wipe_machine(space, *, dry_run: bool = False) -> WipeResult:
    """Уничтожение личных данных этой машины: все архивы и общий справочник.

    Вызывающая сторона обязана держать writer-lock **каждого** архива и не
    иметь открытых соединений с базами: удалять файл, в который кто-то пишет,
    бессмысленно.
    """
    result = WipeResult(dry_run=dry_run)
    from . import scratch  # noqa: PLC0415

    try:
        temporary = scratch.inspect_for_wipe(space.root)
    except scratch.ScratchError as exc:
        raise purge.PurgeError(str(exc)) from exc
    known = {entry.id for entry in space.archives if entry.scratch}
    if known != {entry.id for entry in temporary if not entry.closing}:
        raise purge.PurgeError("Временные архивы изменились или их идентификаторы заняты")
    configs = archive_configs(space)
    # Настроенный, но недоступный каталог превью — отказ: молчаливый пропуск
    # оставил бы уменьшенные копии фотографий на сервере навсегда.
    for config in configs:
        purge.preview_root_check(config)

    protected = [config.archive.path for config in configs]
    protected.extend(config.trash.path for config in configs if config.trash.enabled)
    locations = space_locations(space, configs)
    try:
        for location in locations:
            if location.wipeable:
                config_mod.check_cleanup_target(location.name, location.path, protected)
    except ConfigError as exc:
        raise purge.PurgeError(str(exc)) from exc

    if not dry_run:
        applog.detach_file_handlers()

    locks = [directory_mod.lock_path(space.directory), space.directory.with_name("person-forget.lock"),
             *(config.storage.lock_file for config in configs)]
    controls = [path for item in temporary for path in (
        item.config_path, item.root / (scratch.CLOSING if item.closing else scratch.MARKER))]
    # Метаданные временного архива позволяют безопасно повторить уборку.
    # Сам архив закроется обычной командой после освобождения всех замков.
    exclude = frozenset(paths.path_key(path) for path in [*locks, *controls])
    result.scratch_ids = [item.id for item in temporary]
    for location in locations:
        result.failed.extend(location.failures)
        if not location.wipeable:
            continue
        if location.kind == "tree":
            outcome = purge.clear_tree(location.path, dry_run, exclude=exclude)
            result.requested += outcome.requested
            result.removed += outcome.removed
            result.failed.extend(outcome.failed)
            continue
        for target in _files_of(location):
            if paths.path_key(target) not in exclude:
                _wipe_file(target, result, dry_run=dry_run)

    # Отдельная проверка после удаления: отчёт об успехе должен опираться на
    # фактическое состояние файловой системы, а не на то, что операция не
    # вернула ошибку. Перечень тот же — но теперь он полон, и в этом вся
    # разница: раньше проверялся тот же неполный список, которым удаляли.
    #
    # В `dry_run` проверка тоже нужна, хотя ничего не удалялось: корзину она не
    # трогает, а без неё отчёт-репетиция объявлял корзину пустой, ни разу её не
    # измерив (FINDINGS, 2026-09-19). Остатки в `leftovers` при этом не
    # собираются: там «не удалилось», а в репетиции не удалялось ничего.
    remaining_trash: list[Location] = []
    for item in space_locations(space, configs):
        location = measure(item, exclude=exclude)
        result.failed.extend(failure for failure in location.failures
                             if failure not in result.failed)
        if not (location.exists and location.files):
            continue
        if not location.wipeable:
            remaining_trash.append(location)
            if location.name == "локальная конфигурация":
                result.checklist.append(f"Проверить и убрать личные настройки: {location.path}")
        elif not dry_run:
            result.leftovers.append((location.name, location.path,
                                     location.files))

    for config in configs:
        root = root_of_trash(config) if config.trash.enabled else None
        mine = [item for item in remaining_trash
                if root and (paths.same_path(item.path, root)
                             or paths.is_within(item.path, root))]
        result.checklist.extend(trash_notices(config, mine))
        for notice in purge.replica_notices(config):
            if notice not in result.checklist:
                result.checklist.append(notice)
    return result


def trash_notices(config, remaining: list[Location]) -> list[str]:
    """Что сказать о корзине при подготовке машины к передаче.

    Корзина не очищается вместе с остальным намеренно. Всё прочее в списке мест
    — производные: миниатюры, превью, эмбеддинги, копии базы; они пересчитываются
    из оригиналов. В корзине лежат сами оригиналы, и второго экземпляра у них
    нет. Уничтожение того, что человек ещё может вернуть, не должно быть
    побочным следствием команды про эту машину — тем более что корзина лежит на
    томе архива, то есть вообще не на ней.
    """
    if not config.trash.enabled:
        return []
    if not remaining:
        return [f"корзина {root_of_trash(config)} пуста"]
    # Складываются только верхние места: `[trash].path/exif-backup` лежит внутри
    # `[trash].path`, обход корня уже посчитал его файлы, и простая сумма делала
    # корзину вдвое тяжелее, чем она есть (FINDINGS, 2026-09-20).
    top = [item for item in remaining
           if not any(other is not item and paths.is_within(item.path, other.path)
                      for other in remaining)]
    total = sum(item.files for item in top)
    return [
        f"корзина {remaining[0].path}: {total} файлов остались на месте. Это "
        "оригиналы фотографий, и другого их экземпляра нет — команда про эту "
        "машину не уничтожает то, что лежит на томе архива и может быть "
        "возвращено. Уничтожить окончательно: photoorg trash purge --all",
    ]


def root_of_trash(config) -> str:
    return str(config.trash.path / config.archive_id)


# --- карта хранения по человеку ---------------------------------------------

@dataclass
class PersonPlace:
    """Одно место, где лежат данные конкретного человека и откуда их можно
    убрать точечно. То, где он есть, но адресовать его нечем, живёт отдельным
    списком: смешав их, карта обещала бы удаление там, где возможно только
    уничтожение целиком.
    """
    where: str
    what: str
    count: int
    biometric: bool = False
    #: Обязано ли это место опустеть после `person forget`. Ложь стоит у двух
    #: журналов: они и есть запись о выполненном удалении, их содержимое при
    #: удалении обезличивается, а сами строки остаются намеренно. Считать их
    #: остатком значило бы объявлять каждое успешное удаление невыполненным.
    residue: bool = True
    note: str = ""


@dataclass
class PersonMap:
    person_id: int
    #: Псевдоним, а не имя: карту печатают и сохраняют, а раздел 7 PLAN.md
    #: запрещает настоящие имена в отчётах. Пусто, если человека уже нет.
    alias: str | None
    known: bool
    places: list[PersonPlace] = field(default_factory=list)
    #: Места, где человек присутствует, но адресовать его там нечем.
    unaddressable: list[str] = field(default_factory=list)
    #: Архивы, которые прочитать не удалось. Молчать о них нельзя: «ноль
    #: записей» и «не смогли посмотреть» — разные ответы.
    unreadable: list[str] = field(default_factory=list)
    checked_archives: dict[str, str] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(item.count for item in self.places)

    @property
    def biometric(self) -> int:
        return sum(item.count for item in self.places if item.biometric)

    @property
    def residue(self) -> int:
        """Сколько должно быть нулём после удаления. Журналы сюда не входят."""
        return sum(item.count for item in self.places if item.residue)


#: Что о человеке считается в одной архивной базе: описание, запрос, биометрия
#: ли это, обязано ли место опустеть после удаления, примечание. Порядок — от
#: решений человека к производным: сверху то, что он делал сам, снизу то, что
#: посчитала машина.
_ARCHIVE_COUNTS = (
    ("проекция справочника: имя, псевдоним, год рождения",
     "SELECT COUNT(*) FROM people WHERE id = ?", False, True, ""),
    ("решений о лицах (подтверждения и отказы)",
     "SELECT COUNT(*) FROM face_assignments WHERE person_id = ?", False, True, ""),
    ("эталонов лица",
     "SELECT COUNT(*) FROM person_prototypes WHERE person_id = ?", True, True, ""),
    ("эмбеддингов подтверждённых лиц",
     "SELECT COUNT(*) FROM face_embeddings e JOIN face_assignments a "
     "ON a.face_id = e.face_id WHERE a.person_id = ? AND a.status = 'confirmed'",
     True, True, ""),
    ("вырезок лиц на диске",
     "SELECT COUNT(*) FROM face_detections d JOIN face_assignments a "
     "ON a.face_id = d.id WHERE a.person_id = ? AND a.status = 'confirmed' "
     "AND d.crop_key IS NOT NULL", True, True, ""),
    ("векторов в кэше справочника",
     "SELECT COUNT(*) FROM directory_prototype_cache WHERE person_id = ?",
     True, True, ""),
    ("предположений о нём",
     "SELECT COUNT(*) FROM face_suggestions WHERE person_id = ?", False, True, ""),
    ("упоминаний в семейных историях",
     "SELECT COUNT(*) FROM story_item_people WHERE person_id = ?", False, True, ""),
    ("снимков отмены решений",
     "SELECT COUNT(*) FROM face_assignment_undo WHERE person_id = ?1 OR person_key = ?1",
     False, True, ""),
    ("связей с лицом в журнале решений",
     "SELECT COUNT(*) FROM audit_log WHERE object_type = 'face' AND "
     "((action = 'face-confirm' AND new_value = CAST(?1 AS TEXT)) "
     "OR (action = 'face-reject' AND old_value = CAST(?1 AS TEXT)))", False, True, ""),
    ("кадров с его лицом в корзине",
     "SELECT COUNT(DISTINCT f.id) FROM media_files f "
     "JOIN face_detections d ON d.media_id = f.id "
     "JOIN face_assignments a ON a.face_id = d.id "
     "WHERE a.person_id = ? AND a.status = 'confirmed' AND f.state = 'deleted'",
     False, True, ""),
    ("записей в журнале решений",
     "SELECT COUNT(*) FROM audit_log WHERE object_type = 'person' "
     "AND object_id = ?", False, False,
     "остаются после удаления обезличенными: имя и псевдоним из них сняты, "
     "строки сохранены — журнал решений человека не переписывается задним числом"),
)

#: Места, где человек есть, но адресовать его нечем. Перечисляются всегда —
#: молчание здесь означало бы, что после `person forget` не осталось ничего.
UNADDRESSABLE = (
    "матрица эмбеддингов [storage].cache/embeddings — собирается по всем лицам "
    "сразу, одного человека из неё не вынуть; уничтожается целиком",
    "миниатюры и превью кадров, где он снят, — адресуются кадром, а не человеком",
    "выгрузки [storage].exports и отчёты [storage].reports, сделанные раньше",
    "резервные копии базы [backup].path — прежнее состояние целиком",
    "кэш браузера, в котором открывался интерфейс",
)


def _count(conn: sqlite3.Connection, query: str, person_id: int) -> int:
    return int(conn.execute(query, (person_id,)).fetchone()[0])


def archive_identity(config) -> str:
    """Привязка квитанции к каталогу и кэшу без раскрытия путей."""
    return _fingerprint({key: paths.path_key(config_mod.resolved_path(value))
                         for key, value in (("root", config.archive.path),
                                            ("database", config.storage.database),
                                            ("cache", config.storage.cache))})


def person_catalog_exists(config) -> bool:
    path = config.storage.database
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise OSError(f"{path}: путь каталога не указывает на обычный файл")
    return True


def _archive_places(conn, config, person_id: int) -> list[PersonPlace]:
    place = f"архив {config.archive_id}"
    items = [PersonPlace(place, what, _count(conn, query, person_id),
                         biometric=biometric, residue=residue, note=note)
             for what, query, biometric, residue, note in _ARCHIVE_COUNTS]
    items.append(PersonPlace(place, "необработанных удалений вырезок лиц",
                             pending_face_crops(conn), biometric=True,
                             note="Ключи очереди не содержат идентификаторов людей."))
    items.append(PersonPlace(place, "контейнеров с непроверенными остатками вырезок лиц",
                             crop_pack_residue(config), biometric=True,
                             note="В удалённых сегментах нельзя определить принадлежность человеку."))
    return items


def pending_face_crops(conn) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM cache_deletions WHERE kind = 'face-crops'")
               .fetchone()[0])


def crop_pack_residue(config) -> int:
    """Сверяет индекс с физическими файлами, включая потерянный индекс и хвосты."""
    root = Path(paths.extended(packstore.packs_root(config.storage.cache)))
    kind = cache.KIND_FACE_CROPS
    try:
        listing = os.scandir(root)
    except FileNotFoundError:
        packs = {}
    else:
        with listing as files:
            packs = {file.name: file.stat().st_size for file in files
                     if file.name.startswith(f"{kind}-") and file.name.endswith(".pack")}
    index = packstore.index_path(config)
    try:
        index.stat()
    except FileNotFoundError:
        return len(packs)
    handle = db.connect(index, read_only=True)
    try:
        registered = {f"{kind}-{number:04d}.pack": live
                      for number, live in handle.execute(
                          "SELECT number, live FROM pack_files WHERE kind = ?", (kind,))}
    finally:
        handle.close()
    return sum(name not in registered or actual > registered[name]
               for name, actual in packs.items())


def archive_person_remains(config, person_id: int) -> bool:
    conn = db.connect(config.storage.database, read_only=True)
    try:
        return any(place.residue and place.count
                   for place in _archive_places(conn, config, person_id))
    finally:
        conn.close()


def person_map(space, person_id: int) -> PersonMap:
    """Где лежат данные человека — по всему рабочему пространству.

    Работает и когда человека уже нет: счётчики берутся по идентификатору, а не
    по строке справочника. Именно это делает карту пригодной для проверки после
    удаления — иначе «человека нет» отвечало бы на вопрос «остатков нет».
    """
    found = PersonMap(person_id=person_id, alias=None, known=False)
    # Справочник читается под тем же перехватом, что и архивные базы ниже: его
    # схема тоже бывает старше приложения, и без перехвата такой отказ ронял всю
    # карту вместо честного «не смогли посмотреть» (FINDINGS, 2026-09-20).
    try:
        handle = directory_mod.connect(space.directory, read_only=True)
    except sqlite3.Error as exc:
        found.unreadable.append(f"справочник: {exc}")
    else:
        try:
            row = directory_mod.person(handle, person_id)
            found.alias = row["alias"] if row else None
            found.known = row is not None
            if row is not None:
                found.places.append(PersonPlace(
                    "справочник", "запись человека: имя, псевдоним, год рождения", 1))
            found.places.append(PersonPlace(
                "справочник", "эталонов лица (векторы)",
                _count(handle, "SELECT COUNT(*) FROM directory_prototypes "
                               "WHERE person_id = ?", person_id), biometric=True))
            found.places.append(PersonPlace(
                "справочник", "записей в журнале удаления",
                _count(handle, "SELECT COUNT(*) FROM forget_outbox WHERE person_id = ?",
                       person_id),
                residue=False,
                note="это и есть запись о выполненном удалении: перечень мест и "
                     "состояние каждого. Стереть её значило бы лишить удаление "
                     "доказательства"))
        except sqlite3.Error as exc:
            found.unreadable.append(f"справочник: {exc}")
        finally:
            handle.close()

    for entry in space.archives:
        try:
            config = entry.load(space.root)
            identity = archive_identity(config)
            if person_catalog_exists(config):
                conn = db.connect(config.storage.database, read_only=True)
                try:
                    found.places.extend(_archive_places(conn, config, person_id))
                finally:
                    conn.close()
            found.checked_archives[entry.id] = identity
        except (ConfigError, OSError, ValueError, sqlite3.Error) as exc:
            found.unreadable.append(f"{entry.id}: {exc}")

    found.unaddressable = list(UNADDRESSABLE)
    return found


# --- квитанция удаления ------------------------------------------------------

RECEIPT_VERSION = 1


def _fingerprint(body: dict) -> str:
    """Отпечаток тела квитанции. Ключи сортируются — иначе он зависел бы от
    порядка вставки, то есть от версии интерпретатора, а не от содержимого."""
    text = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def receipt(*, person_id: int, alias: str, totals: dict, targets: list,
            external: list[str], measured_at: str | None = None,
            archives: dict[str, str] | None = None, previous: dict | None = None) -> dict:
    """Квитанция об удалении человека.

    Ни лиц, ни координат, ни настоящего имени: только счётчики, идентификаторы
    мест и отпечаток. Псевдоним оставлен намеренно — раздел 7 PLAN.md разрешает
    его в отчётах, а без него квитанцию не сопоставить с журналом удаления, и
    доказательством она быть перестаёт.

    `measured_at` отличается от `created_at`, когда квитанция перевыпущена после
    ручного закрытия внешней реплики: счётчики удалённого измерялись один раз, и
    подставлять к ним свежее время значило бы датировать измерение задним числом.
    При отсутствии счётчиков и даты измерения `measured_at` остаётся пустым.
    """
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    body = {
        "version": RECEIPT_VERSION,
        "kind": "person-forget",
        "person_id": person_id,
        "alias": alias,
        "created_at": now,
        "measured_at": measured_at or (now if totals else None),
        "removed": dict(sorted(totals.items())),
        "places": [
            {"target": item.target, "kind": item.kind, "state": item.state,
             # `human` означает «подтверждено человеком», а не «проверено
             # приложением», и это записано в самой квитанции, а не в инструкции
             # рядом с ней.
             "confirmed_by": "человеком" if item.kind == "human" else "проверкой",
             "detail": item.detail if item.target != "directory" else None}
            for item in targets],
        "external": list(external),
    }
    if archives is not None:
        body["archives"] = archives
    if previous is not None:
        body["previous_receipt"] = previous["fingerprint"]
        body["removed_since_previous"] = {
            key: max(0, value - previous["removed"].get(key, 0))
            for key, value in totals.items()}
    return {**body, "fingerprint": _fingerprint(body)}


def write_receipt(config, payload: dict) -> Path:
    """Кладёт квитанцию в отчёты. Имя содержит псевдоним и время — не имя.

    Запись атомарная. Квитанция — документ-доказательство с отпечатком своего же
    тела, а прямая запись оставляла при обрыве файл, у которого отпечаток не
    сходится с содержимым: `latest_receipt` такие пропускает молча, и последнее
    целое доказательство исчезало из выборки без всякого признака (FINDINGS,
    2026-09-20). Временный файл — в том же каталоге, иначе `os.replace` не
    атомарен: он переехал бы через границу тома.
    """
    root = Path(config.storage.reports)
    stamp = payload["created_at"].replace(":", "").replace("-", "")[:15]
    # Псевдоним — свободный ввод (`person add --alias`, пакет восстановления), и
    # в имя файла он идёт только безопасными знаками: `/` и `..` уводили
    # квитанцию из отчётов, `:` на NTFS — в альтернативный поток, `?` давал
    # отказ ОС уже после удаления (FINDINGS, 2026-10-25). Поиск это не задевает:
    # `latest_receipt` узнаёт человека по содержимому, а псевдоним в теле цел.
    safe_alias = re.sub(r"[^\w-]", "_", payload["alias"])
    target = root / (f"forget-receipt-{safe_alias[:40]}-{stamp}-"
                     f"{payload['person_id']}-{uuid.uuid4().hex}.json")
    return fileops.publish_text(target, json.dumps(payload, ensure_ascii=False, indent=2),
                                durable=True)


def latest_receipt(config, person_id: int) -> dict | None:
    """Последняя целая квитанция этого человека.

    Нужна там, где удаление дозакрывается человеком: счётчики удалённого
    измерялись один раз — в момент технического удаления, — и выдумывать их
    заново при перевыпуске нельзя. Повреждённые файлы пропускаются молча: это
    поиск, а не проверка.
    """
    best = best_created = None
    root = Path(config.storage.reports)
    for path in sorted(root.glob("forget-receipt-*.json")):
        try:
            payload = read_receipt(path)
            created = datetime.fromisoformat(payload["created_at"])
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
        except (OSError, KeyError, TypeError, ValueError, purge.PurgeError):
            continue
        if payload.get("person_id") != person_id:
            continue
        if best_created is None or created >= best_created:
            best = payload
            best_created = created
    return best


def read_receipt(path: str | Path) -> dict:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except ValueError as exc:
        raise purge.PurgeError(f"{path}: не удалось прочитать JSON квитанции: {exc}") from exc
    if not isinstance(payload, dict):
        raise purge.PurgeError(f"{path}: ожидался объект квитанции")
    stored = payload.get("fingerprint")
    body = {key: value for key, value in payload.items() if key != "fingerprint"}
    if stored != _fingerprint(body):
        raise purge.PurgeError(
            f"{path}: отпечаток не совпадает с содержимым. Квитанция изменена "
            "после выпуска и доказательством больше не является.")
    places = payload.get("places")
    archives = payload.get("archives", {})
    removed = payload.get("removed")
    if (payload.get("version") != RECEIPT_VERSION
            or type(payload.get("person_id")) is not int
            or any(not isinstance(payload.get(key), str) for key in ("alias", "created_at"))
            or not isinstance(archives, dict)
            or not isinstance(removed, dict)
            or any(type(value) is not int or value < 0 for value in removed.values())
            or not isinstance(places, list)
            or any(not isinstance(item, dict) or not isinstance(item.get("target"), str)
                   for item in places)):
        raise purge.PurgeError(f"{path}: неподдерживаемая структура квитанции")
    return payload


def verify_receipt(space, payload: dict) -> PersonMap:
    """Повторный обход тех же мест: не вернулось ли удалённое обратно.

    Архив живёт под Syncthing и Resilio, а справочник и кэши лежат в `data/`,
    которое тоже синхронизируется. Реплика, поднявшаяся через час после
    удаления, возвращает файлы молча, и единственный способ это заметить —
    посчитать заново.
    """
    if payload.get("kind") != "person-forget":
        raise purge.PurgeError(
            f"квитанция вида {payload.get('kind')!r} этой проверке не подлежит")
    found = person_map(space, int(payload["person_id"]))
    archives = payload.get("archives", {})
    targets = {item["target"].split(":", 1)[1] for item in payload.get("places", [])
               if item["target"].startswith(("archive:", "cache:"))}
    for archive_id in sorted(targets):
        checked = found.checked_archives.get(archive_id)
        if checked is None:
            found.unreadable.append(f"{archive_id}: архив из квитанции не проверен")
        elif checked != archives.get(archive_id):
            found.unreadable.append(f"{archive_id}: принадлежность архива из квитанции "
                                    "не подтверждена")
    return found
