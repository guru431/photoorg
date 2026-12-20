"""Непрочитанная область обхода не служит доказательством исчезновения кадров."""

import pytest

from photoorg import db
from photoorg.scanner import runner, walk


def test_empty_walk_over_known_archive_is_incomplete(config, monkeypatch):
    conn = db.connect(":memory:")
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                     "VALUES (1, 'test', 'fixed')")
        conn.execute("INSERT INTO media_files (archive_root_id, rel_path, "
                     "rel_path_key, state, first_seen_at) "
                     "VALUES (1, 'a.jpg', 'a.jpg', 'indexed', 'fixed')")
        conn.commit()
        monkeypatch.setattr(runner.Walker, "__iter__", lambda self: iter(()))
        monkeypatch.setattr(runner, "archive_root_id", lambda *args: 1)
        for _ in range(3):
            result = runner.scan(config, conn)
            assert result.status == "incomplete"
            assert result.counters.errors == 1
            assert result.access_errors == []
        row = conn.execute("SELECT state, missing_streak FROM media_files").fetchone()
        assert tuple(row) == ("indexed", 0)
        assert {row[0] for row in conn.execute("SELECT status FROM scan_runs")} == {
            "incomplete"}
    finally:
        conn.close()


def test_resumed_scan_counts_absence_only_once(config, monkeypatch):
    conn = db.connect(":memory:")
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                     "VALUES (1, 'test', 'fixed')")
        conn.execute("INSERT INTO media_files (archive_root_id, rel_path, "
                     "rel_path_key, state, missing_streak, first_seen_at) "
                     "VALUES (1, 'gone.jpg', 'gone.jpg', 'missing', 1, 'fixed')")
        conn.commit()
        monkeypatch.setattr(runner, "archive_root_id", lambda *args: 1)
        monkeypatch.setattr(runner.Scanner, "_process", lambda *args: None)
        monkeypatch.setattr(runner.Walker, "__iter__", lambda self: iter([
            walk.Entry("present.jpg", walk.STATE_FILE),
        ]))
        # Снимок базы после _mark_missing и до записи статуса завершения:
        # при гибели процесса со статусом running возобновляется тот же прогон.
        run_id, _ = runner.open_run(conn, config, 1, "metadata-only", restart=False)
        conn.commit()
        assert runner.Scanner(config, conn)._mark_missing(
            1, run_id, runner.known_files(conn, 1), {"present.jpg"}, None)
        resumed = runner.scan(config, conn)
        assert resumed.run_id == run_id
        row = conn.execute("SELECT state, missing_streak FROM media_files").fetchone()
        assert tuple(row) == ("missing", 2)
        assert runner.scan(config, conn).run_id != resumed.run_id
        row = conn.execute("SELECT state, missing_streak FROM media_files").fetchone()
        assert tuple(row) == ("deleted", 3)
    finally:
        conn.close()


@pytest.mark.parametrize("unreadable", ["blocked", r"blocked\photo.jpg"])
def test_partial_walk_preserves_unreadable_files_and_deletes_real_missing(
        config, monkeypatch, unreadable):
    conn = db.connect(":memory:")
    db.apply_migrations(conn)
    conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                 "VALUES (1, 'test', 'fixed')")
    for number, path in enumerate((r"blocked\photo.jpg", r"readable\gone.jpg"), 1):
        conn.execute("INSERT INTO media_files (id, archive_root_id, rel_path, "
                     "rel_path_key, state, first_seen_at) "
                     "VALUES (?, 1, ?, ?, 'indexed', 'fixed')", (number, path, path))
    conn.commit()

    class PartialWalker(walk.Walker):
        def __iter__(self):
            self.stats.access_errors.append((unreadable, PermissionError("нет доступа")))
            yield walk.Entry(r"readable\exists.jpg", walk.STATE_FILE)

    monkeypatch.setattr(runner, "Walker", PartialWalker)
    monkeypatch.setattr(runner, "archive_root_id", lambda *args: 1)
    monkeypatch.setattr(runner.Scanner, "_process", lambda *args: None)
    try:
        for _ in range(3):
            result = runner.scan(config, conn)
            assert result.status == "incomplete"
        rows = {row["id"]: dict(row) for row in conn.execute(
            "SELECT id, state, missing_streak FROM media_files")}
        assert rows[1]["state"] == "indexed" and rows[1]["missing_streak"] == 0
        assert rows[2]["state"] == "deleted" and rows[2]["missing_streak"] == 3
    finally:
        conn.close()
