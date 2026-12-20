"""Отказ при создании копии не оставляет недособранную базу ни у базы, ни на шаре.

Недособранная копия — та же база целиком, с именами и биометрией, а ретенция
видит только `catalog-*.sqlite3`. Сбой `copyfile` оставлял на шаре
`.sqlite3.partial`, сбой `backup()` или `verify()` — `.staging` рядом с базой,
и они копились навсегда (ревью 2026-10-26).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import backup as backup_mod
from photoorg import db


def catalog(path: Path) -> Path:
    conn = db.connect(path)
    try:
        db.apply_migrations(conn)
    finally:
        conn.close()
    return path


def leftovers(*directories: Path) -> list[str]:
    return sorted(item.name for directory in directories if directory.is_dir()
                  for item in directory.iterdir()
                  if item.name.endswith((".partial", ".staging")))


def test_a_copy_that_did_not_arrive_leaves_nothing_behind(tmp_path, monkeypatch):
    database = catalog(tmp_path / "local" / "catalog.sqlite3")
    share = tmp_path / "share"
    monkeypatch.setattr(backup_mod.fileops, "same_volume", lambda a, b: False)

    def broken_copy(source, target):
        Path(target).write_bytes(Path(source).read_bytes()[:100])
        raise OSError("сеть пропала посреди копирования")

    monkeypatch.setattr(backup_mod.shutil, "copyfile", broken_copy)
    with pytest.raises(backup_mod.BackupError, match="не доехала"):
        backup_mod.create(database, share)

    assert leftovers(database.parent, share) == []
    assert backup_mod.existing(share) == []


def test_a_failed_check_leaves_no_staging_next_to_the_database(tmp_path,
                                                              monkeypatch):
    database = catalog(tmp_path / "local" / "catalog.sqlite3")
    share = tmp_path / "share"
    monkeypatch.setattr(backup_mod.fileops, "same_volume", lambda a, b: False)

    def broken_verify(path, source):
        raise OSError("диск отказал при чтении копии")

    monkeypatch.setattr(backup_mod, "verify", broken_verify)
    with pytest.raises(OSError, match="диск отказал"):
        backup_mod.create(database, share)

    assert leftovers(database.parent, share) == []


def test_an_ordinary_copy_is_still_published(tmp_path):
    database = catalog(tmp_path / "local" / "catalog.sqlite3")
    info = backup_mod.create(database, tmp_path / "backup")

    assert info.path.is_file() and info.verified.ok
    assert leftovers(database.parent, tmp_path / "backup") == []


@pytest.mark.parametrize("broken_log", [False, True])
def test_failed_cleanup_is_visible_without_hiding_the_copy_error(tmp_path, monkeypatch, broken_log):
    database = catalog(tmp_path / "local" / "catalog.sqlite3")
    share = tmp_path / "share"
    monkeypatch.setattr(backup_mod.fileops, "same_volume", lambda a, b: False)

    def broken_copy(source, target):
        Path(target).write_bytes(b"partial")
        raise OSError("сеть пропала")

    real_unlink = Path.unlink

    def broken_unlink(path, *args, **kwargs):
        if path.parent == share:
            raise PermissionError("удаление недоступно")
        return real_unlink(path, *args, **kwargs)

    warnings = []

    def warning(*args):
        warnings.append(args)
        if broken_log:
            raise OSError("журнал недоступен")

    monkeypatch.setattr(backup_mod.shutil, "copyfile", broken_copy)
    monkeypatch.setattr(Path, "unlink", broken_unlink)
    monkeypatch.setattr(backup_mod.log, "warning", warning)
    with pytest.raises(backup_mod.BackupError, match="не доехала"):
        backup_mod.create(database, share)
    assert len(warnings) == 1
    assert warnings[0][1].parent == share
    assert isinstance(warnings[0][2], PermissionError)
    assert len(leftovers(share)) == 1
