r"""Предохранитель необратимых операций обязан быть связан с самим файлом копии.

Отметка о проверке лежит рядом с копией отдельным файлом, и до сих пор она была
несвязанным утверждением: достаточно положить рядом с чем угодно подходящего
имени JSON `{"ok": true}`, и обязательный рубеж перед корзиной и записью EXIF
считал условие выполненным. Возраст при этом брался из изменяемого `mtime`
самой копии, поэтому обычный `touch` делал прошлогоднюю копию «свежей».

Проверено воспроизведением 2026-08-09: 17 байт `not a sqlite database` и такой
sidecar давали `backup_problem(...) == None`.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from photoorg import backup as backup_mod
from photoorg import preflight

BODY = "содержимое копии".encode() * 8


def make_backup(backup_dir: Path, *, body: bytes = BODY) -> Path:
    """Копия с честно записанным результатом проверки."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    path = backup_dir / "catalog-20260809-120000-000000.sqlite3"
    path.write_bytes(body)
    backup_mod.write_status(path, backup_mod.VerifyResult(
        path=path, ok=True, problems=[], source_counts={}, backup_counts={}))
    return path


def read_status(path: Path) -> dict:
    return json.loads(backup_mod.status_path(path).read_text(encoding="utf-8"))


def write_status_raw(path: Path, payload: dict) -> None:
    backup_mod.status_path(path).write_text(json.dumps(payload, ensure_ascii=False),
                                            encoding="utf-8")


def test_a_handwritten_status_is_not_a_verified_copy(tmp_path):
    """Ровно то воспроизведение: 17 байт мусора и `{"ok": true}` рядом."""
    path = tmp_path / "catalog-20260809-120000-000000.sqlite3"
    path.write_bytes(b"not a sqlite database")
    backup_mod.status_path(path).write_text('{"ok": true}', encoding="utf-8")

    assert not backup_mod.is_known_good(path)
    assert preflight.backup_problem(tmp_path) is not None


def test_the_status_records_the_identity_of_that_file(tmp_path):
    path = make_backup(tmp_path, body=b"payload")
    status = read_status(path)
    assert status["size"] == len(b"payload")
    assert status["sha256"] == hashlib.sha256(b"payload").hexdigest()
    assert status["mtime_ns"] == path.stat().st_mtime_ns
    assert backup_mod.is_known_good(path)
    assert backup_mod.digest_matches(path)


def test_a_changed_copy_loses_its_verified_status(tmp_path):
    path = make_backup(tmp_path)
    assert backup_mod.is_known_good(path)
    with open(path, "ab") as handle:
        handle.write(b"x")
    assert not backup_mod.is_known_good(path)
    assert not backup_mod.digest_matches(path)
    assert "изменилась" in preflight.backup_problem(tmp_path)


def test_age_is_counted_from_the_verification_not_from_the_file(tmp_path):
    """`touch` не делает старую копию свежей: возраст — у проверки, а не у файла."""
    path = make_backup(tmp_path)
    status = read_status(path)
    status["verified_at"] = (datetime.now() - timedelta(days=30)) \
        .isoformat(timespec="seconds")
    write_status_raw(path, status)

    trouble = preflight.backup_problem(tmp_path)
    assert trouble is not None and "старше" in trouble


def test_a_fresh_copy_passes(tmp_path):
    make_backup(tmp_path)
    assert preflight.backup_problem(tmp_path) is None


@pytest.mark.parametrize(("stamp", "message"), [
    ("2026-01-08T14:00:00+03:00", None),
    ("2026-01-08T15:00:01+03:00", "будущем"),
    ("2026-01-01T14:59:59+03:00", "старше"),
    (42, "неразборчиво"),
])
def test_backup_age_uses_the_instant_of_verification(tmp_path, stamp, message):
    path = make_backup(tmp_path)
    status = read_status(path)
    status["verified_at"] = stamp
    write_status_raw(path, status)

    now = datetime(2026, 1, 8, 12, tzinfo=timezone.utc)
    problem = preflight.backup_problem(tmp_path, now=now)
    if message is None:
        assert problem is None
    else:
        assert problem and message in problem


def test_legacy_verification_time_is_local(tmp_path):
    path = make_backup(tmp_path)
    status = read_status(path)
    local_time = datetime(2026, 1, 8, 12)
    status["verified_at"] = local_time.isoformat()
    write_status_raw(path, status)
    now = local_time.astimezone(timezone.utc) + timedelta(hours=1)

    assert preflight.backup_problem(tmp_path, now=now) is None


def test_same_size_and_mtime_but_other_bytes_is_refused_before_a_deletion(tmp_path):
    """Ровно то воспроизведение: подменены байты, размер и время оставлены.

    Дешёвая проверка (`stat`) такую копию признаёт годной по построению, и до
    2026-08-09 больше ничего перед удалением не проверялось. Предохранитель
    необратимой операции читает содержимое и отказывает.
    """
    path = make_backup(tmp_path)
    stat = path.stat()
    other = bytes(byte ^ 0x01 for byte in path.read_bytes())
    path.write_bytes(other)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    assert path.stat().st_size == stat.st_size
    assert backup_mod.is_known_good(path)             # размер и время совпали
    assert preflight.backup_problem(tmp_path) is None  # обзорная проверка молчит
    trouble = preflight.backup_problem(tmp_path, full=True)
    assert trouble is not None and "не совпадает с SHA-256" in trouble


def test_a_status_without_a_digest_is_refused(tmp_path):
    """Отметка без SHA-256 не описывает содержимое — значит, копии нет."""
    path = make_backup(tmp_path)
    status = read_status(path)
    del status["sha256"]
    write_status_raw(path, status)
    trouble = preflight.backup_problem(tmp_path)
    assert trouble is not None and "SHA-256" in trouble


def test_a_copy_damaged_on_the_way_to_the_share_is_not_published(tmp_path,
                                                                 monkeypatch):
    """Удалённый backup читается обратно, и расхождение — отказ без публикации.

    Проверялся локальный staging, а удостоверение получала копия на шаре: файл,
    который до 2026-08-09 не читал никто.
    """
    from photoorg import db                                      # noqa: PLC0415

    database = tmp_path / "catalog.sqlite3"
    conn = db.connect(database)
    db.apply_migrations(conn)
    conn.close()
    share = tmp_path / "share"

    monkeypatch.setattr(backup_mod.fileops, "same_volume",
                        lambda *args, **kwargs: False)

    def damaged(source, destination, *args, **kwargs):
        """Копирование, теряющее один бит: обрыв SMB выглядит так же."""
        data = bytearray(Path(source).read_bytes())
        data[-1] ^= 0x01
        Path(destination).write_bytes(bytes(data))

    monkeypatch.setattr(backup_mod.shutil, "copyfile", damaged)
    with pytest.raises(backup_mod.BackupError, match="изменилась при переносе"):
        backup_mod.create(database, share)
    assert not list(share.glob("catalog-*.sqlite3"))
    assert not list(share.glob("*.partial"))


def test_a_status_without_the_identity_fields_is_refused(tmp_path):
    """Отметка старого формата — не «сойдёт», а «связи с файлом нет»."""
    path = make_backup(tmp_path)
    write_status_raw(path, {"ok": True, "verified_at": datetime.now()
                            .isoformat(timespec="seconds")})
    assert not backup_mod.is_known_good(path)
    assert preflight.backup_problem(tmp_path) is not None
