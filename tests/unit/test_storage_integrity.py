from __future__ import annotations

import argparse
import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from photoorg import backup, cli, db, directory, doctor, forecast, health, preflight, privacy, purge
from photoorg import scratch, workspace
from photoorg.config import ConfigError, load
from photoorg.media import cache, packstore


def _catalog(path):
    with closing(db.connect(path)) as conn:
        db.apply_migrations(conn)
    return path


@pytest.mark.integration
def test_copy_rotation_and_preflight_are_scoped_to_the_catalog(tmp_path):
    first = _catalog(tmp_path / "first.sqlite3")
    second = _catalog(tmp_path / "second.sqlite3")
    copies = tmp_path / "copies"
    copies.mkdir()
    legacy = copies / "catalog-20000101-010000.sqlite3"
    legacy.touch()

    other = backup.create(second, copies, keep=1).path
    assert preflight.backup_problem(copies, database=first) is not None
    replaced = backup.create(first, copies, keep=1).path
    latest = backup.create(first, copies, keep=1).path

    assert backup.latest(copies, database=first) == latest
    assert backup.latest(copies, database=second) == other
    assert not replaced.exists()
    assert other.is_file() and legacy.is_file()


@pytest.mark.integration
@pytest.mark.parametrize("blocked_part", ["catalog", "people", "status"])
def test_rotation_resumes_at_every_part_without_losing_latest_copy(
        tmp_path, monkeypatch, blocked_part):
    source = _catalog(tmp_path / "catalog.sqlite3")
    people = tmp_path / "people.sqlite3"
    directory.connect(people).close()
    copies = tmp_path / "copies"
    previous = backup.create(source, copies, directory_database=people).path
    latest = backup.create(source, copies, directory_database=people).path
    parts = {"catalog": previous, "people": backup.companion_of(previous),
             "status": backup.status_path(previous)}
    unlink = Path.unlink

    def failing_unlink(path, *args, **kwargs):
        if path == parts[blocked_part]:
            raise PermissionError("часть комплекта недоступна")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", failing_unlink)
        with pytest.raises(PermissionError, match="часть комплекта"):
            backup.prune(copies, keep=1, database=source)
    assert backup.latest(copies, database=source) == latest
    assert backup.is_known_good(latest)
    assert parts["status"].is_file()
    assert backup.prune(copies, keep=1, database=source) == [previous]
    assert all(not path.exists() for path in parts.values())
    assert backup.is_known_good(latest)


@pytest.mark.integration
def test_a_failed_sidecar_publication_leaves_only_the_preceding_backup(tmp_path, monkeypatch):
    source = _catalog(tmp_path / "catalog.sqlite3")
    directory_path = tmp_path / "people.sqlite3"
    directory.connect(directory_path).close()
    copies = tmp_path / "copies"
    previous = backup.create(source, copies, directory_database=directory_path).path
    files = sorted(copies.iterdir())

    def unavailable(*args, **kwargs):
        raise PermissionError("хранилище запретило публикацию отметки")

    monkeypatch.setattr(backup.fileops, "publish_text", unavailable)
    with pytest.raises(PermissionError, match="публикацию"):
        backup.create(source, copies, keep=1, directory_database=directory_path)
    assert sorted(copies.iterdir()) == files
    assert backup.latest(copies, database=source) == previous


def test_verify_and_drill_refuse_a_file_without_a_catalog(tmp_path):
    blank = tmp_path / "restore-drill.sqlite3"
    blank.touch()
    assert not backup.verify(blank).ok
    result = backup.drill(blank, workdir=tmp_path)
    assert not result["ok"]
    assert any("схему каталога" in problem for problem in result["problems"])
    assert blank.is_file()


@pytest.mark.integration
def test_verify_checks_the_published_bytes_and_the_directory(tmp_path):
    source = _catalog(tmp_path / "catalog.sqlite3")
    people = tmp_path / "people.sqlite3"
    with closing(directory.connect(people)) as handle, closing(db.connect(source)) as conn:
        directory.add_person(handle, "Пример", alias="P01")
        directory.project(handle, conn)
        handle.commit()
        conn.commit()

    copied = backup.create(source, tmp_path / "copies", directory_database=people).path
    assert backup.verify(copied, source).ok
    with closing(db.connect(copied)) as conn:
        conn.execute("UPDATE people SET name = 'Изменено'")
        conn.commit()
        db.checkpoint(conn)
    assert any("SHA-256" in problem for problem in backup.verify(copied, source).problems)

    newer = backup.create(source, tmp_path / "copies", directory_database=people).path
    backup.companion_of(newer).unlink()
    assert not backup.verify(newer).ok
    assert "справочника" in preflight.backup_problem(
        newer.parent, database=source, full=True)


def test_recovered_catalog_refuses_a_new_directory_using_the_same_numeric_id(tmp_path):
    source = _catalog(tmp_path / "catalog.sqlite3")
    with closing(directory.connect(tmp_path / "people.sqlite3")) as old, \
            closing(directory.connect(tmp_path / "new.sqlite3")) as new, \
            closing(db.connect(source)) as conn:
        identifier = directory.add_person(old, "Прежний", alias="P01")
        directory.project(old, conn)
        assert directory.add_person(new, "Другой", alias="P01") == identifier
        with pytest.raises(directory.DirectoryError, match="из того же комплекта"):
            directory.project(new, conn)
        assert conn.execute("SELECT name FROM people WHERE id = ?",
                            (identifier,)).fetchone()[0] == "Прежний"


def test_cleanup_refuses_parent_of_an_archive_and_protects_other_archives(
        archive_dir, project, config, make_config):
    invalid = make_config(project / "unsafe.toml", archive_dir, project,
                          previews=archive_dir.parent)
    with pytest.raises(ConfigError, match="пересекается"):
        load(invalid, project_root=project)

    other = project / "other"
    other.mkdir()
    original = other / "original.jpg"
    original.write_bytes(b"original")
    changed = replace(config, storage=replace(config.storage, previews=str(other)))
    _catalog(changed.storage.database)
    with closing(db.connect(changed.storage.database)) as conn:
        with pytest.raises(purge.PurgeError, match="пересекается"):
            purge.everything(changed, conn, protected_roots=[archive_dir, other])
    assert original.read_bytes() == b"original"


def test_workspace_refuses_two_archives_for_one_database(tmp_path, project,
                                                        archive_dir, make_config):
    other = tmp_path / "other"
    other.mkdir()
    make_config(project / "other.toml", other, project, storage_root="other-data",
                database="data/catalog.sqlite3")
    local = project / "photoorg.toml"
    local.write_text(
        '[[archive]]\nid = "main"\nconfig = "config.toml"\n'
        '[[archive]]\nid = "other"\nconfig = "other.toml"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="main.*other.*одну базу"):
        workspace.load(local, project_root=project)


@pytest.mark.parametrize("conflict", ["cache", "index"])
def test_workspace_rejects_shared_writable_resources(config, project, monkeypatch, conflict):
    cache_root = config.storage.cache / "nested" if conflict == "cache" else project / "cache-b"
    database = (config.storage.database.with_name("second.sqlite3") if conflict == "index"
                else project / "second" / "catalog.sqlite3")
    second = replace(config, archive_id="other", storage=replace(
        config.storage, cache=cache_root, database=database))
    entries = tuple(workspace.ArchiveEntry(item.archive_id, item.title, None)
                    for item in (config, second))
    monkeypatch.setattr(workspace.ArchiveEntry, "load",
                        lambda entry, root: config if entry.id == config.archive_id else second)
    space = workspace.Workspace(project, None, project / "people.sqlite3", entries)
    with pytest.raises(ConfigError, match="кэш" if conflict == "cache" else "индекс"):
        workspace.validate(space)


@pytest.mark.integration
@pytest.mark.parametrize("scope", ["all", "deleted"])
@pytest.mark.parametrize("overlap", ["same", "ancestor", "descendant"])
def test_derived_cleanup_protects_the_other_trash(config, project, scope, overlap):
    trash_root = project / "other-trash"
    original = trash_root / "other" / "exif-backup" / "source.jpg"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"original")
    previews = {"same": trash_root, "ancestor": project, "descendant": original.parent}[overlap]
    config = replace(config, storage=replace(config.storage, previews=str(previews)))
    _catalog(config.storage.database)
    operation = purge.everything if scope == "all" else purge.deleted
    with closing(db.connect(config.storage.database)) as conn:
        for dry_run in (True, False):
            with pytest.raises(purge.PurgeError, match="пересекается"):
                operation(config, conn, dry_run=dry_run, protected_roots=[trash_root])
    assert original.read_bytes() == b"original"


def test_machine_wipe_leaves_data_intact_when_a_scratch_cannot_be_described(config, project):
    database = _catalog(config.storage.database)
    residue = project / "scratch" / "s-broken" / "data" / "catalog.sqlite3"
    residue.parent.mkdir(parents=True)
    residue.write_bytes(b"private residue")
    (residue.parent.parent / "scratch.json").write_text("{", encoding="utf-8")
    space = workspace.of_config(config)
    for dry_run in (True, False):
        with pytest.raises(purge.PurgeError, match="s-broken"):
            privacy.wipe_machine(space, dry_run=dry_run)
    assert database.is_file()
    assert residue.read_bytes() == b"private residue"


# Два запуска CLI проходят через реальные каталоги, контейнер и замки ОС.
@pytest.mark.integration
def test_machine_wipe_releases_the_scratch_lock_and_does_not_open_pack_index(
        config, project, tmp_path):
    _catalog(config.storage.database)
    source = tmp_path / "import"
    source.mkdir()
    original = source / "original.jpg"
    original.write_bytes(b"original")
    item = scratch.open_folder(config, workspace.of_config(config), str(source))
    temporary = scratch.config_of(project, item.id)
    _catalog(temporary.storage.database)
    other = tmp_path / "old-import"
    other.mkdir()
    residue = scratch.open_folder(config, workspace.of_config(config), str(other))
    (residue.root / scratch.MARKER).rename(residue.root / scratch.CLOSING)
    packed = packstore.attach(config, writable=True)
    packed.add_many(cache.KIND_FACE_CROPS, [("aa/test.jpg", b"crop")])
    cache.forget_store(packed)
    packed.close()
    args = ["--config", str(config.config_path), "--quiet", "privacy", "wipe", "--machine"]
    assert cli.main([*args, "--dry-run"]) == cli.EXIT_OK
    assert temporary.storage.database.is_file()
    assert residue.config_path.is_file()
    assert cli.main([*args, "--yes"]) == cli.EXIT_OK
    assert not packstore.index_path(config).exists()
    assert not item.root.exists()
    assert not residue.root.exists()
    assert original.read_bytes() == b"original"


def test_cleanup_counts_regular_nested_directories(tmp_path):
    nested = tmp_path / "nested"
    nested.mkdir()
    media = nested / "preview.bin"
    media.write_bytes(b"preview")

    plan = purge.clear_tree(tmp_path, dry_run=True)

    assert plan.requested == 1 and not plan.failed
    assert media.is_file()


def test_unreadable_tree_fails_wipe_and_final_inventory(config, monkeypatch):
    space = workspace.of_config(config)
    config.storage.reports.mkdir(parents=True)
    real_walk = purge.os.walk
    target = purge.paths.extended(config.storage.reports)

    def unavailable(path, *, onerror):
        if path == target:
            onerror(PermissionError(13, "нет доступа", str(config.storage.reports / "nested")))
            return iter([])
        return real_walk(path, onerror=onerror)

    monkeypatch.setattr(purge.os, "walk", unavailable)
    assert not privacy.wipe_machine(space, dry_run=True).complete
    assert any(location.failures for location in privacy.space_inventory(space))


def test_inventory_and_wipe_include_abandoned_backups(config):
    db_dir = config.storage.database.parent
    db_dir.mkdir(parents=True, exist_ok=True)
    rejected = db_dir / "catalog-20261118-182000-123456.rejected"
    staging = db_dir / "catalog-20261118-182000-123456.sqlite3.staging"
    drill = config.storage.root / "drill" / "restore-drill.sqlite3-wal"
    drill.parent.mkdir(parents=True)
    for path in (rejected, staging, drill):
        path.write_bytes(b"copy")

    space = workspace.of_config(config)
    planned = privacy.wipe_machine(space, dry_run=True)
    assert planned.complete and planned.requested == 3
    result = privacy.wipe_machine(space)
    assert result.complete and result.removed == 3
    assert not any(path.exists() for path in (rejected, staging, drill))


def test_forecast_budgets_measured_bytes_and_the_overlapping_copy():
    measured = 823_000_000
    estimate = forecast.estimate(47_814, backup_keep=5, database_size=measured)
    assert estimate.db == measured
    assert estimate.backups == 6 * measured


def test_doctor_reports_snapshot_failure_without_breaking_json(config, monkeypatch, capsys):
    monkeypatch.setattr(doctor, "run", lambda _: [doctor.Check("Тест", doctor.OK, "ок")])
    monkeypatch.setattr(cli, "_store_doctor_snapshot", lambda *_: False)
    args = argparse.Namespace(json=True, json_output=None, require_snapshot=True)
    assert cli.cmd_doctor(config, args) == cli.EXIT_ERROR
    captured = capsys.readouterr()
    assert json.loads(captured.out)[0]["status"] == doctor.OK
    assert "не сохранён" in captured.err


def test_doctor_replaces_the_json_report_atomically(config, monkeypatch, capsys, tmp_path):
    checks = [doctor.Check("Тест", doctor.FAIL, "Первый отчёт")]
    monkeypatch.setattr(doctor, "run", lambda _: checks)
    monkeypatch.setattr(cli, "_store_doctor_snapshot", lambda *_: True)
    target = tmp_path / "logs" / "doctor-last.json"
    args = cli.build_parser().parse_args(["doctor", "--json-output", str(target),
                                          "--require-snapshot"])

    assert cli.cmd_doctor(config, args) == cli.EXIT_ERROR
    snapshot = target.read_bytes()
    assert json.loads(snapshot)[0]["message"] == "Первый отчёт"

    checks[:] = [doctor.Check("Тест", doctor.OK, "Следующий отчёт")]

    def blocked_replace(_source, _target):
        raise PermissionError("замена недоступна")

    with monkeypatch.context() as patch:
        patch.setattr(cli.fileops.os, "replace", blocked_replace)
        assert cli.cmd_doctor(config, args) == cli.EXIT_ERROR
    assert target.read_bytes() == snapshot
    assert list(target.parent.iterdir()) == [target]
    captured = capsys.readouterr()
    assert not captured.out and "замена недоступна" in captured.err

    assert cli.cmd_doctor(config, args) == cli.EXIT_OK
    assert json.loads(target.read_bytes())[0]["message"] == "Следующий отчёт"


def test_doctor_refuses_existing_config_and_new_files_within_archive(
        config, monkeypatch, archive_dir):
    monkeypatch.setattr(doctor, "run", lambda _: pytest.fail("diagnosis ran before validation"))
    outside = config.config_path
    content = outside.read_bytes()
    for path in (outside, archive_dir / "forbidden.json"):
        args = cli.build_parser().parse_args(["doctor", "--json-output", str(path)])
        assert cli.cmd_doctor(config, args) == cli.EXIT_CONFIG
    assert outside.read_bytes() == content
    assert not (archive_dir / "forbidden.json").exists()


def test_doctor_redacted_output_retains_technical_values_only(config, monkeypatch, capsys):
    monkeypatch.setattr(doctor, "run", lambda _: [doctor.Check(
        "Тест", doctor.OK, "private-host folder with spaces",
        {"schema": 50, "fstype": "cifs", "host": "private-host",
         "mount": "/tmp/folder with spaces"})])
    monkeypatch.setattr(cli, "_store_doctor_snapshot", lambda *_: True)
    args = cli.build_parser().parse_args(["doctor", "--redacted", "--json"])
    assert cli.cmd_doctor(config, args) == cli.EXIT_OK
    report = json.loads(capsys.readouterr().out)
    assert report[0]["details"] == {"schema": 50, "fstype": "cifs"}
    assert "private-host" not in report[0]["message"]


@pytest.mark.parametrize("answer", [(-1, "PowerShell недоступен"), (0, "")])
def test_doctor_distinguishes_an_unknown_long_paths_setting(monkeypatch, answer):
    monkeypatch.setattr(doctor, "_powershell", lambda _: answer)

    check = doctor.check_long_paths()

    assert check.status == doctor.WARN
    assert "определить не удалось" in check.message
    assert "long_paths_enabled" not in check.details


def test_health_does_not_report_integrity_or_bitlocker_from_a_linux_snapshot(config):
    database = _catalog(config.storage.database)
    with closing(db.connect(database)) as conn:
        db.set_state(conn, health.SNAPSHOT_KEY, json.dumps({
            "platform": "posix",
            "checks": {"База данных": {"status": "ok", "message": "схема 36"}},
        }))
        cards = {card.key: card for card in health.cards(config, conn)}
    assert "bitlocker" not in cards
    assert cards["database"].title == "Схема базы и журнал SQLite"
