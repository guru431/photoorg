r"""Состояние приложения и зависимости запроса.

Три правила, каждое из которых легко нарушить незаметно:

* **соединение с базой живёт один запрос.** SQLite-соединение не потокобезопасно,
  а uvicorn выполняет синхронные обработчики в пуле потоков. Общее соединение
  «на приложение» работало бы ровно до первой параллельной вкладки;
* **обработчики синхронные (`def`, не `async def`).** Внутри блокирующие
  `sqlite3`, чтение с SMB и ONNX. В `async def` они встали бы в event loop и
  заморозили весь сервер на время чтения превью по сети. Starlette выполняет
  `def`-обработчики в threadpool — это здесь не оптимизация, а условие работы;
* **архив выбирается префиксом адреса, а не кукой.** Кука означала бы скрытое
  состояние: две вкладки с разными архивами показывали бы одно и то же, а
  закладка вела бы неизвестно куда.
"""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .. import db, directory, search
from ..config import Config, ConfigError
from ..media import cache
from ..workspace import Workspace
from . import security


@dataclass
class Archive:
    """Один архив рабочего пространства: своя база, свой кэш, свой lock."""
    id: str
    title: str
    config: Config
    #: Временный архив произвольной папки. Показывается иначе: его индекс живёт
    #: до `scratch close`, и принимать его за постоянный человек не должен.
    scratch: bool = False
    _summaries: dict = field(default_factory=dict, repr=False, compare=False)
    _summary_lock: threading.Lock = field(default_factory=threading.Lock, repr=False,
                                          compare=False)

    @property
    def thumbnails(self) -> Path:
        return cache.thumbnails_root(self.config.storage.cache)

    @property
    def previews(self) -> str | None:
        return self.config.storage.previews

    @property
    def face_crops(self) -> Path:
        return cache.face_crops_root(self.config.storage.cache)

    @property
    def keep_crops(self) -> bool:
        """Хранить ли вырезку лица после подтверждения (раздел 2.5 PLAN.md)."""
        return bool(self.config.faces.get("keep_crops", False))

    @property
    def exists(self) -> bool:
        return self.config.storage.database.is_file()

    def read_only(self) -> sqlite3.Connection:
        return db.connect(self.config.storage.database, read_only=True)

    def writable(self) -> sqlite3.Connection:
        return db.connect(self.config.storage.database)

    def summary(self, conn: sqlite3.Connection, query, *inputs: str):
        """Агрегат текущего снимка, общий для запросов этого архива."""
        identity = self.config.storage.database.stat()
        markers = ",".join("?" * len(inputs))
        revisions = tuple(row[0] for row in conn.execute(
            f"SELECT revision FROM dependency_input_revisions WHERE input IN ({markers}) "
            "ORDER BY input", inputs))
        key = (identity.st_dev, identity.st_ino, revisions)
        with self._summary_lock:
            previous = self._summaries.get(query)
        if previous is not None and previous[0] == key:
            return previous[1]
        result = query(conn)
        with self._summary_lock:
            self._summaries[query] = key, result
        return result


@dataclass
class Application:
    workspace: Workspace
    archives: dict[str, Archive]
    session: security.Session
    #: Порт слушающего сокета. `None` — интерфейс на unix-сокете за обратным
    #: прокси: порта у него нет, и проверка `Host` номер не сравнивает.
    port: int | None
    #: Адрес привязки, когда он не loopback. Идёт в проверку `Host`: сокет,
    #: слушающий 192.0.2.7, обязан принимать `Host: 192.0.2.7`, иначе
    #: интерфейс отвечает 403 самому себе.
    bound: tuple[str, ...] = ()
    lock: threading.Lock = field(default_factory=threading.Lock)
    #: Отдельный замок загрузки моделей лиц. Под общим `lock` загрузка ONNX
    #: (секунды) останавливала подложку карты и `close` всех архивов; свой
    #: замок по-прежнему не даёт двум запросам загрузить модели дважды.
    models_lock: threading.Lock = field(default_factory=threading.Lock)
    face_search_slot: threading.BoundedSemaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(2))

    @property
    def default_id(self) -> str:
        return self.workspace.default_id

    @property
    def ordered(self) -> list[Archive]:
        return [self.archives[key] for key in self.workspace.ids if key in self.archives]

    @property
    def multi(self) -> bool:
        return len(self.archives) > 1

    #: Ленивые тяжёлые объекты — по одному **на архив**, а не на процесс.
    #: Путь к моделям и к контейнеру подложки берётся из конкретного архива, и
    #: единственный экземпляр на процесс означал бы, что их выбрал тот архив,
    #: чью страницу открыли первой (обнаружено 2026-08-09).
    #:
    #: Сессии ONNX весят под двести мегабайт и открываются секундами, а
    #: контейнер подложки — открытый дескриптор файла на сетевой шаре: держать
    #: их один запрос значило бы платить эту цену за каждый поиск и за каждую
    #: картинку карты.
    _pipelines: dict[Path, object] = field(default_factory=dict)
    _packs: dict[str, object] = field(default_factory=dict)
    _pack_problems: dict[str, str] = field(default_factory=dict)

    def archive(self, archive_id: str) -> Archive | None:
        return self.archives.get(archive_id)

    def pipeline(self, archive: Archive):
        """Архивы с одним каталогом моделей используют одни ONNX-сессии."""
        with self.models_lock:
            models = archive.config.storage.models.resolve()
            if models not in self._pipelines:
                from ..faces.pipeline import Pipeline  # noqa: PLC0415 — тянет ONNX

                self._pipelines[models] = Pipeline(models)
            return self._pipelines[models]

    def map_pack(self, item: "Archive"):
        """Пакет подложки этого архива или `None`. Непригодный — не отказ страницы.

        Не отказ, потому что альтернатива у карты есть: сетевой источник либо
        пустой фон. Но и молчать нельзя — причина сохраняется и печатается
        рядом с картой, иначе «подложка пропала» выясняется гаданием.
        """
        with self.lock:
            if item.id in self._packs:
                return self._packs[item.id]
            from ..config import pack_index  # noqa: PLC0415
            from ..geo import tilepack  # noqa: PLC0415

            try:
                self._packs[item.id] = tilepack.open_pack(item.config.map,
                                                          pack_index(item.config))
            except tilepack.PackError as exc:
                self._pack_problems[item.id] = str(exc)
                self._packs[item.id] = None
            return self._packs[item.id]

    def pack_problem(self, item: "Archive") -> str | None:
        return self._pack_problems.get(item.id)

    def directory(self, *, read_only: bool = False) -> sqlite3.Connection:
        return directory.connect(self.workspace.directory, read_only=read_only)

    def prepare(self) -> None:
        """Индекс поиска каждого архива и схема справочника. Занятая база — не отказ."""
        directory_path = self.workspace.directory
        handle = directory.connect(directory_path, read_only=True) if directory_path.is_file() else None
        try:
            for archive in self.archives.values():
                if archive.exists:
                    conn = db.connect(archive.config.storage.database, read_only=True)
                    try:
                        directory.check_pair(handle, conn)
                    except directory.DirectoryError as exc:
                        raise ConfigError(f"Архив {archive.id!r}: {exc}") from exc
                    finally:
                        conn.close()
        finally:
            if handle is not None:
                handle.close()
        # Контейнеры кэша — только на чтение: писать в них имеет право процесс,
        # держащий `catalog.lock`, а веб им не владеет. Подключаются **все**
        # архивы: пока подключался только тот, что по умолчанию, упакованные
        # миниатюры и вырезки остальных отдавались как 404.
        from ..media import packstore  # noqa: PLC0415

        handle = directory.connect(self.workspace.directory)
        try:
            for archive in self.archives.values():
                if not archive.exists:
                    continue
                packstore.attach(archive.config)
                conn = archive.writable()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    directory.project(handle, conn)
                    conn.commit()
                    search.ensure(conn)
                except sqlite3.OperationalError as exc:
                    if not db.is_busy(exc):
                        raise
                finally:
                    conn.close()
        finally:
            handle.close()

    def close(self) -> None:
        """Закрывает всё, что держит открытые дескрипторы.

        Нужно при остановке: контейнеры кэша и подложки держат файлы на сетевой
        шаре открытыми, и оставлять их процессу, который уже не обслуживает
        запросы, незачем.
        """
        from ..media import cache as cache_mod  # noqa: PLC0415
        from ..media import packstore  # noqa: PLC0415

        with self.lock:
            for pack in self._packs.values():
                if pack is not None:
                    pack.close()
            self._packs.clear()
            self._pack_problems.clear()
        with self.models_lock:
            self._pipelines.clear()
        for archive in self.archives.values():
            store = cache_mod.store(cache_mod.thumbnails_root(
                archive.config.storage.cache))
            if isinstance(store, packstore.PackStore):
                store.close()
        cache_mod.set_store(None)
        self.session.close()


def build(workspace: Workspace, *, port: int | None, token: str | None = None,
          password_hash: str | None = None, host: str | None = None,
          allowed_hosts: tuple[str, ...] = ()) -> Application:
    archives = {}
    for entry in workspace.archives:
        config = entry.load(workspace.root)
        archives[entry.id] = Archive(id=entry.id, title=entry.title, config=config,
                                     scratch=entry.scratch)
    # `0.0.0.0` в список не попадает: это не адрес, по которому обращаются, а
    # указание слушать все интерфейсы. Допустимым `Host` он быть не может.
    bound = () if not host or security.is_loopback(host) or host in ("0.0.0.0", "::") \
        else (host.lower(),)
    # За прокси привязки нет вовсе, и список приходит из конфигурации.
    return Application(workspace=workspace, archives=archives,
                       session=security.Session(token, password_hash=password_hash,
                                                store=workspace.sessions),
                       port=port,
                       bound=bound or allowed_hosts)
