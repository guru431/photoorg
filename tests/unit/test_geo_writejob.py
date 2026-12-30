r"""Задание ExifTool: имена файлов задания не переписывают предыдущее.

Полная приёмка задания (резервная копия, preflight, сверка) — в приёмке этапа
7б; здесь только именование, которому база и ExifTool не нужны.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest

from photoorg import cli
from photoorg.geo import writejob


@pytest.mark.parametrize(("taken", "offset", "method", "expected"), [
    ("2024-07-01T12:00:00", 0, "none", None),
    ("2024-07-01T12:00:00+03:00", 10800, "exif-timezone", "2024-07-01T09:00:00"),
    ("2024-07-01T09:00:00Z", 10800, "manual", "2024-07-01T09:00:00"),
    ("2024-07-01T12:00:00", 10800, "manual", "2024-07-01T09:00:00"),
])
def test_gps_time_uses_only_one_offset_and_requires_evidence(taken, offset, method, expected):
    assert writejob._to_utc(taken, offset, method) == expected


class FrozenClock(datetime):
    """Одна и та же секунда на оба экспорта — без реальных часов."""

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 10, 4, 12, 0, 0, tzinfo=tz)


@pytest.mark.parametrize("value,matched", [
    ("12:34:56", True), ("12:34:56.000", True),
    ("12:34:56.5", False), ("12:34:560", False),
    ("12:34:56+01:00", False), ("12:34:56garbage", False),
])
def test_gps_time_verification_does_not_accept_a_matching_prefix(monkeypatch, value, matched):
    monkeypatch.setattr(writejob, "_mtime_preserved", lambda item: True)
    item = writejob.JobItem(media_id=1, path="IMG.jpg", sha256="1" * 64, size=1,
                            gps_utc="2026-10-04T12:34:56+00:00")
    record = {"EXIF:GPSMapDatum": "WGS-84", "EXIF:GPSDateStamp": "2026:10:04",
              "EXIF:GPSTimeStamp": value}
    assert (writejob._tag_mismatch(item, record) is None) is matched


def test_two_exports_in_one_second_keep_both_manifests(tmp_path, monkeypatch):
    """Воспроизведение находки ревью: метка до секунды, второй экспорт той же
    секунды переписывал `.args` и манифест первого — свидетельство исходного
    состояния, по которому сверяется запись."""
    backup = tmp_path / "backup"
    backup.mkdir()
    config = SimpleNamespace(storage=SimpleNamespace(exports=tmp_path / "exports"),
                             archive=SimpleNamespace(path=tmp_path / "archive"))
    batches = iter([
        [writejob.JobItem(media_id=1, path="IMG_1.jpg", sha256="1" * 64, size=1)],
        [writejob.JobItem(media_id=2, path="IMG_2.jpg", sha256="2" * 64, size=2)],
    ])
    monkeypatch.setattr(writejob, "datetime", FrozenClock)
    monkeypatch.setattr(writejob, "collect", lambda *args, **kwargs: next(batches))
    monkeypatch.setattr(writejob, "match_backups", lambda items, root: [])

    first = writejob.export(config, None, backup=str(backup),
                            kind=writejob.KIND_ALTITUDE)
    second = writejob.export(config, None, backup=str(backup),
                             kind=writejob.KIND_ALTITUDE)

    assert first.manifest_path != second.manifest_path
    assert first.args_path != second.args_path
    for job, media_id in ((first, 1), (second, 2)):
        manifest = json.loads(open(job.manifest_path, encoding="utf-8").read())
        assert [item["media_id"] for item in manifest["items"]] == [media_id]
        assert f"IMG_{media_id}.jpg" in open(job.args_path, encoding="utf-8").read()


def test_an_orphaned_args_file_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(writejob, "datetime", FrozenClock)
    stem = f"exiftool-{writejob.KIND_ALTITUDE}-20261004-120000"
    orphan = tmp_path / f"{stem}.args"
    orphan.write_bytes(b"old arguments\n")
    item = writejob.JobItem(media_id=1, path="IMG_1.jpg", sha256="1" * 64, size=1)

    job = writejob._publish_job(tmp_path, writejob.KIND_ALTITUDE, "backup", [item])

    assert orphan.read_bytes() == b"old arguments\n"
    assert not (tmp_path / f"{stem}.manifest.json").exists()
    assert job.manifest_path.endswith(f"{stem}-2.manifest.json")


@pytest.mark.parametrize("failure", ["invalid_path", "publish_manifest"])
def test_failed_export_leaves_no_manifest_or_args(tmp_path, monkeypatch, failure):
    backup = tmp_path / "backup"
    backup.mkdir()
    exports = tmp_path / "exports"
    config = SimpleNamespace(storage=SimpleNamespace(exports=exports),
                             archive=SimpleNamespace(path=tmp_path / "archive"))
    name = "IMG\n1.jpg" if failure == "invalid_path" else "IMG_1.jpg"
    item = writejob.JobItem(media_id=1, path=name, sha256="1" * 64, size=1)
    monkeypatch.setattr(writejob, "collect", lambda *args, **kwargs: [item])
    monkeypatch.setattr(writejob, "match_backups", lambda items, root: [])

    if failure == "publish_manifest":
        rename = writejob.rename_noreplace

        def fail_manifest_publish(source, target):
            if target.name.endswith(".manifest.json"):
                raise OSError("место закончилось при публикации манифеста")
            rename(source, target)

        monkeypatch.setattr(writejob, "rename_noreplace", fail_manifest_publish)

    with pytest.raises(writejob.ReviewError if failure == "invalid_path" else OSError):
        writejob.export(config, None, backup=str(backup), kind=writejob.KIND_ALTITUDE)

    assert not list(exports.glob("*"))


@pytest.mark.parametrize("record, clean", [
    ({}, True),
    ({"EXIF:GPSAltitude": 152.0}, False),
    ({"XMP:GPSAltitude": 152.0}, False),
    ({"EXIF:GPSAltitudeRef": 0}, False),
    ({"XMP:GPSAltitudeRef": "Below Sea Level"}, False),
])
def test_altitude_left_in_xmp_is_not_reported_clean(tmp_path, monkeypatch, record, clean):
    """Задание снимает высоту и из EXIF, и из XMP, а сверка смотрела только в
    EXIF: уцелевшая XMP-копия давала «всё сошлось» (FINDINGS, 2026-10-17)."""
    from photoorg.scanner import runner

    image = tmp_path / "IMG_1.jpg"
    image.write_bytes(b"x")
    item = writejob.JobItem(media_id=1, path=str(image), sha256="1" * 64, size=1)

    class Pool:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return None

        def read(self, block, *, tags, duplicates):
            assert "GPSAltitudeRef" in tags and duplicates
            return {writejob.paths.path_key(path): dict(record) for path in block}, []

    monkeypatch.setattr(runner, "ExifToolPool", Pool)
    monkeypatch.setattr(writejob, "_mtime_preserved", lambda item: True)
    config = SimpleNamespace(exiftool_path="exiftool", archive=SimpleNamespace(path=tmp_path),
                             processing=SimpleNamespace(io_workers=1))
    job = writejob.Job(kind=writejob.KIND_ALTITUDE, created_at="", backup="",
                       args_path="", manifest_path=str(tmp_path / "job.manifest.json"),
                       items=[item])

    result = writejob.verify_after(config, job)

    assert result.checked == 1
    assert (result.matched == 1) is clean
    assert (not result.mismatched) is clean


def test_backup_replaced_during_the_read_is_refused(tmp_path, monkeypatch):
    root = tmp_path / "backup"
    root.mkdir()
    original = tmp_path / "original.jpg"
    backup = root / original.name
    replacement = root / "replacement"
    content = b"original bytes copied to another file"
    for path in (original, backup, replacement):
        path.write_bytes(content)
    item = writejob.JobItem(1, str(original), sha256(content).hexdigest(), len(content))
    hash_of = writejob.sha256_of

    def replace_after_hash(path):
        hashed = hash_of(path)
        replacement.replace(backup)
        return hashed

    monkeypatch.setattr(writejob, "sha256_of", replace_after_hash)

    assert writejob.match_backups([item], str(root)) == [item]
    assert item.backup_path is None


def test_backup_must_be_separate_and_preflight_rechecks_it(tmp_path, capsys):
    archive = tmp_path / "archive"
    backup = tmp_path / "backup"
    archive.mkdir()
    backup.mkdir()
    originals = [archive / "a.jpg", archive / "b.jpg"]
    content = b"same original bytes"
    items = []
    for index, original in enumerate(originals):
        original.write_bytes(content)
        items.append(writejob.JobItem(index, str(original),
                                      sha256(content).hexdigest(), len(content)))
    assert writejob.match_backups(items, str(archive)) == items
    for index, original in enumerate(originals):
        os.link(originals[1 - index], backup / original.name)
    assert writejob.match_backups(items, str(backup)) == items
    for original in originals:
        candidate = backup / original.name
        candidate.unlink()
        candidate.write_bytes(content)
    assert not writejob.match_backups(items, str(backup))

    job = writejob.Job(writejob.KIND_ALTITUDE, "", str(backup), str(tmp_path / "run.args"),
                       str(tmp_path / "job.manifest.json"), items)
    manifest = tmp_path / "job.manifest.json"
    manifest.write_text(json.dumps(job.as_dict()), encoding="utf-8")
    config = SimpleNamespace(exiftool_path="exiftool", archive=SimpleNamespace(path=archive))
    (backup / "a.jpg").write_bytes(b"bad")
    assert writejob.verify_before(config, job).invalid_backup == [items[0].path]
    assert writejob.written_items(job) == items[1:]
    (backup / "a.jpg").write_bytes(content)
    assert writejob.verify_before(config, job).matched == 2
    assert writejob.written_items(job) == items
    assert (tmp_path / "run.args").read_text(encoding="utf-8").count("-execute") == 2

    # Обрыв между публикациями должен быть видимым даже при целых JSON и args.
    writejob.write_survivors(job, items[1:])
    with pytest.raises(writejob.ReviewError, match="файл аргументов"):
        writejob.written_items(job)
    for original in originals:
        original.write_bytes(b"changed")
    args = SimpleNamespace(before=True, manifest=manifest)
    assert cli.cmd_geo_verify_write(config, args) == cli.EXIT_ERROR
    assert "Теперь запустите" not in capsys.readouterr().out
    assert writejob.written_items(job) == []
