"""Неполный подбор и старая дата не превращаются в подтверждённое место."""

import sqlite3
from contextlib import closing

import pytest

from photoorg import db, dependencies
from photoorg import paths
from photoorg.geo import candidates, offsets, runner, trackruns
from photoorg.review import ReviewError
from photoorg.scanner import Walker


@pytest.fixture
def conn(tmp_path):
    handle = db.connect(tmp_path / "catalog.sqlite3")
    db.apply_migrations(handle)
    handle.execute("INSERT INTO archive_roots (unc_path, created_at) VALUES ('synthetic', 'then')")
    handle.execute("INSERT INTO analysis_runs (id, stage, app_version, started_at, status) "
                   "VALUES (1, 'geo-candidates', '0', 'then', 'completed')")
    for number in (1, 2, 3):
        handle.execute("INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                       "state, first_seen_at) VALUES (?, 1, ?, ?, 'indexed', 'then')",
                       (number, f"{number}.jpg", f"{number}.jpg"))
        handle.execute("INSERT INTO geo_candidates (media_id, analysis_run_id, latitude, "
                       "longitude, uncertainty_m, method, group_key, status, created_at) "
                       "VALUES (?, 1, 55, 37, 100, 'nearest', ?, 'suggested', 'then')",
                       (number, "failed" if number == 1 else "good"))
    handle.commit()
    yield handle
    handle.close()


def test_failed_group_is_partial_preserves_its_previous_candidates(config, conn, monkeypatch):
    dependencies.stamp(conn, "geo-candidates", run_id=1)
    conn.commit()
    groups = {"failed": [{"id": 1}], "good": [{"id": 2}]}
    monkeypatch.setattr(candidates, "group_frames", lambda *args: groups)
    def build(handle, run_id, key, *args):
        if key == "failed":
            args[-2].suggested += 99
            raise OSError("synthetic failure")
    monkeypatch.setattr(trackruns, "_build_group", build)

    result = trackruns.build_candidates(config, conn)

    assert result.status == "partial"
    assert result.counters.failed_groups == 1
    assert result.counters.suggested == 0
    assert result.counters.dropped_stale == 1
    left = {row["media_id"]: row["date_stale"] for row in
            conn.execute("SELECT media_id, date_stale FROM geo_candidates")}
    assert left == {1: 1, 3: 0}, "только полностью обработанная область может потерять кандидата"
    assert "failed" in " ".join(result.notes)
    assert not dependencies.recorded(conn).get("geo-candidates")


def test_confirm_rejects_a_mixed_stale_group_without_any_partial_write(conn):
    conn.execute("UPDATE geo_candidates SET date_stale=1 WHERE media_id=3")
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(ReviewError, match="пересч"):
        candidates.confirm_group(conn, "good")
    assert conn.execute("SELECT COUNT(*) FROM geo_points").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM geo_candidates WHERE status='confirmed'").fetchone()[0] == 0
    conn.rollback()


def test_confirm_uses_one_transaction_even_without_an_external_writer(conn):
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        assert candidates.confirm_group(conn, "good") == 2
    finally:
        conn.set_trace_callback(None)
    read = next(i for i, sql in enumerate(statements) if "SELECT c.*" in sql)
    assert any(sql == "BEGIN IMMEDIATE" for sql in statements[:read])
    conn.rollback()


def test_revoke_stale_handles_more_frames_than_sqlite_parameters(conn):
    for media_id in range(4, 9):
        name = f"{media_id}.jpg"
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
            "state, first_seen_at) VALUES (?,1,?,?,'indexed','then')", (media_id, name, name))
        conn.execute(
            "INSERT INTO geo_candidates (media_id, analysis_run_id, latitude, longitude, "
            "uncertainty_m, method, group_key, status, created_at) "
            "SELECT ?, analysis_run_id, latitude, longitude, uncertainty_m, method, group_key, "
            "status, created_at FROM geo_candidates WHERE media_id=2", (media_id,))
    assert candidates.confirm_group(conn, "good") == 7
    assert candidates.confirm_group(conn, "failed") == 1
    conn.execute("UPDATE geo_candidates SET date_stale=1")
    conn.execute("UPDATE geo_points SET source='manual' WHERE media_id=2")
    limit = conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 8)
    try:
        assert candidates.revoke_stale(conn) == 8
        assert candidates.revoke_stale(conn) == 0
    finally:
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)
    assert [tuple(row) for row in conn.execute(
        "SELECT media_id, source FROM geo_points")] == [(2, "manual")]
    assert {row["status"] for row in conn.execute(
        "SELECT status FROM geo_candidates")} == {candidates.STATUS_SUGGESTED}
    assert [row["new_value"] for row in conn.execute(
        "SELECT new_value FROM audit_log WHERE action='geo-candidates-revoke-stale'")] == ["8"]


@pytest.mark.parametrize("source", ["manual", "inferred-track"])
def test_extract_keeps_gps_written_during_exif_read(config, conn, source, monkeypatch):
    conn.execute("INSERT INTO media_metadata (media_id, gps_latitude, updated_at) "
                 "VALUES (1, 5, 'then')")
    conn.commit()
    database = conn.execute("PRAGMA database_list").fetchone()["file"]
    path = Walker(config.archive.path).plain("1.jpg")

    class Pool:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, *args, **kwargs):
            writer = db.connect(database)
            try:
                writer.execute("INSERT INTO geo_points (media_id, analysis_run_id, latitude, "
                               "longitude, source, status, updated_at) "
                               "VALUES (1, 1, 55, 37, ?, 'confirmed', 'now')", (source,))
                writer.commit()
            finally:
                writer.close()
            return {paths.path_key(path): {"EXIF:GPSLatitude": 5, "EXIF:GPSLongitude": 2}}, []

    monkeypatch.setattr(runner, "ExifToolPool", Pool)
    result = runner.extract(config, conn)

    assert result.counters.manual_kept == 1
    assert result.counters.imported == 0
    assert tuple(conn.execute("SELECT source, latitude FROM geo_points").fetchone()) == (source, 55)


def test_deleted_candidate_is_hidden_and_never_accepted(conn):
    conn.execute("UPDATE media_files SET state='deleted' WHERE id=2")
    conn.commit()
    assert [row["media_id"] for row in candidates.frames_of(conn, "good")] == [3]
    assert candidates.confirm_group(conn, "good") == 1
    assert [row["media_id"] for row in conn.execute("SELECT media_id FROM geo_points")] == [3]
    with pytest.raises(ReviewError, match="нет кандидатов"):
        candidates.reject_group(conn, "good")
    conn.rollback()


def test_candidate_group_keeps_each_source_with_its_own_owner(conn):
    conn.executemany("INSERT INTO track_sources (id, code, kind, owner, imported_at) "
                     "VALUES (?, ?, 'gpx', ?, 'then')", [(1, "a", "Z"), (2, "b", "A")])
    conn.execute("UPDATE geo_candidates SET track_source_id=media_id-1 WHERE group_key='good'")
    group = next(row for row in candidates.groups(conn) if row["group_key"] == "good")
    assert group["sources"] == [("a", "Z"), ("b", "A")]


def test_manual_undo_restores_the_complete_point_and_refuses_a_newer_edit(conn):
    conn.execute("INSERT INTO geo_points (media_id, analysis_run_id, latitude, longitude, "
                 "altitude, source, status, legacy_signals, gps_datetime, updated_at) "
                 "VALUES (1, 1, 55, 37, 30, 'exif', 'confirmed', 'legacy', 'gps', 'then')")
    prior = tuple(conn.execute("SELECT * FROM geo_points").fetchone())
    first = candidates.place_media(conn, [1, 2], 10, 20, only_without_gps=False, detailed=True)
    assert (first["new"], first["replaced"], first["skipped"]) == (1, 1, 0)
    assert tuple(conn.execute("SELECT source, altitude, gps_datetime FROM geo_points "
                              "WHERE media_id=1").fetchone()) == ("manual", None, None)

    # У двух одинаковых точек разные прогоны, поэтому позднее решение сохраняется.
    second = candidates.place_media(conn, [1], 10, 20, only_without_gps=False, detailed=True)
    blocked = candidates.undo_placement(conn, first["id"])
    assert [frame["id"] for frame in blocked["conflicts"]] == [1]
    assert conn.execute("SELECT COUNT(*) FROM geo_points").fetchone()[0] == 2

    assert candidates.undo_placement(conn, second["id"])["undone_at"]
    assert candidates.undo_placement(conn, first["id"])["undone_at"]
    assert [tuple(row) for row in conn.execute("SELECT * FROM geo_points")] == [prior]
    assert candidates.undo_placement(conn, first["id"])["undone_at"]


def test_undo_refuses_a_batch_if_a_snapshot_was_removed(conn):
    batch = candidates.place_media(conn, [1, 2], 10, 20, detailed=True)
    conn.execute("DELETE FROM geo_place_undo WHERE media_id=1")
    assert candidates.undo_placement(conn, batch["id"])["missing"] == 1
    assert conn.execute("SELECT COUNT(*) FROM geo_points").fetchone()[0] == 2


def test_upgrade_marks_legacy_mixed_track_candidates_stale(tmp_path, monkeypatch):
    with closing(db.connect(tmp_path / "old.sqlite3")) as conn:
        with monkeypatch.context() as old:
            old.setattr(db, "MIGRATIONS", db.MIGRATIONS[:36])
            db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id,unc_path,created_at) VALUES (1,'test','then')")
        conn.execute("INSERT INTO analysis_runs (id,stage,app_version,started_at,status) "
                     "VALUES (1,'geo-candidates','0','then','completed')")
        conn.execute("INSERT INTO media_files (id,archive_root_id,rel_path,rel_path_key,"
                     "state,first_seen_at) VALUES (1,1,'test','test','indexed','then')")
        conn.executemany("INSERT INTO track_sources (id,code,kind,imported_at) "
                         "VALUES (?,?,'gpx','then')", [(1, "a"), (2, "b")])
        conn.executemany("INSERT INTO track_points (id,track_source_id,ts_utc,latitude,"
                         "longitude) VALUES (?,?,?,10,20)", [(1, 1, 0), (2, 2, 10)])
        conn.execute("INSERT INTO geo_candidates (media_id,analysis_run_id,latitude,longitude,"
                     "uncertainty_m,method,group_key,status,created_at,before_point_id,"
                     "after_point_id) VALUES (1,1,10,20,50,'interpolated','g','confirmed',"
                     "'then',1,2)")
        conn.commit()
        db.apply_migrations(conn)
        assert tuple(conn.execute("SELECT status,date_stale FROM geo_candidates").fetchone()) == (
            "confirmed", 1)


@pytest.mark.parametrize("change", ["date", "offset", "confirmed"])
def test_candidate_publication_rechecks_inputs_and_keeps_other_frames(config, conn,
                                                                   monkeypatch, change):
    group = offsets.group_key("2.jpg", "2020-01-01", None)
    day = "2020-01-01T00:00:00"
    conn.executemany(
        "INSERT INTO media_metadata (media_id, datetime_original, updated_at) "
        "VALUES (?, ?, 'then')", [(2, day), (3, day)])
    conn.execute("UPDATE geo_candidates SET group_key=? WHERE media_id IN (2,3)", (group,))
    conn.execute("INSERT INTO track_sources (id, code, kind, imported_at) "
                 "VALUES (1, 'device', 'gpx', 'then')")
    conn.execute("INSERT INTO track_points (track_source_id, ts_utc, latitude, longitude) "
                 "VALUES (1, ?, 10, 20)", (candidates.local_epoch(day),))
    conn.commit()
    database = conn.execute("PRAGMA database_list").fetchone()["file"]
    real_match = candidates.match_frame

    def competing_decision(*args, **kwargs):
        if kwargs["media_id"] == 2:
            writer = db.connect(database)
            try:
                if change == "date":
                    writer.execute("UPDATE media_metadata SET datetime_original='2020-01-02' "
                                   "WHERE media_id=2")
                    writer.execute("UPDATE geo_candidates SET date_stale=1 WHERE media_id=2")
                elif change == "offset":
                    offsets.save(writer, scope_type="media", scope_value="2",
                                 seconds=1, method=offsets.METHOD_MANUAL, run_id=None)
                else:
                    writer.execute("UPDATE geo_candidates SET status='confirmed' WHERE media_id=2")
                    writer.execute("INSERT INTO geo_points (media_id, analysis_run_id, latitude, "
                                   "longitude, source, status, updated_at) VALUES "
                                   "(2, 1, 55, 37, 'inferred-track', 'confirmed', 'now')")
                writer.commit()
            finally:
                writer.close()
        return real_match(*args, **kwargs)

    monkeypatch.setattr(candidates, "match_frame", competing_decision)
    result = trackruns.build_candidates(config, conn)

    records = {row["media_id"]: row for row in conn.execute("SELECT * FROM geo_candidates")}
    assert result.status == "partial"
    assert records[2]["latitude"] == 55
    assert records[2]["date_stale"] == (change != "confirmed")
    assert records[3]["latitude"] == 10
    assert records[3]["analysis_run_id"] == result.run_id
    assert not dependencies.recorded(conn).get("geo-candidates")
