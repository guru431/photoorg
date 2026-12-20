"""Перезапуск ExifTool не принимает чужой сигнал конца за ответ нового процесса.

Настоящий ExifTool здесь не нужен: гонка живёт между потоком чтения прежнего
процесса и очередью нового, и воспроизводится подделкой `Popen`, у которой
моменты конца вывода задаются событиями.
"""

from __future__ import annotations

import io
import threading

from photoorg.metadata import exiftool


class GatedLines:
    """stdout, который отдаёт строки только после разрешения."""

    def __init__(self, lines: list[str], gate: threading.Event) -> None:
        self.lines = lines
        self.gate = gate

    def __iter__(self):
        self.gate.wait(5)
        yield from self.lines

    def close(self) -> None:
        pass


class FakeProc:
    def __init__(self, lines: list[str], gate: threading.Event) -> None:
        self.stdin = io.StringIO()
        self.stdout = GatedLines(lines, gate)
        self.stderr = io.StringIO("")

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0

    def kill(self) -> None:
        pass


def test_the_old_reader_end_does_not_reach_the_new_process(monkeypatch):
    """Поток прежнего процесса умирает после перезапуска — новый это не задевает.

    Поток читал очередь из атрибута в момент записи и клал свой завершающий None
    уже в очередь нового процесса: следующая пачка получала «процесс завершился
    неожиданно», перезапуск и так по кругу (ревью 2026-10-04).
    """
    old_gate, new_gate = threading.Event(), threading.Event()
    spare = threading.Event()
    spare.set()
    procs = [FakeProc([], old_gate), FakeProc(["13.40", "{ready}"], new_gate),
             FakeProc([], spare)]
    monkeypatch.setattr(exiftool.subprocess, "Popen",
                        lambda *args, **kwargs: procs.pop(0))

    tool = exiftool.ExifTool("exiftool", timeout=2)
    tool.start()
    old_reader = tool._reader
    tool.restart()

    # Прежний процесс заканчивает вывод уже после перезапуска, и раньше, чем
    # новый успевает ответить.
    old_gate.set()
    old_reader.join(5)
    new_gate.set()

    assert tool.version() == "13.40"
    assert tool.stats.restarts == 1
