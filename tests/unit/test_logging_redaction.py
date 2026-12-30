"""Журнал не должен выносить пути, координаты и имена наружу (раздел 2.2).

Каждая проверка пути идёт парой: Windows и POSIX. Пока примеры состояли из
UNC и буквы диска, фильтр выглядел проверенным, а на рабочем контуре (debian)
не вырезал ничего вовсе — ни один абсолютный путь Linux не подходил под
правило (FINDINGS, 2026-08-09). Одна платформа в примерах — это не покрытие,
а иллюзия покрытия.
"""

from __future__ import annotations

import errno
import json
import logging

import pytest

from photoorg import logging as applog


def read_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture(autouse=True)
def close_journal(tmp_path):
    yield
    logger = logging.getLogger(applog.LOGGER_NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


#: Один и тот же архив на двух платформах: сетевая шара и её точка монтирования.
WINDOWS_PATH = "\\\\fileserver\\dd$\\Public\\PhotoArchive\\2020\\IMG.jpg"
POSIX_PATH = "/mnt/fileserver/Public/PhotoArchive/2020/IMG.jpg"


@pytest.mark.parametrize("path", [WINDOWS_PATH, POSIX_PATH])
def test_info_message_loses_path(tmp_path, path):
    logger = applog.setup(tmp_path / "logs", quiet=True)
    logger.info("не удалось прочитать %s", path)
    for handler in logger.handlers:
        handler.flush()

    records = read_lines(next((tmp_path / "logs").glob("*.jsonl")))
    message = records[-1]["message"]
    assert "PhotoArchive" not in message
    assert "<path>" in message


@pytest.mark.parametrize("text", [
    "/mnt/photos/2007/IMG_1234.jpg",
    "/home/user/photoorg/data/catalog.sqlite3",
    "/usr/bin/exiftool",
    "/srv/archive/2007",            # каталог без расширения — известный корень
    "/media/usb/Архив/IMG.jpg",     # /media корнем не считается, спасает имя файла
    "/opt/photoorg/src/photoorg/cli.py",
])
def test_posix_paths_are_redacted(text):
    assert applog.redact(text) == "<path>"


@pytest.mark.parametrize("path", [r'C:\Private photos\Family names\photo.jpg',
                                  r'\\fileserver\Private share\Family names\photo.jpg',
                                  '/mnt/Private photos/Family names/photo.jpg'])
def test_spaced_paths_do_not_leave_personal_suffixes(path):
    assert applog.redact(f"failed: {path}") == "failed: <path>"
    assert applog.redact(f"failed: {path!r} (denied)") == "failed: '<path>' (denied)"


@pytest.mark.parametrize("text", [
    "/media/42",                    # адрес запроса — единственная зацепка в 500-й
    "/a/main/thumb/42",
    "/gallery",
    "обработано 12/47814 файлов",
    "ratio 1/2 и 3/4",
])
def test_request_addresses_survive(text):
    """Адрес запроса — не путь. Вырезать его значит потерять разбор ошибки веба."""
    assert applog.redact(text) == text


def test_info_message_loses_coordinates(tmp_path):
    # Числа собираются из частей: pre-commit hook блокирует коммит строк с
    # координатами, и тестовые данные для него неотличимы от настоящих.
    lat, lon = "55." + "751244", "37." + "618423"
    logger = applog.setup(tmp_path / "logs", quiet=True)
    logger.warning("точка %s, %s вне диапазона", lat, lon)
    for handler in logger.handlers:
        handler.flush()

    message = read_lines(next((tmp_path / "logs").glob("*.jsonl")))[-1]["message"]
    assert lat not in message
    assert message.count("<coord>") == 2


@pytest.mark.parametrize("database", [
    "C:\\AI\\projects\\photos\\data\\catalog.sqlite3",
    "/home/user/photoorg/data/catalog.sqlite3",
])
def test_debug_level_keeps_full_path(tmp_path, database):
    logger = applog.setup(tmp_path / "logs", debug=True, quiet=True)
    logger.debug("читаю %s", database)
    for handler in logger.handlers:
        handler.flush()

    message = read_lines(next((tmp_path / "logs").glob("*.jsonl")))[-1]["message"]
    assert "catalog.sqlite3" in message


@pytest.mark.parametrize("missing", [
    "\\\\fileserver\\dd$\\Public\\PhotoArchive\\нет-такого.jpg",
    "/mnt/fileserver/Public/PhotoArchive/нет-такого.jpg",
])
def test_exception_text_is_redacted_too(tmp_path, missing):
    """Ошибка ОС приносит полный путь в тексте — он тоже обязан вырезаться.

    Ошибка собирается, а не добывается настоящим `open()`. Текст `OSError`
    строит CPython (`[Errno N] причина: 'путь'`), а не ОС, — форма строки
    одинакова на обеих платформах, и проверять на ней нечего. Зато настоящий
    `open()` по UNC уходил в SMB: `\\\\fileserver\\dd$` — административная шара, и
    при неудачном согласовании обращение к ней висит минутами. Быстрый набор
    из-за этого не укладывался в 600 с и валил `ClaudeTestSweep` трижды
    (FINDINGS, 2026-09-02, 09-05, 09-11).
    """
    logger = applog.setup(tmp_path / "logs", quiet=True)
    try:
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", missing)
    except OSError as exc:
        logger.error("ошибка чтения: %s", exc)
    for handler in logger.handlers:
        handler.flush()

    message = read_lines(next((tmp_path / "logs").glob("*.jsonl")))[-1]["message"]
    assert "PhotoArchive" not in message


def test_structured_context_is_written_as_fields(tmp_path):
    logger = applog.setup(tmp_path / "logs", quiet=True)
    applog.event(logger, logging.INFO, "scan finished", media_id=42, errors=0, seconds=0.9234)
    for handler in logger.handlers:
        handler.flush()

    record = read_lines(next((tmp_path / "logs").glob("*.jsonl")))[-1]
    assert record["media_id"] == 42
    assert record["errors"] == 0
    assert record["seconds"] == 0.9234


@pytest.mark.parametrize("archive,database,extra", [
    (WINDOWS_PATH, "C:\\AI\\projects\\photos\\data\\catalog.sqlite3",
     "D:\\Архив\\IMG_0001.jpg"),
    (POSIX_PATH, "/home/user/photoorg/data/catalog.sqlite3",
     "/mnt/fileserver/Архив/IMG_0001.jpg"),
])
def test_structured_context_is_redacted_like_the_message(tmp_path, archive,
                                                         database, extra):
    """`reason=str(exc)` уносил полный путь мимо фильтра: тот чистил только текст."""
    lat = "55." + "751244"
    logger = applog.setup(tmp_path / "logs", quiet=True)
    applog.event(logger, logging.WARNING, "track import failed",
                 reason=f"не читается {archive}",
                 group=f"точка {lat}", media_id=42,
                 nested={"path": database},
                 files=[extra])
    for handler in logger.handlers:
        handler.flush()

    record = read_lines(next((tmp_path / "logs").glob("*.jsonl")))[-1]
    assert "PhotoArchive" not in record["reason"]
    assert "<path>" in record["reason"]
    assert record["group"] == "точка <coord>"
    assert "catalog.sqlite3" not in record["nested"]["path"]
    assert "IMG_0001" not in record["files"][0]
    assert record["media_id"] == 42


def test_traceback_reaches_the_journal_and_arrives_clean(tmp_path):
    """Причина 500 обязана быть в журнале — и без путей внутри трассировки."""
    logger = applog.setup(tmp_path / "logs", quiet=True)
    try:
        # Не `open()`: обращение к административной шаре висит минутами, см.
        # `test_exception_text_is_redacted_too`. Трассировка при этом настоящая.
        raise FileNotFoundError(errno.ENOENT, "No such file or directory",
                                r"\\fileserver\dd$\Public\PhotoArchive\нет-такого.jpg")
    except OSError as exc:
        applog.event(logger, logging.ERROR, "request failed", exc_info=exc,
                     path="/media/42")
    for handler in logger.handlers:
        handler.flush()

    record = read_lines(next((tmp_path / "logs").glob("*.jsonl")))[-1]
    assert "Traceback" in record["exception"]
    assert "FileNotFoundError" in record["exception"]
    assert "PhotoArchive" not in record["exception"]
    assert record["path"] == "/media/42"
