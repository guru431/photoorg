"""Ручные решения и неизвестные классы не должны исчезать при выгрузке."""

from __future__ import annotations

import csv
import json
from types import SimpleNamespace

import pytest

from photoorg import db, exports, review
from photoorg.dedup import runner
from photoorg.web import queries


@pytest.fixture
def conn(tmp_path):
    handle = db.connect(tmp_path / "catalog.sqlite3")
    db.apply_migrations(handle)
    handle.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                   "VALUES (1, 'synthetic', 'then')")
    handle.execute("INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                   "state, first_seen_at) VALUES (1, 1, 'test.jpg', 'test.jpg', 'indexed', 'then')")
    handle.commit()
    try:
        yield handle
    finally:
        handle.close()


def test_labels_keep_both_kinds_of_rejection(config, conn):
    conn.execute("INSERT INTO people (id, name, alias, created_at, updated_at) "
                 "VALUES (1, 'Test', 'test', 'then', 'then')")
    for key, status, person in [("a", "confirmed", 1), ("b", "rejected", 1),
                                 ("c", "not-in-directory", None)]:
        conn.execute("INSERT INTO face_assignments (media_id, geom_key, person_id, "
                     "person_key, status, source, author, created_at, updated_at) "
                     "VALUES (1, ?, ?, ?, ?, 'manual', 'test', 'then', 'then')",
                     (key, person, person or 0, status))
    conn.commit()
    result = json.loads(exports.labels(config, conn).read_text(encoding="utf-8"))
    assert [row["status"] for row in result["face_decisions"]] == [
        "confirmed", "rejected", "not-in-directory"]
    assert result["face_decisions"][-1]["person_id"] is None
    assert result["face_decisions"][-1]["alias"] is None


def test_labels_preserve_both_the_event_path_and_its_lookup_key(config, conn):
    review.set_event_name(conn, "2020/ПОЕЗДКА", "В гостях")
    result = json.loads(exports.labels(config, conn).read_text(encoding="utf-8"))

    event, = result["events"]
    assert event["rel_dir"] == "2020/ПОЕЗДКА"
    assert event["rel_dir_key"] == review.folder_key("2020\\Поездка")


def test_csv_preserves_unknown_duplicate_classes(tmp_path, monkeypatch):
    member = {"media_id": 1, "distance": 0, "rel_path": "test.jpg", "size": 1,
              "width": 1, "height": 1, "datetime_original": None, "content_hash": "test"}
    group = {"id": 1, "kind": "exact", "group_class": "future-class", "members": [member],
             "preferred_media_id": 1, "preferred_reason": "test"}
    monkeypatch.setattr(runner, "list_groups", lambda conn: [group])
    config = SimpleNamespace(storage=SimpleNamespace(exports=tmp_path))
    target = runner.export_csv(config, None)
    with target.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle, delimiter=";"))
    assert len(rows) == 1
    assert rows[0]["class"] == "future-class"


def test_map_without_coordinates_does_not_show_geotagged_frames(conn):
    conn.execute("INSERT INTO analysis_runs (id, stage, app_version, started_at, status) "
                 "VALUES (1, 'geo', 'test', 'then', 'completed')")
    conn.execute("INSERT INTO geo_points (media_id, latitude, longitude, source, "
                 "analysis_run_id, status, updated_at) "
                 "VALUES (1, 55, 37, 'manual', 1, 'confirmed', 'then')")
    assert queries.map_points(conn, west=-180, east=180, south=-90, north=90,
                              zoom=2)["photos"] == 1
    result = queries.map_points(conn, west=-180, east=180, south=-90, north=90,
                                zoom=2, gps="without")
    assert result["photos"] == 0
    assert result["cells"] == []
