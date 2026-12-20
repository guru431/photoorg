r"""Переносимый пакет ручных решений: связь по содержимому, импорт без записи.

Проверяется то, ради чего пакет и отличается от полной копии базы:

* решение связано с кадром по SHA-256, а не по `media_id`: пересоздание базы
  меняет идентификаторы, содержимое — нет;
* кадр без полной суммы в пакет не идёт и считается отдельно;
* манифест связан с телом: изменённый пакет доказательством не является;
* `plan` ничего не пишет и честно делит записи на найденное, спорное и
  потерявшее исходный кадр;
* биометрия попадает в пакет только явным флагом и помечается.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from photoorg import db, recovery
from photoorg.config import load, writable_dirs

from ..conftest import Client, serve, write_config

NOW = "2026-08-09T00:00:00+00:00"


def digest_of(number: int) -> str:
    return hashlib.sha256(f"кадр {number}".encode()).hexdigest()


@pytest.fixture
def marked(tmp_path: Path):
    """Два человека, три кадра (у одного нет суммы), решения и место."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n",
                                         encoding="utf-8")
    archive = tmp_path / "archive"
    archive.mkdir()
    write_config(root / "config.toml", archive, root)
    config = load(root / "config.toml", project_root=root)
    for path in writable_dirs(config):
        path.mkdir(parents=True, exist_ok=True)

    conn = db.connect(config.storage.database)
    db.apply_migrations(conn)
    conn.execute("INSERT INTO archive_roots (unc_path, read_only, created_at) "
                 "VALUES (?, 1, ?)", (str(archive), NOW))
    for number, name in ((1, "Аня"), (2, "Борис")):
        conn.execute(
            "INSERT INTO people (id, name, alias, created_at, updated_at) "
            "VALUES (?,?,?,?,?)", (number, name, f"P{number}", NOW, NOW))
    conn.execute(
        "INSERT INTO places (id, name, name_source, kind, center_lat, "
        "center_lon, radius_m, member_count, created_at, updated_at) "
        "VALUES (1,'Дача','manual','manual',55.0,37.0,100,1,?,?)", (NOW, NOW))

    for media_id in (1, 2, 3):
        rel = f"2020\\IMG_{media_id}.jpg"
        digest = digest_of(media_id) if media_id != 3 else None
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, "
            "rel_path_key, size, content_hash, content_hash_algo, state, "
            "format, first_seen_at) VALUES (?,1,?,?,100,?,?,'indexed','jpeg',?)",
            (media_id, rel, rel.lower(), digest,
             "sha256" if digest else None, NOW))
        conn.execute(
            "INSERT INTO face_assignments (media_id, geom_key, person_id, "
            "person_key, status, source, author, created_at, updated_at) "
            "VALUES (?,'a',1,1,'confirmed','manual','test',?,?)",
            (media_id, NOW, NOW))
    conn.execute(
        "INSERT INTO place_memberships (media_id, place_id, source, status, "
        "updated_at) VALUES (1,1,'manual-place','confirmed',?)", (NOW,))
    conn.execute(
        "INSERT INTO calendar_notes (start_month, end_month, note, author, "
        "created_at) VALUES ('2011-06','2011-06','не снимали','test',?)", (NOW,))
    conn.commit()
    yield {"config": config, "conn": conn, "root": root}
    conn.close()


def records_of(path: Path) -> list[dict]:
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_decisions_are_bound_to_content_not_to_row_ids(marked, tmp_path):
    target = tmp_path / "bundle.jsonl"
    recovery.export(marked["conn"], target)
    rows = [row for row in records_of(target)
            if row["kind"] == recovery.KIND_ASSIGNMENT]
    assert {row["sha256"] for row in rows} == {digest_of(1), digest_of(2)}
    assert all("media_id" not in row for row in rows)


def test_a_frame_without_a_digest_is_counted_not_guessed(marked, tmp_path):
    counters = recovery.export(marked["conn"], tmp_path / "bundle.jsonl")
    assert counters.unlinkable == 1
    assert counters.written[recovery.KIND_ASSIGNMENT] == 2


def test_every_class_of_human_work_reaches_the_bundle(marked, tmp_path):
    target = tmp_path / "bundle.jsonl"
    recovery.export(marked["conn"], target)
    kinds = {row["kind"] for row in records_of(target)}
    for expected in (recovery.KIND_PERSON, recovery.KIND_PLACE,
                     recovery.KIND_ASSIGNMENT, recovery.KIND_MEMBERSHIP,
                     recovery.KIND_NOTE):
        assert expected in kinds, expected


def test_biometry_needs_an_explicit_flag(marked, tmp_path):
    plain = tmp_path / "plain.jsonl"
    recovery.export(marked["conn"], plain)
    assert not any(row["kind"] == recovery.KIND_PROTOTYPE
                   for row in records_of(plain))
    header = records_of(plain)[0]
    assert header["prototypes"] is False


def test_the_manifest_is_bound_to_the_body(marked, tmp_path):
    target = tmp_path / "bundle.jsonl"
    recovery.export(marked["conn"], target)
    header, records = recovery.read(target)
    assert header["version"] == recovery.VERSION and records

    lines = target.read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace("Аня", "Не Аня")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(recovery.BundleError, match="отпечаток"):
        recovery.read(target)


def test_a_bundle_without_a_manifest_is_refused(marked, tmp_path):
    target = tmp_path / "bundle.jsonl"
    recovery.export(marked["conn"], target)
    lines = target.read_text(encoding="utf-8").splitlines()[:-1]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(recovery.BundleError, match="манифест"):
        recovery.read(target)


def test_the_plan_writes_nothing_and_splits_the_records(marked, tmp_path):
    conn = marked["conn"]
    target = tmp_path / "bundle.jsonl"
    recovery.export(conn, target)

    # Кадр 2 больше не тот: содержимое сменилось, решение потеряло опору.
    conn.execute("UPDATE media_files SET content_hash = ? WHERE id = 2",
                 ("f" * 64,))
    # А на кадре 1 здесь уже принято другое решение — это конфликт.
    conn.execute("UPDATE face_assignments SET person_id = 2 WHERE media_id = 1")
    conn.commit()
    before = conn.execute(
        "SELECT COUNT(*) AS n FROM face_assignments").fetchone()["n"]

    found = recovery.plan(conn, target)
    assert any(row["kind"] == recovery.KIND_ASSIGNMENT for row in found.lost)
    assert [row["existing"]["person"] for row in found.conflict] == ["Борис"]
    assert found.matched[recovery.KIND_PERSON] == 2
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM face_assignments").fetchone()["n"] == before


def test_a_person_already_present_is_a_match_not_a_conflict(marked, tmp_path):
    target = tmp_path / "bundle.jsonl"
    recovery.export(marked["conn"], target)
    found = recovery.plan(marked["conn"], target)
    assert found.matched[recovery.KIND_PERSON] == 2
    assert not [row for row in found.conflict
                if row["kind"] == recovery.KIND_PERSON]


def test_a_changed_person_is_a_conflict_not_a_match(marked, tmp_path):
    """Воспроизведение находки: сменили год рождения — план сказал `matched`.

    Совпадением считалось существование человека с тем же именем, а не его
    описание, поэтому отчёт обещал перенос, которого не будет.
    """
    conn = marked["conn"]
    target = tmp_path / "bundle.jsonl"
    recovery.export(conn, target)
    conn.execute("UPDATE people SET birth_year = 2000 WHERE name = 'Аня'")
    conn.commit()

    found = recovery.plan(conn, target)
    assert found.matched.get(recovery.KIND_PERSON, 0) == 1     # только Борис
    assert [row["name"] for row in found.conflict
            if row["kind"] == recovery.KIND_PERSON] == ["Аня"]


CHANGES = [
    (recovery.KIND_PERSON, "UPDATE people SET alias = 'иначе' WHERE name = 'Аня'"),
    (recovery.KIND_PLACE, "UPDATE places SET radius_m = 999 WHERE name = 'Дача'"),
    (recovery.KIND_ASSIGNMENT,
     "UPDATE face_assignments SET status = 'rejected' WHERE media_id = 1"),
    (recovery.KIND_MEMBERSHIP,
     "UPDATE place_memberships SET status = 'suggested' WHERE media_id = 1"),
    (recovery.KIND_NOTE,
     "UPDATE calendar_notes SET note = 'другое' WHERE start_month = '2011-06'"),
]


@pytest.mark.parametrize("kind,change", CHANGES, ids=[item[0] for item in CHANGES])
def test_every_class_notices_a_changed_decision(marked, tmp_path, kind, change):
    """Изменение любого переносимого класса обязано стать конфликтом."""
    conn = marked["conn"]
    target = tmp_path / f"bundle-{kind}.jsonl"
    recovery.export(conn, target)
    conn.execute(change)
    conn.commit()

    found = recovery.plan(conn, target)
    assert any(row["kind"] == kind for row in found.conflict), found.conflict


def test_a_removed_decision_is_new_not_matched(marked, tmp_path):
    """Ровно то, что импорт добавил бы: здесь такого решения нет."""
    conn = marked["conn"]
    target = tmp_path / "bundle.jsonl"
    recovery.export(conn, target)
    conn.execute("DELETE FROM calendar_notes")
    conn.commit()

    found = recovery.plan(conn, target)
    assert found.new.get(recovery.KIND_NOTE) == 1
    assert found.applicable >= 1


def test_prototypes_are_declared_and_not_promised(marked, tmp_path):
    """Биометрия объявлена классом, но переносить её план не берётся."""
    conn = marked["conn"]
    target = tmp_path / "bundle.jsonl"
    recovery.export(conn, target, prototypes=True)
    header, _ = recovery.read(target)
    assert recovery.KIND_PROTOTYPE in header["classes"]


def test_a_forged_record_count_is_refused(marked, tmp_path):
    """`record_count = 999999` принимался без возражений."""
    target = tmp_path / "bundle.jsonl"
    recovery.export(marked["conn"], target)
    lines = target.read_text(encoding="utf-8").splitlines()
    manifest = json.loads(lines[-1])
    manifest["records"] = 999999
    lines[-1] = json.dumps(manifest, ensure_ascii=False)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(recovery.BundleError, match="записей"):
        recovery.read(target)


def test_a_broken_line_is_a_message_not_a_traceback(marked, tmp_path):
    target = tmp_path / "bundle.jsonl"
    recovery.export(marked["conn"], target)
    lines = target.read_text(encoding="utf-8").splitlines()
    lines.insert(2, "{это не json")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(recovery.BundleError, match="строка 3"):
        recovery.read(target)


def test_a_bundle_of_another_version_is_refused(marked, tmp_path):
    target = tmp_path / "bundle.jsonl"
    recovery.export(marked["conn"], target)
    lines = target.read_text(encoding="utf-8").splitlines()
    header = json.loads(lines[0])
    header["version"] = recovery.VERSION + 1
    lines[0] = json.dumps(header, ensure_ascii=False, sort_keys=True)
    body = hashlib.sha256()
    for line in lines[:-1]:
        body.update(line.encode("utf-8"))
    manifest = json.loads(lines[-1])
    manifest["sha256"] = body.hexdigest()
    lines[-1] = json.dumps(manifest, ensure_ascii=False)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(recovery.BundleError, match="версия формата"):
        recovery.read(target)


def test_series_best_carries_the_composition_of_the_series(marked, tmp_path):
    """Одна сумма лучшего кадра не говорит, к какой серии он относится."""
    conn = marked["conn"]
    conn.execute("INSERT INTO analysis_runs (stage, status, started_at, "
                 "app_version) VALUES ('quality', 'completed', ?, 'test')", (NOW,))
    run_id = conn.execute("SELECT MAX(id) AS id FROM analysis_runs").fetchone()["id"]
    conn.execute("INSERT INTO series (id, analysis_run_id, best_media_id, "
                 "best_source, member_count, created_at) "
                 "VALUES (1, ?, 1, 'manual', 2, ?)", (run_id, NOW))
    for rank, media_id in enumerate((1, 2), start=1):
        conn.execute("INSERT INTO series_members (series_id, media_id, rank) "
                     "VALUES (1, ?, ?)", (media_id, rank))
    conn.commit()

    target = tmp_path / "bundle.jsonl"
    recovery.export(conn, target)
    record = [row for row in records_of(target)
              if row["kind"] == recovery.KIND_SERIES_BEST][0]
    assert record["members"] == sorted([digest_of(1), digest_of(2)])

    found = recovery.plan(conn, target)
    assert found.matched.get(recovery.KIND_SERIES_BEST) == 1


def test_bundle_starts_with_marker(marked, tmp_path):
    """По этой строке `--file` узнаёт свой прежний пакет — она не должна уехать."""
    target = tmp_path / "bundle.jsonl"
    recovery.export(marked["conn"], target)
    assert target.read_text(encoding="utf-8").startswith(recovery.BUNDLE_MARKER)


def test_the_export_refuses_to_overwrite_a_photo(marked, tmp_path, capsys):
    """Воспроизведение находки: путь кадра в `--file` возвращал 0 и стирал кадр."""
    from photoorg import cli                                     # noqa: PLC0415

    photo = Path(marked["config"].archive.path) / "family-photo.jpg"
    photo.write_bytes(b"\xff\xd8\xff\xe0 JPEG")
    args = ["--config", str(marked["root"] / "config.toml"), "--quiet"]
    assert cli.main([*args, "recovery", "export", "--file", str(photo)]) \
        == cli.EXIT_CONFIG
    assert photo.read_bytes().startswith(b"\xff\xd8")
    assert "внутри архивного корня" in capsys.readouterr().err


def test_the_export_refuses_a_foreign_file_outside_the_archive(marked, tmp_path,
                                                               capsys):
    """Вне архива и вне облака — тот же отказ: опечатка стирает так же насмерть."""
    from photoorg import cli                                     # noqa: PLC0415

    letter = tmp_path / "письмо.txt"
    letter.write_text("важный текст", encoding="utf-8")
    args = ["--config", str(marked["root"] / "config.toml"), "--quiet"]
    assert cli.main([*args, "recovery", "export", "--file", str(letter)]) \
        == cli.EXIT_CONFIG
    assert letter.read_text(encoding="utf-8") == "важный текст"
    assert "не является прежним выпуском" in capsys.readouterr().err


def test_the_export_replaces_its_own_previous_bundle(marked, tmp_path):
    from photoorg import cli                                     # noqa: PLC0415

    target = tmp_path / "bundle.jsonl"
    recovery.export(marked["conn"], target)
    args = ["--config", str(marked["root"] / "config.toml"), "--quiet"]
    assert cli.main([*args, "recovery", "export", "--file", str(target)]) \
        == cli.EXIT_OK


# --- применение ---------------------------------------------------------------
#
# Первый слой применения узок намеренно: имена людей и подтверждённые лица.
# Проверяется не «оно записало», а три обещания: по умолчанию не пишет ничего,
# один конфликт отменяет всё, неоднозначное не разрешается само.

@pytest.fixture
def empty(tmp_path: Path):
    """Пустой каталог-приёмник: те же кадры по содержимому, решений нет."""
    from photoorg import directory, workspace                    # noqa: PLC0415

    root = tmp_path / "приёмник"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n",
                                         encoding="utf-8")
    archive = tmp_path / "archive-2"
    archive.mkdir()
    write_config(root / "config.toml", archive, root)
    config = load(root / "config.toml", project_root=root)
    for path in writable_dirs(config):
        path.mkdir(parents=True, exist_ok=True)

    conn = db.connect(config.storage.database)
    db.apply_migrations(conn)
    conn.execute("INSERT INTO archive_roots (unc_path, read_only, created_at) "
                 "VALUES (?, 1, ?)", (str(archive), NOW))
    for media_id in (1, 2):
        rel = f"новая-раскладка\\{media_id}.jpg"
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, "
            "rel_path_key, size, content_hash, content_hash_algo, state, "
            "format, first_seen_at) VALUES (?,1,?,?,100,?, 'sha256','indexed',"
            "'jpeg',?)", (media_id, rel, rel.lower(), digest_of(media_id), NOW))
    conn.commit()
    space = workspace.of_config(config)
    handle = directory.connect(space.directory)
    yield {"config": config, "conn": conn, "root": root, "directory": handle}
    handle.close()
    conn.close()


def make_bundle(marked, tmp_path: Path) -> Path:
    target = tmp_path / "перенос.jsonl"
    recovery.export(marked["conn"], target)
    return target


def test_apply_writes_nothing_without_the_flag(marked, empty, tmp_path):
    """Холостой прогон — умолчание: перенос решений не бывает случайным."""
    bundle = make_bundle(marked, tmp_path)
    found = recovery.apply(empty["conn"], empty["directory"], bundle)

    assert found.dry_run is True
    assert found.applied[recovery.KIND_PERSON] == 2
    assert found.applied[recovery.KIND_ASSIGNMENT] == 2
    assert empty["conn"].execute(
        "SELECT COUNT(*) AS n FROM face_assignments").fetchone()["n"] == 0
    assert empty["directory"].execute(
        "SELECT COUNT(*) AS n FROM directory_people").fetchone()["n"] == 0


def test_apply_transfers_people_and_confirmed_faces(marked, empty, tmp_path):
    bundle = make_bundle(marked, tmp_path)
    found = recovery.apply(empty["conn"], empty["directory"], bundle,
                           dry_run=False)

    assert found.total == 4 and found.bundle_sha256
    conn = empty["conn"]
    names = {row["name"] for row in conn.execute("SELECT name FROM people")}
    assert names == {"Аня", "Борис"}
    rows = [dict(row) for row in conn.execute(
        "SELECT a.media_id, a.geom_key, a.status, a.source, p.name "
        "FROM face_assignments a JOIN people p ON p.id = a.person_id "
        "ORDER BY a.media_id")]
    assert [row["media_id"] for row in rows] == [1, 2]
    assert {row["name"] for row in rows} == {"Аня"}
    assert {row["source"] for row in rows} == {recovery.SOURCE}

    # Повторный прогон ничего не добавляет: те же решения уже здесь.
    again = recovery.apply(empty["conn"], empty["directory"], bundle,
                           dry_run=False)
    assert again.total == 0

    # Время — в UTC, как у остальных писателей присвоений (ревью 2026-10-26).
    stamps = {row["created_at"] for row in conn.execute(
        "SELECT created_at FROM face_assignments")}
    assert stamps and all(stamp.endswith("+00:00") for stamp in stamps)


def test_an_interrupted_apply_leaves_no_open_transaction(marked, empty, tmp_path,
                                                         monkeypatch):
    """Ctrl+C посреди импорта откатывает обе базы (ревью 2026-10-26).

    Обработчик ловил `Exception`, и `KeyboardInterrupt` уходил мимо отката:
    транзакции справочника и архива оставались открытыми.
    """
    bundle = make_bundle(marked, tmp_path)

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("photoorg.directory.project", interrupted)
    with pytest.raises(KeyboardInterrupt):
        recovery.apply(empty["conn"], empty["directory"], bundle, dry_run=False)

    assert not empty["conn"].in_transaction
    assert not empty["directory"].in_transaction
    assert empty["directory"].execute(
        "SELECT COUNT(*) AS n FROM directory_people").fetchone()["n"] == 0


def test_repeated_apply_projects_a_person_from_an_already_committed_directory(
        marked, empty, tmp_path):
    from photoorg import directory

    bundle = make_bundle(marked, tmp_path)
    _, records = recovery.read(bundle)
    people = [item for item in records if item["kind"] == recovery.KIND_PERSON]
    ids = {item["name"]: directory.add_person(
        empty["directory"], item["name"], alias=item.get("alias"),
        birth_year=item.get("birth_year"), notes=item.get("notes"),
        inner_circle=bool(item.get("inner_circle"))) for item in people}
    empty["directory"].commit()

    result = recovery.apply(empty["conn"], empty["directory"], bundle, dry_run=False)
    projected = {row["name"]: row["id"] for row in
                 empty["conn"].execute("SELECT name, id FROM people")}
    assert result.applied[recovery.KIND_ASSIGNMENT] == 2
    assert projected == ids


def test_a_repeated_apply_counts_each_skipped_record_once(marked, empty, tmp_path):
    """Воспроизведение находки: присвоение не в состоянии NEW считалось дважды.

    Первый проход по записям пакета засчитывал его пропущенным, второй —
    проход только по присвоениям — ещё раз, и отчёт завышал пропуски вдвое
    (ревью 2026-10-03).
    """
    bundle = make_bundle(marked, tmp_path)
    recovery.apply(empty["conn"], empty["directory"], bundle, dry_run=False)

    again = recovery.apply(empty["conn"], empty["directory"], bundle,
                           dry_run=False)
    assert again.skipped == {recovery.KIND_PERSON: 2, recovery.KIND_ASSIGNMENT: 2}


def test_one_conflict_cancels_the_whole_apply(marked, empty, tmp_path):
    """Частично применённый снимок нельзя ни повторить, ни откатить."""
    bundle = make_bundle(marked, tmp_path)
    conn = empty["conn"]
    # Здесь уже принято другое решение по тому же кадру и той же рамке.
    conn.execute("INSERT INTO people (id, name, alias, created_at, updated_at) "
                 "VALUES (9,'Аня','P9',?,?)", (NOW, NOW))
    conn.execute(
        "INSERT INTO face_assignments (media_id, geom_key, person_id, "
        "person_key, status, source, author, created_at, updated_at) "
        "VALUES (1,'a',9,9,'rejected','manual','human',?,?)", (NOW, NOW))
    conn.commit()

    with pytest.raises(recovery.BundleError, match="конфликт"):
        recovery.apply(conn, empty["directory"], bundle, dry_run=False)
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM face_assignments").fetchone()["n"] == 1
    assert empty["directory"].execute(
        "SELECT COUNT(*) AS n FROM directory_people").fetchone()["n"] == 0


def test_a_conflict_beyond_the_shown_list_still_cancels_the_apply(marked, empty,
                                                                  tmp_path):
    """Воспроизведение находки: отказ решался по списку, усечённому для показа.

    План откладывает в `conflict` только первые 50 записей всех классов сразу.
    Пятьдесят конфликтов невыбранного класса (события идут в пакете раньше
    присвоений) закрывали собой конфликт присвоения, и применение шло частично
    (FINDINGS, 2026-09-26).
    """
    source = marked["conn"]
    for number in range(50):
        source.execute("INSERT INTO events (rel_dir_key, rel_dir, name, author, "
                       "updated_at) VALUES (?,?,'Поездка','test',?)",
                       (f"2020\\день {number:02d}", f"2020\\день {number:02d}", NOW))
    source.commit()
    bundle = make_bundle(marked, tmp_path)

    conn = empty["conn"]
    for number in range(50):
        conn.execute("INSERT INTO events (rel_dir_key, rel_dir, name, author, "
                     "updated_at) VALUES (?,?,'Другое имя','human',?)",
                     (f"2020\\день {number:02d}", f"2020\\день {number:02d}", NOW))
    # Аня здесь та же самая — совпадение, а не конфликт; спорит только решение
    # о её лице на кадре 1.
    conn.execute("INSERT INTO people (id, name, alias, created_at, updated_at) "
                 "VALUES (1,'Аня','P1',?,?)", (NOW, NOW))
    conn.execute(
        "INSERT INTO face_assignments (media_id, geom_key, person_id, "
        "person_key, status, source, author, created_at, updated_at) "
        "VALUES (1,'a',1,1,'rejected','manual','human',?,?)", (NOW, NOW))
    conn.commit()

    with pytest.raises(recovery.BundleError, match="конфликт"):
        recovery.apply(conn, empty["directory"], bundle, dry_run=False)
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM face_assignments").fetchone()["n"] == 1
    assert empty["directory"].execute(
        "SELECT COUNT(*) AS n FROM directory_people").fetchone()["n"] == 0


def test_a_busy_archive_leaves_no_open_transaction_in_the_directory(marked, empty,
                                                                    tmp_path):
    """Воспроизведение находки: второй `BEGIN IMMEDIATE` стоял вне `try`.

    Архивная база занята — и транзакция справочника, открытая строкой раньше,
    оставалась висеть вместе с его замком записи (FINDINGS, 2026-09-26).
    """
    bundle = make_bundle(marked, tmp_path)
    other = db.connect(empty["config"].storage.database)
    try:
        other.execute("BEGIN IMMEDIATE")
        # Ждать тридцать секунд тайм-аута занятости тесту незачем.
        empty["conn"].execute("PRAGMA busy_timeout = 0")
        with pytest.raises(sqlite3.OperationalError):
            recovery.apply(empty["conn"], empty["directory"], bundle, dry_run=False)
        assert not empty["directory"].in_transaction
    finally:
        other.rollback()
        other.close()


def test_two_frames_with_the_same_bytes_are_ambiguous(marked, empty, tmp_path):
    """Какому из двух одинаковых кадров принадлежит подтверждение — не знает никто."""
    bundle = make_bundle(marked, tmp_path)
    rel = "копия\\1.jpg"
    empty["conn"].execute(
        "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
        "size, content_hash, content_hash_algo, state, format, first_seen_at) "
        "VALUES (7,1,?,?,100,?, 'sha256','indexed','jpeg',?)",
        (rel, rel.lower(), digest_of(1), NOW))
    empty["conn"].commit()

    found = recovery.apply(empty["conn"], empty["directory"], bundle,
                           dry_run=False)
    assert found.applied.get(recovery.KIND_ASSIGNMENT) == 1
    assert [item["sha256"] for item in found.ambiguous] == [digest_of(1)]


def test_source_copies_deduplicate_or_report_exclusive_conflicts(marked, empty, tmp_path):
    source = marked["conn"]
    source.execute("UPDATE media_files SET content_hash = ?, content_hash_algo = 'sha256' "
                   "WHERE id = 3", (digest_of(1),))
    target = make_bundle(marked, tmp_path)
    applied = recovery.apply(empty["conn"], empty["directory"], target)
    assert applied.applied[recovery.KIND_ASSIGNMENT] == 2
    source.execute("UPDATE face_assignments SET person_id = 2, person_key = 2 WHERE media_id = 3")
    make_bundle(marked, tmp_path)
    with pytest.raises(recovery.BundleError, match="конфликтов"):
        recovery.apply(empty["conn"], empty["directory"], target, dry_run=False)
    assert empty["conn"].execute("SELECT COUNT(*) FROM face_assignments").fetchone()[0] == 0


def test_import_honors_the_receiving_validation_split(marked, empty, tmp_path):
    conn = empty["conn"]
    conn.execute("INSERT INTO validation_manifest VALUES (1, 'held', 1, ?, 'manifest')", (NOW,))
    conn.commit()
    recovery.apply(conn, empty["directory"], make_bundle(marked, tmp_path), dry_run=False)
    rows = conn.execute("SELECT media_id, validation_hold FROM face_assignments ORDER BY media_id")
    assert [tuple(row) for row in rows] == [(1, 1), (2, 0)]


def test_web_recovery_chooses_one_copy_and_rechecks_its_bytes(marked, empty):
    config = empty["config"]
    content = "кадр 1".encode()
    folder = Path(config.archive.path) / "copy"
    folder.mkdir()
    photo = folder / "same.jpg"
    photo.write_bytes(content)
    conn = empty["conn"]
    conn.execute(
        "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, size, content_hash, "
        "content_hash_algo, state, first_seen_at) VALUES (7,1,?,?,?,?,'sha256','indexed',?)",
        ("copy\\same.jpg", "copy\\same.jpg", len(content), digest_of(1), NOW))
    conn.commit()
    marked["conn"].execute("UPDATE face_assignments SET geom_key = '1000-1000-1500-1500' "
                           "WHERE media_id = 1")
    target = config.storage.exports / recovery.BUNDLE_NAME
    recovery.export(marked["conn"], target)

    with contextmanager(serve)(config) as server:
        client = Client(server)
        client.login()
        status, _, payload = client.get("/recovery")
        body = payload.decode("utf-8")
        assert status == 200 and "/thumb/7" in body and "copy\\same.jpg" in body
        fields = {name: re.search(rf'name="{name}" value="([0-9a-f]+)"', body)[1]
                  for name in ("digest", "signature")}
        fields["copies"] = re.search(r'value="([0-9a-f]{64}:7)"', body)[1]
        photo.write_bytes(b"other content")
        assert client.post("/recovery", fields)[0] == 409
        assert conn.execute("SELECT COUNT(*) FROM face_assignments").fetchone()[0] == 0
        photo.write_bytes(content)
        assert client.post("/recovery", fields)[0] == 200
    assert [row[0] for row in conn.execute("SELECT media_id FROM face_assignments ORDER BY media_id")] == [2, 7]


def test_people_without_an_alias_do_not_block_each_other(marked, empty, tmp_path):
    """Записи без поля `alias` не занимают место друг другу.

    Свои пакеты псевдоним несут всегда (столбец `NOT NULL`), но пакет читается и
    чужой: там поля может не быть, и тогда его придумывает `add_person`. `None`
    попадал в множество занятых псевдонимов, и второй безымянный получал ложную
    неоднозначность «псевдоним None занят» (FINDINGS, 2026-08-15).
    """
    bundle = make_bundle(marked, tmp_path)
    lines, body = [], hashlib.sha256()
    for line in bundle.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        if record.get("kind") == "manifest":
            continue
        record.pop("alias", None)
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        body.update(line.encode("utf-8"))
        lines.append(line)
    manifest = {"kind": "manifest", "records": len(lines) - 1,
                "sha256": body.hexdigest()}
    lines.append(json.dumps(manifest, ensure_ascii=False, sort_keys=True))
    bundle.write_text("\n".join(lines) + "\n", encoding="utf-8")

    found = recovery.apply(empty["conn"], empty["directory"], bundle,
                           dry_run=False)
    assert found.applied[recovery.KIND_PERSON] == 2
    assert not found.ambiguous
    aliases = {row["name"]: row["alias"] for row in empty["directory"].execute(
        "SELECT name, alias FROM directory_people")}
    assert set(aliases) == {"Аня", "Борис"}
    assert len(set(aliases.values())) == 2      # придуманы, и оба разные


def test_apply_carries_the_inner_circle_flag(marked, empty, tmp_path):
    """Воспроизведение находки: признак близкого круга терялся при создании.

    Экспорт и план его учитывали, а `add_person` вызывался без него: запись с
    `inner_circle=1` восстанавливалась нулём, и следующий план сообщал конфликт
    вместо идемпотентного совпадения.
    """
    marked["conn"].execute("UPDATE people SET inner_circle = 1 WHERE name = 'Аня'")
    marked["conn"].commit()
    bundle = make_bundle(marked, tmp_path)
    recovery.apply(empty["conn"], empty["directory"], bundle, dry_run=False)

    flags = {row["name"]: row["inner_circle"] for row in empty["directory"].execute(
        "SELECT name, inner_circle FROM directory_people")}
    assert flags == {"Аня": 1, "Борис": 0}

    # Тот же пакет второй раз: всё уже здесь, конфликтов нет.
    again = recovery.apply(empty["conn"], empty["directory"], bundle,
                           dry_run=False)
    assert again.total == 0


def test_two_rejections_of_different_people_do_not_collapse(marked, tmp_path):
    """Воспроизведение находки: ключ без человека склеивал независимые решения.

    «Это не Аня» и «это не Борис» об одной рамке сосуществуют в базе законно, а
    пакет различал их только по паре «сумма + геометрия»: собственный
    export → plan уже отвечал конфликтом.
    """
    conn = marked["conn"]
    conn.execute("UPDATE face_assignments SET status = 'rejected' "
                 "WHERE media_id = 1")
    conn.execute(
        "INSERT INTO face_assignments (media_id, geom_key, person_id, "
        "person_key, status, source, author, created_at, updated_at) "
        "VALUES (1,'a',2,2,'rejected','manual','test',?,?)", (NOW, NOW))
    conn.commit()

    target = tmp_path / "bundle.jsonl"
    recovery.export(conn, target)
    rows = [row for row in records_of(target)
            if row["kind"] == recovery.KIND_ASSIGNMENT and row["geom_key"] == "a"
            and row["sha256"] == digest_of(1)]
    assert sorted(row["person"] for row in rows) == ["Аня", "Борис"]

    found = recovery.plan(conn, target)
    assert found.conflict == []
    assert found.matched.get(recovery.KIND_ASSIGNMENT) == 3


def test_not_in_directory_reaches_the_bundle_and_comes_back(marked, empty,
                                                            tmp_path):
    """«Не из справочника» — тоже решение человека, а человека у него нет.

    Внутреннее соединение с `people` и фильтр из двух статусов выбрасывали такие
    записи из пакета молча.
    """
    conn = marked["conn"]
    conn.execute("DELETE FROM face_assignments WHERE media_id = 2")
    conn.execute(
        "INSERT INTO face_assignments (media_id, geom_key, person_id, "
        "person_key, status, source, author, created_at, updated_at) "
        "VALUES (2,'b',NULL,0,'not-in-directory','manual','test',?,?)",
        (NOW, NOW))
    conn.commit()

    bundle = make_bundle(marked, tmp_path)
    record = [row for row in records_of(bundle)
              if row["kind"] == recovery.KIND_ASSIGNMENT
              and row["status"] == "not-in-directory"]
    assert len(record) == 1 and record[0]["person"] is None

    recovery.apply(empty["conn"], empty["directory"], bundle, dry_run=False)
    row = empty["conn"].execute(
        "SELECT person_id, person_key, status FROM face_assignments "
        "WHERE geom_key = 'b'").fetchone()
    assert row["person_id"] is None and row["person_key"] == 0
    assert row["status"] == "not-in-directory"


def test_an_exclusive_decision_over_another_persons_is_a_conflict(marked,
                                                                  empty,
                                                                  tmp_path):
    """Ключ содержит человека, но `confirmed` вытесняет чужое подтверждение.

    Перенос поверх него снял бы решение человека молча, поэтому это конфликт, а
    не «новая запись».
    """
    bundle = make_bundle(marked, tmp_path)
    conn = empty["conn"]
    conn.execute("INSERT INTO people (id, name, alias, created_at, updated_at) "
                 "VALUES (9,'Борис','P9',?,?)", (NOW, NOW))
    conn.execute(
        "INSERT INTO face_assignments (media_id, geom_key, person_id, "
        "person_key, status, source, author, created_at, updated_at) "
        "VALUES (1,'a',9,9,'confirmed','manual','human',?,?)", (NOW, NOW))
    conn.commit()

    found = recovery.plan(conn, bundle)
    assert [row["existing"]["person"] for row in found.conflict
            if row["kind"] == recovery.KIND_ASSIGNMENT] == ["Борис"]
    with pytest.raises(recovery.BundleError, match="конфликт"):
        recovery.apply(conn, empty["directory"], bundle, dry_run=False)


def test_apply_refuses_a_class_it_cannot_transfer(marked, empty, tmp_path):
    bundle = make_bundle(marked, tmp_path)
    with pytest.raises(recovery.BundleError, match="unsupported"):
        recovery.apply(empty["conn"], empty["directory"], bundle,
                       classes=(recovery.KIND_PLACE,))


def test_the_command_applies_only_with_write(marked, empty, tmp_path, capsys):
    from photoorg import cli                                     # noqa: PLC0415

    bundle = make_bundle(marked, tmp_path)
    args = ["--config", str(empty["root"] / "config.toml"), "--quiet",
            "recovery", "apply", "--file", str(bundle)]
    empty["conn"].commit()
    empty["directory"].commit()

    assert cli.main(args) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "холостой прогон" in out

    assert cli.main([*args, "--write"]) == cli.EXIT_OK
    assert "Перенесено записей: 4" in capsys.readouterr().out


def test_the_command_exports_and_reports(marked, capsys):
    from photoorg import cli                                     # noqa: PLC0415

    marked["conn"].commit()
    args = ["--config", str(marked["root"] / "config.toml"), "--quiet"]
    assert cli.main([*args, "recovery", "export"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "Не связано с кадром: 1" in out

    assert cli.main([*args, "recovery", "plan"]) == cli.EXIT_OK
    assert "Ничего не применено" in capsys.readouterr().out
