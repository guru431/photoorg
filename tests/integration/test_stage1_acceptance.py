"""Приёмка этапа 1: init, doctor, jobs status, backup, единственный писатель."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from photoorg import backup as backup_mod
from photoorg import cli, db, locking
from photoorg.config import load, writable_dirs
from photoorg.db.migrations import MIGRATIONS

SCHEMA_VERSION = MIGRATIONS[-1].version


def run(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


@pytest.fixture
def initialized(project: Path):
    assert run(project, "init") == cli.EXIT_OK
    return load(project / "config.toml", project_root=project)


# --- init -------------------------------------------------------------------

def test_init_creates_schema_and_directories(initialized):
    config = initialized
    assert config.storage.database.is_file()
    for path in writable_dirs(config):
        assert path.is_dir()

    conn = db.connect(config.storage.database, read_only=True)
    try:
        assert db.schema_version(conn) == SCHEMA_VERSION
        assert db.pending(conn) == ()
    finally:
        conn.close()


def test_init_is_idempotent(project, initialized):
    conn = db.connect(initialized.storage.database, read_only=True)
    try:
        before = conn.execute("SELECT COUNT(*) AS c FROM archive_roots").fetchone()["c"]
    finally:
        conn.close()

    assert run(project, "init") == cli.EXIT_OK

    conn = db.connect(initialized.storage.database, read_only=True)
    try:
        after = conn.execute("SELECT COUNT(*) AS c FROM archive_roots").fetchone()["c"]
        assert conn.execute("SELECT COUNT(*) AS c FROM schema_migrations"
                            ).fetchone()["c"] == len(MIGRATIONS)
    finally:
        conn.close()
    assert before == after == 1


def test_archive_root_records_identity(initialized):
    conn = db.connect(initialized.storage.database, read_only=True)
    try:
        row = conn.execute("SELECT * FROM archive_roots").fetchone()
    finally:
        conn.close()
    assert row["unc_path"] == initialized.archive.path
    assert row["read_only"] == 1
    assert row["volume_serial"] is not None


def test_init_refuses_cache_inside_archive(archive_dir, project, make_config):
    make_config(project / "config.toml", archive_dir, project,
                storage_root=str(archive_dir / "data"))
    assert run(project, "init") == cli.EXIT_CONFIG


# --- jobs status ------------------------------------------------------------

def test_jobs_status_on_empty_db(project, initialized, capsys):
    assert run(project, "jobs", "status") == cli.EXIT_OK
    out = capsys.readouterr().out
    assert f"Схема: {SCHEMA_VERSION}" in out
    assert "Файлы по состояниям" in out


def test_jobs_status_without_db_reports_error(project):
    assert run(project, "jobs", "status") == cli.EXIT_ERROR


# --- backup -----------------------------------------------------------------

def test_backup_create_and_verify(project, initialized):
    assert run(project, "backup", "create") == cli.EXIT_OK
    latest = backup_mod.latest(initialized.backup.path)
    assert latest is not None

    result = backup_mod.verify(latest, initialized.storage.database)
    assert result.ok
    assert result.mismatched == {}
    assert run(project, "backup", "verify") == cli.EXIT_OK


def test_backup_retention_keeps_configured_number(project, initialized):
    for _ in range(5):
        backup_mod.create(initialized.storage.database, initialized.backup.path,
                          keep=initialized.backup.keep)
    assert len(backup_mod.existing(initialized.backup.path)) == initialized.backup.keep


def test_backup_is_verified_before_it_is_published(project, initialized, monkeypatch):
    """Порядок «опубликовать → подчистить → проверить» терял единственную
    проверенную копию при `keep = 1`."""
    good = backup_mod.create(initialized.storage.database, initialized.backup.path,
                             keep=1)
    assert backup_mod.is_known_good(good.path)

    def broken(path, source=None):
        return backup_mod.VerifyResult(path=Path(path), ok=False,
                                       problems=["повреждение страницы"],
                                       source_counts={}, backup_counts={})

    monkeypatch.setattr(backup_mod, "verify", broken)
    with pytest.raises(backup_mod.BackupError):
        backup_mod.create(initialized.storage.database, initialized.backup.path, keep=1)

    # Прежняя known-good копия на месте, негодная под своим именем не появилась.
    assert good.path.is_file()
    assert backup_mod.existing(initialized.backup.path) == [good.path]
    assert list(Path(initialized.backup.path).glob("*.rejected"))


def test_retention_never_removes_the_last_known_good_copy(project, initialized):
    good = backup_mod.create(initialized.storage.database, initialized.backup.path,
                             keep=1)
    # Копия, о состоянии которой ничего не известно: без отметки о проверке она
    # не может вытеснить проверенную.
    unverified = Path(initialized.backup.path) / "catalog-29991231-235959-000000.sqlite3"
    unverified.write_bytes(good.path.read_bytes())

    backup_mod.prune(initialized.backup.path, keep=1)
    assert good.path.is_file()
    assert unverified.is_file()


def test_backup_verify_detects_damaged_copy(project, initialized):
    info = backup_mod.create(initialized.storage.database, initialized.backup.path,
                             keep=initialized.backup.keep)
    data = bytearray(info.path.read_bytes())
    # Портим заголовок каждой страницы, кроме первой: первая несёт заголовок
    # файла, и без неё копия не откроется вовсе, а проверять нужно именно то,
    # что integrity_check ловит повреждение открывающегося файла. Байтовый
    # диапазон «середина файла» для этого не годится: с ростом схемы он
    # попадает в незанятое место и повреждением быть перестаёт.
    page_size = int.from_bytes(data[16:18], "big")
    page_size = 65536 if page_size == 1 else page_size
    for start in range(page_size, len(data), page_size):
        for offset in range(start, min(start + 8, len(data))):
            data[offset] ^= 0xFF
    info.path.write_bytes(bytes(data))

    result = backup_mod.verify(info.path)
    assert not result.ok
    assert result.problems


def test_backup_uses_backup_api_not_file_copy(project, initialized):
    """Копия, снятая при незакоммиченном WAL, обязана содержать все данные."""
    config = initialized
    conn = db.connect(config.storage.database)
    try:
        conn.execute("INSERT INTO app_state (key, value, updated_at) VALUES "
                     "('probe', 'значение', '2026-08-03T00:00:00+00:00')")
        conn.commit()   # закоммичено, но checkpoint не выполнялся — данные в -wal
        wal = config.storage.database.with_name(config.storage.database.name + "-wal")
        assert wal.is_file() and wal.stat().st_size > 0

        info = backup_mod.create(config.storage.database, config.backup.path, keep=3)
    finally:
        conn.close()

    copy = db.connect(info.path, read_only=True)
    try:
        row = copy.execute("SELECT value FROM app_state WHERE key = 'probe'").fetchone()
    finally:
        copy.close()
    assert row is not None and row["value"] == "значение"


# --- один писатель ----------------------------------------------------------

def test_second_writer_is_refused(project, initialized):
    lock = locking.WriterLock(initialized.storage.lock_file, purpose="test")
    lock.acquire()
    try:
        assert locking.is_locked(initialized.storage.lock_file)
        owner = locking.read_owner(initialized.storage.lock_file)
        assert owner["pid"] > 0
        assert run(project, "init") == cli.EXIT_BUSY
    finally:
        lock.release()

    assert not locking.is_locked(initialized.storage.lock_file)
    assert run(project, "init") == cli.EXIT_OK


def test_lock_is_released_when_process_dies(project, initialized):
    """Блокировку снимает ОС: мёртвый lock-файл не должен блокировать работу."""
    script = (
        "import sys; sys.path.insert(0, r'%s');"
        "from photoorg import locking;"
        "lock = locking.WriterLock(r'%s').acquire();"
        "print('locked', flush=True);"
        "import time; time.sleep(30)"
        % (str(Path(cli.__file__).resolve().parents[1]),
           str(initialized.storage.lock_file))
    )
    proc = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE,
                            text=True)
    try:
        assert proc.stdout.readline().strip() == "locked"
        assert locking.is_locked(initialized.storage.lock_file)
    finally:
        proc.kill()
        proc.wait(timeout=10)

    # Windows освобождает дескрипторы убитого процесса асинхронно — важно, что
    # это происходит без нашего участия, а не мгновенно.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not locking.is_locked(initialized.storage.lock_file):
            break
        time.sleep(0.1)
    assert not locking.is_locked(initialized.storage.lock_file)


# --- устойчивость к прерыванию ---------------------------------------------

def test_hard_interrupt_leaves_database_intact(project, initialized):
    """Убитый посреди записи процесс не должен повредить БД."""
    config = initialized
    script = (
        "import sqlite3, sys, time;"
        "conn = sqlite3.connect(r'%s', timeout=30);"
        "conn.execute('PRAGMA journal_mode=WAL');"
        "conn.execute('PRAGMA synchronous=NORMAL');"
        "conn.execute(\"INSERT INTO app_state (key, value, updated_at) VALUES "
        "('interrupted', 'x', '2026-08-03')\");"
        "conn.commit();"
        "print('written', flush=True);"
        "conn.execute('BEGIN IMMEDIATE');"
        "conn.execute(\"INSERT INTO app_state (key, value, updated_at) VALUES "
        "('rolled-back', 'x', '2026-08-03')\");"
        "time.sleep(30)"
        % str(config.storage.database)
    )
    proc = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE,
                            text=True)
    try:
        assert proc.stdout.readline().strip() == "written"
    finally:
        proc.kill()
        proc.wait(timeout=10)

    # Windows освобождает дескрипторы убитого процесса асинхронно, и открытие
    # базы сразу после `kill` иногда падает `disk I/O error` на `journal_mode`:
    # `-wal` и `-shm` ещё заняты. Проверяется здесь целость базы, а не скорость
    # уборки за процессом, поэтому ожидание явное — как в тесте о снятии
    # `catalog.lock` выше (наблюдено 2026-08-30 на загруженной машине).
    deadline = time.monotonic() + 10
    while True:
        try:
            conn = db.connect(config.storage.database)
            break
        except sqlite3.OperationalError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)
    try:
        ok, problems = db.integrity(conn)
        keys = {row["key"] for row in conn.execute("SELECT key FROM app_state")}
    finally:
        conn.close()

    assert ok, problems
    assert "interrupted" in keys        # закоммиченное уцелело
    assert "rolled-back" not in keys    # незавершённая транзакция откатилась


# --- doctor -----------------------------------------------------------------

def test_doctor_reports_missing_archive(project, initialized, archive_dir, capsys):
    for child in sorted(archive_dir.rglob("*"), reverse=True):
        child.rmdir()
    archive_dir.rmdir()

    code = run(project, "doctor")
    out = capsys.readouterr().out
    assert code == cli.EXIT_ERROR
    assert "Архив: доступность" in out


def test_doctor_reports_missing_exiftool(project, archive_dir, make_config, capsys):
    make_config(project / "config.toml", archive_dir, project,
                exiftool=str(project / "data" / "нет" / "exiftool.exe"))
    run(project, "init")
    capsys.readouterr()

    run(project, "doctor")
    out = capsys.readouterr().out
    assert "ExifTool" in out
    # Отказ обязан называть именно тот ключ, который читает конвейер: на машине
    # с apt-овским ExifTool в PATH проверка раньше подменяла им цель и печатала
    # зелёное, а первый же `scan` падал FileNotFoundError.
    assert "нет файла по [tools].exiftool_path" in out


def test_doctor_reports_the_interface_left_loopback(project, archive_dir, make_config,
                                                    capsys):
    """Выставленность в сеть — состояние, которое обязано быть видно в сводке."""
    make_config(project / "config.toml", archive_dir, project,
                web={"host": "192.0.2.7", "port": 8768,
                     "allow_non_loopback": True, "token": "т" * 43})
    run(project, "init")
    capsys.readouterr()

    run(project, "doctor")
    out = capsys.readouterr().out
    assert "Интерфейс" in out
    assert "192.0.2.7:8768" in out
    assert "Токен постоянный" in out


def test_doctor_json_output_is_machine_readable(project, initialized, capsys):
    import json

    run(project, "doctor", "--json")
    payload = json.loads(capsys.readouterr().out)
    names = {item["name"] for item in payload}
    assert {"Платформа", "База данных", "ExifTool"} <= names
    assert all(item["status"] in {"ok", "warn", "fail"} for item in payload)
