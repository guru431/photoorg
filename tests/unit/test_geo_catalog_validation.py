"""Непригодный ввод сообщает о причине, не превращая её в пустую выдачу."""

from __future__ import annotations

import json
import sqlite3

import pytest

from photoorg import db
from photoorg.geo import candidates, gazetteer, reverse
from photoorg.review import ReviewError


@pytest.mark.parametrize("payload", [
    {}, {"files": []}, {"files": {}}, [],
    {"files": {name: {"size": "10", "sha256": "x" * 64} for name in reverse.REQUIRED_FILES}},
])
def test_a_malformed_manifest_has_its_own_diagnostic(tmp_path, payload):
    (tmp_path / reverse.MANIFEST_FILE).write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(reverse.GazetteerMissing, match="повреждён"):
        reverse.read_manifest(tmp_path)


def test_a_valid_manifest_still_checks_the_actual_files(tmp_path):
    for name in reverse.REQUIRED_FILES:
        (tmp_path / name).write_text("test", encoding="utf-8")
    manifest = reverse.build_manifest(tmp_path)
    (tmp_path / reverse.MANIFEST_FILE).write_text(json.dumps(manifest), encoding="utf-8")
    assert reverse.read_manifest(tmp_path) == manifest


@pytest.mark.parametrize("key, value", [("features", "много"), ("names", None)])
def test_index_status_reports_unusable_metadata_as_absent(tmp_path, key, value):
    conn = sqlite3.connect(gazetteer.index_path(tmp_path))
    try:
        conn.execute("CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO index_meta VALUES (?, ?)", (key, value))
        conn.commit()
    finally:
        conn.close()

    assert gazetteer.status(tmp_path) == {"exists": False}


def test_empty_event_replacement_does_not_claim_a_gps_filter(tmp_path):
    conn = db.connect(tmp_path / "catalog.sqlite3")
    try:
        db.apply_migrations(conn)
        with pytest.raises(ReviewError) as refusal:
            candidates.place_event(conn, "Пустая папка", 10.0, 20.0,
                                   only_without_gps=False)

        assert str(refusal.value) == "в папке нет проиндексированных файлов"
    finally:
        conn.close()
