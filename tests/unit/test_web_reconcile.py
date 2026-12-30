from __future__ import annotations

import asyncio
import re
from contextlib import closing
from dataclasses import replace

import httpx
import pytest

from photoorg import db, reconcile, workspace
from photoorg.web.app import create_app
from photoorg.web.deps import Application, Archive
from photoorg.web.security import SESSION_COOKIE, Session


@pytest.mark.integration
def test_reconcile_reads_scratch_and_records_decision_in_main_only(config, tmp_path):
    scratch = replace(config, storage=replace(config.storage, database=tmp_path / "scratch.sqlite3"))
    for settings in (config, scratch):
        with closing(db.connect(settings.storage.database)) as conn:
            db.apply_migrations(conn)
            conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                         "VALUES (1, 'archive', 'fixed')")
            conn.execute(
                "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                "state, first_seen_at, content_hash, content_hash_algo) "
                "VALUES (1, 1, 'a.jpg', 'a.jpg', 'indexed', 'fixed', ?, 'sha256')",
                ("a" * 64 if settings is config else "b" * 64,))
            conn.execute("INSERT INTO media_metadata (media_id, datetime_original, updated_at) "
                         "VALUES (1, '2024-07-01T10:00:00', 'fixed')")
            if settings is scratch:
                conn.execute("INSERT INTO analysis_runs "
                             "(id, stage, app_version, started_at, status) "
                             "VALUES (1, 'thumbs', 'test', 'fixed', 'completed')")
                conn.execute("INSERT INTO media_derivatives "
                             "(media_id, analysis_run_id, pipeline_version, cache_key, "
                             "preview_state, updated_at) "
                             "VALUES (1, 1, 'test', 'thumb.jpg', 'done', 'fixed')")
            conn.commit()
    archives = {
        "main": Archive("main", "Main", config),
        "scratch": Archive("scratch", "Scratch", scratch, scratch=True),
    }
    space = workspace.Workspace(tmp_path, None, tmp_path / "people.sqlite3", (
        workspace.ArchiveEntry("main", "Main", None),
        workspace.ArchiveEntry("scratch", "Scratch", None, scratch=True),
    ))
    session = Session()
    app = create_app(Application(space, archives, session, 8765))
    async def review_scratch():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765",
                                     cookies={SESSION_COOKIE: session.issue()}) as client:
            route = "/a/main/reconcile"
            report = await client.get(route, params={"source": "scratch", "month": "2024-07"})
            assert report.status_code == 200 and "/a/scratch/media/1" in report.text
            assert 'src="/a/scratch/thumb/1"' in report.text
            signature = re.search(r'name="signature" value="([a-f0-9]+)"', report.text).group(1)
            result = await client.post(
                route, data={"csrf": session.csrf, "source": "scratch", "month": "2024-07",
                             "verdict": "needs-import", "signature": signature},
                follow_redirects=False, headers={"Origin": "http://127.0.0.1:8765"})
            assert result.status_code == 303

    try:
        asyncio.run(review_scratch())
    finally:
        session.close()
    with closing(db.connect(config.storage.database, read_only=True)) as conn:
        row = reconcile.sessions(conn)[0]
        assert row["verdict"] == "needs-import" and row["new_count"] == 1
        assert conn.execute("SELECT COUNT(*) FROM media_files").fetchone()[0] == 1
    with closing(db.connect(scratch.storage.database, read_only=True)) as conn:
        assert not reconcile.sessions(conn)
