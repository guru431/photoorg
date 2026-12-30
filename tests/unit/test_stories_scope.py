r"""Область истории «папка события» ищется тем же ключом, что и коррекция дат.

Своя нормализация знала только хвостовой `\`: «2020/Поездка», набранное на
debian, или ведущий разделитель давали другой ключ и пустую подборку (ревью
2026-10-03).
"""

from __future__ import annotations

import sqlite3

import pytest

from photoorg import db, review, stories


def test_story_time_gap_crosses_a_leap_day():
    before = stories._seconds("2024-02-28T12:00:00")
    after = stories._seconds("2024-03-01T12:00:00")
    assert after - before == 2 * 24 * 60 * 60
    assert stories._seconds("2023-02-29T12:00:00") is None


def test_missing_hash_is_neutral_and_flat_frame_has_no_novelty():
    frames = [
        stories.Frame(1, "sharp.jpg", None, None, 2.0, "0000000000000000", None, 1),
        stories.Frame(2, "good.jpg", None, None, 1.9, "00000000000000ff", None, 1),
        stories.Frame(3, "flat.jpg", None, None, -5.0, None, None, 1, flat=True),
        stories.Frame(4, "unmeasured.jpg", None, None, None, None, None, 1),
    ]
    assert [row.media_id for row in stories.compose(frames[:3], limit=2)] == [1, 2]
    assert "новая сцена" not in stories.compose(frames[3:], limit=1)[0].reason


def test_story_people_names_are_resolved_at_read_time_and_removed_by_cascade(tmp_path):
    conn = db.connect(tmp_path / "catalog.sqlite3")
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                     "VALUES (1, 'archive', 'fixed')")
        conn.execute("INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                     "state, first_seen_at) VALUES (1, 1, 'a', 'a', 'indexed', 'fixed')")
        conn.execute("INSERT INTO people (id, name, alias, created_at, updated_at) "
                     "VALUES (1, 'Имя; Фамилия', 'alias', 'fixed', 'fixed')")
        story = stories.Story(stories.SCOPE_DAY, "2024-01-01", "День", 1, [
            stories.Pick(1, "первое появление; новая сцена", first_people=(1,))])

        manifest_id = stories.save(conn, story)
        assert conn.execute("SELECT reason FROM story_items").fetchone()[0] == story.picks[0].reason
        assert "Имя; Фамилия" in stories.items(conn, manifest_id)[0]["reason"]

        conn.execute("DELETE FROM people WHERE id=1")
        assert stories.items(conn, manifest_id)[0]["reason"] == story.picks[0].reason
        assert conn.execute("SELECT COUNT(*) FROM story_item_people").fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.parametrize("spelling", [
    "2020\\Поездка", "2020/Поездка", "\\2020\\Поездка\\", "/2020/ПОЕЗДКА/",
])
def test_every_spelling_of_the_folder_gives_one_key(spelling):
    key = review.folder_key("2020\\Поездка")
    assert stories._scope_params(stories.SCOPE_EVENT, spelling) == [len(key), key]


@pytest.mark.parametrize("empty", ["\\", "/", "\\\\"])
def test_an_empty_folder_is_refused_not_widened_to_the_archive(empty):
    with pytest.raises(review.ReviewError, match="не указана"):
        stories._scope_params(stories.SCOPE_EVENT, empty)


def test_a_place_named_instead_of_numbered_is_refused_not_crashed():
    """Поле области в форме одно на папку, день и место — туда пишут и название.

    `int()` отвечал `ValueError`, который не `ReviewError`: обработчик формы
    его не ловил, и человек получал 500 (FINDINGS, 2026-10-10).
    """
    assert stories._scope_params(stories.SCOPE_PLACE, "12") == [12]
    with pytest.raises(review.ReviewError, match="номером"):
        stories._scope_params(stories.SCOPE_PLACE, "Дача")


def test_one_place_has_one_manifest_however_its_number_is_written(tmp_path):
    """«12», «012» и « 12 » — одно место и потому одна подборка.

    Кадры области искались по числу, а манифест — по строке как введена:
    пересборка «012» не находила подборку «12», заводила вторую и теряла ручные
    замены первой.
    """
    from photoorg import db  # noqa: PLC0415

    now = "2026-10-10T00:00:00+00:00"
    conn = db.connect(tmp_path / "catalog.sqlite3")
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (unc_path, read_only, created_at) "
                     "VALUES ('\\\\host\\share', 1, ?)", (now,))
        conn.execute(
            "INSERT INTO places (id, name, name_source, kind, center_lat, "
            "center_lon, radius_m, member_count, created_at, updated_at) "
            "VALUES (12, 'Дача', 'manual', 'manual', 0, 0, 100, 2, ?, ?)", (now, now))
        for name in ("a.jpg", "b.jpg"):
            media_id = conn.execute(
                "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, "
                "size, state, format, first_seen_at) "
                "VALUES (1, ?, ?, 1000, 'indexed', 'jpeg', ?)",
                (name, name, now)).lastrowid
            conn.execute(
                "INSERT INTO place_memberships (media_id, place_id, source, "
                "status, updated_at) VALUES (?, 12, 'manual-place', 'confirmed', ?)",
                (media_id, now))

        first = stories.build(conn, stories.SCOPE_PLACE, "12")
        for spelling in ("012", " 12 "):
            again = stories.build(conn, stories.SCOPE_PLACE, spelling)
            assert again.manifest_id == first.manifest_id, spelling
        assert [row["scope_value"] for row in stories.manifests(conn)] == ["12"]
    finally:
        conn.close()


def test_rebuild_with_a_limit_below_manual_count_preserves_the_story(tmp_path):
    from photoorg import db  # noqa: PLC0415

    conn = db.connect(tmp_path / "catalog.sqlite3")
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                     "VALUES (1, 'archive', 'fixed')")
        for number in range(1, 5):
            name = f"folder\\{number}.jpg"
            conn.execute(
                "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                "size, state, format, first_seen_at) "
                "VALUES (?, 1, ?, ?, 1000, 'indexed', 'jpeg', 'fixed')",
                (number, name, name))
        first = stories.build(conn, stories.SCOPE_EVENT, "folder", limit=2)
        stories.replace(conn, first.manifest_id, 1, 3)
        stories.replace(conn, first.manifest_id, 2, 4)
        before = stories.items(conn, first.manifest_id)

        with pytest.raises(review.ReviewError, match="минимальный размер.*2"):
            stories.build(conn, stories.SCOPE_EVENT, "folder", limit=1)

        assert stories.manifest(conn, first.manifest_id)["limit_frames"] == 2
        assert stories.items(conn, first.manifest_id) == before
        with pytest.raises(review.ReviewError, match="уже нет"):
            stories.unpin(conn, first.manifest_id, 2, 3)
        stories.unpin(conn, first.manifest_id, 2, 4)
        assert [row["media_id"] for row in stories.items(conn, first.manifest_id)] == [3, 4]
        rebuilt = stories.build(conn, stories.SCOPE_EVENT, "folder", limit=1)
        assert [pick.media_id for pick in rebuilt.picks] == [3]
    finally:
        conn.close()


def test_one_folder_has_one_manifest_however_its_path_is_written(tmp_path):
    """Три написания одной папки — одна подборка, и хранится первое написание.

    Кадры искались по ключу папки, а манифест — по строке как введена:
    «2020/Поездка», набранное после «2020\\Поездка», заводило вторую подборку
    той же папки без ручных замен первой. Показываемое человеку не меняется:
    в манифесте остаётся то, что введено при создании.
    """
    from photoorg import db  # noqa: PLC0415

    now = "2026-10-10T00:00:00+00:00"
    conn = db.connect(tmp_path / "catalog.sqlite3")
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (unc_path, read_only, created_at) "
                     "VALUES ('\\\\host\\share', 1, ?)", (now,))
        for name in ("2020\\Поездка\\a.jpg", "2020\\Поездка\\b.jpg",
                     "2020\\Поездка в горы\\c.jpg"):
            conn.execute(
                "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, "
                "size, state, format, first_seen_at) "
                "VALUES (1, ?, ?, 1000, 'indexed', 'jpeg', ?)",
                (name, name.lower(), now))

        first = stories.build(conn, stories.SCOPE_EVENT, "2020/Поездка")
        for spelling in ("2020\\Поездка", "\\2020\\ПОЕЗДКА\\"):
            again = stories.build(conn, stories.SCOPE_EVENT, spelling)
            assert again.manifest_id == first.manifest_id, spelling
        # Соседняя папка с тем же началом имени — другая область.
        other = stories.build(conn, stories.SCOPE_EVENT, "2020/Поездка в горы")
        assert other.manifest_id != first.manifest_id

        rows = {row["id"]: row for row in stories.manifests(conn)}
        assert len(rows) == 2
        assert rows[first.manifest_id]["scope_value"] == "2020/Поездка"
        assert rows[first.manifest_id]["title"] == "2020/Поездка"
    finally:
        conn.close()


def test_candidates_keep_confirmed_people_over_the_sqlite_parameter_limit(tmp_path):
    from photoorg import db  # noqa: PLC0415

    conn = db.connect(tmp_path / "catalog.sqlite3")
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                     "VALUES (1, 'archive', 'fixed')")
        conn.execute("INSERT INTO people (id, name, alias, inner_circle, created_at, updated_at) "
                     "VALUES (1, 'Тест', 'test', 1, 'fixed', 'fixed')")
        for number in range(1, 7):
            path = f"folder\\{number}.jpg"
            conn.execute(
                "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                "size, state, format, first_seen_at) "
                "VALUES (?, 1, ?, ?, 1000, 'indexed', 'jpeg', 'fixed')",
                (number, path, path))
        conn.executemany("INSERT INTO face_assignments (media_id, geom_key, person_id, "
                         "person_key, status, source, author, created_at, updated_at) "
                         "VALUES (?, '1', 1, 1, 'confirmed', 'manual', 'test', 'fixed', 'fixed')",
                         [(1,), (6,)])

        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 3)
        frames = stories.candidates(conn, stories.SCOPE_EVENT, "folder")

        assert [frame.media_id for frame in frames] == list(range(1, 7))
        assert {frame.media_id: frame.circle for frame in frames if frame.people} == {
            1: (1,), 6: (1,)}
    finally:
        conn.close()
