"""Восстановление копии после аварии не подхватывает старый WAL."""

import shutil
import sqlite3
import subprocess
import sys


def test_clean_local_restore_ignores_the_crashed_database_wal(tmp_path):
    live = tmp_path / "live.sqlite3"
    copy = tmp_path / "verified.sqlite3"
    with sqlite3.connect(live) as conn:
        conn.execute("CREATE TABLE state (value TEXT)")
        conn.execute("INSERT INTO state VALUES ('backup-state')")
        conn.commit()
    conn.close()
    shutil.copyfile(live, copy)
    subprocess.run([sys.executable, "-c", (
        "import os,sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
        "c.execute('PRAGMA journal_mode=WAL'); c.execute('PRAGMA wal_autocheckpoint=0'); "
        "c.execute(\"UPDATE state SET value='post-backup-state'\"); c.commit(); os._exit(0)"
    ), str(live)], check=True, timeout=10)
    assert live.with_name(live.name + "-wal").stat().st_size > 0
    # Выбранная копия разворачивается в новом месте, прежний комплект сохранён.
    target = tmp_path / "restored" / "catalog.sqlite3"
    target.parent.mkdir()
    shutil.copyfile(copy, target)
    restored = sqlite3.connect(target)
    try:
        assert restored.execute("PRAGMA integrity_check").fetchone()[0] == 'ok'
        assert restored.execute("SELECT value FROM state").fetchone()[0] == 'backup-state'
    finally:
        restored.close()
    # Завершаем аварийный стенд корректно, чтобы tmp_path не оставил открытый WAL.
    crashed = sqlite3.connect(live)
    try:
        assert crashed.execute("SELECT value FROM state").fetchone()[0] == 'post-backup-state'
    finally:
        crashed.close()
