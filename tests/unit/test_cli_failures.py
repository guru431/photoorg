"""Ожидаемые отказы CLI сохраняют данные и дают штатный код возврата."""

import csv
import json
import sqlite3
from types import SimpleNamespace

import pytest

from photoorg import cli, db, exports, locking, reconcile
from photoorg import recovery, review


@pytest.fixture
def catalog(config):
    conn = db.connect(config.storage.database)
    try:
        db.apply_migrations(conn)
        conn.commit()
    finally:
        conn.close()
    return config


def test_thumbnail_repair_reports_a_busy_writer(catalog, capsys):
    with locking.WriterLock(catalog.storage.lock_file, purpose="test"):
        result = cli.cmd_thumbnails_repair(
            catalog, SimpleNamespace(apply=True, media_id=[1]))
    assert result == cli.EXIT_BUSY
    assert "Отказ:" in capsys.readouterr().err


@pytest.mark.parametrize("command", [
    ["add", "Парк", "10", "20"], ["rename", "1", "Парк"],
    ["radius", "1", "100"], ["merge", "1", "2"], ["split", "1"],
])
def test_places_changes_report_a_busy_writer(catalog, capsys, command):
    args = cli.build_parser().parse_args(["places", *command])
    with locking.WriterLock(catalog.storage.lock_file, purpose="test"):
        assert getattr(cli, f"cmd_places_{command[0]}")(catalog, args) == cli.EXIT_BUSY
    assert "Отказ:" in capsys.readouterr().err


def test_story_list_explains_how_to_initialize_database(config, capsys):
    assert cli.cmd_story_list(config, SimpleNamespace()) == cli.EXIT_ERROR
    assert "photoorg init" in capsys.readouterr().err


@pytest.mark.parametrize("command", [
    ["places", "rename", "1", "Парк"], ["places", "radius", "1", "100"],
    ["places", "merge", "1", "2"], ["places", "split", "1"],
    ["story", "export", "1"], ["privacy", "exports"],
    ["reconcile", "s-flash", "--mark", "2026-11"],
    ["reconcile", "s-flash", "--session", "2026-11"],
])
def test_catalog_commands_refuse_to_open_a_missing_database(config, capsys, command):
    args = cli.build_parser().parse_args(command)
    assert cli.dispatch(config, args) == cli.EXIT_ERROR
    assert "photoorg init" in capsys.readouterr().err
    assert not config.storage.database.exists()


@pytest.mark.parametrize("workers", ["", "1,two", "1,0", "-1,2"])
def test_inventory_refuses_invalid_worker_counts(config, capsys, monkeypatch, workers):
    def unexpected(*args, **kwargs):
        pytest.fail("Замер не должен запускаться с недопустимым числом потоков")

    monkeypatch.setattr(cli.inventory, "run", unexpected)
    args = SimpleNamespace(bench_workers=workers, sample_size=1, bench_files=1,
                           skip_bench=False, seed=1)
    assert cli.cmd_inventory(config, args) == cli.EXIT_CONFIG
    assert "--bench-workers" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["preview", "write"])
def test_exif_refuses_two_target_selectors(command):
    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args(["exif", command, "--media", "1", "--folder", "2025"])
    assert error.value.code == 2


def test_exif_folder_selection_respects_the_directory_boundary():
    conn = db.connect(":memory:")
    try:
        conn.execute("CREATE TABLE media_files (id INTEGER, state TEXT, rel_path_key TEXT)")
        conn.executemany("INSERT INTO media_files VALUES (?, 'indexed', ?)",
                         [(1, r"2008\day\a.jpg"), (2, r"2008-trip\b.jpg"), (3, "2008x.jpg")])
        assert cli._exif_targets(conn, SimpleNamespace(media=None, folder="2008", limit=10)) == [1]
        with pytest.raises(review.ReviewError, match="относительную папку"):
            cli._exif_targets(conn, SimpleNamespace(media=None, folder="/", limit=10))
    finally:
        conn.close()


def test_accept_rejects_conflicting_options():
    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args(["accept", "--note", "проверено", "--revoke"])
    assert error.value.code == 2


def test_empty_accept_note_is_refused_as_a_write(catalog, capsys):
    args = cli.build_parser().parse_args(["accept", "--note", ""])
    assert cli.cmd_accept(catalog, args) == cli.EXIT_ERROR
    assert "пояснени" in capsys.readouterr().err


def test_empty_track_source_selection_cannot_start_a_full_import(catalog, monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        pytest.fail("Пустой список источников не должен запускать импорт")

    monkeypatch.setattr(cli.geo, "import_tracks", unexpected)
    args = SimpleNamespace(only=" , , ", quiet=True)
    assert cli.cmd_geo_import_tracks(catalog, args) == cli.EXIT_CONFIG
    assert "--only" in capsys.readouterr().err


def test_track_import_ignores_empty_separators_in_a_partial_selection(catalog, monkeypatch):
    import_tracks = cli.geo.import_tracks

    def observe(config, conn, *, only, progress):
        assert only == ["gpx", "kml"]
        return import_tracks(config, conn, only=only, progress=progress)

    monkeypatch.setattr(cli.geo, "import_tracks", observe)
    args = SimpleNamespace(only=" gpx,, kml, ", quiet=True)
    assert cli.cmd_geo_import_tracks(catalog, args) == cli.EXIT_OK


def test_faces_validation_without_suggestion_run_has_its_own_report(catalog):
    assert cli.cmd_faces_validate(catalog, SimpleNamespace()) == cli.EXIT_ERROR
    reports = list(catalog.storage.reports.iterdir())
    assert [path.name for path in reports] == ["faces-validation.md"]
    report = reports[0].read_text(encoding="utf-8")
    assert "Не измерены" in report
    assert "прогон #0" not in report

    conn = db.connect(catalog.storage.database)
    try:
        conn.execute("INSERT INTO analysis_runs (id, stage, app_version, started_at, status) "
                     "VALUES (1, ?, 'test', 'now', 'completed')", (cli.faces.suggest.STAGE,))
        conn.commit()
    finally:
        conn.close()
    prior = catalog.storage.reports / "faces-identity-0001.md"
    prior.write_bytes(b"suggestion report\n")
    assert cli.cmd_faces_validate(catalog, SimpleNamespace()) == cli.EXIT_ERROR
    assert prior.read_bytes() == b"suggestion report\n"


def test_backup_drill_records_results_under_the_writer_lock(catalog, tmp_path, monkeypatch):
    target = tmp_path / "backup.sqlite3"
    target.touch()
    result = {"ok": True, "seconds": 0, "schema_version": 40, "rows": 0,
              "notes": [], "problems": []}

    def drill(*args, **kwargs):
        return result

    monkeypatch.setattr(cli.backup_mod, "drill", drill)
    args = SimpleNamespace(path=str(target))
    with locking.WriterLock(catalog.storage.lock_file, purpose="test"):
        assert cli.cmd_backup_drill(catalog, args) == cli.EXIT_BUSY
    conn = db.connect(catalog.storage.database, read_only=True)
    try:
        assert cli.health.load_drill(conn) == {}
        assert cli.cmd_backup_drill(catalog, args) == cli.EXIT_OK
        assert cli.health.load_drill(conn) == result
    finally:
        conn.close()


@pytest.mark.parametrize("failure", [PermissionError("denied"), sqlite3.OperationalError("busy")])
def test_reconcile_hash_reports_a_refusal_and_releases_writer(catalog, monkeypatch, capsys, failure):
    from photoorg import scratch

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(scratch, "config_of", lambda *_: catalog)
    monkeypatch.setattr(reconcile, "fill_digests", fail)
    args = cli.build_parser().parse_args(["reconcile", "s-flash", "--hash"])
    assert cli.cmd_reconcile(catalog, args) == cli.EXIT_ERROR
    assert str(failure) in capsys.readouterr().err
    assert not locking.is_locked(catalog.storage.lock_file)


def test_exif_restore_plan_refuses_manifest_without_items(tmp_path, capsys):
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps({"kind": "batch", "operation": cli.exifwrite.KIND_FILE_DATE})
                        + "\n", encoding="utf-8")
    assert cli.main(["exif", "restore-plan", "--manifest", str(manifest),
                     "--archive-root", str(tmp_path), "--copies-root", str(tmp_path),
                     "--exiftool", "exiftool"]) == cli.EXIT_ERROR
    assert "нет проверяемых копий" in capsys.readouterr().err


@pytest.mark.parametrize("size, expected", [(0, "0 Б"), (512, "512 Б"),
                                          (2048, "2.0 КБ"), (1 << 20, "1.0 МБ")])
def test_small_sizes_are_not_displayed_as_zero_megabytes(size, expected):
    assert cli._human_bytes(size) == expected


@pytest.mark.parametrize("record", [
    {"path": "missing.csv"}, {"path": ["bad"]},
    {"path": "missing.csv", "kind": {}, "released_at": [],
     "gps_precision": None, "zones_version": None},
])
def test_privacy_exports_counts_incomplete_records_as_damaged(catalog, capsys, record):
    target = exports.manifest_path(catalog)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(record) + "\n", encoding="utf-8")
    assert cli.cmd_privacy_exports(catalog, SimpleNamespace()) == cli.EXIT_ERROR
    assert "1 нечитаемых строк" in capsys.readouterr().err


def test_privacy_exports_checks_published_bytes_and_interrupted_replacement(
        catalog, monkeypatch, capsys):
    conn = db.connect(catalog.storage.database)
    try:
        target = exports.timeline(catalog, conn)
        assert cli.cmd_privacy_exports(catalog, SimpleNamespace()) == cli.EXIT_OK
        original = target.read_bytes()
        target.write_bytes(original + b"modified")
        assert cli.cmd_privacy_exports(catalog, SimpleNamespace()) == cli.EXIT_ERROR
        target.write_bytes(original)

        def abort(*args):
            raise OSError("publication interrupted")

        with monkeypatch.context() as changes:
            changes.setattr(exports.fileops.os, "replace", abort)
            with pytest.raises(OSError, match="publication interrupted"):
                exports.timeline(catalog, conn)
        assert target.read_bytes() == original
        assert cli.cmd_privacy_exports(catalog, SimpleNamespace()) == cli.EXIT_ERROR
        assert "Нельзя подтвердить завершённый выпуск" in capsys.readouterr().out
        exports.timeline(catalog, conn)
        assert cli.cmd_privacy_exports(catalog, SimpleNamespace()) == cli.EXIT_OK
    finally:
        conn.close()


def test_privacy_exports_lists_personal_reports_without_geo(catalog, capsys):
    target = catalog.storage.exports / "duplicates.csv"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(cli.dedup.DUPLICATES_MARKER + "\n", encoding="utf-8-sig")
    assert cli.cmd_privacy_exports(catalog, SimpleNamespace()) == cli.EXIT_OK
    assert "содержит персональные данные" in capsys.readouterr().out


@pytest.mark.parametrize("precision", [-1, exports.EXACT_GPS_PRECISION])
def test_explicit_gps_precision_must_be_coarser_than_exact(precision):
    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args(["export", "timeline", "--gps-precision", str(precision)])
    assert error.value.code == 2


def test_timeline_hides_manual_place_and_share_profile_uses_safe_fields(catalog):
    from photoorg import review
    from photoorg.geo import zones

    conn = db.connect(catalog.storage.database)
    try:
        stamp = "2026-11-18T12:34:56"
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) VALUES (1, 'test', ?)",
                     (stamp,))
        conn.execute("INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                     "state, first_seen_at, content_hash) VALUES (1, 1, ?, ?, 'indexed', ?, 'hash')",
                     ("folder\\private.jpg", "folder\\private.jpg", stamp))
        conn.execute("INSERT INTO media_metadata (media_id, datetime_original, updated_at) "
                     "VALUES (1, ?, ?)", (stamp, stamp))
        conn.execute("INSERT INTO people (id, name, alias, created_at, updated_at) "
                     "VALUES (1, 'Private Name', 'private-alias', ?, ?)", (stamp, stamp))
        conn.execute("INSERT INTO face_assignments (media_id, geom_key, person_id, person_key, "
                     "status, source, author, created_at, updated_at) "
                     "VALUES (1, 'box', 1, 1, 'confirmed', 'manual', 'test', ?, ?)", (stamp, stamp))
        conn.execute("INSERT INTO places (id, name, kind, center_lat, center_lon, radius_m, "
                     "city, created_at, updated_at) VALUES "
                     "(1, 'Private Place', 'manual', 10, 20, 100, 'Private City', ?, ?)",
                     (stamp, stamp))
        conn.execute("INSERT INTO place_memberships (media_id, place_id, source, status, "
                     "updated_at) VALUES (1, 1, 'manual-assign', 'confirmed', ?)", (stamp,))
        review.set_event_name(conn, "folder", "Private Event")
        zones.add(conn, name="Test Zone", latitude=10, longitude=20, radius_m=50, policy="hide")
        with exports.timeline(catalog, conn).open(encoding="utf-8-sig") as handle:
            row = next(csv.DictReader(handle, delimiter=";"))
            assert row["place"] == row["city"] == ""
        with exports.places(catalog, conn).open(encoding="utf-8-sig") as handle:
            row = next(csv.DictReader(handle, delimiter=";"))
            assert row["name"] == row["city"] == ""

        report = exports.timeline_share(catalog, conn, date_detail="month", place_detail="grid")
        with report.open(encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle, delimiter=";")
            assert reader.fieldnames == exports.SHARE_COLUMNS
            published = list(reader)
        alias = published[0]["people"]
        assert alias.startswith("P") and len(alias) == 33
        assert published == [{"date": "2026-11", "people": alias, "latitude": "",
                              "longitude": "", "gps_zone": "hide"}]
        report = exports.timeline_share(catalog, conn, date_detail="year", place_detail="grid")
        with report.open(encoding="utf-8-sig") as handle:
            assert next(csv.DictReader(handle, delimiter=";"))["people"] != alias
    finally:
        conn.close()


def test_timeline_share_order_depends_only_on_the_published_fields(catalog):
    conn = db.connect(catalog.storage.database)
    try:
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) VALUES (1, 'test', 'now')")
        conn.execute("INSERT INTO analysis_runs (id, stage, app_version, started_at, status) "
                     "VALUES (1, 'geo', 'test', 'now', 'completed')")
        for media_id in (1, 2):
            path = f"image-{media_id}.jpg"
            conn.execute("INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                         "state, first_seen_at) VALUES (?, 1, ?, ?, 'indexed', 'now')",
                         (media_id, path, path))
            conn.execute("INSERT INTO media_metadata (media_id, datetime_original, updated_at) "
                         "VALUES (?, ?, 'now')", (media_id, f"2026-11-0{media_id}T09:00:00"))
            conn.execute("INSERT INTO geo_points (media_id, analysis_run_id, latitude, longitude, "
                         "source, status, updated_at) VALUES (?, 1, ?, 0, 'exif', 'confirmed', 'now')",
                         (media_id, 3 - media_id))
        for detail in ("month", "year"):
            target = exports.timeline_share(catalog, conn, date_detail=detail, place_detail="grid")
            original = target.read_bytes()
            with target.open(encoding="utf-8-sig") as handle:
                assert [float(row["latitude"]) for row in csv.DictReader(handle, delimiter=";")] == [1, 2]
            conn.execute("UPDATE media_metadata SET datetime_original = "
                         "CASE media_id WHEN 1 THEN '2026-11-02T09:00:00' ELSE '2026-11-01T09:00:00' END")
            assert exports.timeline_share(catalog, conn, date_detail=detail,
                                          place_detail="grid").read_bytes() == original
            conn.execute("UPDATE media_metadata SET datetime_original = "
                         "CASE media_id WHEN 1 THEN '2026-11-01T09:00:00' ELSE '2026-11-02T09:00:00' END")
    finally:
        conn.close()


@pytest.fixture
def session_args():
    return SimpleNamespace(session="2026-11", source="s-flash", verdict="checked", note=None)


def test_a_rejected_session_does_not_replace_its_manifest(catalog, session_args):
    target = catalog.storage.reports / "reconcile-2026-11-s-flash.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("previous\n", encoding="utf-8")
    session_args.verdict = "unknown"
    found = reconcile.Reconciliation(source="flash")
    assert cli._reconcile_session(catalog, session_args, reconcile, found, "stamp") == cli.EXIT_CONFIG
    assert target.read_text(encoding="utf-8") == "previous\n"


@pytest.mark.parametrize("failure", [PermissionError("denied"), sqlite3.OperationalError("busy")])
def test_session_errors_are_reported_and_leave_no_session(
        catalog, session_args, monkeypatch, capsys, failure):
    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(cli.fileops, "publish_text", fail)
    assert cli._reconcile_session(
        catalog, session_args, reconcile, reconcile.Reconciliation(source="flash"),
        "stamp") == cli.EXIT_CONFIG
    assert "Отказ:" in capsys.readouterr().err
    conn = db.connect(catalog.storage.database)
    try:
        assert reconcile.session_of(conn, "2026-11", "s-flash") is None
    finally:
        conn.close()


@pytest.mark.parametrize("existing", [False, True])
def test_a_commit_failure_restores_the_previous_manifest(
        catalog, session_args, monkeypatch, existing):
    target = catalog.storage.reports / "reconcile-2026-11-s-flash.txt"
    if existing:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"previous\r\n")
    connect = db.connect

    class Connection:
        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            return getattr(self.conn, name)

        def commit(self):
            raise sqlite3.OperationalError("commit failed")

    monkeypatch.setattr(db, "connect", lambda *a, **kw: Connection(connect(*a, **kw)))
    assert cli._reconcile_session(
        catalog, session_args, reconcile, reconcile.Reconciliation(source="flash"),
        "stamp") == cli.EXIT_CONFIG
    assert target.exists() == existing
    if existing:
        assert target.read_bytes() == b"previous\r\n"


def test_recovery_classes_allow_spaces_and_still_validate_unknown_classes(
        catalog, tmp_path, monkeypatch, capsys):
    observed = []
    monkeypatch.setattr(cli.workspace, "of_config",
                        lambda config: SimpleNamespace(directory=tmp_path / "people.sqlite3"))
    apply = recovery.apply

    def observe(*args, **kwargs):
        observed.append(kwargs["classes"])
        return apply(*args, **kwargs)

    monkeypatch.setattr(recovery, "apply", observe)
    args = SimpleNamespace(file=None, classes=" person , assignment ", write=False)
    assert cli._recovery_apply(catalog, args, recovery, tmp_path / "missing") == cli.EXIT_ERROR
    assert observed == [("person", "assignment")]
    args.classes = "unknown"
    assert cli._recovery_apply(catalog, args, recovery, tmp_path / "missing") == cli.EXIT_ERROR
    assert "умеет применять только" in capsys.readouterr().err


@pytest.mark.parametrize("classes", ["", "person,", ",", " "])
def test_empty_recovery_classes_are_refused(catalog, tmp_path, classes):
    args = SimpleNamespace(file=None, classes=classes, write=False)
    assert cli._recovery_apply(catalog, args, recovery, tmp_path / "missing") == cli.EXIT_CONFIG


def test_recovery_releases_catalog_and_lock_when_directory_open_fails(
        catalog, tmp_path, monkeypatch):
    directory_path = cli.workspace.of_config(catalog).directory
    directory_path.write_bytes(b"not a SQLite database")
    catalog_handle = db.connect(catalog.storage.database)
    monkeypatch.setattr(cli.db, "connect", lambda *args: catalog_handle)
    args = SimpleNamespace(file=None, classes=None, write=True)
    assert cli._recovery_apply(catalog, args, recovery, tmp_path / "missing") == cli.EXIT_ERROR
    with pytest.raises(sqlite3.ProgrammingError):
        catalog_handle.execute("SELECT 1")
    assert not locking.is_locked(catalog.storage.lock_file)
    directory_path.rename(directory_path.with_suffix(".damaged"))
