r"""Журналирование.

Правило раздела 2.2: журнал не содержит содержимого изображений, эмбеддингов,
координат и имён людей. На уровне INFO путь заменяется на `media_id`, человек —
на `person_id`; полные пути допускаются только на DEBUG, выключенном по
умолчанию.

Дисциплина вызова обеспечивает это в первую очередь, но одной дисциплины мало:
любая ошибка ОС приносит полный путь в тексте исключения. Поэтому на уровнях
выше DEBUG работает фильтр, который вырезает пути и координаты из уже
сформированного сообщения.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

LOGGER_NAME = "photoorg"

# Путь Windows: UNC или буква диска, минимум один разделитель. Разделитель
# допускается удвоенным: в тексте исключения путь приходит через repr, где
# каждый обратный слэш уже экранирован.
_SEP = r"\\{1,2}"
_UNC_COMPONENT = r"[^\\\r\n\"'<>|]+"
_PATH_TAIL = r"[^\r\n\"'<>|]*"
_WINDOWS_PATH = rf"(?:{_SEP}{_SEP}[^\s\\]+{_SEP}{_UNC_COMPONENT}|[A-Za-z]:{_SEP}){_PATH_TAIL}"

# Путь POSIX. Пока правило состояло из одной буквы диска и UNC, на рабочем
# контуре (debian с 2026-08-08) фильтр по путям был no-op целиком: ни один
# абсолютный путь Linux под него не подходил, и обещание docs/privacy.md о
# журнале без путей там не выполнялось (FINDINGS, 2026-08-09).
#
# «Строка, начинающаяся со слэша» путём не считается: ровно так же выглядит
# адрес запроса, который веб кладёт в журнал намеренно (`path="/media/42"`), и
# без него 500-я не разбирается. Нужен один из двух признаков, которых у адреса
# запроса нет: известный корень файловой системы либо имя файла с расширением
# на конце. Каталог `/media` в список корней не входит по той же причине —
# `/media/usb/фото.jpg` перехватывается вторым признаком.
_POSIX_ROOT = r"mnt|home|srv|opt|usr|etc|var|tmp|root|run|proc|sys|boot|dev|lib|s?bin"
_POSIX_ROOTED = rf"/(?:{_POSIX_ROOT})/{_PATH_TAIL}"
_POSIX_NAMED = r"(?:/[^\r\n\"'<>|,;:/]+)+/[^\r\n\"'<>|,;:/]+\.[A-Za-z0-9]{1,8}"

_PATH_RE = re.compile(rf"{_WINDOWS_PATH}|{_POSIX_ROOTED}|{_POSIX_NAMED}")
# Одиночная координата в свободном тексте неотличима от числа с дробью.
# Дробные метрики передавайте числовыми полями event(): фильтр их сохраняет.
_COORD_RE = re.compile(r"\b-?\d{1,3}\.\d{4,}\b")


def redact(text: str) -> str:
    """Единственное место, где вырезаются пути и координаты.

    Функция одна на всё: сообщение, структурированный контекст и трассировку
    чистит один и тот же код. Пока чистилось только `record.getMessage()`,
    `reason=str(exc)` в контексте уносил полный путь мимо фильтра — а добавить
    туда трассировку значило бы просто расширить ту же утечку.
    """
    return _COORD_RE.sub("<coord>", _PATH_RE.sub("<path>", text))


def _redacted_value(value):
    """Контекст события: чистятся строки на любой глубине, числа не трогаются."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: _redacted_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redacted_value(item) for item in value]
    return value


class RedactFilter(logging.Filter):
    """Убирает пути и координаты из сообщений уровня выше DEBUG."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno <= logging.DEBUG:
            return True
        message = record.getMessage()
        redacted = redact(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


class _RedactingFormatter(logging.Formatter):
    """Общее для обоих форматов: трассировка проходит ту же чистку, что сообщение.

    Текст исключения приносит полный путь чаще, чем сообщение: любая ошибка ОС
    состоит из него целиком. Трассировка чистится на всех уровнях, включая
    DEBUG: послабление, ради которого существует DEBUG, распространяется на
    сообщение и контекст, а трассировка попадает в журнал редко и почти всегда
    там, где его потом кому-то показывают.
    """

    def formatException(self, exc_info) -> str:  # noqa: N802 — имя из logging
        return redact(super().formatException(exc_info))


class JsonFormatter(_RedactingFormatter):
    """Одна строка JSON на запись — журнал читается и глазами, и скриптом."""

    def format(self, record: logging.LogRecord) -> str:
        clean = record.levelno > logging.DEBUG
        payload = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in getattr(record, "context", {}).items():
            payload[key] = _redacted_value(value) if clean else value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


class ConsoleFormatter(_RedactingFormatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")


class DailyFileHandler(logging.FileHandler):
    """Файл `photoorg-YYYY-MM-DD.jsonl` по дате записи, а не по дате запуска.

    Имя фиксировалось один раз в `setup()`, и веб-процесс, живущий неделями,
    писал всё в файл дня старта (ревью 2026-10-03). `TimedRotatingFileHandler`
    не подходит: он переименовывает прожитый файл в `имя.суффикс`, то есть меняет
    принятую схему имён. Здесь при смене даты прежний файл просто закрывается,
    а следующий открывается под своим днём — как `RotatingFileHandler` меняет
    поток внутри `emit` под замком обработчика. Дата берётся у самой записи
    (`record.created`), а не у часов, и потому проверяется без них.

    День — **местный**, как и у прежнего имени из `setup()`: файл ищет человек,
    и «журнал за сегодня» для него — сегодня по его часам. Поле `ts` внутри
    записи при этом в UTC, так что имя файла и дата в `ts` расходятся у записей
    между местной полуночью и полуночью UTC (при UTC+3 — первые три часа суток).
    Прежняя фраза «та же, что в поле `ts`» этого не оговаривала и читалась как
    обещание суточной выборки по имени файла (FINDINGS, 2026-10-10).
    """

    def __init__(self, log_dir: Path) -> None:
        self._dir = log_dir
        self._day = ""
        # delay=True: файл открывается первой записью, когда её день уже известен.
        super().__init__(log_dir / "photoorg.jsonl", encoding="utf-8", delay=True)

    def emit(self, record: logging.LogRecord) -> None:
        day = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d")
        if day != self._day:
            if self.stream is not None:
                self.stream.close()
                self.stream = None
            self._day = day
            self.baseFilename = str((self._dir / f"photoorg-{day}.jsonl").absolute())
        super().emit(record)


def setup(log_dir: Path | None = None, *, debug: bool = False,
          quiet: bool = False) -> logging.Logger:
    """Настраивает корневой логгер приложения. Повторный вызов переинициализирует."""
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.DEBUG if debug else logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    redact = RedactFilter()

    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.WARNING if quiet else (logging.DEBUG if debug else logging.INFO))
    console.setFormatter(ConsoleFormatter())
    console.addFilter(redact)
    logger.addHandler(console)

    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = DailyFileHandler(log_dir)
        file_handler.setLevel(logging.DEBUG if debug else logging.INFO)
        file_handler.setFormatter(JsonFormatter())
        file_handler.addFilter(redact)
        logger.addHandler(file_handler)

    return logger


def detach_file_handlers() -> None:
    """Закрывает файловые обработчики журнала.

    Нужно ровно одной операции — уничтожению данных этой машины: открытый
    журнал в Windows удалить нельзя, и очистка каталога `logs` отчиталась бы об
    отказе на файле, который держит она сама.
    """
    logger = logging.getLogger(LOGGER_NAME)
    for handler in list(logger.handlers):
        if isinstance(handler, logging.FileHandler):
            logger.removeHandler(handler)
            handler.close()


def get(name: str | None = None) -> logging.Logger:
    return logging.getLogger(LOGGER_NAME if name is None else f"{LOGGER_NAME}.{name}")


def event(logger: logging.Logger, level: int, message: str, *,
          exc_info=None, **context) -> None:
    """Структурированное событие: контекст попадает в JSON отдельными полями.

    `exc_info` — отдельным именованным аргументом, а не полем контекста: он
    доходит до `logging` как есть, и трассировку чистит форматтер.
    """
    logger.log(level, message, exc_info=exc_info, extra={"context": context})
