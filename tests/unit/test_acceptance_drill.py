"""Малая приёмка необратимых операций: копии кадров обязаны быть все.

По этому прогону человек ставит отметку `photoorg accept`, то есть открывает
корзину и запись в оригиналы. Приёмка, тихо выполненная на меньшем наборе, чем
заявлено, — это приёмка, про которую человек знает меньше, чем думает.
"""

from __future__ import annotations

import hashlib
import importlib.util
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from photoorg.config import ARCHIVE_ID

MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "acceptance_drill.py"


def _load():
    spec = importlib.util.spec_from_file_location("acceptance_drill", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


acceptance_drill = _load()


def test_frames_with_one_name_from_different_folders_are_all_copied(tmp_path,
                                                                    monkeypatch):
    """`IMG_0001.jpg` в двух днях съёмки — обычное дело для фотоархива.

    Копии складывались в плоскую папку по имени файла: вторая перезаписывала
    первую, словарь сумм терял запись, и удаление с возвратом прогонялись на
    неполном наборе без единого предупреждения (FINDINGS, 2026-09-26).
    """
    archive = tmp_path / "archive"
    first = archive / "2003" / "01" / "IMG_0001.jpg"
    second = archive / "2003" / "02" / "IMG_0001.jpg"
    for path, body in ((first, b"first"), (second, b"second")):
        path.parent.mkdir(parents=True)
        path.write_bytes(body)
    monkeypatch.setattr(acceptance_drill, "pick_frames",
                        lambda config, count: [first, second])

    digests = acceptance_drill.prepare(None, tmp_path / "work", 2)

    assert len(digests) == 2
    assert sorted(digests.values()) == sorted(
        hashlib.sha256(body).hexdigest() for body in (b"first", b"second"))
    frames = tmp_path / "work" / "frames"
    assert sorted(path.name for path in frames.iterdir()) == sorted(digests)


def test_a_file_missing_after_restore_is_a_mismatch_not_a_crash(tmp_path,
                                                               monkeypatch):
    """Частично неудачный возврат: отчёт обязан дойти до `restore_failed`.

    Сверка открывала каждый файл без проверки и падала `FileNotFoundError`
    раньше отчёта (ревью 2026-10-26).
    """
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "01-a.jpg").write_bytes(b"a")
    digests = {"01-a.jpg": hashlib.sha256(b"a").hexdigest(),
               "02-b.jpg": hashlib.sha256(b"b").hexdigest()}
    batch = SimpleNamespace(batch_id="b" * 32, moved=[1, 2])
    restored = SimpleNamespace(restored=[1], failed=[("02-b.jpg", "отказ")])
    lock = SimpleNamespace(acquire=lambda: None, release=lambda: None)
    conn = SimpleNamespace(commit=lambda: None, close=lambda: None)
    monkeypatch.setattr(acceptance_drill.locking, "WriterLock", lambda *a, **k: lock)
    monkeypatch.setattr(acceptance_drill.db, "connect", lambda *a, **k: conn)
    monkeypatch.setattr(acceptance_drill.trash, "send", lambda *a, **k: batch)
    monkeypatch.setattr(acceptance_drill.trash, "restore", lambda *a, **k: restored)
    monkeypatch.setattr(acceptance_drill.trash, "batch_root",
                        lambda config, batch_id: tmp_path / "trash" / batch_id)
    config = SimpleNamespace(archive=SimpleNamespace(path=str(archive)),
                             storage=SimpleNamespace(lock_file=tmp_path / "lock",
                                                     database=tmp_path / "db"))

    report = acceptance_drill.drill_trash(config, [1, 2], digests)

    assert report["mismatched"] == ["02-b.jpg"]
    assert report["restore_failed"] == 1


def test_trash_path_with_a_quote_stays_one_toml_string(tmp_path, monkeypatch):
    """Кавычка в имени каталога законна и не должна разрывать строку TOML."""
    import tomllib  # noqa: PLC0415

    work = tmp_path / 'acc "q" \\ dir'
    config_path = tmp_path / "scratch" / "acc" / "config.toml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text('[archive]\npath = "x"\n', encoding="utf-8")
    monkeypatch.setattr(acceptance_drill, "run", lambda command, cwd: None)

    acceptance_drill.open_scratch(tmp_path, work, "acc")

    parsed = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert parsed["trash"]["path"] == str(work / "trash")
    assert set(parsed) == {"archive", "trash"}


@pytest.mark.parametrize("name, expected", [("nt", "rmdir /s /q"),
                                            ("posix", "rm -rf --")])
def test_cleanup_hint_matches_the_platform(monkeypatch, name, expected):
    monkeypatch.setattr(acceptance_drill.os, "name", name)
    assert acceptance_drill.cleanup_command(Path("work")).startswith(expected)


def test_two_runs_on_one_day_get_different_archive_ids(tmp_path, monkeypatch,
                                                       capsys):
    """Воспроизведение находки: идентификатор брал из метки только дату.

    Второй прогон за день получал тот же `accept<ГГММДД>` и падал на
    `scratch open` уже после копирования кадров (ревью 2026-10-03).
    """
    class Stop(Exception):
        pass

    def stop(*_args, **_kwargs):
        raise Stop

    config = SimpleNamespace(trash=SimpleNamespace(path=str(tmp_path / "trash")))
    monkeypatch.setattr(acceptance_drill, "load", lambda path: config)
    monkeypatch.setattr(acceptance_drill, "prepare", stop)

    found = []
    for moment in (datetime(2026, 10, 4, 10, 0, 0), datetime(2026, 10, 4, 15, 30, 12)):
        monkeypatch.setattr(acceptance_drill, "datetime",
                            SimpleNamespace(now=lambda moment=moment: moment))
        with pytest.raises(Stop):
            acceptance_drill.main(["--config", str(tmp_path / "config.toml"), "--yes"])
        line = capsys.readouterr().out
        found.append(line.split("«", 1)[1].split("»", 1)[0])

    assert found[0] != found[1]
    assert all(ARCHIVE_ID.fullmatch(value) for value in found), found
