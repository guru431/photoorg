r"""Рабочее пространство: несколько архивов и один общий справочник людей.

Почему это отдельный модуль, а не расширение `Config`. `Config` описывает **один**
архив и намеренно заморожен: `Walker(config.archive.path)` вызывается из десяти
мест, и каждое берёт путь оттуда. Второй архив — это второй `Config`, вторая
база, второй `catalog.lock` и второй кэш, а не поле «список путей» внутри
первого. Тогда изоляция получается сама собой, без единой правки в конвейере.

Общим остаётся ровно одно — справочник людей (`photoorg.directory`). Он живёт
отдельным файлом и является владельцем записи: имя, псевдоним, год рождения и
прототипы существуют в одном месте, а в архивных базах лежат только назначения
и производный кэш векторов.

Отсутствие `photoorg.toml` не ошибка: рабочее пространство синтезируется из
единственного `config.toml`. Проект, у которого архив один, продолжает работать
без единой новой строки конфигурации.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import paths
from .config import (ARCHIVE_ID, Config, ConfigError, check_keys, check_writable_target,
                     find_project_root, pack_index, resolved_path)
from .config import load as load_config
from .media import packstore

WORKSPACE_FILE = "photoorg.toml"
WORKSPACE_KEYS = {"workspace": {"directory": None, "default": None}, "archive": None}
ENTRY_KEYS = dict.fromkeys(("id", "title", "config"))
DEFAULT_DIRECTORY = "data/people.sqlite3"
DEFAULT_ARCHIVE_ID = "main"


@dataclass(frozen=True)
class ArchiveEntry:
    id: str
    title: str
    config_path: Path | None
    #: Временный архив произвольной папки (`photoorg scratch open`). Он равен
    #: остальным во всём, кроме одного: человек обязан видеть, что этот индекс
    #: живёт до `scratch close`, и не принимать его за постоянный.
    scratch: bool = False

    def load(self, project_root: Path) -> Config:
        return load_config(self.config_path, project_root=project_root,
                           archive_id=self.id, archive_title=self.title)


@dataclass(frozen=True)
class Workspace:
    root: Path
    path: Path | None
    directory: Path
    archives: tuple[ArchiveEntry, ...]

    @property
    def sessions(self) -> Path:
        return self.directory.with_name("web-sessions.sqlite3")

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(entry.id for entry in self.archives)

    @property
    def default_id(self) -> str:
        return self.archives[0].id

    def entry(self, archive_id: str | None = None) -> ArchiveEntry:
        wanted = archive_id or self.default_id
        for entry in self.archives:
            if entry.id == wanted:
                return entry
        known = ", ".join(self.ids) or "нет ни одного"
        raise ConfigError(
            f"Архива {wanted!r} нет в рабочем пространстве. Известны: {known}.")

    def config(self, archive_id: str | None = None) -> Config:
        return self.entry(archive_id).load(self.root)


def _text(raw: dict, key: str, where: str, default: str = "") -> str:
    value = raw.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"{where}: поле `{key}` должно быть строкой.")
    return value


def _entry_of(raw: dict, root: Path, position: int, filename: str) -> ArchiveEntry:
    where = f"{filename}, [[archive]] №{position}"
    check_keys(raw, ENTRY_KEYS, where)
    archive_id = _text(raw, "id", where).strip()
    if not archive_id:
        raise ConfigError(
            f"{WORKSPACE_FILE}: у архива №{position} нет поля `id`. "
            "Идентификатор — это префикс адреса и имя каталога корзины, "
            "поэтому он задаётся человеком, а не выводится из пути.")
    if not ARCHIVE_ID.fullmatch(archive_id):
        raise ConfigError(
            f"{WORKSPACE_FILE}: идентификатор {archive_id!r} непригоден — "
            "строчные латинские буквы, цифры, дефис и подчёркивание, "
            "не длиннее 32 символов.")

    config_raw = _text(raw, "config", where) or f"config-{archive_id}.toml"
    title = _text(raw, "title", where) or archive_id
    config_path = Path(config_raw)
    if not config_path.is_absolute():
        config_path = root / config_path
    if not config_path.is_file():
        raise ConfigError(
            f"{WORKSPACE_FILE}: архив {archive_id!r} ссылается на "
            f"{config_path}, а такого файла нет.")
    return ArchiveEntry(id=archive_id, title=title, config_path=config_path)


def load(path: str | Path | None = None, project_root: Path | None = None) -> Workspace:
    """Читает `photoorg.toml`; при его отсутствии синтезирует пространство из одного архива."""
    if path is not None:
        resolved = Path(path).resolve()
        if not resolved.is_file():
            raise ConfigError(f"Файл рабочего пространства не найден: {resolved}")
        root = project_root or find_project_root(resolved.parent)
    else:
        root = project_root or find_project_root()
        candidate = root / WORKSPACE_FILE
        resolved = candidate if candidate.is_file() else None

    if resolved is None:
        return synthesize(root)

    with open(resolved, "rb") as handle:
        try:
            data = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{resolved.name}: {exc}") from exc
    check_keys(data, WORKSPACE_KEYS, resolved.name)

    archive_raw = data.get("archive", [])
    if not isinstance(archive_raw, list) or not all(isinstance(raw, dict) for raw in archive_raw):
        raise ConfigError(f"{resolved.name}: архивы задаются блоками [[archive]].")
    entries = [_entry_of(raw, root, position, resolved.name)
               for position, raw in enumerate(archive_raw, start=1)]
    if not entries:
        raise ConfigError(
            f"{WORKSPACE_FILE} есть, но в нём нет ни одного блока [[archive]]. "
            "Пустое рабочее пространство — это не «один архив по умолчанию», "
            "а необъявленное состояние: удалите файл или опишите архивы.")

    seen: set[str] = set()
    for entry in entries:
        if entry.id in seen:
            raise ConfigError(
                f"{WORKSPACE_FILE}: идентификатор {entry.id!r} встречается дважды. "
                "Два архива с одним адресом означали бы, что записи одного "
                "молча уходят в базу другого.")
        seen.add(entry.id)

    workspace_raw = data.get("workspace", {})
    if not isinstance(workspace_raw, dict):
        raise ConfigError(f"{resolved.name}: [workspace] должен быть таблицей.")
    where = f"{resolved.name}, [workspace]"
    if "default" in workspace_raw:
        default_id = _text(workspace_raw, "default", where)
        if default_id not in seen:
            raise ConfigError(
                f"{WORKSPACE_FILE}: [workspace].default = {default_id!r}, "
                f"а такого архива нет. Известны: {', '.join(sorted(seen))}.")
        entries.sort(key=lambda item: item.id != default_id)

    directory = Path(_text(workspace_raw, "directory", where, DEFAULT_DIRECTORY))
    if not directory.is_absolute():
        directory = root / directory

    space = Workspace(root=root, path=resolved, directory=directory,
                      archives=tuple(entries + _scratch(root, seen)))
    validate(space)
    return space


def validate(space: Workspace, *, selected: Config | None = None) -> None:
    """Проверки уровня пространства — то, чего не видит ни один `Config`.

    Общий справочник людей настраивается (`[workspace].directory`), создаётся и
    меняется приложением и содержит имена, годы рождения и биометрические
    эталоны. Через `config.validate` он не проходил вовсе: у `Config` его нет.
    Проверяется он против архивов **всех** архивов пространства — справочник
    один, а корней много.
    """
    directory = resolved_path(space.directory)
    sessions = resolved_path(space.sessions)
    if kind := paths.network_filesystem(directory):
        raise ConfigError(f"[workspace].directory должен лежать на локальном диске "
                          f"для SQLite. Обнаружена сетевая файловая система {kind}.")
    files: dict[str, tuple[str, str]] = {
        paths.path_key(directory): ("справочник", "база людей"),
    }
    if paths.path_key(sessions) in files:
        raise ConfigError("Справочник людей и база веб-сессий должны быть разными файлами.")
    if space.sessions.is_symlink() or paths.network_filesystem(sessions):
        raise ConfigError("База веб-сессий должна быть обычным файлом на локальном диске.")
    files[paths.path_key(sessions)] = ("веб-интерфейс", "база сессий")
    identities: dict[tuple[int, int], tuple[str, str]] = {}
    try:
        info = space.directory.stat()
    except FileNotFoundError:
        pass
    else:
        if info.st_ino:
            identities[(info.st_dev, info.st_ino)] = ("справочник", "база людей")
    trees: list[tuple[str, str, str]] = []
    for entry in space.archives:
        try:
            config = (selected if selected is not None and selected.archive_id == entry.id
                      else entry.load(space.root))
        except (ConfigError, OSError, ValueError):
            # Непригодная конфигурация архива — своя ошибка, и она уже поднята
            # там, где этот архив открывают. Здесь она не должна подменять собой
            # проверку справочника. `OSError` и `ValueError` — по той же причине:
            # `load` читает файл с диска, и недоступная шара или битая кодировка
            # соседнего архива роняли загрузку всего пространства трассировкой
            # (FINDINGS, 2026-08-15).
            continue
        check_writable_target(config, "[workspace].directory", space.directory)
        check_writable_target(config, "web-sessions.sqlite3", sessions)
        for role, target in (("база SQLite", config.storage.database),
                             ("индекс контейнеров", packstore.index_path(config)),
                             ("индекс карты", pack_index(config))):
            canonical = paths.path_key(resolved_path(target))
            other = files.get(canonical)
            try:
                stat = target.stat()
            except FileNotFoundError:
                pass
            else:
                if stat.st_ino:
                    identity = (stat.st_dev, stat.st_ino)
                    other = other or identities.get(identity)
                    identities[identity] = (entry.id, role)
            if other:
                owner, other_role = other
                kind = "одну базу SQLite" if role == other_role == "база SQLite" else (
                    f"один файл ({other_role}, {role})")
                raise ConfigError(f"Архивы {owner!r} и {entry.id!r} используют "
                                  f"{kind}: {target}.")
            files[canonical] = (entry.id, role)

        for role, target in (("кэш", config.storage.cache),
                             ("превью", config.storage.previews)):
            if not target:
                continue
            canonical = resolved_path(target)
            for owner, other_role, other in trees:
                if owner != entry.id and (paths.is_within(canonical, other)
                                          or paths.is_within(other, canonical)):
                    raise ConfigError(f"Пересекаются деревья архивов {owner!r} ({other_role}, "
                                      f"{other}) и {entry.id!r} ({role}, {target}).")
            trees.append((entry.id, role, canonical))


def _scratch(root: Path, taken: set[str]) -> list[ArchiveEntry]:
    """Временные архивы произвольных папок — тоже архивы пространства.

    Они приписываются в конец: первый архив пространства — тот, что открывается
    по умолчанию, и временная папка не должна оказываться на его месте после
    одной команды. Совпавший идентификатор игнорируется молча: постоянный архив
    объявлен человеком в `photoorg.toml`, и подменять его временным нельзя.
    """
    from . import scratch  # noqa: PLC0415 — цикл импорта

    return [entry for entry in scratch.workspace_entries(root)
            if entry.id not in taken]


def synthesize(root: Path, config_path: Path | None = None) -> Workspace:
    """Рабочее пространство из единственного `config.toml`.

    Справочник кладётся рядом с базой этого архива, а не в жёстко заданный
    `data/`: у тестов и у второй копии проекта хранилище своё, и общий
    справочник обязан ехать вместе с ним.
    """
    resolved = config_path or (root / "config.toml" if (root / "config.toml").is_file()
                               else None)
    entry = ArchiveEntry(id=DEFAULT_ARCHIVE_ID, title=DEFAULT_ARCHIVE_ID,
                         config_path=resolved)
    directory = entry.load(root).storage.root / "people.sqlite3"
    space = Workspace(root=root, path=None, directory=directory,
                      archives=(entry, *_scratch(root, {entry.id})))
    # Та же проверка, что у `load`: справочник обязан лежать вне корня каждого
    # архива пространства, и временные архивы здесь тоже есть. Без неё
    # одноархивная установка пропускала временный архив, открытый поверх
    # `data/`, — то есть поверх имён и биометрии (ревью 2026-10-26).
    validate(space)
    return space


def of_config(config: Config) -> Workspace:
    """Пространство вокруг уже загруженной конфигурации.

    Нужно там, где `Config` пришёл извне (тесты, команды, получившие его
    параметром) и загружать его второй раз незачем.
    """
    root = config.project_root
    candidate = root / WORKSPACE_FILE
    if candidate.is_file():
        return load(candidate, project_root=root)
    scratches = _scratch(root, set())
    if (config.config_path is not None and (root / "config.toml").is_file()
            and any(item.config_path is not None
                    and paths.same_path(item.config_path, config.config_path)
                    for item in scratches)):
        # Явный --config временного архива выбирает его каталог, а справочник
        # остаётся общим с основным архивом, как при выборе через --archive.
        return synthesize(root)
    entry = ArchiveEntry(id=config.archive_id, title=config.title,
                         config_path=config.config_path)
    space = Workspace(root=root, path=None,
                      directory=config.storage.root / "people.sqlite3",
                      archives=(entry, *(item for item in scratches if item.id != entry.id)))
    validate(space, selected=config)
    return space
