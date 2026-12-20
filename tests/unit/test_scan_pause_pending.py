"""Сетевая пауза сохраняет число необработанных файлов в отчёте сканирования."""

import pytest

from photoorg.media import cache
from photoorg.scanner import runner


def test_pending_files_are_counted_when_the_network_does_not_return(config, monkeypatch):
    scanner = runner.Scanner(config, None)
    block = [object() for _ in range(5)]

    def write_part(*args):
        scanner.network_error_streak = runner.NETWORK_ERROR_LIMIT
        return block[2:]

    def pause():
        raise runner.NetworkPaused("архив недоступен")

    monkeypatch.setattr(scanner, "_write_part", write_part)
    monkeypatch.setattr(scanner, "_wait_for_root", pause)
    monkeypatch.setattr(cache, "sweep_deletions", lambda *args, **kwargs: None)
    with pytest.raises(runner.NetworkPaused):
        scanner._write_block(None, 1, 1, block, {}, {}, {})
    assert scanner.counters.as_dict()["pending_after_pause"] == 3
