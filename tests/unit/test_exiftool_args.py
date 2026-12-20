"""Имя файла не может стать аргументом ExifTool.

Режим `-@` читает по аргументу на строку и экранирования не знает. Имя с
переводом строки (на POSIX оно законно) распадалось на несколько аргументов, и
хвост вида `-all=` превращал чтение метаданных в их стирание у всех оригиналов
пачки — при том что сканирование обязано только читать (FINDINGS, 2026-10-10).

Настоящий ExifTool здесь не нужен и вреден: проверяется то, что уходит в его
stdin, а не то, что он с этим сделает.
"""

from __future__ import annotations

import io
import json
from hashlib import sha256
from pathlib import Path

import pytest

from photoorg import cli, exifwrite, paths
from photoorg.geo import writejob
from photoorg.metadata import exiftool
from photoorg.review import ReviewError

#: Имя, которое на POSIX законно, а в файле аргументов — три строки.
HOSTILE = "/архив/x\n-all=\n.jpg"


class Lines:
    """stdout подделки: готовые строки ответа."""

    def __init__(self, lines: list[str]) -> None:
        self.lines = lines

    def __iter__(self):
        yield from self.lines

    def close(self) -> None:
        pass


class FakeProc:
    def __init__(self, lines: list[str]) -> None:
        self.stdin = io.StringIO()
        self.stdout = Lines(lines)
        self.stderr = io.StringIO("")

    def poll(self):
        return None


def test_a_line_break_in_a_file_name_does_not_become_arguments(monkeypatch):
    proc = FakeProc(['[{"SourceFile": "/архив/ok.jpg"}]', "{ready}"])
    monkeypatch.setattr(exiftool.subprocess, "Popen", lambda *args, **kwargs: proc)

    tool = exiftool.ExifTool("exiftool", timeout=2)
    records = tool.read_batch(["/архив/ok.jpg", "/архив/x\n-all=\n.jpg"])

    sent = proc.stdin.getvalue().splitlines()
    assert "/архив/ok.jpg" in sent
    assert "-all=" not in sent
    assert [record["SourceFile"] for record in records] == ["/архив/ok.jpg"]
    # Счётчик файлов — по тому, что действительно ушло на чтение.
    assert tool.stats.files == 1


def test_a_write_job_refuses_a_path_with_a_line_break():
    """Запись строже чтения: путь не пропускается, а всё задание отвергается.

    Чтение без такого файла обойдётся, а задание записи обязано охватывать
    ровно то, что показал план. Барьер стоит на каждой сборке файла аргументов:
    запись, откат и задание координат, которое человек запускает сам.
    """
    item = exifwrite.PlanItem(media_id=1, rel_path="x.jpg", path=HOSTILE,
                              tags_after={"Artist": "Аня"}, size=10)
    with pytest.raises(exifwrite.ExifWriteError, match="перевод строки"):
        exifwrite.render_args([item], kind=exifwrite.KIND_TAGS)
    with pytest.raises(exifwrite.ExifWriteError, match="перевод строки"):
        exifwrite.render_rollback_args([{
            "path": HOSTILE, "tags_before": '{"Artist": "Оля"}',
            "tags_after": '{"Artist": "Аня"}', "current_size": 10}])

    geo = writejob.JobItem(media_id=1, path=HOSTILE, sha256="1" * 64, size=10,
                           latitude=55.0, longitude=37.0)
    with pytest.raises(ReviewError, match="перевод строки"):
        writejob.render_args([geo])

    # Обычный путь задание не ломает — барьер не мешает основному ходу.
    plain = exifwrite.PlanItem(media_id=2, rel_path="ok.jpg", path="/архив/ok.jpg",
                               tags_after={"Artist": "Аня"}, size=10)
    assert "/архив/ok.jpg" in exifwrite.render_args(
        [plain], kind=exifwrite.KIND_TAGS).splitlines()


def test_exif_read_error_cannot_prove_absent_tags(config, monkeypatch):
    source = Path(config.archive.path) / "a.jpg"
    source.write_bytes(b"synthetic data")
    entry = exifwrite.PlanItem(1, "a.jpg", str(source), tags_after={"Artist": None})
    key = paths.path_key(source)
    from photoorg.scanner import runner

    class Pool:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            pass

        def read(self, *args, **kwargs):
            return {key: {"ExifTool:Error": "read error"}}, []

    monkeypatch.setattr(runner, "ExifToolPool", Pool)
    exifwrite._read_before(config, [entry], kind=exifwrite.KIND_TAGS)
    assert entry.sha256 and entry.read_problem
    result = {"item": entry, "status": exifwrite.STATUS_PLANNED}
    exifwrite._verify_after(config, [entry], [result], kind=exifwrite.KIND_TAGS)
    assert result["status"] == exifwrite.STATUS_PLANNED
    assert "не прочитал" in result["detail"]
    assert exifwrite._tags_match({}, {"Artist": None}) is None


def test_offline_exif_restore_plan_checks_copies_and_reports_provenance(
        tmp_path, monkeypatch, capsys):
    archive = tmp_path / "archive"
    copies = tmp_path / "copies"
    archive.mkdir()
    copies.mkdir()
    origin = b"old bytes"
    entries = [{"kind": "batch", "operation": "tags"}]
    for name in ("unchanged.jpg", "matches.jpg", "drift.jpg", "lost-copy.jpg"):
        (archive / name).write_bytes(origin if name == "unchanged.jpg" else b"new")
        if name != "lost-copy.jpg":
            (copies / name).write_bytes(origin)
        entries.append({"kind": "item", "rel_path": name, "size_before": len(origin),
                        "sha256_before": sha256(origin).hexdigest(),
                        "tags_after": {"Artist": "Тест"}})
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text("".join(json.dumps(row) + "\n" for row in entries),
                        encoding="utf-8")
    monkeypatch.setattr(exifwrite, "_read_tags", lambda _executable, targets, **_kw: {
        paths.path_key(path): {"Artist": "Тест" if Path(path).name == "matches.jpg" else "другой"}
        for path in targets})
    monkeypatch.setattr(cli, "_select_config", lambda _args: pytest.fail("загрузил БД"))

    result = cli.main(["exif", "restore-plan", "--manifest", str(manifest),
                       "--archive-root", str(archive), "--copies-root", str(copies),
                       "--exiftool", "exiftool"])
    assert result == cli.EXIT_ERROR
    output = capsys.readouterr().out
    assert "unchanged.jpg: исходный; копия проверена" in output
    assert "matches.jpg: совпадает с заданием; копия проверена" in output
    assert "происхождение изменений не доказано" in output
    assert "drift.jpg: расхождение; копия проверена" in output
    assert "lost-copy.jpg: расхождение; нет проверенной копии" in output
    assert (archive / "matches.jpg").read_bytes() == b"new"
