"""Workspace preflight, archive binding, and web startup commands."""

from __future__ import annotations

import argparse
import getpass
import sqlite3
import sys
from contextlib import closing

from . import db, passwords, web, workspace
from .cli_support import EXIT_ERROR, EXIT_OK
from .config import Config, ConfigError, load


def _select_config(args: argparse.Namespace) -> Config:
    """Какой архив обслуживает эта команда.

    Явный `--config` продолжает означать ровно то, что означал: этот файл и
    никакой другой. Рабочее пространство подключается там, где файл не назван, —
    тогда `--archive` выбирает архив, а без него берётся первый из
    `photoorg.toml`. Если файла пространства нет вовсе, поведение прежнее.
    """
    if args.config:
        if args.archive:
            raise ConfigError(
                "--config и --archive вместе не имеют смысла: первый называет "
                "конкретный файл конфигурации, второй выбирает архив из "
                "photoorg.toml. Оставьте один.")
        return load(args.config)
    space = workspace.load()
    return space.config(args.archive)


# --- архивы рабочего пространства -------------------------------------------

def cmd_config_check(_config: Config | None, args: argparse.Namespace) -> int:
    if args.config or args.archive:
        configs = [_select_config(args)]
        workspace.of_config(configs[0])
    else:
        space = workspace.load()
        configs = [entry.load(space.root) for entry in space.archives]
    for config in configs:
        print(f"{config.archive_id}: конфигурация проверена")
    return EXIT_OK


def cmd_archive_rebind(config: Config, args: argparse.Namespace) -> int:
    from . import rebind  # noqa: PLC0415

    count = rebind.apply(config, args.new_path, sample=args.sample, confirmed=args.yes)
    print(f"Проверено файлов: {count}.")
    if args.yes:
        print("Каталог перепривязан. Укажите новый путь в [archive].path перед запуском.")
    else:
        print("План проверен. Для фиксации используйте --yes.")
    return EXIT_OK


def cmd_archives(config: Config, args: argparse.Namespace) -> int:
    """Что вообще есть в рабочем пространстве и в каком оно состоянии."""
    space = workspace.of_config(config)
    print(f"Справочник людей: {space.directory}"
          + ("" if space.directory.is_file() else "  (ещё не создан)"))
    print(f"Файл пространства: {space.path or 'нет — один архив из config.toml'}")
    print()
    print(f"{'id':<14} {'файлов':>9}  {'база':>9}  архив")
    for entry in space.archives:
        try:
            archive_config = entry.load(space.root)
        except ConfigError as exc:
            print(f"{entry.id:<14} {'—':>9}  {'—':>9}  ОТКАЗ: {exc}")
            continue
        database = archive_config.storage.database
        if not database.is_file():
            print(f"{entry.id:<14} {'—':>9}  {'нет':>9}  "
                  f"{archive_config.archive.path}")
            continue
        conn = db.connect(database, read_only=True)
        try:
            files = conn.execute(
                "SELECT COUNT(*) AS n FROM media_files").fetchone()["n"]
        finally:
            conn.close()
        size = database.stat().st_size / 1e6
        print(f"{entry.id:<14} {files:>9}  {size:>8.0f}М  {archive_config.archive.path}")
    return EXIT_OK


# --- serve ------------------------------------------------------------------

def cmd_serve(config: Config, args: argparse.Namespace) -> int:
    space = workspace.of_config(config)

    # Схема проверяется до старта, а не при первом запросе. `serve` миграций не
    # применяет намеренно — это делает `init` под `catalog.lock`, — но и молча
    # подниматься на устаревшей схеме нельзя: новый код на старой базе отвечает
    # пятисоткой на странице, а не понятным отказом (FINDINGS, 2026-08-12).
    for entry in space.archives:
        try:
            scope = config if entry.id == config.archive_id else entry.load(space.root)
            if not scope.storage.database.is_file():
                raise ConfigError("База не создана")
            with closing(db.connect(scope.storage.database, read_only=True)) as conn:
                pending = db.pending(conn)
            if pending:
                raise ConfigError("не применены миграции: " +
                                  ", ".join(f"{m.version:03d}-{m.name}" for m in pending))
        except (ConfigError, OSError, ValueError, sqlite3.Error) as exc:
            print(f"Отказ: архив {entry.id}: {exc}.\n"
                  f"Применить: photoorg --archive {entry.id} init (остановив службу).",
                  file=sys.stderr)
            return EXIT_ERROR

    socket_path = args.socket or config.web.socket
    if socket_path:
        if args.host or args.port is not None:
            print("--socket несовместим с --host/--port: это два "
                  "взаимоисключающих способа слушать.", file=sys.stderr)
            return EXIT_ERROR
        # Требование стоит в конфигурации в ветке `[web].socket`, и флаг,
        # перекрывающий отсутствующий ключ, его обходил. С пустым списком
        # проверка `Host` отвергает и собственный адрес сервера: 403 на каждой
        # странице через прокси. Правило то же, что в `config.load`, и отказ
        # тот же — служба, которая никому не отвечает, хуже неподнявшейся.
        if not config.web.allowed_hosts:
            raise ConfigError(
                "--socket, как и [web].socket, требует [web].allowed_hosts — "
                "списка имён, допустимых в заголовке Host. При TCP список "
                "брался из адреса привязки, у сокета адреса нет, и узнать его "
                "неоткуда.")
        # Сокет отдаёт наружу только Apache, и с 2026-10-21 он отдаёт его по TLS
        # (photos.example.org, deploy/apache-vhost.conf). Схема `http://` печатала бы
        # адрес открытого порта, на котором имя только уводит на https.
        public = f"https://{config.web.allowed_hosts[0]}{config.web.root_path}/"
        server = web.create(space, socket_path=socket_path,
                            root_path=config.web.root_path,
                            allowed_hosts=config.web.allowed_hosts,
                            token=config.web.token,
                            password_hash=config.web.password_hash,
                            public_url=public)
        print(f"Интерфейс: {web.address_of(server)}")
        print(f"Слушает сокет {socket_path}. Наружу отдаёт обратный прокси; "
              "прямого TCP-порта у интерфейса нет намеренно.")
    else:
        # Умолчания берутся из `[web]`, флаги их перекрывают. Значение `None`
        # означает «флаг не задан»: `--port 0` — осмысленная величина, и отличить
        # её от отсутствия флага по самому числу нельзя.
        host = config.web.host if args.host is None else args.host
        port = config.web.port if args.port is None else args.port
        allow_non_loopback = args.allow_non_loopback or config.web.allow_non_loopback

        if not web.is_loopback(host) and not allow_non_loopback:
            print(f"Отказ: {host} — не loopback. Интерфейс отдаёт личные "
                  "фотографии, координаты и в дальнейшем биометрию; выставлять его в "
                  "сеть можно только осознанно — флагом --allow-non-loopback или "
                  "[web].allow_non_loopback в конфигурации.",
                  file=sys.stderr)
            return EXIT_ERROR

        server = web.create(space, host=host, port=port, token=config.web.token,
                            password_hash=config.web.password_hash)
        # Постоянный токен в stdout — это постоянный ключ в файле журнала:
        # автозапуск перенаправляет вывод в `serve-task.log`, а журналы тайлят,
        # пересылают и реплицируют. Одноразовый жил там до перезапуска,
        # постоянный лежал бы вечно. Пароль не печатается по той же причине,
        # усиленной вдвое: его знает человек.
        print("Интерфейс: "
              f"{web.url_of(server) if server.app.session.ephemeral else web.address_of(server)}")

    if len(space.archives) > 1:
        print("Архивы: " + ", ".join(f"{entry.id} ({entry.title})"
                                     for entry in space.archives))
    if config.web.password_hash:
        print("Вход по паролю — в конфигурации только его scrypt-запись, сам "
              "пароль не хранится нигде. Форма отправляет его телом запроса, "
              "поэтому он не попадает ни в историю браузера, ни в журнал "
              "обращений обратного прокси. Дальше неделю работает cookie, "
              "продлеваясь на каждом заходе. Ctrl+C — остановить.")
    elif config.web.token:
        print("Токен постоянный — он в [web].token конфигурации, и в вывод не "
              "печатается. Откройте адрес и введите его в форму входа: она "
              "отправляет токен телом запроса, поэтому он не попадает ни в "
              "историю браузера, ни в журнал обращений обратного прокси. "
              "Дальше работает cookie. Ctrl+C — остановить.")
    else:
        print("Токен действует до завершения команды. Ctrl+C — остановить.")
    if not socket_path and not web.is_loopback(host):
        print(f"ВНИМАНИЕ: сервер слушает {host} — не loopback-адрес. Архив "
              "доступен всей сети по открытому http.", file=sys.stderr)

    try:
        web.run(server)
    except KeyboardInterrupt:
        print("\nОстановлено")
    return EXIT_OK


# --- web --------------------------------------------------------------------

def cmd_web_password(config: Config, args: argparse.Namespace) -> int:
    """Создаёт scrypt-запись пароля интерфейса для `[web].password_hash`.

    Пароль спрашивается, а не берётся ключом командной строки: аргумент осел бы
    в истории оболочки и был бы виден в списке процессов всем на машине.

    Готовая строка печатается, а не вписывается в `config.toml` сама. Писателя
    TOML у проекта нет, и заводить его ради одной строки значило бы, что
    комментарии и порядок ключей в конфигурации переживают команду по
    случайности, а не по устройству. Правка руками стоит одной вставки и делает
    очевидным, какой файл изменился.
    """
    try:
        first = getpass.getpass("Пароль интерфейса: ")
        second = getpass.getpass("Ещё раз: ")
    except (EOFError, KeyboardInterrupt):
        print("\nОтменено", file=sys.stderr)
        return EXIT_ERROR

    if first != second:
        print("Пароли не совпали — запись не создана.", file=sys.stderr)
        return EXIT_ERROR
    if len(passwords.normalize(first)) < passwords.MIN_LENGTH:
        print(f"Пароль короче {passwords.MIN_LENGTH} символов. Это не "
              "формальность: интерфейс отвечает всей локальной сети через "
              "обратный прокси.", file=sys.stderr)
        return EXIT_ERROR

    print()
    print("Впишите строку в config.toml, секция [web]:")
    print()
    print(f'password_hash = "{passwords.hash_password(first)}"')
    print()
    if config.web.token:
        print("И уберите оттуда token: два входа в один архив закрывают его по "
              "слабейшему, конфигурация с обоими не принимается.")
    print("Затем перезапустите интерфейс. Прежние сессии переживут перезапуск "
          "только если пароль не менялся: cookie — производное от этой записи.")
    return EXIT_OK
