r"""Сверка внешней папки с архивом: что уже есть, чего нет, что нечем проверить.

Проверяются три обещания и один отказ:

* сравнение идёт по полной сумме, а не по имени и не по размеру;
* кадр без полной суммы попадает в отдельную очередь: «нечем проверить» — это
  не «нового нет»;
* очередь «вероятно, отредактировано» объявлена и пуста, а не молча отсутствует;
* сверка ничего не импортирует и пропуск закрытым не объявляет.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from photoorg import cli, completeness, db, locking, reconcile, scratch, workspace
from photoorg.config import load

NOW = "2026-08-09T00:00:00+00:00"

SCHEMA = """
CREATE TABLE media_files (
    id INTEGER PRIMARY KEY, rel_path TEXT, size INTEGER, quick_key TEXT,
    content_hash TEXT, content_hash_algo TEXT, state TEXT);
CREATE TABLE media_metadata (media_id INTEGER PRIMARY KEY, camera_model TEXT);
CREATE VIEW media_effective_dates AS
    SELECT id AS media_id, taken AS effective_at FROM taken_at;
CREATE TABLE taken_at (id INTEGER PRIMARY KEY, taken TEXT);
"""


@pytest.fixture
def external():
    """Внешняя папка: два известных кадра, два новых и один без суммы."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    rows = [
        (1, r"DCIM\IMG_1.jpg", "aaa", "sha256", "2011-06-01T10:00:00", "Nokia"),
        (2, r"DCIM\IMG_2.jpg", "bbb", "sha256", "2011-06-02T10:00:00", "Nokia"),
        (3, r"DCIM\IMG_3.jpg", "ccc", "sha256", "2011-06-03T10:00:00", "Nokia"),
        (4, r"DCIM\IMG_4.jpg", "ddd", "sha256", "2011-06-04T10:00:00", "Canon"),
        (5, r"DCIM\IMG_5.jpg", None, None, "2011-06-05T10:00:00", "Nokia"),
        (6, r"DCIM\IMG_6.jpg", "eee", "sha256", "2015-01-01T10:00:00", "Nokia"),
    ]
    for media_id, rel, digest, algo, taken, camera in rows:
        conn.execute(
            "INSERT INTO media_files (id, rel_path, size, quick_key, "
            "content_hash, content_hash_algo, state) "
            "VALUES (?,?,1000,?,?,?,'indexed')",
            (media_id, rel, f"1000:{media_id}", digest, algo))
        conn.execute("INSERT INTO taken_at VALUES (?,?)", (media_id, taken))
        conn.execute("INSERT INTO media_metadata VALUES (?,?)",
                     (media_id, camera))
    conn.commit()
    yield conn
    conn.close()


def test_exact_copies_are_matched_by_the_full_digest(external):
    found = reconcile.compare(external, {"aaa", "bbb"}, source="флешка")
    assert [item["id"] for item in found.exact] == [1, 2]
    assert [item["id"] for item in found.new] == [3, 4, 6]


def test_a_frame_without_a_digest_is_its_own_queue(external):
    """«Нечем проверить» — это не «нового нет»."""
    found = reconcile.compare(external, set())
    assert [item["id"] for item in found.unverifiable] == [5]
    assert 5 not in [item["id"] for item in found.new]


def test_the_near_copy_queue_is_declared_and_empty(external):
    """Объявлена и пуста — а не отсутствует молча: порогов ещё нет."""
    found = reconcile.compare(external, set())
    assert found.near == []
    assert hasattr(found, "near")


def test_the_period_is_a_boundary(external):
    found = reconcile.compare(external, set(), first_day="2011-06-01",
                              last_day="2011-06-30")
    assert 6 not in [item["id"] for item in found.new]
    assert found.outside == 1


def test_the_camera_narrows_the_source(external):
    found = reconcile.compare(external, set(), camera="Canon")
    assert [item["id"] for item in found.new] == [4]
    assert found.outside == 5


def test_the_list_for_copying_is_paths_not_a_command(external):
    """Готовая команда копирования приглашала бы выполнить её не глядя."""
    found = reconcile.compare(external, {"aaa"}, first_day="2011-06-01",
                              last_day="2011-06-30")
    lines = reconcile.as_lines(found)
    assert lines[0].startswith(reconcile.LIST_MARKER)
    assert lines[1:] == [r"DCIM\IMG_2.jpg", r"DCIM\IMG_3.jpg", r"DCIM\IMG_4.jpg"]
    assert not any(line.startswith("copy") or line.startswith("cp")
                   for line in lines)


def test_the_note_explains_the_gap_instead_of_closing_it(external):
    found = reconcile.compare(external, {"aaa"}, source="флешка Nokia")
    text = reconcile.note_text(found)
    assert "источник проверен" in text and "флешка Nokia" in text
    assert "закрыт" not in text


def test_a_frame_without_a_date_stays_outside_a_period(external):
    external.execute("UPDATE taken_at SET taken = NULL WHERE id = 3")
    external.commit()
    found = reconcile.compare(external, set(), first_day="2011-06-01",
                              last_day="2011-06-30")
    assert 3 not in [item["id"] for item in found.new]
    # Кадр без даты — своя очередь, а не «вне периода»: про него неизвестно,
    # попадает он в пропуск или нет.
    assert found.outside == 1 and [item["id"] for item in found.undated] == [3]


def test_without_a_period_every_frame_is_considered(external):
    found = reconcile.compare(external, set())
    assert found.total == 6 and found.outside == 0


def test_an_undated_frame_is_its_own_queue_not_a_silent_loss(external):
    """Кадр без даты в период не отнести — но и «вне периода» он не равен."""
    external.execute("UPDATE taken_at SET taken = NULL WHERE id = 3")
    external.commit()
    found = reconcile.compare(external, set(), first_day="2011-06-01",
                              last_day="2011-06-30")
    assert [item["id"] for item in found.undated] == [3]
    assert 3 not in [item["id"] for item in found.new]

    # Без периода недатированный кадр сравнивается как все остальные: вопрос
    # «в периоде ли он» остаётся без ответа, только когда период задан.
    everything = reconcile.compare(external, set())
    assert 3 in [item["id"] for item in everything.new]


def test_a_calendar_impossible_period_is_refused(external):
    """Десять символов и правильный порядок — но такого дня не существует."""
    with pytest.raises(reconcile.RangeError, match="ГГГГ-ММ-ДД"):
        reconcile.compare(external, set(), first_day="2011-13-45",
                          last_day="2011-14-45")
    with pytest.raises(reconcile.RangeError, match="позже"):
        reconcile.compare(external, set(), first_day="2011-07-01",
                          last_day="2011-06-01")


# --- сквозной сценарий из документации ----------------------------------------

def run_cli(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


def run_scratch(project: Path, archive_id: str, *args: str) -> int:
    config_path = project / scratch.SCRATCH_DIR / archive_id / "config.toml"
    return cli.main(["--config", str(config_path), "--quiet", *args])


@pytest.fixture
def documented(tmp_path: Path, archive_dir: Path, make_config, jpeg_factory):
    """Ровно то, что написано в operations: архив, флешка, свой индекс.

    Ручных INSERT здесь нет намеренно: прежние тесты подготавливали суммы и
    действующие даты сами и потому не замечали, что публичная последовательность
    их не создаёт.
    """
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n",
                                         encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root)

    folder = archive_dir / "2011"
    jpeg_factory(folder / "известный.jpg", color=(10, 20, 30),
                 datetime_original="2011:06:04 12:01:00")
    stick = tmp_path / "flash"
    stick.mkdir()
    (stick / "известный.jpg").write_bytes((folder / "известный.jpg").read_bytes())
    jpeg_factory(stick / "новый.jpg", color=(200, 200, 10),
                 datetime_original="2011:06:05 10:00:00")

    assert run_cli(root, "init") == cli.EXIT_OK
    assert run_cli(root, "scan") == cli.EXIT_OK
    # `--near` читает каждый кадр целиком и потому оставляет полную сумму у всех;
    # обычный `dups scan` считает её только кандидатам, и уникальный кадр архива
    # остаётся без суммы — сравнивать сверке будет не с чем.
    assert run_cli(root, "dups", "scan", "--near") == cli.EXIT_OK

    config = load(root / "config.toml", project_root=root)
    scratch.open_folder(config, workspace.of_config(config), str(stick),
                        archive_id="s-flash")
    assert run_scratch(root, "s-flash", "init") == cli.EXIT_OK
    assert run_scratch(root, "s-flash", "scan") == cli.EXIT_OK
    return {"root": root, "config": config, "stick": stick}


def test_scan_alone_leaves_the_unique_frame_unverifiable(documented, capsys):
    """Воспроизведение находки: команда советовала scan, а сумм после него нет."""
    assert run_cli(documented["root"], "reconcile", "s-flash") == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "сверить нечем          : 2" in out
    assert "--hash" in out, "команда обязана сказать, чем это лечится"


def test_an_explicit_output_contains_a_header_when_there_are_no_new_files(documented):
    target = documented["root"] / "empty-list.txt"
    assert run_cli(documented["root"], "reconcile", "s-flash",
                   "--output", str(target)) == cli.EXIT_OK
    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and "0 кадров" in lines[0]


def test_reconcile_mark_writes_a_calendar_note_while_stage_holds_writer_lock(documented):
    config = documented["config"]
    with locking.WriterLock(config.storage.lock_file, purpose="test-stage"):
        assert run_cli(documented["root"], "reconcile", "s-flash",
                       "--mark", "2011-06") == cli.EXIT_OK

    with closing(db.connect(config.storage.database, read_only=True)) as conn:
        note, = completeness.notes(conn)
        assert note["start_month"] == note["end_month"] == "2011-06"
        assert "источник проверен" in note["note"]


def test_a_session_records_the_source_and_shows_up_in_the_calendar(documented,
                                                                    capsys):
    """Сеанс превращает разовый ответ в проверяемый процесс.

    Календарь до сих пор не отличал непроверенный пропуск от проверенного и
    объяснённого: один и тот же носитель приходилось исследовать заново.
    """
    from photoorg import db                                      # noqa: PLC0415

    root = documented["root"]
    assert run_cli(root, "reconcile", "s-flash", "--hash",
                   "--session", "2011-06", "--verdict", "needs-import",
                   "--note", "перенести вручную") == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "Сеанс сверки за 2011-06" in out and "сеанс открыт впервые" in out

    conn = db.connect(documented["config"].storage.database, read_only=True)
    try:
        session = reconcile.session_of(conn, "2011-06", "s-flash")
    finally:
        conn.close()
    assert session["verdict"] == "needs-import"
    assert session["new_count"] == 1 and session["fingerprint"]
    assert Path(session["manifest"]).is_file()

    # Повторный запуск того же источника видит его неизменным.
    assert run_cli(root, "reconcile", "s-flash", "--session", "2011-06") \
        == cli.EXIT_OK
    assert "источник тот же" in capsys.readouterr().out

    # Источник изменился — сеанс говорит об этом, а не пересказывает прежнее.
    (documented["stick"] / "ещё-один.jpg").write_bytes(
        (documented["stick"] / "новый.jpg").read_bytes() + b"x")
    assert run_scratch(root, "s-flash", "scan") == cli.EXIT_OK
    capsys.readouterr()
    assert run_cli(root, "reconcile", "s-flash", "--session", "2011-06") \
        == cli.EXIT_OK
    assert "источник изменился" in capsys.readouterr().out


def test_a_month_without_a_session_is_not_the_same_as_a_checked_one(documented):
    """Сеанс — про этот месяц и этот носитель, а не про календарь вообще."""
    from photoorg import db                                      # noqa: PLC0415

    assert run_cli(documented["root"], "reconcile", "s-flash",
                   "--session", "2011-06") == cli.EXIT_OK
    conn = db.connect(documented["config"].storage.database, read_only=True)
    try:
        assert reconcile.sessions(conn, "2011-07") == []
        assert len(reconcile.sessions(conn)) == 1
        assert reconcile.sessions(conn, "2011-06")[0]["verdict"] is None
    finally:
        conn.close()


def test_a_session_month_is_checked_calendarly(documented, capsys):
    assert run_cli(documented["root"], "reconcile", "s-flash",
                   "--session", "2011") == cli.EXIT_CONFIG
    assert "ГГГГ-ММ" in capsys.readouterr().err


def test_a_nonexistent_month_is_refused(documented, capsys):
    """`2026-99` состоит из семи символов и проходил проверку длины."""
    assert run_cli(documented["root"], "reconcile", "s-flash",
                   "--session", "2026-99") == cli.EXIT_CONFIG
    assert "ГГГГ-ММ" in capsys.readouterr().err


def test_the_session_cannot_write_outside_the_reports_folder(documented, capsys):
    """Воспроизведение находки: путь манифеста строился из сырого `--session`.

    Строка `x/../../victim` успевала записать файл вне каталога отчётов и лишь
    потом получала отказ по формату.
    """
    reports = Path(documented["config"].storage.reports)
    # Ровно та цель, куда уводил `reconcile-{session}-{source}.txt`:
    # `reports/reconcile-x/../../victim-s-flash.txt` — это `reports/../`.
    victim = reports.parent / "victim-s-flash.txt"
    victim.write_text("важный файл", encoding="utf-8")

    assert run_cli(documented["root"], "reconcile", "s-flash",
                   "--session", "x/../../victim") == cli.EXIT_CONFIG
    assert victim.read_text(encoding="utf-8") == "важный файл"
    assert "ГГГГ-ММ" in capsys.readouterr().err


def test_filling_the_digests_does_not_look_like_a_changed_source(external):
    """Полная сумма производна: её появление источник не меняет."""
    before, _ = reconcile.fingerprint(external)
    external.execute("UPDATE media_files SET content_hash = 'fff', "
                     "content_hash_algo = 'sha256' WHERE id = 5")
    external.commit()
    assert reconcile.fingerprint(external)[0] == before


def test_a_changed_file_of_the_same_size_changes_the_fingerprint(external):
    """А правка содержимого той же длины проходила незамеченной."""
    before, _ = reconcile.fingerprint(external)
    external.execute("UPDATE media_files SET quick_key = 'другое' WHERE id = 1")
    external.commit()
    assert reconcile.fingerprint(external)[0] != before


def test_the_fingerprint_carries_its_level_of_confidence(external):
    """Кадр без быстрого ключа ослабляет утверждение, и это видно в отпечатке."""
    assert reconcile.fingerprint(external)[0].startswith(
        reconcile.LEVEL_QUICK + ":")
    external.execute("UPDATE media_files SET quick_key = NULL WHERE id = 3")
    external.commit()
    assert reconcile.fingerprint(external)[0].startswith(
        reconcile.LEVEL_PARTIAL + ":")


def test_the_documented_sequence_with_hash_finds_exactly_the_new_frame(
        documented, capsys):
    assert run_cli(documented["root"], "reconcile", "s-flash",
                   "--hash") == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "Достроено полных сумм: 2 из 2" in out
    assert "уже есть точной копией : 1" in out
    assert "нового                 : 1" in out
    assert "сверить нечем          : 0" in out
    assert "новый.jpg" in out
