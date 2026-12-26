"""Проверка копии не имеет права зависеть от блокировок носителя.

`[backup].path` рабочего контура — CIFS. SQLite и под `mode=ro` держит
WAL-режим через разделяемую память, которой CIFS не гарантирует: 2026-08-10
`doctor` вернул отказ «проверка прервана: locking protocol» на копии, у которой
`integrity_check` десятью минутами позже прошёл. Отказ носителя объявлялся
непригодностью копии, а ночной прогон получал то отказ, то успех на одном файле.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from photoorg import backup as backup_mod
from photoorg import db


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "catalog.sqlite3"
    conn = db.connect(path)
    db.apply_migrations(conn)
    conn.close()
    return path


@pytest.fixture
def copy(database: Path, tmp_path: Path) -> Path:
    return backup_mod.create(database, tmp_path / "backups", keep=2).path


def test_a_published_copy_is_opened_immutable(copy: Path, monkeypatch):
    seen = {}
    original = db.connect

    def spy(path, **kwargs):
        seen.update(kwargs)
        return original(path, **kwargs)

    monkeypatch.setattr(backup_mod.db, "connect", spy)
    assert backup_mod.verify(copy).ok
    assert seen == {"read_only": True, "immutable": True}


def test_verification_leaves_no_shared_memory_next_to_the_copy(copy: Path):
    """Прямое следствие `immutable=1`: блокировок нет, `-shm` не создаётся.

    Это и есть наблюдаемая разница с прежним `mode=ro`, из-за которой проверка
    отказывала на CIFS.
    """
    for suffix in ("-shm", "-wal"):
        Path(f"{copy}{suffix}").unlink(missing_ok=True)

    assert backup_mod.verify(copy).ok
    assert not Path(f"{copy}-shm").exists()


def test_drill_reads_its_private_copy_without_network_locks(copy, tmp_path, monkeypatch):
    original = db.connect
    workdir = tmp_path / "drill"

    def connect(path, **kwargs):
        if path.parent == workdir and kwargs.get("read_only") and not kwargs.get("immutable"):
            raise sqlite3.OperationalError("locking protocol")
        return original(path, **kwargs)

    monkeypatch.setattr(backup_mod.db, "connect", connect)
    result = backup_mod.drill(copy, workdir=workdir)

    assert result["ok"], result["problems"]
    assert not list(workdir.iterdir())


def test_a_copy_with_a_non_empty_wal_is_opened_the_strict_way(copy: Path, monkeypatch):
    """Страницы вне основного файла `immutable=1` не увидит — тогда только mode=ro.

    Пусть лучше проверка откажет на носителе, чем подтвердит целостность
    неполной копии.
    """
    Path(f"{copy}-wal").write_bytes(b"\x00" * 32)

    seen = {}
    original = db.connect

    def spy(path, **kwargs):
        seen.update(kwargs)
        return original(path, **kwargs)

    monkeypatch.setattr(backup_mod.db, "connect", spy)
    backup_mod.verify(copy)
    assert seen == {"read_only": True, "immutable": False}


def test_a_broken_copy_is_still_reported_as_broken(copy: Path):
    """Послабление не должно превратиться в «проверка всегда довольна»."""
    data = bytearray(copy.read_bytes())
    # Портим середину файла, а не заголовок: заголовок SQLite отвергнет до
    # проверки, и это не отличалось бы от «файл не открылся».
    middle = len(data) // 2
    data[middle:middle + 4096] = b"\xa5" * 4096
    copy.write_bytes(bytes(data))

    result = backup_mod.verify(copy)
    assert not result.ok
    assert result.problems


def test_the_immutable_mode_is_not_reachable_by_accident(database: Path):
    """Действующая база так не открывается: это чтение мимо `-wal`."""
    conn = db.connect(database, read_only=True)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        conn.close()

    immutable = db.connect(database, immutable=True)
    try:
        assert immutable.execute("SELECT 1").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            immutable.execute("CREATE TABLE t (id INTEGER)")
    finally:
        immutable.close()
