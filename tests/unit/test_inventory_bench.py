"""Замер чтения в `photoorg inventory`: поток, а не файл целиком, и без падения.

Файл читался в память целиком пулом до шестнадцати потоков, а в выборку
попадают видео; исчезнувший между обходом и замером файл ронял весь запуск
необработанным `OSError` (ревью 2026-10-26).
"""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from photoorg import fileops, inventory


def test_a_short_sample_reports_every_level_and_its_limit(tmp_path, monkeypatch):
    files = [SimpleNamespace(rel_path=f"{n}.jpg", size=300_000) for n in range(2)]
    monkeypatch.setattr(inventory, "_read_full", lambda path: 300_000)
    result = inventory.bench_throughput(Walker(tmp_path), files, [1, 2, 4], 10)
    assert [row["workers"] for row in result] == [1, 2, 4]
    assert [row["files"] for row in result] == [1, 1, 0]
    assert all(row.get("note") for row in result)
    assert result[-1]["mb_per_s"] is None


@pytest.mark.parametrize("mode", ["short", "small", "unreadable"])
def test_inventory_publishes_a_report_without_inventing_missing_measurements(
        config, archive_dir, monkeypatch, mode):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 14, 12, 0, tzinfo=tz)

    (archive_dir / "synthetic.bin").write_bytes(b"x" * (210_000 if mode != "small" else 10))
    monkeypatch.setattr(inventory, "datetime", Clock)
    monkeypatch.setattr(inventory, "hardware", lambda root: {
        "cpu": "test", "logical_cpus": 2, "ram_bytes": 0, "gpu": "test",
        "drive_total": 1000, "drive_free": 500, "long_paths_enabled": True, "python": "test"})
    monkeypatch.setattr(inventory, "_read_full",
                        lambda path: None if mode == "unreadable" else 210_000)

    report, payload = inventory.run(config, sample_size=0, bench_files=10, bench_workers=(1, 2))
    data = json.loads(payload.read_text(encoding="utf-8"))
    assert len(data["throughput"]) == 2
    assert sum(row["files"] for row in data["small_reads"]) == int(mode == "small")
    text = report.read_text(encoding="utf-8")
    assert "Замер не выполнен" in text
    if mode == "short":
        assert "Сокращённая выборка: 1 из 10" in text
    else:
        assert "`io_workers`" not in text
        assert "Максимум" not in text

    if mode == "short":
        published = payload.read_bytes()
        replace = fileops.os.replace

        def fail_json_publish(source, target):
            if target.endswith(payload.name):
                raise OSError("публикация JSON прервана")
            replace(source, target)

        monkeypatch.setattr(fileops.os, "replace", fail_json_publish)
        with pytest.raises(OSError, match="публикация JSON прервана"):
            inventory.run(config, sample_size=0, skip_bench=True)
        assert payload.read_bytes() == published
        assert not list(payload.parent.glob("*.part"))


class Walker:
    def __init__(self, root):
        self.root = root

    def absolute(self, rel_path):
        return str(self.root / rel_path)


def test_small_reads_report_levels_without_enough_files(tmp_path, monkeypatch):
    monkeypatch.setattr(inventory, "_read_head", lambda path: 10)
    files = [SimpleNamespace(rel_path="synthetic.jpg")]
    result = inventory.bench_small_reads(Walker(tmp_path), files, [1, 2, 4], 10)
    assert [row["workers"] for row in result] == [1, 2, 4]
    assert [row["files"] for row in result] == [1, 0, 0]
    assert all(row["ms_per_file"] is None and row["note"] for row in result[1:])


def test_a_vanished_file_is_counted_not_fatal(tmp_path):
    (tmp_path / "a.jpg").write_bytes(b"x" * 300_000)
    (tmp_path / "b.jpg").write_bytes(b"y" * 300_000)
    files = [SimpleNamespace(rel_path=name, size=300_000)
             for name in ("a.jpg", "b.jpg", "gone.jpg")]

    throughput = inventory.bench_throughput(Walker(tmp_path), files, [2], 3)
    small = inventory.bench_small_reads(Walker(tmp_path), files, [2], 3)

    assert throughput[0]["files"] == 2 and throughput[0]["errors"] == 1
    assert throughput[0]["bytes"] == 600_000
    assert small[0]["errors"] == 1


def test_the_full_read_goes_in_portions(tmp_path, monkeypatch):
    monkeypatch.setattr(inventory, "READ_CHUNK", 1000)
    target = tmp_path / "big.mp4"
    target.write_bytes(b"z" * 4500)
    sizes = []
    real_open = open

    class Handle:
        def __init__(self, inner):
            self.inner = inner

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.inner.close()

        def read(self, size=-1):
            sizes.append(size)
            return self.inner.read(size)

    monkeypatch.setattr("builtins.open",
                        lambda path, *a, **k: Handle(real_open(path, *a, **k)))
    assert inventory._read_full(str(target)) == 4500
    assert sizes and all(size == 1000 for size in sizes)
