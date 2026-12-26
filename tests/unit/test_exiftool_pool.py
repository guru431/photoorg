"""Пачка держит один эксклюзивный канал ExifTool до получения ответа."""

from threading import Event, Lock

import pytest

from photoorg import paths
from photoorg.scanner import runner


def test_next_batch_uses_the_free_exiftool_process(monkeypatch):
    release_first = Event()
    entered_first = Event()
    calls = Lock()
    active = set()
    overlaps = []

    class Tool:
        def __init__(self, *_args, **_kwargs):
            pass

        def read_batch(self, batch, **_kwargs):
            name = batch[0]
            with calls:
                if self in active:
                    overlaps.append(name)
                active.add(self)
            try:
                if name == "first.jpg":
                    entered_first.set()
                    assert release_first.wait(2)
                elif name == "second.jpg":
                    assert entered_first.wait(2)
                elif name == "third.jpg":
                    release_first.set()
                return [{"SourceFile": name}]
            finally:
                with calls:
                    active.discard(self)

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(runner, "ExifTool", Tool)
    monkeypatch.setattr(runner, "EXIFTOOL_BATCH", 1)
    names = ["first.jpg", "second.jpg", "third.jpg"]
    with runner.ExifToolPool("unused", size=2) as pool:
        records, failed = pool.read(names)

    assert not overlaps
    assert not failed
    assert records.keys() == {paths.path_key(name) for name in names}


def test_start_failure_stops_started_and_partly_started_exiftool_processes(monkeypatch):
    tools = []
    failure = OSError("невозможно запустить следующий процесс")

    class Tool:
        def __init__(self, *_args, **_kwargs):
            self.number = len(tools)
            self.active = False
            tools.append(self)

        def start(self):
            self.active = True
            if self.number == 1:
                raise failure

        def stop(self):
            self.active = False

    monkeypatch.setattr(runner, "ExifTool", Tool)
    with pytest.raises(OSError) as exc:
        with runner.ExifToolPool("unused", size=3):
            pytest.fail("Пул запустился")
    assert exc.value is failure
    assert not any(tool.active for tool in tools)
