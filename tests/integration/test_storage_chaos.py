"""Проверки аварийного выхода запускаются на временных каталогах."""

from __future__ import annotations

import errno
import os
import sqlite3
from pathlib import Path

import pytest

from photoorg import backup, db
from photoorg.media import cache, packstore
from ..conftest import run_crash_child

pytestmark = pytest.mark.chaos


def _catalog(path: Path) -> None:
    conn = db.connect(path)
    try:
        db.apply_migrations(conn)
    finally:
        conn.close()


def test_backup_process_dies_before_signing_a_published_copy(tmp_path, monkeypatch):
    database = tmp_path / "catalog.sqlite3"
    copies = tmp_path / "backup"
    _catalog(database)
    previous = backup.create(database, copies)
    child = """
import os
import sys
from pathlib import Path
from photoorg import backup
backup.write_status = lambda *args, **kwargs: os._exit(79)
backup.create(Path(sys.argv[1]), Path(sys.argv[2]))
"""
    run_crash_child(child, str(database), str(copies))
    assert backup.latest(copies, database=database) == previous.path
    abandoned = set(copies.glob("catalog-*.sqlite3")) - {previous.path}
    [copy] = abandoned
    timestamp = copy.stat().st_mtime
    monkeypatch.setattr(backup.time, "time", lambda: timestamp + backup.ORPHAN_AGE_SECONDS + 1)
    assert backup.gc(copies, database) == [copy]
    assert backup.gc(copies, database, apply=True) == [copy]
    assert not copy.exists() and backup.is_known_good(previous.path)
    assert backup.create(database, copies).verified.ok


def test_pack_write_enospc_and_forward_clock_do_not_revive_a_deleted_crop(
        tmp_path, monkeypatch):
    store = packstore.PackStore(tmp_path / "cache", tmp_path / "index.sqlite3")
    kind = cache.KIND_FACE_CROPS
    crop = "aa/crop.jpg"
    root = cache.face_crops_root(store.cache_root)
    path = root / crop
    path.parent.mkdir(parents=True)
    path.write_bytes(b"fixture")
    try:
        store.add_many(kind, [(crop, b"fixture")])
        store.drop(kind, crop)
        stamp = path.stat().st_mtime + 10
        os.utime(path, (stamp, stamp))

        def full(_fd):
            raise OSError(errno.ENOSPC, "disk full")

        with monkeypatch.context() as patch:
            patch.setattr(packstore.os, "fsync", full)
            with pytest.raises(OSError, match="disk full"):
                store.add_many(kind, [("aa/live.jpg", b"uncommitted")])
        assert store.pack_loose(kind, root)["packed"] == 0
        assert store.read(kind, crop) is None and not path.exists()
        assert store.compact(kind, all_waste=True)["failed"] == []
        assert not store.has_dead_space(kind)
        assert store.fsck()["ok"]
    finally:
        store.close()


def test_sqlite_full_during_backup_preserves_the_previous_copy(tmp_path, monkeypatch):
    database = tmp_path / "catalog.sqlite3"
    copies = tmp_path / "backup"
    _catalog(database)
    previous = backup.create(database, copies)
    connect = sqlite3.connect

    def limited(path, *args, **kwargs):
        connection = connect(path, *args, **kwargs)
        if str(path).endswith(".sqlite3.partial"):
            connection.execute("PRAGMA max_page_count=1")
        return connection

    monkeypatch.setattr(backup.sqlite3, "connect", limited)
    with pytest.raises(sqlite3.DatabaseError) as failure:
        backup.create(database, copies)
    assert failure.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert backup.latest(copies, database=database) == previous.path
    assert backup.is_known_good(previous.path)
    assert not list(copies.glob("*.partial"))
