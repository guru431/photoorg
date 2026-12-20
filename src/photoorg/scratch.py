r"""Произвольная папка как временный архив (этап 6 плана дашборда).

Сценарий один и понятный: принесли флешку или чужой каталог, надо посмотреть,
что там, и понять, чего из этого в архиве ещё нет. Соблазн — научить конвейер
работать «по любому пути»: добавить параметр в `Walker`, потом в дедупликацию,
потом в детекцию лиц. Это десять мест и потерянный инвариант.

Здесь сделано иначе: **папка становится ещё одним архивом рабочего
пространства**, только временным. У неё свой `config.toml`, своя база, свой
`catalog.lock`, свой корень в `archive_roots` и своя проверка серийника тома.
Ни строки в конвейере менять не нужно, доступен он весь, а люди узнаются из
общего справочника — то есть ровно то, ради чего сценарий и заводился.

Две проверки, без которых временный архив опасен:

* **папка не внутри уже зарегистрированного архива и не содержит его.** Иначе
  один и тот же файл оказался бы в двух базах под разными идентификаторами, и
  «удалить копию» означало бы удалить оригинал;
* **закрытие уносит только производное.** `scratch close` удаляет временную базу
  и её кэш; сама папка не трогается никогда — приложение пришло посмотреть, а не
  распоряжаться.
"""

from __future__ import annotations

import json
import re
import shutil
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from . import locking, paths
from .config import ARCHIVE_ID, ConfigError, check_writable_target
from .review import ReviewError

#: Каталог временных архивов внутри проекта. Не в `[storage].root`: временный
#: архив — это отдельная конфигурация, и лежать она должна там, где рабочее
#: пространство её найдёт, не читая ничьих настроек.
SCRATCH_DIR = "scratch"
MARKER = "scratch.json"
CLOSING = "scratch.closing.json"

_SLUG = re.compile(r"[^a-z0-9_-]+")


class ScratchError(ReviewError):
    """Временный архив открыть или закрыть нельзя."""


@dataclass(frozen=True)
class Scratch:
    id: str
    folder: str
    config_path: Path
    root: Path
    created_at: str
    closing: bool = False

    @property
    def title(self) -> str:
        return f"{folder_name(self.folder) or self.id} (временный)"


def root_for(project_root: Path) -> Path:
    return Path(project_root) / SCRATCH_DIR


def folder_name(folder: str) -> str:
    """Последний каталог пути, независимо от платформы.

    Разделитель приводится к прямому слэшу и разбирается `PurePosixPath`, а не
    `Path`: на debian `Path('a\\b\\c').name` — это вся строка, и в имя архива и
    в его адрес уезжал бы путь целиком, а архив живёт как раз на UNC-шаре с
    обратными слэшами (FINDINGS, 2026-09-20).
    """
    return PurePosixPath(str(folder).replace("\\", "/").rstrip("/")).name


def slug_of(folder: str) -> str:
    """Идентификатор из имени папки. Не путь целиком: он уходит в адрес страницы."""
    name = folder_name(folder).lower()
    # Транслитерация не нужна: идентификатор виден в адресе, а имя папки
    # человек видит в заголовке. Достаточно оставить то, что разрешено.
    value = _SLUG.sub("-", name).strip("-")[:24]
    return f"s-{value}" if value else "s-folder"


def entries(project_root: Path) -> list[Scratch]:
    """Открытые временные архивы. Источник — файлы на диске, а не реестр.

    Реестр рядом с ними означал бы третье место, где хранится одно и то же, и
    первое, что разошлось бы с действительностью после ручного удаления папки.
    """
    found: list[Scratch] = []
    base = root_for(project_root)
    if not base.is_dir():
        return found
    for marker in sorted(base.glob(f"*/{MARKER}")):
        try:
            found.append(_describe(marker.parent, require_config=True))
        except (OSError, ValueError, ScratchError):
            continue
    return found


def _describe(root: Path, *, require_config: bool, marker_name: str = MARKER) -> Scratch:
    marker = root / marker_name
    config = root / "config.toml"
    if (root.is_symlink() or root.is_junction() or marker.is_symlink()
            or config.is_symlink()):
        raise ScratchError(f"{root}: временный архив ссылается на другое место")
    data = json.loads(marker.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or data.get("kind", "scratch") != "scratch"
            or data.get("id") != root.name or not ARCHIVE_ID.fullmatch(root.name)
            or not isinstance(data.get("folder"), str) or not data["folder"]):
        raise ScratchError(f"{marker}: не подтверждён владелец временного каталога")
    if require_config and not config.is_file():
        raise ScratchError(f"{config}: конфигурация временного архива отсутствует")
    return Scratch(root.name, data["folder"], config, root, str(data.get("created_at") or ""),
                   closing=marker_name == CLOSING)


def inspect_for_wipe(project_root: Path) -> list[Scratch]:
    """Перечисляет и известные, и повреждённые места до удаления данных."""
    base = root_for(project_root)
    try:
        if base.is_symlink() or base.is_junction():
            raise ScratchError(f"{base}: каталог временных архивов подменён ссылкой")
        children = sorted(base.iterdir())
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ScratchError(f"{base}: не удалось прочитать временные архивы: {exc}") from exc
    found = []
    for child in children:
        try:
            if not child.is_symlink() and not child.is_junction() and child.is_dir():
                remaining = set(child.iterdir())
                if not remaining:
                    continue
                if child / CLOSING in remaining:
                    entry = _describe(child, require_config=False, marker_name=CLOSING)
                    data = child / "data"
                    config = child / "config.toml"
                    lock = data / "catalog.lock"
                    if (remaining <= {child / CLOSING, config, data}
                            and (config not in remaining or config.is_file())
                            and (data not in remaining or (
                                not data.is_symlink() and not data.is_junction()
                                and all(path == lock and path.is_file() and not path.is_symlink()
                                        for path in data.iterdir())))):
                        found.append(entry)
                        continue
            found.append(_describe(child, require_config=True))
        except (OSError, ValueError, ScratchError) as exc:
            raise ScratchError(f"{child}: неполное описание временного архива: {exc}") from exc
    return found


def _conflicts(folder: str, other: str) -> bool:
    """Пересекаются ли два дерева. Вложенность в любую сторону — конфликт."""
    return paths.is_within(folder, other) or paths.is_within(other, folder)


def _toml_text(value: str) -> str:
    r"""Значение для строки TOML в кавычках.

    Экранируются обратный слэш, кавычка и управляющие символы. Одних слэшей не
    хватало: кавычка в имени каталога законна на обеих платформах, она разрывала
    строку, и остаток пути становился произвольными ключами сгенерированной
    конфигурации (FINDINGS, 2026-08-15). Перевод строки в имени каталога (POSIX
    его допускает) кончался тем же.
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return "".join(char if " " <= char != "\x7f" else f"\\u{ord(char):04X}"
                   for char in escaped)


CONFIG_TEMPLATE = """# Временный архив photoorg: {folder}
# Создан {created_at} командой `photoorg scratch open`.
# Файл существует ради одного: у папки должен быть свой индекс, свой lock и
# свой корень, а не режим «работать по чужому пути» внутри основного архива.

[archive]
path  = "{folder_escaped}"
id    = "{archive_id}"
title = "{title}"

[storage]
root     = "{storage}"
database = "{storage}/catalog.sqlite3"
cache    = "{storage}/cache"
models   = "{models}"
geodata  = "{geodata}"
exports  = "{storage}/exports"
reports  = "{storage}/reports"
logs     = "{storage}/logs"

[backup]
path = "{storage}/backup"
keep = 1

[tools]
exiftool_path = "{exiftool}"

[processing]
offline     = true
io_workers  = {io_workers}
cpu_workers = {cpu_workers}
"""


def open_folder(config, workspace, folder: str, *,
                archive_id: str | None = None) -> Scratch:
    """Заводит временный архив на папке. Базу не создаёт — это делает `init`.

    `config` берётся у основного архива: у временного те же модели, тот же
    ExifTool и та же параллельность. Копировать эти пути человеку заново значило
    бы заводить второе место, где они могут разойтись.
    """
    resolved = paths.normalize(paths.resolve_drive(folder))
    if not Path(paths.extended(resolved)).is_dir():
        raise ScratchError(f"Папки нет или это не каталог: {resolved}")

    for entry in workspace.archives:
        other = entry.load(workspace.root).archive.path
        if _conflicts(resolved, other):
            raise ScratchError(
                f"Папка {resolved} пересекается с архивом «{entry.id}» ({other}). "
                "Один файл в двух базах под разными идентификаторами означает, "
                "что «удалить копию» когда-нибудь удалит оригинал.")

    chosen = archive_id or slug_of(resolved)
    if not ARCHIVE_ID.fullmatch(chosen):
        raise ScratchError(
            f"Идентификатор {chosen!r} непригоден: строчные латинские буквы, "
            "цифры, дефис и подчёркивание, не длиннее 32 символов.")
    if chosen in workspace.ids:
        raise ScratchError(
            f"Идентификатор {chosen!r} уже занят архивом рабочего пространства. "
            "Укажите другой через --id.")

    root = root_for(workspace.root) / chosen
    # Каталог временного архива — такой же путь записи, как всё в реестре
    # `config.writable_paths`: приложение его создаёт, наполняет и удаляет
    # целиком (`scratch close` — это `rmtree`). Через `config.validate` он не
    # проходил вовсе, потому что в конфигурации его нет, и попасть внутрь архива
    # или в облачный каталог ему ничто не мешало (FINDINGS, 2026-08-30).
    try:
        check_writable_target(config, f"scratch/{chosen}", root)
    except ConfigError as exc:
        raise ScratchError(str(exc)) from exc
    if root.exists():
        raise ScratchError(
            f"Временный архив {chosen!r} уже открыт ({root}). Закройте его "
            "командой photoorg scratch close, если он больше не нужен.")
    root.mkdir(parents=True)

    created_at = datetime.now().isoformat(timespec="seconds")
    storage = f"{SCRATCH_DIR}/{chosen}/data"
    text = CONFIG_TEMPLATE.format(
        # В комментарии путь показывается как есть, но одной строкой: перенос
        # внутри имени каталога вывел бы остаток пути из-под знака комментария.
        folder=" ".join(resolved.split()),
        folder_escaped=_toml_text(resolved),
        created_at=created_at, archive_id=chosen,
        title=_toml_text(f"{folder_name(resolved) or chosen} (временный)"),
        storage=storage,
        models=_toml_text(str(config.storage.models)),
        geodata=_toml_text(str(config.storage.geodata)),
        exiftool=_toml_text(str(config.exiftool_path)),
        io_workers=config.processing.io_workers,
        cpu_workers=config.processing.cpu_workers)
    (root / "config.toml").write_text(text, encoding="utf-8", newline="\n")
    (root / MARKER).write_text(json.dumps({
        "id": chosen, "folder": resolved, "created_at": created_at,
        "kind": "scratch",
    }, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")

    return Scratch(id=chosen, folder=resolved, config_path=root / "config.toml",
                   root=root, created_at=created_at)


def _size_of(path: Path) -> int:
    """Размер файла для справки; исчезнувший файл весит ноль.

    Между `rglob` и `stat` файл вправе исчезнуть — `-wal` базы при закрытии
    соединения, временный файл синхронизатора, — и `FileNotFoundError` из
    справочного числа прерывал `close` до `rmtree`: временный архив оставался
    открытым (FINDINGS, 2026-09-26). Настоящий отказ доступа всё равно
    проявится в самом `rmtree`, так что здесь он ничего не прячет.
    """
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _remove_all_but(root: Path, keep: set[Path]) -> None:
    """Удаляет содержимое `root`, сохраняя файлы, необходимые для повтора."""
    for child in root.iterdir():
        if child in keep:
            continue
        # Даже каталог на пути к lock может быть подменён ссылкой. Рекурсия
        # должна удалять только дерево временного архива, а не её цель.
        if child.is_junction():
            child.rmdir()
        elif child.is_symlink():
            child.unlink()
        elif any(path.is_relative_to(child) for path in keep):
            _remove_all_but(child, keep)
        elif child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()


def close(project_root: Path, archive_id: str) -> dict:
    """Убирает временный архив: индекс, кэш и конфигурацию. Папку — никогда.

    Под `catalog.lock` самого временного архива, как любой его писатель. Без
    замка `rmtree` шёл по каталогу, в который пишет идущий этап: на Windows он
    удалял `config.toml`, падал на открытой базе, и остаток с кэшем вырезок лиц
    пропадал из `entries` — закрыть его второй раз было уже нечем
    (FINDINGS, 2026-09-26). Занятость — `LockBusy`, как у остальных писателей.
    Переименование маркера после удаления производных скрывает архив из
    списка, но сохраняет подтверждение владения для повторного `close`.
    Windows требует отпустить замок перед удалением его файла.
    """
    if not ARCHIVE_ID.fullmatch(archive_id):
        raise ScratchError(f"Временного архива {archive_id!r} нет")
    base = root_for(project_root)
    if base.is_symlink() or base.is_junction():
        raise ScratchError(f"{base}: каталог временных архивов подменён ссылкой")
    root = base / archive_id
    marker = root / MARKER
    closing = root / CLOSING
    try:
        marker_name = CLOSING if closing.exists(follow_symlinks=False) else MARKER
        entry = _describe(root, require_config=False, marker_name=marker_name)
    except FileNotFoundError as exc:
        if (not root.is_symlink() and not root.is_junction() and root.is_dir()
                and not any(root.iterdir())):
            root.rmdir()
            return {"id": archive_id, "folder": "", "bytes": 0}
        raise ScratchError(f"Временного архива {archive_id!r} нет") from exc
    except (OSError, ValueError) as exc:
        raise ScratchError(f"Временный архив {archive_id!r} не прочитан: {exc}") from exc
    # Конфигурация может ссылаться на уже отсоединённую флешку. Замок
    # определяется по фиксированной раскладке временного архива.
    lock_path = entry.root / "data" / "catalog.lock"
    # В подменённой папке замка нет данных этого временного архива. Убирается
    # сама ссылка, без открытия блокировки в её цели.
    if lock_path.parent.is_junction():
        lock_path.parent.rmdir()
    elif lock_path.parent.is_symlink():
        lock_path.parent.unlink()
    if lock_path.is_symlink():
        lock_path.unlink()
    with locking.WriterLock(lock_path, purpose="scratch close"):
        # Другой close мог успеть сменить стадию, пока мы получали замок.
        current = closing if closing.exists(follow_symlinks=False) else marker
        _describe(root, require_config=False, marker_name=current.name)
        size = sum(_size_of(path) for path in root.rglob("*") if path.is_file())
        _remove_all_but(root, {lock_path, entry.config_path, current})
        if current == marker:
            marker.rename(closing)
        entry.config_path.unlink(missing_ok=True)
    lock_path.unlink(missing_ok=True)
    with suppress(FileNotFoundError):
        lock_path.parent.rmdir()
    closing.unlink(missing_ok=True)
    with suppress(FileNotFoundError):
        root.rmdir()
    return {"id": archive_id, "folder": entry.folder, "bytes": size}


def workspace_entries(project_root: Path):
    """Временные архивы в виде записей рабочего пространства."""
    from .workspace import ArchiveEntry  # noqa: PLC0415 — цикл импорта

    return [ArchiveEntry(id=item.id, title=item.title,
                         config_path=item.config_path, scratch=True)
            for item in entries(project_root)]


def config_of(project_root: Path, archive_id: str):
    """Конфигурация временного архива по идентификатору."""
    from .config import load as load_config  # noqa: PLC0415

    for entry in entries(project_root):
        if entry.id == archive_id:
            return load_config(entry.config_path, project_root=project_root,
                               archive_id=entry.id, archive_title=entry.title)
    raise ConfigError(f"Временного архива {archive_id!r} нет")
