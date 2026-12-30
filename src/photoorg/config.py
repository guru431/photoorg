r"""Загрузка и проверка конфигурации.

Запрет следования по reparse points настройкой не является (раздел 2.1 плана) —
его здесь нет и быть не может. Режим «только чтение» перестал быть безусловным
решением пользователя 2026-08-04: приложение переносит файлы в корзину и пишет
EXIF. Но обставлено это тем же способом — путь корзины проверяется до первого
запуска, и чужой том означает отказ, а не тихое копирование десятков гигабайт
по сети.
"""

from __future__ import annotations

import os
import posixpath
import re
import tomllib
from dataclasses import dataclass, field
from difflib import get_close_matches
from pathlib import Path

from . import passwords, paths

# Идентификатор архива уходит в префикс маршрута `/a/<id>/…` и в имена файлов
# корзины. Поэтому он ограничен тем, что безопасно и в URL, и в пути.
ARCHIVE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

TILES_OSM = "osm"
TILES_NONE = "none"
#: Подложка только из локального пакета: сетевого источника нет вовсе.
TILES_PACK = "pack"

# Постоянный токен интерфейса короче этого не принимается: 32 случайных байта
# в `token_urlsafe` дают 43 символа, и всё, что заметно короче, писалось руками.
MIN_WEB_TOKEN = 32

DEFAULT_EXCLUDE_DIRS = (".stfolder", ".stversions", ".sync")
DEFAULT_EXCLUDE_GLOBS = (
    "*.tmp", ".syncthing.*", "~syncthing~*", ".!sync", "*.!Sync", "*.bts",
    "*.sync-conflict-*", "Thumbs.db", "desktop.ini", "*.picasa.ini",
    "ZbThumbnail.info", ".nomedia",
)

# Переменные окружения и типичные каталоги облачных клиентов. Рабочий каталог
# внутри любого из них означает, что биометрическая база уедет в облако.
CLOUD_ENV_VARS = ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")
CLOUD_DIR_NAMES = ("OneDrive", "Dropbox", "YandexDisk", "Яндекс.Диск",
                   "Google Drive", "GoogleDrive", "iCloudDrive")


class ConfigError(Exception):
    """Конфигурация непригодна: запуск прекращается, а не продолжается с умолчанием."""


@dataclass(frozen=True)
class ArchiveConfig:
    path: str
    exclude_dirs: tuple[str, ...] = DEFAULT_EXCLUDE_DIRS
    exclude_globs: tuple[str, ...] = DEFAULT_EXCLUDE_GLOBS


@dataclass(frozen=True)
class StorageConfig:
    root: Path
    database: Path
    cache: Path
    models: Path
    geodata: Path
    exports: Path
    reports: Path
    logs: Path
    previews: str | None

    @property
    def lock_file(self) -> Path:
        return self.database.with_name(self.database.name.replace(".sqlite3", "") + ".lock")



@dataclass(frozen=True)
class BackupConfig:
    path: Path
    keep: int = 5
    encrypt_recipient: str | None = None


def _default_cpu_workers() -> int:
    return os.cpu_count() or 8


@dataclass(frozen=True)
class ProcessingConfig:
    offline: bool = True
    io_workers: int = 8
    cpu_workers: int = field(default_factory=_default_cpu_workers)


@dataclass(frozen=True)
class TrashConfig:
    """Корзина удалённых файлов.

    `path is None` означает, что удаление файлов в этой конфигурации не
    включено вовсе, а не «удалять сразу»: операции без корзины не существует.
    """
    path: Path | None = None
    keep_days: int = 90
    batch_max: int = 100

    @property
    def enabled(self) -> bool:
        return self.path is not None


@dataclass(frozen=True)
class WebConfig:
    """Интерфейс: на чём слушать, под каким префиксом и чем открывать.

    Два способа слушать, и они взаимоисключающие. `host`/`port` — прямой TCP:
    так работает разработка и так работают тесты, которым нужен настоящий
    заголовок `Host` с портом. `socket` — unix-сокет за обратным прокси: так
    работает сервер, потому что TCP на нём открыл бы архив всей подсети в обход
    прокси (squid на 43131 пускает LAN без пароля и ходит на 127.0.0.1).

    Умолчание — прежнее loopback-поведение: конфигурации без секции `[web]`
    продолжают работать как работали. Выход в сеть по TCP записывается явно и в
    двух местах сразу (`host` и `allow_non_loopback`), потому что одного адреса
    мало: строку `host` легко поправить не глядя, а второе поле требует
    признать, что делаешь.

    `token is None` означает прежнее поведение — случайный токен на запуск.
    Постоянный нужен автозапуску: там некому прочитать напечатанную ссылку.

    `password_hash` — то же место входа, но для человека. Токен на 43 случайных
    символа задумывался под автозапуск: его невозможно ввести с телефона и
    неоткуда взять, кроме конфигурации на сервере. Пароль вводится по памяти, а
    в конфигурации лежит только scrypt-запись (`passwords.py`). С `token` он
    взаимоисключающий: два входа рядом означают, что закрыт архив по слабейшему
    из них.
    """
    host: str = "127.0.0.1"
    port: int = 8765
    allow_non_loopback: bool = False
    token: str | None = None
    #: scrypt-запись пароля. Сам пароль не хранится нигде.
    password_hash: str | None = None
    #: Путь unix-сокета. Задан — `host`/`port` не используются вовсе.
    socket: str | None = None
    #: Префикс, под которым интерфейс отдаётся прокси. Сам прокси его срезает;
    #: приложению он нужен, чтобы ссылки и статика указывали в префикс, а не в
    #: корень чужого сайта.
    root_path: str = ""
    #: Имена, допустимые в заголовке `Host` за прокси. При TCP список берётся из
    #: привязки сокета, здесь — из конфигурации: узнать его иначе неоткуда.
    allowed_hosts: tuple[str, ...] = ()

    @property
    def on_socket(self) -> bool:
        return self.socket is not None


@dataclass(frozen=True)
class MapConfig:
    """Карта и тайлы. `tiles = "none"` оставляет приложение полностью офлайновым.

    Три режима, и различие между ними внешнее, а не техническое: `"none"` —
    подложки нет; `"pack"` — подложка есть, но берётся из локального контейнера
    и наружу не ходит никогда; `"osm"` — при промахе пакета и кэша уходит запрос
    к тайл-серверу, и тот узнаёт просматриваемую область.
    """
    tiles: str = TILES_NONE
    cache: Path | None = None
    url: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    #: Контейнер офлайн-пакета. Лежит там, где есть место, — обычно на сервере;
    #: индекс к нему всегда локальный (см. `pack_index`).
    pack: Path | None = None

    @property
    def online(self) -> bool:
        return self.tiles == TILES_OSM

    @property
    def enabled(self) -> bool:
        return self.tiles in (TILES_OSM, TILES_PACK)


def pack_index(config: "Config") -> Path:
    """Где лежит индекс офлайн-пакета карты.

    Рядом с базой каталога, а не рядом с контейнером. Причина не в удобстве:
    контейнер обычно лежит на сетевой шаре, а SQLite на CIFS теряет блокировки
    и повреждается. Каталог базы проверен `doctor` на «локальный диск», и это
    единственное место, про которое известно, что оно локальное.
    """
    return config.storage.database.with_name("map-pack.sqlite3")


@dataclass(frozen=True)
class Config:
    project_root: Path
    config_path: Path | None
    archive: ArchiveConfig
    storage: StorageConfig
    backup: BackupConfig
    processing: ProcessingConfig
    exiftool_path: Path
    # Идентификатор архива в рабочем пространстве. Один архив — одна база, один
    # префикс маршрута, один lock. Значение по умолчанию делает старый
    # однобазовый config.toml полноценным архивом без правок.
    archive_id: str = "main"
    archive_title: str = ""
    trash: TrashConfig = field(default_factory=TrashConfig)
    map: MapConfig = field(default_factory=MapConfig)
    web: WebConfig = field(default_factory=WebConfig)
    faces: dict = field(default_factory=dict)
    geo: dict = field(default_factory=dict)
    privacy: dict = field(default_factory=dict)
    age_path: Path | None = None

    @property
    def title(self) -> str:
        return self.archive_title or self.archive_id


def find_project_root(start: Path | None = None) -> Path:
    """Корень проекта — ближайший каталог с pyproject.toml вверх по дереву.

    Если ничего не найдено, корнем считается сам `start`: иначе конфигурация,
    лежащая вне дерева проекта, молча начнёт складывать данные в каталог
    установленного пакета.
    """
    current = (start or Path(__file__)).resolve()
    for candidate in [current, *current.parents]:
        if (candidate / "pyproject.toml").is_file():
            return candidate
    return current if start is not None else Path.cwd()


def _resolve(project_root: Path, value: str) -> Path:
    """Относительные пути конфигурации считаются от корня проекта."""
    path = Path(value)
    if not path.is_absolute():
        path = project_root / path
    return Path(paths.normalize(path))


def _keys(names: str) -> dict:
    return dict.fromkeys(names.split())


_TRACK_INPUT = _keys("enabled owners import_offset_seconds import_offset_until")
_TRACK_DB = {**_TRACK_INPUT, **_keys("dsn_env devices valid_from")}
CONFIG_KEYS = {
    "archive": _keys("path id title exclude_dirs exclude_globs"),
    "storage": _keys("root database cache models geodata exports reports logs previews"),
    "backup": _keys("path keep encrypt_recipient"),
    "processing": _keys("offline io_workers cpu_workers"),
    "tools": _keys("exiftool_path age_path"),
    "trash": _keys("path keep_days batch_max"),
    "map": _keys("tiles cache url pack"),
    "web": _keys("host port allow_non_loopback token password_hash socket root_path allowed_hosts"),
    "faces": _keys("keep_crops model auto_confirm"),
    "privacy": _keys("replicas"),
    "geo": {
        **_keys("provider allow_inference"),
        "matching": _keys("max_gap_seconds interpolate_below max_uncertainty_m static_radius_m"),
        "sources": {
            "order": None,
            "gpx": {**_TRACK_INPUT, "paths": None},
            "opengts": _TRACK_DB,
            "phonetrack": {**_TRACK_DB, "session": None},
            "photo-exif": {**_TRACK_INPUT, **_keys("paths extensions assume_utc_offset_seconds")},
        },
    },
}


def check_keys(data, schema: dict, where: str) -> None:
    if not isinstance(data, dict):
        raise ConfigError(f"{where} должен быть таблицей TOML.")
    for key, value in data.items():
        if key not in schema:
            matches = get_close_matches(key, schema, n=1)
            hint = f" Возможно, имелось в виду {matches[0]!r}." if matches else ""
            raise ConfigError(f"{where}: неизвестный ключ {key!r}.{hint}")
        if schema[key] is not None:
            check_keys(value, schema[key], f"{where}.{key}")


def _string_array(value: object, field: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{field} должен быть массивом строк TOML")
    return tuple(value)


def load(config_path: str | os.PathLike[str] | None = None,
         project_root: Path | None = None, *,
         archive_id: str | None = None, archive_title: str | None = None) -> Config:
    data: dict = {}
    resolved_path: Path | None = None

    if config_path is not None:
        resolved_path = Path(config_path).resolve()
        # Относительные пути конфигурации считаются от проекта, которому этот
        # config принадлежит, а не от каталога установленного пакета.
        root = project_root or find_project_root(resolved_path.parent)
    else:
        root = project_root or find_project_root()
        default = root / "config.toml"
        if default.is_file():
            resolved_path = default

    if resolved_path is not None:
        if not resolved_path.is_file():
            raise ConfigError(f"Файл конфигурации не найден: {resolved_path}")
        with open(resolved_path, "rb") as handle:
            try:
                data = tomllib.load(handle)
            except tomllib.TOMLDecodeError as exc:
                raise ConfigError(f"{resolved_path.name}: {exc}") from exc
        check_keys(data, CONFIG_KEYS, resolved_path.name)
    if data.get("geo", {}).get("provider", "offline") != "offline":
        raise ConfigError("[geo].provider поддерживает только значение 'offline'.")

    archive_raw = data.get("archive", {})
    archive_path = archive_raw.get("path")
    if not archive_path:
        raise ConfigError(
            "Не задан [archive].path. Скопируйте config.example.toml в config.toml "
            "и укажите UNC-путь к архиву."
        )
    # Буква диска допустима для интерактивного запуска, но хранится и
    # используется только UNC: на машине несколько шар с одинаковым именем.
    archive = ArchiveConfig(
        path=paths.resolve_drive(archive_path),
        exclude_dirs=_string_array(archive_raw.get("exclude_dirs", DEFAULT_EXCLUDE_DIRS),
                                   "[archive].exclude_dirs"),
        exclude_globs=_string_array(archive_raw.get("exclude_globs", DEFAULT_EXCLUDE_GLOBS),
                                    "[archive].exclude_globs"),
    )

    storage_raw = data.get("storage", {})
    storage_root = storage_raw.get("root", "data")
    previews = storage_raw.get("previews") or None
    storage = StorageConfig(
        root=_resolve(root, storage_root),
        database=_resolve(root, storage_raw.get("database", f"{storage_root}/catalog.sqlite3")),
        cache=_resolve(root, storage_raw.get("cache", f"{storage_root}/cache")),
        models=_resolve(root, storage_raw.get("models", f"{storage_root}/models")),
        geodata=_resolve(root, storage_raw.get("geodata", f"{storage_root}/geodata")),
        exports=_resolve(root, storage_raw.get("exports", f"{storage_root}/exports")),
        reports=_resolve(root, storage_raw.get("reports", f"{storage_root}/reports")),
        logs=_resolve(root, storage_raw.get("logs", f"{storage_root}/logs")),
        # Той же функцией, что и остальные пути `[storage]`. Один только
        # `normalize` разрешал относительное значение от текущего каталога
        # процесса: у службы, стартующей не из каталога проекта, превью молча
        # уезжали в непредсказуемое место — ровно тот класс ошибки, что описан
        # в этом же файле для `[web].socket` (FINDINGS, 2026-09-20). Тип
        # остаётся строкой: каталог превью обычно UNC, и потребители ждут её.
        previews=str(_resolve(root, previews)) if previews else None,
    )

    backup_raw = data.get("backup", {})
    backup = BackupConfig(
        path=_resolve(root, backup_raw.get("path", f"{storage_root}/backup")),
        keep=int(backup_raw.get("keep", 5)),
        encrypt_recipient=backup_raw.get("encrypt_recipient"),
    )

    processing_raw = data.get("processing", {})
    processing = ProcessingConfig(
        offline=bool(processing_raw.get("offline", True)),
        io_workers=int(processing_raw.get("io_workers", 8)),
        cpu_workers=int(processing_raw.get("cpu_workers", _default_cpu_workers())),
    )

    tools_raw = data.get("tools", {})
    exiftool_path = _resolve(
        root, tools_raw.get("exiftool_path", f"{storage_root}/tools/exiftool/exiftool.exe")
    )
    age_raw = tools_raw.get("age_path")
    if age_raw is not None and (not isinstance(age_raw, str) or not age_raw.strip()):
        raise ConfigError("[tools].age_path должен быть непустым путём к age.")

    trash_raw = data.get("trash", {})
    trash_path = trash_raw.get("path") or None
    trash = TrashConfig(
        # Путь корзины задаётся через `resolve_drive`, как и архив: буква
        # сетевого диска существует только внутри сессии пользователя, а
        # сравнение томов идёт по UNC.
        path=Path(paths.resolve_drive(trash_path)) if trash_path else None,
        keep_days=int(trash_raw.get("keep_days", 90)),
        batch_max=int(trash_raw.get("batch_max", 100)),
    )

    map_raw = data.get("map", {})
    map_cache = map_raw.get("cache") or (f"{storage_root}/cache/tiles"
                                         if map_raw.get("tiles") == TILES_OSM else None)
    map_pack = map_raw.get("pack")
    map_config = MapConfig(
        tiles=str(map_raw.get("tiles", TILES_NONE)),
        cache=_resolve(root, map_cache) if map_cache else None,
        url=str(map_raw.get("url", MapConfig.url)),
        # Контейнер обычно лежит на сетевой шаре, поэтому буква диска
        # разворачивается в UNC той же функцией, что и у корзины: подключённый
        # диск не существует в сессии фоновой задачи.
        pack=Path(paths.resolve_drive(str(map_pack))) if map_pack else None,
    )

    web_raw = data.get("web", {})
    web = WebConfig(
        host=str(web_raw.get("host", WebConfig.host)),
        port=int(web_raw.get("port", WebConfig.port)),
        allow_non_loopback=bool(web_raw.get("allow_non_loopback", False)),
        token=str(web_raw["token"]) if web_raw.get("token") else None,
        password_hash=(str(web_raw["password_hash"])
                       if web_raw.get("password_hash") else None),
        socket=str(web_raw["socket"]) if web_raw.get("socket") else None,
        root_path=str(web_raw.get("root_path", "")).rstrip("/"),
        allowed_hosts=tuple(name.lower() for name in
                            _string_array(web_raw.get("allowed_hosts", ()), "[web].allowed_hosts")),
    )

    # Префикс проверяется вне ветки сокета: `serve --socket` перекрывает
    # отсутствующий `[web].socket` и берёт `root_path` из той же секции. Пока
    # проверка жила внутри ветки, префикс без слэша доходил до приложения, и оно
    # собирало из него относительные ссылки и `Location` (FINDINGS, 2026-10-10).
    if web.root_path and not web.root_path.startswith("/"):
        raise ConfigError(
            f"[web].root_path = {web.root_path!r} обязан начинаться со "
            "слэша: это префикс адреса, а не имя каталога.")

    # Проверка стоит здесь, а не в `validate`: ей нужен признак «host записан
    # явно», а сравнение с умолчанием `127.0.0.1` не отличило бы запись от
    # пропуска. В готовом `Config` этого признака уже нет.
    if web.socket is not None:
        if "host" in web_raw or "port" in web_raw:
            raise ConfigError(
                "[web].socket задан одновременно с host/port. Это два "
                "взаимоисключающих способа слушать: unix-сокет за обратным "
                "прокси либо прямой TCP. Оставьте один.")
        if not web.allowed_hosts:
            raise ConfigError(
                "[web].socket требует [web].allowed_hosts — списка имён, "
                "допустимых в заголовке Host. При TCP список брался из адреса "
                "привязки, у сокета адреса нет, и узнать его неоткуда.")
        # `posixpath`, а не `os.path`: unix-сокет существует только на POSIX, и
        # конфигурация с ним пишется для сервера. На Windows-машине
        # разработчика `ntpath.isabs` с версии 3.13 не считает `/run/...`
        # абсолютным, и правило проверялось бы не то.
        if not posixpath.isabs(web.socket):
            # Служба стартует не из каталога проекта: относительный путь
            # означал бы сокет неизвестно где, а при остановке — удаление файла
            # неизвестно какого.
            raise ConfigError(
                f"[web].socket = {web.socket!r} обязан быть абсолютным путём.")

    config = Config(
        project_root=root,
        config_path=resolved_path,
        archive=archive,
        storage=storage,
        backup=backup,
        processing=processing,
        exiftool_path=exiftool_path,
        age_path=_resolve(root, age_raw) if age_raw is not None else None,
        archive_id=str(archive_id or archive_raw.get("id") or "main"),
        archive_title=str(archive_title or archive_raw.get("title") or ""),
        trash=trash,
        map=map_config,
        web=web,
        faces=data.get("faces", {}),
        geo=data.get("geo", {}),
        privacy=data.get("privacy", {}),
    )
    validate(config)
    return config


def cloud_sync_roots() -> list[Path]:
    """Каталоги облачных синхронизаторов, найденные в этом профиле."""
    found: list[Path] = []
    for name in CLOUD_ENV_VARS:
        value = os.environ.get(name)
        if value:
            found.append(Path(paths.normalize(value)))
    home = Path.home()
    for name in CLOUD_DIR_NAMES:
        candidate = home / name
        if candidate.is_dir():
            found.append(Path(paths.normalize(candidate)))
    unique: list[Path] = []
    for item in found:
        if not any(paths.same_path(item, seen) for seen in unique):
            unique.append(item)
    return unique


#: Пути реестра, указывающие на файл, а не на каталог: `init` создаёт их
#: родителя, а проверка — их самих.
FILE_TARGETS = ("[storage].database", "[map].pack", "[web].socket")

#: Пути реестра, которые `init` не создаёт. Оба живут на сервере, и пустой
#: каталог, созданный на месте неподключённой шары, хуже отсутствующего:
#: `previews_root()` считает несуществующий каталог «сейчас недоступен» и
#: пропускает превью, а созданный локально — начинает наполнять системный диск
#: семью гигабайтами. То же у контейнера карты: он уехал бы не туда, куда
#: считает человек.
#: Каталог сокета создаёт systemd через `RuntimeDirectory` — вместе с правами
#: (0750, владелец — пользователь службы, группа — прокси). Создавать его вторым способом значило бы иметь два
#: ответа на вопрос, кто может подключиться.
NOT_CREATED = ("[storage].previews", "[map].pack", "[web].socket")


def writable_paths(config: Config) -> list[tuple[str, Path]]:
    """Единственный список путей, в которые приложение пишет само.

    Один источник для `validate`, `init` и `doctor`: неполный список означал бы,
    что часть каталогов создаётся внутри архива или в облаке в обход проверок.

    `[storage].previews` тоже здесь, и это исправление. Комментарий объявлял его
    внешним деревом, которое приложение «только читает», — но конвейер пишет туда
    каждый preview, а `purge` и `privacy wipe` оттуда удаляют. При рабочем объёме
    это 6.97 ГБ личных изображений, которые проверка облака не видела вовсе.

    `[map].pack` — по той же причине: сборка пакета заменяет цель целиком.

    Общий справочник людей (`photoorg.directory`) сюда не входит: он один на всё
    рабочее пространство, и проверяется на его уровне (`workspace.validate`).
    """
    storage = config.storage
    extra: list[tuple[str, Path]] = []
    if storage.previews:
        extra.append(("[storage].previews", Path(storage.previews)))
    if config.web.socket is not None:
        # Сокет — тоже путь, по которому приложение создаёт и удаляет файл.
        # Внутри архива или в облачном каталоге ему делать нечего.
        extra.append(("[web].socket", Path(config.web.socket)))
    if config.trash.path is not None:
        extra.append(("[trash].path", config.trash.path))
    if config.map.cache is not None:
        extra.append(("[map].cache", config.map.cache))
    if config.map.pack is not None:
        extra.append(("[map].pack", config.map.pack))
    return [
        ("[storage].root", storage.root),
        ("[storage].database", storage.database),
        ("[storage].cache", storage.cache),
        ("[storage].models", storage.models),
        ("[storage].geodata", storage.geodata),
        ("[storage].exports", storage.exports),
        ("[storage].reports", storage.reports),
        ("[storage].logs", storage.logs),
        ("[backup].path", config.backup.path),
        ("[tools].exiftool_path", config.exiftool_path.parent),
        *extra,
    ]


def writable_dirs(config: Config) -> list[Path]:
    """Каталоги, которые создаёт `init`.

    Выводятся из `writable_paths`, чтобы список создаваемого не мог разойтись со
    списком проверяемого: для файловых путей берётся родительский каталог, а
    названные в `NOT_CREATED` пропускаются по причинам, записанным рядом с этой
    константой.
    """
    dirs: list[Path] = []
    for name, path in writable_paths(config):
        if name in NOT_CREATED:
            continue
        target = path.parent if name in FILE_TARGETS else path
        if not any(paths.same_path(target, seen) for seen in dirs):
            dirs.append(target)
    return dirs


def check_writable_target(config: Config, name: str, path) -> None:
    """Один путь записи против архивного корня и облачных каталогов.

    Отдельной функцией, потому что реестр покрывает не только конфигурацию:
    `map pack build --container` принимает путь аргументом, и проверять его
    «где-нибудь в команде» значило бы иметь второй, расходящийся ответ на тот же
    вопрос.
    """
    target = Path(paths.normalize(path))
    archive = config.archive.path
    if paths.is_within(target, archive) or paths.same_path(target, archive):
        raise ConfigError(
            f"{name} = {target} находится внутри архивного корня {archive}. "
            "Приложение не пишет в архив (раздел 2.1 плана)."
        )
    for cloud in cloud_sync_roots():
        if paths.is_within(target, cloud):
            raise ConfigError(
                f"{name} = {target} находится в синхронизируемом каталоге {cloud}. "
                "Каталог содержит биометрию и координаты — он не должен уезжать "
                "в облако (раздел 2.2 плана)."
            )


def resolved_path(path) -> str:
    """Разрешает ссылки и точки соединения, включая существующих предков."""
    expanded = paths.extended(paths.resolve_drive(path))
    return paths.resolve_drive(os.path.realpath(expanded, strict=os.path.ALLOW_MISSING))


def check_cleanup_target(name: str, path, protected_roots) -> None:
    """Рекурсивная очистка не должна пересекать каталог оригиналов."""
    try:
        target = resolved_path(path)
        for root in protected_roots:
            resolved = resolved_path(root)
            if (paths.is_within(path, root) or paths.is_within(root, path)
                    or paths.is_within(target, resolved) or paths.is_within(resolved, target)):
                raise ConfigError(f"{name} = {path} пересекается с деревом оригиналов "
                                  f"{root}. Очистка этого пути запрещена.")
    except OSError as exc:
        raise ConfigError(f"Нельзя проверить путь очистки {path}: {exc}") from exc


def check_output_target(config: Config, name: str, path, *,
                        marker: str | tuple[str, ...]) -> None:
    """Путь выпуска, названный человеком: тот же реестр плюс проверка чужого файла.

    `--output`, `--file`, `--container` — единственные пути записи, которых нет в
    конфигурации, и одного запрета архива им мало. Опечатка попадает не только в
    архив: `--output /home/user/family-photo.jpg` лежит вне архива, вне облака и
    до 2026-08-09 принимался молча — воспроизведение показало, что
    `recovery export --file <архив>/family-photo.jpg` возвращал 0 и оставлял на
    месте кадра JSONL.

    Поэтому существующая цель принимается только тогда, когда это наш прежний
    выпуск того же формата: `marker` — начало первой строки, которую пишет сам
    выпускающий код, и живёт он рядом с ним (`recovery.BUNDLE_MARKER`,
    `exports.TIMELINE_MARKER`, …). Проверяется содержимое, а не имя и не
    расширение: имя как раз и бывает опечаткой.
    """
    check_writable_target(config, name, path)
    resolved = resolved_path(path)
    if paths.is_within(resolved, resolved_path(config.archive.path)):
        raise ConfigError(f"{name} = {path} через ссылку указывает в архив.")
    check_writable_target(config, name, resolved)
    target = Path(paths.normalize(path))
    real = paths.extended(str(target))
    if not os.path.lexists(real):
        return
    if os.path.islink(real) or not os.path.isfile(real):
        raise ConfigError(
            f"{name} = {target} — не обычный файл (каталог, ссылка или "
            "устройство). Выпуск пишется поверх цели целиком: укажите путь файла.")
    markers = (marker,) if isinstance(marker, str) else marker
    try:
        with open(real, "rb") as handle:
            head = handle.read(max(len(item.encode("utf-8")) for item in markers) + 8)
    except OSError as exc:
        raise ConfigError(
            f"{name} = {target} уже существует, но не читается ({exc}). Пока "
            "неизвестно, что это за файл, замена его недопустима.") from exc
    # BOM срезается: CSV-выгрузки пишутся в `utf-8-sig` ради Excel, и без этого
    # собственный прежний файл не узнавался бы по первому же байту.
    if not head.decode("utf-8", "replace").lstrip("﻿").startswith(markers):
        raise ConfigError(
            f"{name} = {target} уже существует и не является прежним выпуском "
            "photoorg этого формата. Замена стёрла бы этот файл целиком — "
            "проверьте путь и укажите другой.")


def validate(config: Config) -> None:
    """Проверки, нарушение которых делает запуск небезопасным (раздел 2.1)."""
    archive = config.archive.path

    for name, path in writable_paths(config):
        check_writable_target(config, name, path)
        if name in ("[storage].previews", "[storage].cache", "[storage].exports",
                    "[storage].reports", "[storage].logs", "[backup].path",
                    "[map].cache"):
            check_cleanup_target(name, path, (archive,))

    if config.backup.keep < 1:
        raise ConfigError("[backup].keep должен быть не меньше 1")
    if config.backup.encrypt_recipient is not None:
        from .ageio import accepts_recipient  # noqa: PLC0415

        if not accepts_recipient(config.backup.encrypt_recipient):
            raise ConfigError("[backup].encrypt_recipient должен быть публичным ключом age1…")
    if config.processing.io_workers < 1 or config.processing.cpu_workers < 1:
        raise ConfigError("[processing].io_workers и cpu_workers должны быть >= 1")

    if not ARCHIVE_ID.fullmatch(config.archive_id):
        raise ConfigError(
            f"[archive].id = {config.archive_id!r} непригоден. Идентификатор "
            "уходит в адрес страницы и в путь корзины: строчные латинские буквы, "
            "цифры, дефис и подчёркивание, не длиннее 32 символов.")

    if not 0 <= config.web.port <= 65535:
        raise ConfigError(f"[web].port = {config.web.port} вне диапазона портов")
    if config.web.token is not None and len(config.web.token) < MIN_WEB_TOKEN:
        # Постоянный токен — единственный рубеж, остающийся при выходе в сеть:
        # проверка `Host` там разрешает сам адрес привязки, а loopback защитой
        # не считался никогда. Короткий токен превратил бы этот рубеж в
        # формальность.
        raise ConfigError(
            f"[web].token короче {MIN_WEB_TOKEN} символов. Это единственное, что "
            "закрывает архив при выходе в сеть: сгенерируйте его "
            "`python -c \"import secrets; print(secrets.token_urlsafe(32))\"`.")
    if config.web.token and config.web.password_hash:
        raise ConfigError(
            "[web].token и [web].password_hash заданы вместе. Это два входа в "
            "один архив, и закрыт он окажется по слабейшему из них. "
            "Оставьте один: пароль для человека, токен для автозапуска.")
    if config.web.password_hash and passwords.parse(config.web.password_hash) is None:
        raise ConfigError(
            "[web].password_hash не похож на запись пароля "
            f"(ожидается {passwords.SCHEME}$n$r$p$соль$ключ). Проверка формата "
            "стоит здесь, при старте, а не у формы входа: иначе испорченная "
            "запись обнаружилась бы человеком, которого она молча не пускает. "
            "Создать запись заново — photoorg web password.")

    _validate_trash(config, archive)

    if config.map.tiles not in (TILES_OSM, TILES_NONE, TILES_PACK):
        raise ConfigError(
            f"[map].tiles = {config.map.tiles!r}: допустимы только "
            f"{TILES_OSM!r} (тайлы через свой прокси с кэшем), {TILES_PACK!r} "
            f"(только локальный пакет, без сети) и {TILES_NONE!r}.")
    if config.map.tiles == TILES_PACK and config.map.pack is None:
        raise ConfigError(
            "[map].tiles = \"pack\" требует [map].pack — путь к контейнеру "
            "офлайн-пакета. Собрать: photoorg map pack build.")
    if config.map.online and config.map.cache is None:
        raise ConfigError(
            "[map].tiles = \"osm\" требует [map].cache: без дискового кэша каждый "
            "просмотр области уходил бы в сеть заново, а обещание «утечка "
            "ограничена первым просмотром» не выполнялось бы.")


def _validate_trash(config: Config, archive: str) -> None:
    """Корзина обязана лежать на томе архива.

    Иначе `os.replace` откажет (проверено на этой машине: `winerror 17` за 2 мс),
    и «удаление» пришлось бы делать копированием — десятки гигабайт по SMB на
    операцию, которую человек считает мгновенной. Fallback на копирование не
    предусмотрен намеренно: он превратил бы отказ в многочасовое ожидание.
    """
    trash = config.trash
    if trash.path is None:
        return
    if trash.keep_days < 1:
        raise ConfigError("[trash].keep_days должен быть не меньше 1")
    if trash.batch_max < 1:
        raise ConfigError("[trash].batch_max должен быть не меньше 1")

    if paths.is_within(archive, trash.path):
        raise ConfigError(
            f"[trash].path = {trash.path} содержит архивный корень {archive}.")

    archive_volume = paths.volume_id(archive)
    trash_volume = paths.volume_id(trash.path)
    if archive_volume["serial"] is None or trash_volume["serial"] is None:
        # Неизвестный том — не разрешение, а неизвестность. Разрешать по
        # умолчанию значило бы узнать о копировании во время удаления.
        raise ConfigError(
            f"Не удалось определить том для {archive} или {trash.path}: корзина "
            "не включается, пока обе стороны не проверены.")
    if (archive_volume["root"].lower() != trash_volume["root"].lower()
            or archive_volume["serial"] != trash_volume["serial"]):
        raise ConfigError(
            f"[trash].path = {trash.path} лежит на другом томе "
            f"({trash_volume['root']}, серийный {trash_volume['serial']}), чем "
            f"архив ({archive_volume['root']}, серийный {archive_volume['serial']}). "
            "Перенос в корзину стал бы копированием по сети — это отказ, а не "
            "повод копировать.")
