"""SQL-выборка коррекций сохраняет буквальное сравнение папочных префиксов."""

import sqlite3

from photoorg.provenance import _corrections
from photoorg.web.queries import overrides_of


def test_only_active_matching_overrides_are_returned_in_id_order():
    conn = sqlite3.connect(":memory:")
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE date_overrides (id INTEGER, scope_type TEXT, "
                     "scope_value TEXT, kind TEXT, seconds INTEGER, value TEXT, "
                     "created_at TEXT, revoked_at TEXT, reason TEXT, author TEXT)")
        rows = [
            (1, "media", "7", None), (2, "media", "70", None),
            (3, "folder", "year\\100%_\\", None),
            (4, "folder", "year\\100XX\\", None),
            (5, "folder", "year\\", "revoked"),
            (6, "folder", "", None), (7, "camera", "", None),
        ]
        conn.executemany("INSERT INTO date_overrides "
                         "(id, scope_type, scope_value, revoked_at) VALUES (?,?,?,?)", rows)
        found = overrides_of(conn, 7, "year\\100%_\\photo.jpg")
        assert [item["id"] for item in found] == [1, 3, 6]
        links = _corrections(conn, 7, "year\\100%_\\photo.jpg")
        assert [link.key for link in links] == ["override-1", "override-3", "override-6"]
    finally:
        conn.close()
