r"""Журнал переходит на файл нового дня, не дожидаясь перезапуска процесса.

Имя фиксировалось в `setup()`, и веб-процесс, живущий неделями, писал всё в
файл даты старта (ревью 2026-10-03). Часы не нужны: дата берётся у записи.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime

from photoorg import logging as applog


def record_at(moment: datetime, message: str) -> logging.LogRecord:
    record = logging.LogRecord("photoorg.test", logging.INFO, __file__, 1,
                               message, (), None)
    record.created = moment.timestamp()
    return record


def test_a_record_after_midnight_goes_to_the_next_days_file(tmp_path):
    handler = applog.DailyFileHandler(tmp_path)
    handler.setFormatter(applog.JsonFormatter())
    try:
        handler.handle(record_at(datetime(2026, 10, 4, 23, 59, 59), "вечер"))
        handler.handle(record_at(datetime(2026, 10, 5, 0, 0, 1), "утро"))
        handler.handle(record_at(datetime(2026, 10, 5, 9, 0, 0), "день"))
        handler.handle(record_at(datetime(2026, 10, 4, 23, 59, 58), "задержавшаяся"))
        handler.handle(record_at(datetime(2026, 10, 5, 9, 0, 1), "снова день"))
    finally:
        handler.close()

    def messages(name: str) -> list[str]:
        lines = (tmp_path / name).read_text(encoding="utf-8").splitlines()
        return [json.loads(line)["message"] for line in lines]

    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "photoorg-2026-10-04.jsonl", "photoorg-2026-10-05.jsonl"]
    assert messages("photoorg-2026-10-04.jsonl") == ["вечер", "задержавшаяся"]
    assert messages("photoorg-2026-10-05.jsonl") == ["утро", "день", "снова день"]


def test_setup_writes_through_the_daily_handler(tmp_path):
    """`detach_file_handlers` ищет `FileHandler` — подкласс им остаётся."""
    logger = applog.setup(tmp_path / "logs", quiet=True)
    try:
        handlers = [item for item in logger.handlers
                    if isinstance(item, logging.FileHandler)]
        assert [type(item) for item in handlers] == [applog.DailyFileHandler]
    finally:
        applog.detach_file_handlers()
