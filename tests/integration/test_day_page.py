"""Страница дня называет усечение числом.

`media_of_day` отдаёт не больше 500 кадров, а заголовок страницы печатал число
плиток: хвост дня сверх предела пропадал без следа (FINDINGS, 2026-10-25).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import db
from photoorg.config import load, writable_dirs

from ..conftest import Client, serve

NOW = "2026-10-25T00:00:00+00:00"
DAY = "2019-06-15"


@pytest.fixture
def config(tmp_path: Path, archive_dir: Path, make_config):
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root)
    value = load(root / "config.toml", project_root=root)
    for path in writable_dirs(value):
        path.mkdir(parents=True, exist_ok=True)
    return value


def fill(config, count: int) -> None:
    conn = db.connect(config.storage.database)
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, read_only, created_at) "
                     "VALUES (1, '\\\\host\\share', 1, ?)", (NOW,))
        for index in range(count):
            rel_path = f"2019\\день\\{index:04d}.jpg"
            media_id = conn.execute(
                "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, "
                "size, state, format, first_seen_at) "
                "VALUES (1, ?, ?, 1000, 'indexed', 'jpeg', ?)",
                (rel_path, rel_path.lower(), NOW)).lastrowid
            conn.execute(
                "INSERT INTO media_metadata (media_id, datetime_original, updated_at) "
                "VALUES (?, ?, ?)",
                (media_id, f"{DAY}T{index // 3600 % 24:02d}:{index // 60 % 60:02d}:"
                           f"{index % 60:02d}", NOW))
        conn.commit()
    finally:
        conn.close()


def page_of(config) -> str:
    running = serve(config)
    try:
        client = Client(next(running))
        client.login()
        status, _, payload = client.get(f"/day/{DAY}")
    finally:
        running.close()
    assert status == 200
    return payload.decode("utf-8")


def test_truncated_day_names_the_full_count(config):
    fill(config, 501)
    text = page_of(config)
    assert f"{DAY} — 501 снимков" in text
    assert "Показаны первые 500 из 501" in text


def test_complete_day_has_no_truncation_note(config):
    fill(config, 3)
    text = page_of(config)
    assert f"{DAY} — 3 снимков" in text
    assert "Показаны первые" not in text
