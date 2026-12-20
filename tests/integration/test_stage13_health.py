"""Приёмка центра здоровья: одна страница вместо пяти разных мест.

Проверяется не «страница открывается», а то, ради чего она сделана:

* дорогие проверки берутся из снимка `doctor`, и отсутствие снимка показывается
  как «не проверялось», а не как «в порядке» — иначе экран врёт ровно там, где
  на него смотрят перед необратимой операцией;
* дешёвые проверки считаются на месте: состояние предохранителя на странице
  совпадает с тем, чем корзина реально закрыта;
* проверка восстановлением отличается от `verify`: она разворачивает копию и
  открывает её как базу, а развёрнутый файл после себя не оставляет;
* страница остаётся read-only: её открытие не пишет в базу ни строки.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from photoorg import backup as backup_mod
from photoorg import db, doctor, health, preflight
from photoorg.config import load, writable_dirs

from ..conftest import Client, serve


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root,
                trash_path=tmp_path / "trash")
    return root


@pytest.fixture
def config(project_dir: Path):
    value = load(project_dir / "config.toml", project_root=project_dir)
    for path in writable_dirs(value):
        path.mkdir(parents=True, exist_ok=True)
    return value


@pytest.fixture
def conn(config):
    connection = db.connect(config.storage.database)
    db.apply_migrations(connection)
    connection.execute(
        "INSERT INTO archive_roots (unc_path, read_only, created_at) "
        "VALUES ('\\\\\\\\host\\\\share', 1, '2026-08-07T00:00:00+00:00')")
    connection.commit()
    yield connection
    connection.close()


def card_of(items, key: str) -> health.Card:
    found = {card.key: card for card in items}
    assert key in found, sorted(found)
    return found[key]


# --- снимок ------------------------------------------------------------------

def test_without_snapshot_expensive_checks_are_unknown(config, conn):
    """«Не смотрели» и «всё хорошо» — разные состояния, и склеивать их нельзя."""
    items = health.cards(config, conn)
    for key in ("acl", "sync", "archive", "previews", "database"):
        assert card_of(items, key).status == health.UNKNOWN
    if os.name == "nt":
        assert card_of(items, "bitlocker").status == health.UNKNOWN
    else:
        assert all(card.key != "bitlocker" for card in items)
    assert card_of(items, "snapshot").status == health.UNKNOWN


def test_snapshot_supplies_expensive_checks(config, conn):
    health.save_snapshot(conn, [
        doctor.Check("Права на data/", doctor.OK, "широких групп в ACL нет"),
        doctor.Check("Шифрование тома", doctor.WARN, "BitLocker выключен"),
    ])
    snapshot = health.load_snapshot(conn)
    snapshot["platform"] = "nt"
    db.set_state(conn, health.SNAPSHOT_KEY, json.dumps(snapshot))
    conn.commit()

    items = health.cards(config, conn)
    assert card_of(items, "acl").status == health.OK
    assert card_of(items, "acl").source == "snapshot"
    assert card_of(items, "bitlocker").status == health.WARN
    assert card_of(items, "snapshot").status == health.OK
    # Проверка, которой в снимке нет, не становится зелёной за компанию.
    assert card_of(items, "previews").status == health.UNKNOWN


def test_stale_snapshot_is_warned_about(config, conn):
    old = (datetime.now() - health.SNAPSHOT_MAX_AGE - timedelta(days=1))
    db.set_state(conn, health.SNAPSHOT_KEY,
                 '{"checked_at": "%s", "checks": {}}'
                 % old.isoformat(timespec="seconds"))
    conn.commit()
    assert card_of(health.cards(config, conn), "snapshot").status == health.WARN


def test_broken_snapshot_reads_as_absent(config, conn):
    db.set_state(conn, health.SNAPSHOT_KEY, "{не json")
    conn.commit()
    assert health.load_snapshot(conn) == {}


# --- данные ------------------------------------------------------------------

def test_backup_card_fails_without_any_copy(config, conn):
    card = card_of(health.cards(config, conn), "backup")
    assert card.status == health.FAIL
    assert card.action == "photoorg backup create"


def test_backup_card_is_ok_after_verified_copy(config, conn):
    backup_mod.create(config.storage.database, config.backup.path, keep=2)
    assert card_of(health.cards(config, conn), "backup").status == health.OK


def test_unverified_copy_is_not_counted_as_good(config, conn):
    info = backup_mod.create(config.storage.database, config.backup.path, keep=2)
    backup_mod.status_path(info.path).unlink()
    assert card_of(health.cards(config, conn), "backup").status == health.WARN


def test_destructive_card_matches_the_actual_guard(config, conn):
    """Карточка говорит ровно то, чем закрыта корзина, а не похожее на это."""
    assert card_of(health.cards(config, conn), "destructive").status == health.WARN

    backup_mod.create(config.storage.database, config.backup.path, keep=2)
    preflight.accept(conn, "приёмка в тесте")
    conn.commit()

    assert card_of(health.cards(config, conn), "destructive").status == health.OK
    assert preflight.problems(config, conn) == []


# --- проверка восстановлением ------------------------------------------------

def test_drill_unpacks_the_copy_and_leaves_nothing_behind(config, conn):
    info = backup_mod.create(config.storage.database, config.backup.path, keep=2)
    workdir = config.storage.root / "drill"
    result = backup_mod.drill(info.path, config.storage.database, workdir=workdir)

    assert result["ok"], result["problems"]
    assert result["schema_version"] == db.schema_version(conn)
    # Развёрнутая копия — вторая полная копия биометрии: она удаляется сразу.
    assert not (workdir / "restore-drill.sqlite3").exists()


def test_drill_result_is_visible_on_the_card(config, conn):
    assert card_of(health.cards(config, conn), "restore-drill").status == health.UNKNOWN

    info = backup_mod.create(config.storage.database, config.backup.path, keep=2)
    result = backup_mod.drill(info.path, config.storage.database,
                              workdir=config.storage.root / "drill")
    health.save_drill(conn, result)
    conn.commit()

    assert card_of(health.cards(config, conn), "restore-drill").status == health.OK


def test_drill_reports_a_damaged_copy_instead_of_raising(config, conn):
    info = backup_mod.create(config.storage.database, config.backup.path, keep=2)
    handle = open(info.path, "r+b")
    try:
        handle.seek(1 << 14)
        handle.write(b"\x00" * 4096)
    finally:
        handle.close()

    result = backup_mod.drill(info.path, config.storage.database,
                              workdir=config.storage.root / "drill")
    assert not result["ok"]
    assert result["problems"]
    assert health.drill_card(result).status == health.FAIL


def test_an_unreadable_drill_time_is_unknown_not_fresh(config, conn):
    """«Время не разбирается» — это «неизвестно когда», а не «только что».

    `timedelta(0)` показывал карточку зелёной с непроверяемым временем, тогда
    как соседняя карточка снимка в том же положении отвечает UNKNOWN
    (FINDINGS, 2026-08-15).
    """
    card = health.drill_card({"ok": True, "checked_at": "позавчера", "rows": 10})
    assert card.status == health.UNKNOWN
    assert "не разбирается" in card.summary


def test_copy_older_than_the_base_is_a_note_not_a_failure(config, conn):
    """Отставание копии — её возраст, а не повреждение: разные вещи."""
    info = backup_mod.create(config.storage.database, config.backup.path, keep=2)
    conn.execute(
        "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
        "state, format, first_seen_at) VALUES (1, 'a.jpg', 'a.jpg', 10, 'indexed', "
        "'jpeg', '2026-08-07T00:00:00+00:00')")
    conn.commit()

    result = backup_mod.drill(info.path, config.storage.database,
                              workdir=config.storage.root / "drill")
    assert result["ok"]
    assert result["notes"]


def test_a_copy_older_than_the_schema_is_migrated_not_rejected(config, conn, monkeypatch):
    """Копия, сделанная до выката, — это норма, а не негодная копия.

    Копия от 31.08 не знала миграции `vouched-prototypes`, и учения на debian
    падали каждую ночь (FINDINGS, 2026-09-01). Отказ был неизбежным по
    устройству: каждая новая миграция роняла бы учения до первого нового
    бэкапа. Восстановление из такой копии выполнимо — миграции применяются,
    и учения обязаны это показать, а не отбраковать копию.
    """
    info = backup_mod.create(config.storage.database, config.backup.path, keep=2)
    ahead = db.Migration(len(db.MIGRATIONS) + 1, "выкат-после-копии",
                         "CREATE TABLE вышло_позже (id INTEGER PRIMARY KEY);")
    monkeypatch.setattr(db, "MIGRATIONS", (*db.MIGRATIONS, ahead))

    result = backup_mod.drill(info.path, config.storage.database,
                              workdir=config.storage.root / "drill")
    assert result["ok"], result["problems"]
    assert any("выкат-после-копии" in note for note in result["notes"])
    assert result["rows"] == 0


def test_a_copy_that_refuses_migrations_is_a_failure(config, conn, monkeypatch):
    """Отказ настоящий — когда миграции к копии не применяются.

    Узнать об этом надо на учениях, а не в день аварии: такая копия читается
    и `integrity_check` проходит, но начать работать с неё нельзя.
    """
    info = backup_mod.create(config.storage.database, config.backup.path, keep=2)
    broken = db.Migration(len(db.MIGRATIONS) + 1, "битая",
                          "CREATE TABLE archive_roots (id INTEGER PRIMARY KEY);")
    monkeypatch.setattr(db, "MIGRATIONS", (*db.MIGRATIONS, broken))

    result = backup_mod.drill(info.path, config.storage.database,
                              workdir=config.storage.root / "drill")
    assert not result["ok"]
    assert any("миграции не применяются" in problem for problem in result["problems"])
    assert health.drill_card(result).status == health.FAIL


def test_a_failed_copy_gets_no_note_about_its_age(config, conn, monkeypatch):
    """У непригодной копии строки не посчитаны — и сравнивать их не с чем.

    `rows` оставался нулём, и рядом с отказом стояла заметка «в копии 0 кадров,
    в рабочей базе N — копия сделана до последнего сканирования»: ложное
    объяснение отказа (ревью 2026-10-03).
    """
    conn.execute(
        "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
        "state, format, first_seen_at) VALUES (1, 'a.jpg', 'a.jpg', 10, 'indexed', "
        "'jpeg', '2026-08-07T00:00:00+00:00')")
    conn.commit()
    info = backup_mod.create(config.storage.database, config.backup.path, keep=2)
    broken = db.Migration(len(db.MIGRATIONS) + 1, "битая",
                          "CREATE TABLE archive_roots (id INTEGER PRIMARY KEY);")
    monkeypatch.setattr(db, "MIGRATIONS", (*db.MIGRATIONS, broken))

    result = backup_mod.drill(info.path, config.storage.database,
                              workdir=config.storage.root / "drill")
    assert not result["ok"]
    assert not any("сделана до последнего" in note for note in result["notes"])


def test_drill_leaves_no_wal_beside_itself(config, conn, monkeypatch):
    """`-wal`/`-shm` от миграций — те же биометрические страницы под другим именем."""
    info = backup_mod.create(config.storage.database, config.backup.path, keep=2)
    ahead = db.Migration(len(db.MIGRATIONS) + 1, "ещё-одна",
                         "CREATE TABLE ещё_одна (id INTEGER PRIMARY KEY);")
    monkeypatch.setattr(db, "MIGRATIONS", (*db.MIGRATIONS, ahead))
    workdir = config.storage.root / "drill"

    backup_mod.drill(info.path, config.storage.database, workdir=workdir)
    assert sorted(p.name for p in workdir.iterdir()) == []


# --- расчёты -----------------------------------------------------------------

def test_interrupted_run_without_a_writer_is_a_warning(config, conn):
    conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, started_at, status) "
        "VALUES ('faces', '0', '2026-08-07T00:00:00+00:00', 'interrupted')")
    conn.commit()
    assert card_of(health.cards(config, conn), "runs").status == health.WARN


def test_running_stage_with_the_lock_held_is_not_an_alarm(config, conn):
    """Идущая детекция лиц не должна годами гореть предупреждением."""
    from photoorg import locking  # noqa: PLC0415

    conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, started_at, status) "
        "VALUES ('faces', '0', '2026-08-07T00:00:00+00:00', 'running')")
    conn.commit()

    lock = locking.WriterLock(config.storage.lock_file, purpose="faces:detect")
    lock.acquire()
    try:
        assert card_of(health.cards(config, conn), "runs").status == health.OK
    finally:
        lock.release()


def test_failed_jobs_and_open_errors_are_separate_cards(config, conn):
    conn.execute(
        "INSERT INTO analysis_runs (id, stage, app_version, started_at, status) "
        "VALUES (1, 'faces', '0', '2026-08-07T00:00:00+00:00', 'completed')")
    conn.execute(
        "INSERT INTO job_results (stage, analysis_run_id, status, finished_at) "
        "VALUES ('faces', 1, 'failed', '2026-08-07T00:00:00+00:00')")
    conn.commit()

    items = health.cards(config, conn)
    assert card_of(items, "failed").status == health.WARN
    assert card_of(items, "errors").status == health.OK


# --- интерфейс ---------------------------------------------------------------

@pytest.fixture
def server(config, conn):
    conn.commit()
    yield from serve(config)


@pytest.fixture
def client(server) -> Client:
    handle = Client(server)
    handle.login()
    return handle


def test_page_shows_four_groups(client):
    status, _, payload = client.get("/health")
    text = payload.decode("utf-8")
    assert status == 200
    for title in ("Данные", "Приватность", "Хранилища", "Расчёты"):
        assert title in text
    assert "не проверялось" in text


def test_page_does_not_write_anything(client, config):
    """Страница читает соединением mode=ro — её открытие не меняет базу."""
    handle = db.connect(config.storage.database, read_only=True)
    try:
        before = db.counts(handle)
    finally:
        handle.close()

    assert client.get("/health")[0] == 200

    handle = db.connect(config.storage.database, read_only=True)
    try:
        assert db.counts(handle) == before
    finally:
        handle.close()
