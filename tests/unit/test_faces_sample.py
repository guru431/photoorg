"""Стратифицированная выборка кадров для пилотного прогона (этап 9).

Модели здесь не нужны: проверяется только отбор. Пилот, взявший первые N кадров
по порядку обхода, измерил бы один 2004 год и наврал бы про весь архив — потому
выборка обязана раскладываться по десятилетиям и повторяться при том же seed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import db
from photoorg.faces import selftest


@pytest.fixture
def archive(tmp_path: Path):
    conn = db.connect(tmp_path / "catalog.sqlite3")
    db.apply_migrations(conn)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO archive_roots (unc_path, host, read_only, created_at, "
                 "last_seen_at) VALUES ('\\\\\\\\host\\\\share', 'host', 1, '', '')")
    # Годы намеренно неравные: 2008-й больше остальных вместе взятых.
    years = [("2008", 40), ("2012", 8), ("2019", 6), ("2024", 4)]
    media_id = 0
    for year, count in years:
        for index in range(count):
            media_id += 1
            rel_path = f"{year}\\кадр-{index}.jpg"
            conn.execute(
                "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                "size, mtime_ns, state, first_seen_at, last_seen_at) "
                "VALUES (?, 1, ?, ?, 100, 0, 'indexed', '', '')",
                (media_id, rel_path, rel_path.lower()))
            conn.execute(
                "INSERT INTO media_metadata (media_id, datetime_original, updated_at) "
                "VALUES (?, ?, '')",
                (media_id, f"{year}-05-01T12:00:00"))
    conn.commit()
    yield conn
    conn.close()


def test_sample_spreads_over_decades(archive):
    """Перекос архива не должен становиться перекосом пилота."""
    chosen = selftest.sample(archive, frames=12, seed=1)

    assert len(chosen) == 12
    decades = {row["decade"] for row in chosen}
    assert decades == {"2000", "2010", "2020"}


def test_sample_repeats_with_the_same_seed(archive):
    """Пилот должен быть воспроизводим: иначе его замеры не с чем сравнивать."""
    first = [row["id"] for row in selftest.sample(archive, frames=10, seed=7)]
    second = [row["id"] for row in selftest.sample(archive, frames=10, seed=7)]
    other = [row["id"] for row in selftest.sample(archive, frames=10, seed=8)]

    assert first == second
    assert first != other


def test_sample_never_exceeds_the_archive(archive):
    assert len(selftest.sample(archive, frames=1000, seed=1)) == 58


def test_undated_frames_keep_one_bin_when_the_remainder_is_added(archive):
    """Добор остатка называет кадр без даты так же, как основной проход.

    Добор строил метку сам и давал кадру без года «???0» вместо «без даты»:
    одна группа отчёта «По десятилетиям» делилась на две (FINDINGS, 2026-09-26).
    Двадцать кадров без даты больше доли на десятилетие (78 // 4 = 19), поэтому
    лишний из них попадает именно в добор, при любом seed.
    """
    archive.execute("BEGIN IMMEDIATE")
    for index in range(20):
        rel_path = f"сканы\\скан-{index}.jpg"
        archive.execute(
            "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, "
            "size, mtime_ns, state, first_seen_at, last_seen_at) "
            "VALUES (1, ?, ?, 100, 0, 'indexed', '', '')",
            (rel_path, rel_path.lower()))
    archive.commit()

    chosen = selftest.sample(archive, frames=78, seed=1)

    assert len(chosen) == 78
    assert {row["decade"] for row in chosen} == {"2000", "2010", "2020", "без даты"}
    assert sum(row["decade"] == "без даты" for row in chosen) == 20
