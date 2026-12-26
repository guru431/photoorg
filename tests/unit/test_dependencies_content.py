"""Изменение значения старой строки не скрывается за прежними COUNT/MAX."""

from contextlib import closing

import pytest

from photoorg import db, dependencies
from photoorg.geo import offsets


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "catalog.sqlite3")
    db.apply_migrations(connection)
    connection.execute("INSERT INTO archive_roots (unc_path, created_at) "
                       "VALUES ('synthetic', 'then')")
    connection.execute(
        "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
        "state, first_seen_at, phash, phash_algo) "
        "VALUES (1, 1, 'a.jpg', 'a.jpg', 'indexed', 'then', '0000', 'same')")
    connection.execute("INSERT INTO media_metadata (media_id, datetime_original, "
                       "updated_at) VALUES (1, '2020-01-01T12:00:00', 'then')")
    connection.execute("INSERT INTO analysis_runs (id, stage, app_version, "
                       "started_at, status) VALUES (1, 'test', '0', 'then', 'completed')")
    connection.commit()
    yield connection
    connection.close()


def statuses(conn):
    return {item.node.key: item.status for item in dependencies.state(conn)}


def test_original_date_and_existing_phash_changes_invalidate_dependents(conn):
    for key in ("series", "duplicates", "geo-candidates"):
        dependencies.stamp(conn, key)
    conn.execute("UPDATE media_files SET phash='1111' WHERE id=1")
    state = statuses(conn)
    assert state["series"] == state["duplicates"] == "stale"
    assert state["geo-candidates"] == "fresh"

    dependencies.stamp(conn, "series")
    dependencies.stamp(conn, "duplicates")
    conn.execute("UPDATE media_metadata SET datetime_original='2020-01-02T12:00:00'")
    state = statuses(conn)
    assert all(state[key] == "stale" for key in ("series", "duplicates", "geo-candidates"))


def test_clock_offset_change_invalidates_candidates_but_identical_resave_does_not(conn):
    offsets.save(conn, scope_value="scope", seconds=3600, method=offsets.METHOD_MANUAL,
                 run_id=1)
    dependencies.stamp(conn, "geo-candidates")
    offsets.save(conn, scope_value="scope", seconds=3600, method=offsets.METHOD_MANUAL,
                 run_id=1)
    assert statuses(conn)["geo-candidates"] == "fresh"
    offsets.save(conn, scope_value="scope", seconds=7200, method=offsets.METHOD_MANUAL,
                 run_id=1)
    assert statuses(conn)["geo-candidates"] == "stale"


def test_preview_counts_a_cross_chunk_series_and_group_once(conn):
    for number in range(2, 402):
        conn.execute("INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                     "state, first_seen_at) VALUES (?, 1, ?, ?, 'indexed', 'then')",
                     (number, f"{number}.jpg", f"{number}.jpg"))
    conn.execute("INSERT INTO series (id, analysis_run_id, member_count, best_media_id, "
                 "best_source, created_at) VALUES (1, 1, 401, 1, 'manual', 'then')")
    conn.executemany("INSERT INTO series_members (series_id, media_id, rank) VALUES (1, ?, ?)",
                     [(number, number) for number in range(1, 402)])
    conn.execute("INSERT INTO duplicate_groups (id, analysis_run_id, kind, member_count, "
                 "created_at) VALUES (1, 1, 'near', 401, 'then')")
    conn.executemany("INSERT INTO duplicate_members (group_id, media_id) VALUES (1, ?)",
                     [(number,) for number in range(1, 402)])
    impacts = {item.node.key: item for item in dependencies.preview_dates(conn, list(range(1, 402)))}
    assert impacts["series"].affected == impacts["duplicates"].affected == 1
    assert impacts["series"].detail == "из них решений человека: 1"


def test_preview_counts_prototypes_tied_to_edited_frames(conn):
    from photoorg.faces import people  # noqa: PLC0415

    person = people.add_person(conn, "Синтетический человек")
    conn.execute("INSERT INTO face_detections (id, media_id, analysis_run_id, ordinal, "
                 "bbox_x, bbox_y, bbox_w, bbox_h, landmarks, det_score, quality_bin, created_at) "
                 "VALUES (1, 1, 1, 0, 0, 0, 0.1, 0.1, '[]', 0.9, 'high', 'then')")
    conn.execute("INSERT INTO person_prototypes (person_id, face_id, interval_start, "
                 "interval_end, origin, analysis_run_id, created_at) "
                 "VALUES (?, 1, 2020, 2021, 'manual', 1, 'then')", (person,))

    impact = {item.node.key: item for item in dependencies.preview_dates(conn, [1])}
    assert impact["prototypes"].affected == 1
    assert impact["prototypes"].detail == "решений человека среди них нет"


def test_cache_survives_new_connections_and_invalidates_on_an_old_row_edit(conn):
    first = dependencies.input_fingerprint(conn, "dates")
    database = conn.execute("PRAGMA database_list").fetchone()[2]
    with closing(db.connect(database, read_only=True)) as reader:
        statements = []
        reader.set_trace_callback(statements.append)
        assert dependencies.input_fingerprint(reader, "dates") == first
        assert dependencies.INPUT_QUERIES["dates"] not in statements
        conn.execute("UPDATE media_metadata SET datetime_original='2020-01-03T12:00:00'")
        conn.commit()
        statements.clear()
        assert dependencies.input_fingerprint(reader, "dates") != first
        assert dependencies.INPUT_QUERIES["dates"] in statements


def test_a_concurrent_change_during_hashing_is_not_cached_under_the_old_revision(conn):
    database = conn.execute("PRAGMA database_list").fetchone()[2]
    with closing(db.connect(database, read_only=True)) as reader:
        changed = False
        def update_when_reading(sql):
            nonlocal changed
            if sql == dependencies.INPUT_QUERIES["dates"] and not changed:
                changed = True
                conn.execute("UPDATE media_metadata SET datetime_original='2020-01-03T12:00:00'")
                conn.commit()
        reader.set_trace_callback(update_when_reading)
        first = dependencies.input_fingerprint(reader, "dates")
        statements = []
        reader.set_trace_callback(statements.append)
        assert dependencies.input_fingerprint(reader, "dates") == first
        assert dependencies.INPUT_QUERIES["dates"] in statements


def test_rolled_back_revision_cannot_cache_content_for_the_next_writer(conn):
    first = dependencies.input_fingerprint(conn, "dates")
    conn.execute("UPDATE media_metadata SET datetime_original='2020-01-03T12:00:00'")
    intermediate = dependencies.input_fingerprint(conn, "dates")
    assert intermediate != first
    conn.rollback()
    conn.execute("UPDATE media_metadata SET datetime_original='2020-01-04T12:00:00'")
    conn.commit()
    assert dependencies.input_fingerprint(conn, "dates") not in (first, intermediate)


def test_identical_reimport_has_a_new_revision_but_the_same_content_hash(conn):
    conn.execute("INSERT INTO track_sources (id, code, kind, imported_at) "
                 "VALUES (1, 'synthetic', 'gpx', 'then')")
    conn.execute("INSERT INTO track_points (track_source_id, ts_utc, latitude, longitude) "
                 "VALUES (1, 100, 55, 37)")
    conn.commit()
    first = dependencies.input_fingerprint(conn, "tracks")
    conn.execute("DELETE FROM track_points")
    conn.execute("INSERT INTO track_points (track_source_id, ts_utc, latitude, longitude) "
                 "VALUES (1, 100, 55, 37)")
    conn.execute("UPDATE track_sources SET imported_at='later'")
    conn.commit()
    assert dependencies.input_fingerprint(conn, "tracks") == first


def test_replaced_database_does_not_reuse_another_files_cache(tmp_path):
    # Две базы имеют одинаковые номера ревизий; после замены файла одного пути
    # этого недостаточно, чтобы считать содержимое тем же самым.
    active, replacement = tmp_path / "active.sqlite3", tmp_path / "new.sqlite3"
    for path, seconds in ((active, 3600), (replacement, 7200)):
        handle = db.connect(path)
        try:
            db.apply_migrations(handle)
            offsets.save(handle, scope_value="scope", seconds=seconds,
                         method=offsets.METHOD_MANUAL, run_id=None)
            handle.commit()
            digest = dependencies.input_fingerprint(handle, "geo-offsets")
            if path == active:
                first = digest
        finally:
            handle.close()
    replacement.replace(active)
    handle = db.connect(active)
    try:
        assert dependencies.input_fingerprint(handle, "geo-offsets") != first
    finally:
        handle.close()
