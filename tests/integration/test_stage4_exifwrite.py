"""Приёмка этапа 4 дашборда: запись метаданных в оригиналы.

Это первая операция, которая меняет содержимое файлов архива, поэтому
проверяется не «код работает», а обещания, которыми запись обставлена:

* запись без копии оригинала невозможна: без `[trash].path` она отказывает;
* копия делается **до** записи и совпадает с оригиналом побайтно;
* файл, изменившийся между планом и записью, не трогается вовсе;
* записывается ровно обещанное, и время изменения файла сохраняется (`-P`);
* откат возвращает прежние значения, включая **отсутствие** тега, и
  отказывается работать, если файл изменился после записи;
* дата съёмки из времени файла — два шага: сначала обратимая коррекция в базе,
  и только отдельной командой — запись в файл;
* по умолчанию запись даты отказывается трогать файлы, у которых дата пришла
  из самого EXIF: там уже есть показание камеры;
* приложению разрешён закрытый список тегов, и произвольный тег отвергается.

Тесты запускают настоящий ExifTool: обещания «записалось то, что обещано»
проверить подделкой нельзя.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import replace
from pathlib import Path

import pytest

from photoorg import cli, db, exifwrite, fileops, locking, review
from photoorg.config import load, writable_dirs
from photoorg.web.routes import actions

from ..conftest import Client, link_dir, open_destructive, run_crash_child, serve

FOLDER = Path("2020") / "Поездка (лето) & дача"


def run_cli(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config, exiftool_path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root,
                trash_path=tmp_path / "trash", exiftool=exiftool_path)
    return root


@pytest.fixture
def no_trash_dir(tmp_path: Path, archive_dir: Path, make_config,
                 exiftool_path) -> Path:
    """Тот же проект, но без корзины: класть копию оригинала некуда."""
    root = tmp_path / "project-no-trash"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root, exiftool=exiftool_path,
                storage_root="data2")
    return root


@pytest.fixture
def indexed(archive_dir: Path, project_dir: Path, jpeg_factory):
    """Три кадра: с датой в EXIF, без даты вовсе и с датой из EXIF для тегов."""
    folder = archive_dir / FOLDER
    jpeg_factory(folder / "with-exif.jpg", color=(10, 20, 30),
                 datetime_original="2020:07:04 12:01:00")
    jpeg_factory(folder / "no-date.jpg", color=(200, 10, 10))
    jpeg_factory(folder / "tagged.jpg", color=(10, 200, 10),
                 datetime_original="2020:07:05 09:00:00")

    assert run_cli(project_dir, "init") == cli.EXIT_OK
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    settings = load(project_dir / "config.toml", project_root=project_dir)
    open_destructive(settings)
    return settings


@pytest.fixture
def conn(indexed):
    handle = db.connect(indexed.storage.database)
    try:
        yield handle
    finally:
        handle.close()


def media_id_of(conn, name: str) -> int:
    row = conn.execute("SELECT id FROM media_files WHERE rel_path_key LIKE ?",
                       (f"%{name.lower()}",)).fetchone()
    assert row is not None, name
    return row["id"]


def read_tags(config, path: Path, tags: tuple[str, ...]) -> dict:
    from photoorg.scanner.runner import ExifToolPool

    with ExifToolPool(config.exiftool_path, size=1) as pool:
        records, _ = pool.read([str(path)], tags=tags, duplicates=False)
    return next(iter(records.values()), {})


# --- предусловия ------------------------------------------------------------

def test_write_without_a_trash_path_is_refused(indexed, no_trash_dir):
    """Тот же архив, но проект без корзины: копию оригинала класть некуда."""
    assert run_cli(no_trash_dir, "init") == cli.EXIT_OK
    assert run_cli(no_trash_dir, "scan") == cli.EXIT_OK
    config = load(no_trash_dir / "config.toml", project_root=no_trash_dir)
    open_destructive(config)
    conn = db.connect(config.storage.database)
    try:
        media_id = media_id_of(conn, "with-exif.jpg")
        plan = exifwrite.plan(config, conn, [media_id],
                              kind=exifwrite.KIND_TAGS, values={"Artist": "Аня"})
        with pytest.raises(exifwrite.ExifWriteError) as error:
            exifwrite.apply(config, conn, plan)
    finally:
        conn.close()
    assert "копия оригинала обязательна" in str(error.value).lower()


def test_only_allowed_tags_can_be_written(indexed, conn):
    media_id = media_id_of(conn, "tagged.jpg")
    with pytest.raises(exifwrite.ExifWriteError) as error:
        exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                       values={"Make": "Nikon"})
    assert "не разрешено писать" in str(error.value)


def test_a_value_with_a_line_break_is_refused_before_anything_is_copied(indexed, conn):
    """Файл аргументов ExifTool разбирается построчно.

    Значение с переводом строки перестаёт быть значением: остаток становится
    самостоятельными аргументами, то есть произвольными опциями записи, вплоть
    до записи в другой файл (FINDINGS, 2026-08-15). Отказ приходит на плане, до
    копии оригинала.
    """
    media_id = media_id_of(conn, "tagged.jpg")
    payload = "Аня\n-overwrite_original\n-Artist=чужое"
    with pytest.raises(exifwrite.ExifWriteError) as error:
        exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                       values={"Artist": payload})
    assert "перевод строки" in str(error.value)

    # И тот же барьер на сборке задания: значения отката читаются из самих
    # файлов архива, а туда многострочное описание попадает законным путём.
    item = exifwrite.PlanItem(media_id=media_id, rel_path="tagged.jpg",
                              path="tagged.jpg", tags_after={"Artist": payload})
    with pytest.raises(exifwrite.ExifWriteError):
        exifwrite.render_args([item], kind=exifwrite.KIND_TAGS)


def test_a_file_name_with_a_line_break_is_refused_per_frame(indexed, conn):
    """Путь в файле аргументов — такая же строка, как значение.

    Имя с переводом строки распалось бы на несколько аргументов, и хвост вида
    `-all=` стал бы опцией записи в оригиналы блока. На рабочем контуре такое
    имя возможно: клиент CIFS отображает зарезервированные символы обратно в
    управляющие. Отказ — по одному кадру и на плане: остальные выбранные кадры
    планируются как обычно, а до копии оригинала дело не доходит.
    """
    good = media_id_of(conn, "tagged.jpg")
    conn.execute("UPDATE media_files SET rel_path = ? WHERE id = ?",
                 ("x\n-all=\n.jpg", media_id_of(conn, "with-exif.jpg")))
    conn.commit()
    hostile = conn.execute(
        "SELECT id FROM media_files WHERE rel_path LIKE 'x%'").fetchone()["id"]

    plan = exifwrite.plan(indexed, conn, [good, hostile],
                          kind=exifwrite.KIND_TAGS, values={"Artist": "Аня"})

    assert [item.media_id for item in plan.items] == [good]
    assert ["перевод строки" in refusal.reason for refusal in plan.refused] == [True]


def test_a_truncated_tag_is_not_taken_for_a_written_one():
    """Сверка по первым 19 символам осмысленна только для даты.

    Значение длиннее, обрезанное при записи, проходило проверку как «записано
    ровно то, что обещано» (FINDINGS, 2026-08-15).
    """
    long_value = "Анна Ивановна Петрова, съёмка на плёнку"
    assert exifwrite._matches("Artist", long_value, long_value)
    assert not exifwrite._matches("Artist", long_value, long_value[:19])
    assert not exifwrite._matches("Artist", long_value, None)

    # У даты хвост, дописанный ExifTool, — норма, а не расхождение.
    stamp = "2019:05:04 12:00:00"
    assert exifwrite._matches("DateTimeOriginal", stamp, stamp + ".30+03:00")
    assert not exifwrite._matches("DateTimeOriginal", stamp, "2019:05:04 12:00:01")


def test_dates_refuse_files_whose_date_came_from_the_camera(indexed, conn):
    media_id = media_id_of(conn, "with-exif.jpg")
    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_DATES)
    assert not plan.items
    assert "показание камеры" in plan.refused[0].reason

    # С явным согласием файл в план попадает, и видно, что именно изменится:
    # `DateTimeOriginal` там уже такой, а `CreateDate` в файле отсутствует.
    forced = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_DATES,
                            allow_authoritative=True)
    assert len(forced.items) == 1
    assert [tag for tag, _, _ in forced.items[0].changes] == ["CreateDate"]


def test_tags_the_write_does_not_touch_are_not_shown_as_deleted(indexed, conn):
    """Diff плана — только по тегам, которые запись пишет.

    `tags_before` снимает все разрешённые теги файла ради отката, а diff строился
    по объединению с `tags_after`: дата съёмки, которой запись тегов не касается,
    шла в план как «удалить», и файл со значениями «уже такими» проходил полный
    цикл записи — копия, манифест, перезапись ExifTool (ревью 2026-10-25).
    """
    media_id = media_id_of(conn, "tagged.jpg")
    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня"})
    assert "DateTimeOriginal" in plan.items[0].tags_before
    assert plan.items[0].changes == [("Artist", None, "Аня")]

    assert exifwrite.apply(indexed, conn, plan).written == 1
    again = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                           values={"Artist": "Аня"})
    assert not again.items
    assert "записывать нечего" in again.refused[0].reason


def test_a_folder_replaced_by_a_junction_after_the_plan_is_not_written(
        indexed, conn, archive_dir, tmp_path):
    """Junction, поставленный между планом и записью, уводил запись за корень.

    Снаружи лежат файлы с теми же именами и байтами: сверка по SHA-256 их
    пропускала, потому что она доказывает содержимое, а не принадлежность
    файлу архивного корня.
    """
    media_id = media_id_of(conn, "tagged.jpg")
    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня"})
    assert len(plan.items) == 1

    folder = archive_dir / FOLDER
    outside = tmp_path / "чужое-exif" / FOLDER.name
    outside.mkdir(parents=True)
    for item in list(folder.iterdir()):
        (outside / item.name).write_bytes(item.read_bytes())
        item.unlink()
    folder.rmdir()
    link_dir(folder, outside)

    before = (outside / "tagged.jpg").read_bytes()
    result = exifwrite.apply(indexed, conn, plan)
    assert result.written == 0
    assert (outside / "tagged.jpg").read_bytes() == before
    assert any("настоящим каталогом" in (row["detail"] or "") for row in result.items)


# --- запись и сверка --------------------------------------------------------

def test_write_puts_a_copy_aside_and_writes_exactly_what_was_promised(
        indexed, conn, archive_dir):
    media_id = media_id_of(conn, "tagged.jpg")
    source = archive_dir / FOLDER / "tagged.jpg"
    before_digest, _ = fileops.sha256_of(str(source))
    before_mtime = os.stat(source).st_mtime_ns

    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня", "Copyright": "семейный архив"})
    assert len(plan.items) == 1
    assert plan.items[0].changes  # структурированный diff, а не «изменится»

    result = exifwrite.apply(indexed, conn, plan)
    assert result.written == 1 and result.ok, result.items

    # Копия сделана до записи и совпадает с прежним оригиналом побайтно.
    copy = Path(result.root) / exifwrite.FILES_DIR / str(FOLDER / "tagged.jpg")
    assert copy.is_file()
    assert fileops.sha256_of(str(copy))[0] == before_digest

    record = read_tags(indexed, source, ("Artist", "Copyright"))
    assert exifwrite._tag_value(record, "Artist") == "Аня"
    assert exifwrite._tag_value(record, "Copyright") == "семейный архив"
    # `-P` обязан сохранить время изменения файла: иначе архив для Syncthing
    # выглядит изменённым целиком.
    assert abs(os.stat(source).st_mtime_ns - before_mtime) <= 2_000_000_000
    # Содержимое изменилось — значит, sha после записи другая, и она записана.
    row = conn.execute(
        "SELECT sha256_before, sha256_after, status FROM exif_write_items "
        "WHERE batch_id = ?", (result.batch_id,)).fetchone()
    assert row["status"] == exifwrite.STATUS_WRITTEN
    assert row["sha256_before"] != row["sha256_after"]
    job = conn.execute(
        "SELECT status, attempts FROM job_results WHERE stage = ? AND media_id = ?",
        (exifwrite.STAGE, media_id)).fetchone()
    assert tuple(job) == ("succeeded", 1)


def test_a_file_changed_between_plan_and_write_is_left_alone(
        indexed, conn, archive_dir, jpeg_factory):
    media_id = media_id_of(conn, "tagged.jpg")
    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня"})

    # Реплика подменила файл между решением человека и записью.
    source = archive_dir / FOLDER / "tagged.jpg"
    jpeg_factory(source, color=(1, 2, 3), datetime_original="2021:01:01 00:00:00")

    result = exifwrite.apply(indexed, conn, plan)
    assert result.written == 0 and result.skipped == 1
    assert result.items[0]["status"] == exifwrite.STATUS_CHANGED

    record = read_tags(indexed, source, ("Artist",))
    assert exifwrite._tag_value(record, "Artist") is None
    # Журнал решений не получает изменения тегов, которого не было: файл
    # ExifTool не отдавался (ревью 2026-10-26). Отказ — в строке пакета.
    journal = conn.execute("SELECT COUNT(*) AS n FROM audit_log WHERE batch_id = ?",
                           (result.batch_id,)).fetchone()["n"]
    assert journal == 0
    assert conn.execute(
        "SELECT 1 FROM job_results WHERE stage = ? AND media_id = ?",
        (exifwrite.STAGE, media_id)).fetchone() is None


def test_a_copy_failure_does_not_count_as_a_write_attempt(indexed, conn, monkeypatch):
    media_id = media_id_of(conn, "tagged.jpg")
    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня"})
    conn.execute(
        "INSERT INTO job_results (stage, media_id, status, attempts) "
        "VALUES (?, ?, 'succeeded', 3)", (exifwrite.STAGE, media_id))
    conn.commit()
    monkeypatch.setattr(exifwrite, "_copy_original",
                        lambda *args: ("", "копия не создана: нет места"))

    result = exifwrite.apply(indexed, conn, plan)

    assert result.failed == 1
    job = conn.execute(
        "SELECT status, attempts FROM job_results WHERE stage = ? AND media_id = ?",
        (exifwrite.STAGE, media_id)).fetchone()
    assert tuple(job) == ("succeeded", 3)


def test_an_unreadable_mtime_after_the_write_is_a_mismatch(
        indexed, conn, monkeypatch):
    """Сбой `stat` после записи не выдаётся за сохранённое время (2026-10-26).

    Прежде вместо прочитанного значения подставлялось исходное, и проверка
    обещанного `-P` молча проходила, хотя ничего не проверила.
    """
    media_id = media_id_of(conn, "tagged.jpg")
    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня"})
    real_run, written = exifwrite._run, {"done": False}

    def run(*args, **kwargs):
        answer = real_run(*args, **kwargs)
        written["done"] = True
        return answer

    class RefusingStat:
        def __getattr__(self, name):
            return getattr(os, name)

        def stat(self, path, *args, **kwargs):
            if written["done"] and str(path).endswith("tagged.jpg"):
                raise PermissionError("отказ доступа")
            return os.stat(path, *args, **kwargs)

    monkeypatch.setattr(exifwrite, "_run", run)
    monkeypatch.setattr(exifwrite, "os", RefusingStat())
    result = exifwrite.apply(indexed, conn, plan)

    assert result.written == 0
    assert result.items[0]["status"] == exifwrite.STATUS_MISMATCHED
    assert "не прочитано" in result.items[0]["detail"]


def test_rollback_restores_the_previous_values_including_their_absence(
        indexed, conn, archive_dir):
    media_id = media_id_of(conn, "tagged.jpg")
    source = archive_dir / FOLDER / "tagged.jpg"
    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня"})
    assert "Artist" not in plan.items[0].tags_before

    result = exifwrite.apply(indexed, conn, plan)
    assert result.written == 1

    back = exifwrite.rollback(indexed, conn, result.batch_id)
    assert back.restored == 1 and back.ok

    record = read_tags(indexed, source, ("Artist",))
    # Тега не было — после отката его снова нет. «Поставить пусто» было бы
    # другим состоянием.
    assert exifwrite._tag_value(record, "Artist") is None
    batch = exifwrite.batch_of(conn, result.batch_id)
    assert batch["rolled_back_at"]


def test_a_write_interrupted_before_recording_is_still_rollbackable(
        indexed, conn, archive_dir, monkeypatch):
    """Гибель процесса после ExifTool, но до записи результата.

    Строки заводились только после файловой работы: пакет оставался `planned`
    без единого item'а, часть оригиналов была уже изменена, а `rollback`
    выбирал только `written` и отвечал «откатывать нечего»
    (FINDINGS, 2026-08-12).
    """
    media_id = media_id_of(conn, "tagged.jpg")
    source = archive_dir / FOLDER / "tagged.jpg"
    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня"})

    class Died(RuntimeError):
        pass

    def die(*args, **kwargs):
        raise Died("процесс прерван сразу после ExifTool")

    monkeypatch.setattr(exifwrite, "_verify_after", die)
    with pytest.raises(Died):
        exifwrite.apply(indexed, conn, plan)

    # Оригинал уже изменён, и база это знает — строкой `planned`.
    assert exifwrite._tag_value(read_tags(indexed, source, ("Artist",)),
                                "Artist") == "Аня"
    row = conn.execute("SELECT status, backup_path FROM exif_write_items "
                       "WHERE batch_id = ?", (plan_batch(conn),)).fetchone()
    assert row["status"] == exifwrite.STATUS_PLANNED and row["backup_path"]

    back = exifwrite.rollback(indexed, conn, plan_batch(conn))
    assert back.restored == 1
    assert exifwrite._tag_value(read_tags(indexed, source, ("Artist",)),
                                "Artist") is None


def test_rollback_refuses_a_different_size_at_the_exiftool_write(
        indexed, conn, archive_dir, monkeypatch):
    """Реплика может сменить файл уже после последней проверки удостоверения."""
    media_id = media_id_of(conn, "tagged.jpg")
    source = archive_dir / FOLDER / "tagged.jpg"
    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня"})
    batch = exifwrite.apply(indexed, conn, plan)
    replacement = source.read_bytes() + b"replica-version" * 17
    original_run = exifwrite._run

    def replace_then_run(*args, **kwargs):
        source.write_bytes(replacement)
        return original_run(*args, **kwargs)

    monkeypatch.setattr(exifwrite, "_run", replace_then_run)

    back = exifwrite.rollback(indexed, conn, batch.batch_id)

    assert source.read_bytes() == replacement
    assert back.restored == 0 and len(back.mismatched) == 1
    assert exifwrite.batch_of(conn, batch.batch_id)["rolled_back_at"] is None
    with pytest.raises(exifwrite.ExifWriteError, match="после попытки отката"):
        exifwrite.rollback(indexed, conn, batch.batch_id)
    assert source.read_bytes() == replacement


def plan_batch(conn) -> str:
    return conn.execute("SELECT batch_id FROM exif_write_batches "
                        "ORDER BY rowid DESC LIMIT 1").fetchone()["batch_id"]


def test_an_unverified_rollback_does_not_close_the_batch(indexed, conn,
                                                         monkeypatch):
    """ExifTool не тронул файл — пакет остаётся открытым, а строка `written`.

    Код возврата и вывод `_run` выбрасывались, сверки после отката не было
    вовсе: файл, пропущенный ExifTool (EBUSY/EACCES на CIFS), получал
    `rolled-back`, пакет — `rolled_back_at`, и повторить откат было уже нечем
    (FINDINGS, 2026-08-30).
    """
    media_id = media_id_of(conn, "tagged.jpg")
    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня"})
    result = exifwrite.apply(indexed, conn, plan)
    assert result.written == 1

    # Задание сформировано, но ExifTool до файла не дошёл: теги на месте.
    monkeypatch.setattr(exifwrite, "_run", lambda *args, **kwargs: (0, ""))
    back = exifwrite.rollback(indexed, conn, result.batch_id)

    assert back.restored == 0
    assert len(back.mismatched) == 1 and not back.ok
    batch = exifwrite.batch_of(conn, result.batch_id)
    assert batch["rolled_back_at"] is None, "частичный откат закрыл пакет"
    row = conn.execute("SELECT status, detail FROM exif_write_items "
                       "WHERE batch_id = ?", (result.batch_id,)).fetchone()
    assert row["status"] == exifwrite.STATUS_WRITTEN
    assert "откат не подтверждён" in row["detail"]

    # Повторный откат — штатный путь, и он не отвергается «уже откачен».
    monkeypatch.undo()
    again = exifwrite.rollback(indexed, conn, result.batch_id)
    assert again.restored == 1 and again.ok
    assert exifwrite.batch_of(conn, result.batch_id)["rolled_back_at"]


def test_rollback_restores_an_item_whose_write_was_only_partly_verified(
        indexed, conn, monkeypatch):
    plan = exifwrite.plan(indexed, conn, [media_id_of(conn, "tagged.jpg")],
                          kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня", "Copyright": "Пример"})
    run = exifwrite._run

    def partial_write(settings, args_path, **kwargs):
        lines = args_path.read_text(encoding="utf-8").splitlines()
        args_path.write_text("\n".join(line for line in lines
                                        if not line.startswith("-Copyright=")) + "\n",
                             encoding="utf-8")
        return run(settings, args_path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(exifwrite, "_run", partial_write)
        result = exifwrite.apply(indexed, conn, plan)
    [item] = exifwrite.items_of(conn, result.batch_id)
    assert item["status"] == exifwrite.STATUS_MISMATCHED
    assert item["sha256_after"] != item["sha256_before"]
    assert exifwrite.batch_of(conn, result.batch_id)["can_rollback"]

    back = exifwrite.rollback(indexed, conn, result.batch_id)
    assert back.restored == 1 and back.ok
    assert exifwrite.batch_of(conn, result.batch_id)["rolled_back_at"]


def test_rollback_reconciles_an_interruption_after_the_tool_wrote_tags(indexed, conn,
                                                                      monkeypatch):
    plan = exifwrite.plan(indexed, conn, [media_id_of(conn, "tagged.jpg")],
                          kind=exifwrite.KIND_TAGS, values={"Artist": "Аня"})
    result = exifwrite.apply(indexed, conn, plan)
    original_run = exifwrite._run

    def write_then_interrupt(*args, **kwargs):
        original_run(*args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(exifwrite, "_run", write_then_interrupt)
        with pytest.raises(KeyboardInterrupt):
            exifwrite.rollback(indexed, conn, result.batch_id)
    [item] = exifwrite.items_of(conn, result.batch_id)
    assert item["rollback_attempted_at"] and item["rollback_sha256"] is None

    def unexpected_write(*args, **kwargs):
        pytest.fail("файл уже откачен; достаточно сверки")

    monkeypatch.setattr(exifwrite, "_run", unexpected_write)
    assert exifwrite.rollback(indexed, conn, result.batch_id).restored == 1
    assert exifwrite.batch_of(conn, result.batch_id)["rolled_back_at"]


@pytest.mark.chaos
def test_exif_recovers_after_process_death_in_write_and_rollback(
        indexed, conn, archive_dir, project_dir):
    source = archive_dir / FOLDER / "tagged.jpg"
    media_id = media_id_of(conn, source.name)
    script = """
import os
import sys
from pathlib import Path
from photoorg import db, exifwrite, locking
from photoorg.config import load
root, step, identifier = sys.argv[1:]
config = load(Path(root) / 'config.toml', project_root=Path(root))
run = exifwrite._run
def interrupted(*args, **kwargs):
    status, output = run(*args, **kwargs)
    assert status == 0, output
    os._exit(79)
exifwrite._run = interrupted
with locking.WriterLock(config.storage.lock_file):
    handle = db.connect(config.storage.database)
    if step == 'apply':
        plan = exifwrite.plan(config, handle, [int(identifier)],
                              kind=exifwrite.KIND_TAGS, values={'Artist': 'fixture'})
        exifwrite.apply(config, handle, plan)
    else:
        exifwrite.rollback(config, handle, identifier)
"""
    run_crash_child(script, str(project_dir), "apply", str(media_id))
    assert exifwrite._tag_value(read_tags(indexed, source, ("Artist",)), "Artist") == "fixture"
    batch = plan_batch(conn)
    assert exifwrite.batch_of(conn, batch)["rolled_back_at"] is None

    run_crash_child(script, str(project_dir), "rollback", batch)
    assert exifwrite._tag_value(read_tags(indexed, source, ("Artist",)), "Artist") is None
    assert exifwrite.batch_of(conn, batch)["rolled_back_at"] is None
    assert exifwrite.rollback(indexed, conn, batch).ok
    assert exifwrite.batch_of(conn, batch)["rolled_back_at"]
    assert db.integrity(conn) == (True, [])


def test_partial_rollback_changes_bytes_and_remains_retryable(indexed, conn,
                                                            monkeypatch):
    media_id = media_id_of(conn, "tagged.jpg")
    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня", "Copyright": "Пример"})
    result = exifwrite.apply(indexed, conn, plan)
    run = exifwrite._run
    written_digest = conn.execute("SELECT sha256_after FROM exif_write_items "
                                  "WHERE batch_id = ?", (result.batch_id,)).fetchone()[0]

    def partial(settings, args_path, **kwargs):
        # ExifTool действительно меняет оригинал, но возвращает только один
        # прежний тег: повтор должен принять именно эти собственные байты.
        text = args_path.read_text(encoding="utf-8")
        args_path.write_text("\n".join(line for line in text.splitlines()
                                        if not line.startswith("-Copyright=")) + "\n",
                             encoding="utf-8")
        return run(settings, args_path, **kwargs)

    monkeypatch.setattr(exifwrite, "_run", partial)
    back = exifwrite.rollback(indexed, conn, result.batch_id)
    assert back.restored == 0 and len(back.mismatched) == 1
    row = conn.execute("SELECT * FROM exif_write_items WHERE batch_id = ?",
                       (result.batch_id,)).fetchone()
    assert row["sha256_after"] == written_digest
    assert row["rollback_sha256"] and row["rollback_sha256"] != written_digest
    assert row["rollback_attempted_at"]
    assert exifwrite.batch_of(conn, result.batch_id)["rolled_back_at"] is None

    target = Path(plan.items[0].path)
    partial_bytes = target.read_bytes()
    external_bytes = partial_bytes + b"external-edit"
    target.write_bytes(external_bytes)
    with pytest.raises(exifwrite.ExifWriteError, match="после попытки отката"):
        exifwrite.rollback(indexed, conn, result.batch_id)
    assert target.read_bytes() == external_bytes
    target.write_bytes(partial_bytes)

    monkeypatch.setattr(exifwrite, "_run", run)
    again = exifwrite.rollback(indexed, conn, result.batch_id)
    assert again.ok and again.restored == 1
    assert exifwrite.batch_of(conn, result.batch_id)["rolled_back_at"]


def test_exiftool_pairs_rollback_markers_with_the_right_files(
        config, tmp_path, exiftool_path, jpeg_factory):
    items = []
    for position in range(3):
        target = jpeg_factory(tmp_path / f"rollback-{position}.jpg")
        # Средний блок ExifTool пропускает по условию. Последний статус
        # «обновлён» не должен быть приписан ни первому, ни среднему блоку.
        items.append({"path": str(target),
                      "current_size": target.stat().st_size + (position == 1),
                      "tags_before": '{"Artist": "restored"}',
                      "tags_after": '{"Artist": "changed"}'})
    args_path = tmp_path / "rollback.args"
    args_path.write_text(exifwrite.render_rollback_args(items), encoding="utf-8")

    _, output = exifwrite._run(config, args_path, files=len(items))

    assert exifwrite._updated_targets(output) == {0, 2}, output


def test_a_file_unavailable_during_rollback_keeps_the_batch_open(indexed, conn,
                                                                 monkeypatch):
    """Файл, недоступный на откате, не закрывает пакет за остальными.

    `rolled_back_at` ставился при одном лишь отсутствии несверенных: файл,
    выпавший по EBUSY, оставался `written`, а повторный откат отвечал «уже
    откачен» (ревью 2026-10-04).
    """
    from photoorg import archivegate

    ids = [media_id_of(conn, name) for name in ("tagged.jpg", "no-date.jpg")]
    plan = exifwrite.plan(indexed, conn, ids, kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня"})
    result = exifwrite.apply(indexed, conn, plan)
    assert result.written == 2

    original = archivegate.Gate.digest

    def busy(self, rel_path, *args, **kwargs):
        if rel_path.lower().endswith("no-date.jpg"):
            raise PermissionError(13, "файл занят синхронизатором")
        return original(self, rel_path, *args, **kwargs)

    monkeypatch.setattr(archivegate.Gate, "digest", busy)
    back = exifwrite.rollback(indexed, conn, result.batch_id)
    assert back.restored == 1 and not back.ok
    assert "файл недоступен" in back.refused[0]["reason"]
    assert exifwrite.batch_of(conn, result.batch_id)["rolled_back_at"] is None

    # Файл освободился — повторный откат доделывает пакет и закрывает его.
    monkeypatch.undo()
    again = exifwrite.rollback(indexed, conn, result.batch_id)
    assert again.restored == 1 and again.ok
    assert exifwrite.batch_of(conn, result.batch_id)["rolled_back_at"]


def test_rollback_refuses_a_file_changed_after_the_write(indexed, conn,
                                                         archive_dir,
                                                         jpeg_factory):
    media_id = media_id_of(conn, "tagged.jpg")
    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня"})
    result = exifwrite.apply(indexed, conn, plan)
    assert result.written == 1

    jpeg_factory(archive_dir / FOLDER / "tagged.jpg", color=(9, 9, 9))

    with pytest.raises(exifwrite.ExifWriteError) as error:
        exifwrite.rollback(indexed, conn, result.batch_id)
    assert "изменился после записи" in str(error.value)


def test_the_batch_ceiling_holds_until_it_is_lifted_explicitly(indexed, conn):
    ids = [media_id_of(conn, name) for name in
           ("tagged.jpg", "no-date.jpg", "with-exif.jpg")]
    plan = exifwrite.plan(indexed, conn, ids, kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня"})
    object.__setattr__(indexed.trash, "batch_max", 1)
    with pytest.raises(exifwrite.ExifWriteError) as error:
        exifwrite.apply(indexed, conn, plan)
    assert "предел" in str(error.value)

    result = exifwrite.apply(indexed, conn, plan, force_large=True)
    assert result.written == len(plan.items)


# --- дата съёмки из времени файла -------------------------------------------

def test_date_from_mtime_is_two_steps_and_the_first_one_is_reversible(
        indexed, conn, archive_dir, project_dir):
    media_id = media_id_of(conn, "no-date.jpg")
    source = archive_dir / FOLDER / "no-date.jpg"

    rows = review.mtime_candidates(conn)
    assert any(row["id"] == media_id for row in rows)

    assert review.dates_from_mtime(conn, [media_id]) == 1
    conn.commit()
    effective = conn.execute(
        "SELECT effective_at FROM media_effective_dates WHERE media_id = ?",
        (media_id,)).fetchone()["effective_at"]
    assert effective

    # Первый шаг файла не касается: даты в EXIF по-прежнему нет.
    record = read_tags(indexed, source, ("DateTimeOriginal",))
    assert exifwrite._tag_value(record, "DateTimeOriginal") is None

    # Второй шаг — отдельный и явный.
    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_DATES)
    assert len(plan.items) == 1
    result = exifwrite.apply(indexed, conn, plan)
    assert result.written == 1, result.items

    record = read_tags(indexed, source, ("DateTimeOriginal",))
    assert exifwrite._tag_value(record, "DateTimeOriginal") == \
        exifwrite.exif_datetime(effective)

    # Коррекция в базе остаётся обратимой независимо от записи в файл.
    override = conn.execute(
        "SELECT id FROM date_overrides WHERE scope_value = ? AND revoked_at IS NULL",
        (str(media_id),)).fetchone()
    assert review.revoke_override(conn, override["id"]) == 1


def test_file_date_follows_the_shooting_date_and_is_a_separate_action(
        indexed, conn, archive_dir):
    media_id = media_id_of(conn, "with-exif.jpg")
    source = archive_dir / FOLDER / "with-exif.jpg"
    before_digest, _ = fileops.sha256_of(str(source))

    plan = exifwrite.plan(indexed, conn, [media_id],
                          kind=exifwrite.KIND_FILE_DATE)
    result = exifwrite.apply(indexed, conn, plan)
    assert result.written == 1, result.items

    # Содержимое не менялось: изменилось только время изменения файла.
    assert fileops.sha256_of(str(source))[0] == before_digest
    stamp = time.localtime(os.stat(source).st_mtime)
    assert (stamp.tm_year, stamp.tm_mon, stamp.tm_mday) == (2020, 7, 4)

    with pytest.raises(exifwrite.ExifWriteError) as error:
        exifwrite.rollback(indexed, conn, result.batch_id)
    assert "не поддерживается" in str(error.value)


def test_file_date_refuses_a_frame_without_a_shooting_date_in_the_file(
        indexed, conn):
    """Запись копирует `DateTimeOriginal` файла — без тега ей не по чему ставить.

    План пропускал кадр по одной `effective_at` (у `no-date.jpg` она из mtime),
    и отказ всплывал сверкой уже после копии оригинала (ревью 2026-10-26).
    """
    media_id = media_id_of(conn, "no-date.jpg")
    assert conn.execute("SELECT effective_at FROM media_effective_dates "
                        "WHERE media_id = ?", (media_id,)).fetchone()["effective_at"]

    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_FILE_DATE)

    assert not plan.items
    assert "нет DateTimeOriginal" in plan.refused[0].reason


# --- предпросмотр в XMP -----------------------------------------------------

@pytest.mark.parametrize("percent", [False, True])
def test_sidecar_preview_does_not_touch_the_original(indexed, conn, archive_dir, percent):
    media_id = media_id_of(conn, "tagged.jpg")
    source = archive_dir / FOLDER / "tagged.jpg"
    before_digest, _ = fileops.sha256_of(str(source))

    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня"})
    if percent:
        directory = source.parent / "100%done"
        directory.mkdir()
        renamed = directory / "photo_%f.jpg"
        source.rename(renamed)
        source = renamed
        plan.items[0].path = str(source)
        plan.items[0].rel_path = f"{FOLDER}\\100%done\\photo_%f.jpg"
        indexed = replace(indexed, storage=replace(
            indexed.storage, exports=indexed.storage.exports / "exports%f"))
    target = exifwrite.sidecars(indexed, plan)

    sidecars = sorted(target.glob("*.xmp"))
    assert sidecars, "предпросмотр не создан"
    assert "Аня" in sidecars[0].read_text(encoding="utf-8")
    assert fileops.sha256_of(str(source))[0] == before_digest


# --- командная строка -------------------------------------------------------

def test_cli_refuses_to_write_without_yes(indexed, conn, project_dir):
    media_id = media_id_of(conn, "tagged.jpg")
    code = run_cli(project_dir, "exif", "write", "--media", str(media_id),
                   "--tag", "Artist=Аня")
    assert code == cli.EXIT_ERROR
    assert not exifwrite.batches(conn)


def test_cli_writes_and_lists_the_batch(indexed, conn, project_dir, capsys):
    media_id = media_id_of(conn, "tagged.jpg")
    assert run_cli(project_dir, "exif", "preview", "--media", str(media_id),
                   "--tag", "Artist=Аня") == cli.EXIT_OK
    assert not exifwrite.batches(conn), "предпросмотр ничего не записывает"

    assert run_cli(project_dir, "exif", "write", "--media", str(media_id),
                   "--tag", "Artist=Аня", "--yes") == cli.EXIT_OK
    batches = exifwrite.batches(conn)
    assert len(batches) == 1 and batches[0]["written"] == 1
    capsys.readouterr()
    assert run_cli(project_dir, "exif", "list") == cli.EXIT_OK
    shown_id = capsys.readouterr().out.splitlines()[1].split()[0]
    assert shown_id == batches[0]["batch_id"]
    assert run_cli(project_dir, "exif", "list", "--batch", shown_id) == cli.EXIT_OK
    assert "tagged.jpg" in capsys.readouterr().out
    assert run_cli(project_dir, "exif", "list", "--batch", shown_id[:8]) == cli.EXIT_ERROR
    assert f"Пакета {shown_id[:8]} нет" in capsys.readouterr().err
    assert run_cli(project_dir, "exif", "rollback", "--batch", shown_id) == cli.EXIT_OK


def test_cli_deletes_only_an_explicit_tag_and_restores_it_with_a_multiline_caption(
        indexed, conn, project_dir, archive_dir, capsys):
    photo = archive_dir / FOLDER / "tagged.jpg"
    caption = project_dir / "caption.txt"
    caption.write_bytes(b"first line\nsecond line")
    seed = project_dir / "caption.args"
    seed.write_text("\n".join([
        "-charset", "filename=UTF8", "-overwrite_original_in_place",
        "-Artist=Original", f"-ImageDescription<={caption}", str(photo), "-execute",
    ]) + "\n", encoding="utf-8", newline="\n")
    code, output = exifwrite._run(indexed, seed)
    assert code == 0 and "image files updated" in output
    tagged = ["--media", str(media_id_of(conn, "tagged.jpg")), "--yes"]
    before = photo.read_bytes()
    assert run_cli(project_dir, "exif", "write", *tagged, "--tag", "Artist") == cli.EXIT_ERROR
    assert "ИМЯ=ЗНАЧЕНИЕ" in capsys.readouterr().err
    assert photo.read_bytes() == before

    assert run_cli(project_dir, "exif", "write", *tagged, "--tag", "Artist=") == cli.EXIT_OK
    batch = exifwrite.batches(conn)[0]
    assert exifwrite._tag_value(read_tags(indexed, photo, ("Artist",)), "Artist") is None
    assert run_cli(project_dir, "exif", "rollback", "--batch", batch["batch_id"]) == cli.EXIT_OK
    record = read_tags(indexed, photo, ("Artist", "ImageDescription"))
    assert exifwrite._tag_value(record, "Artist") == "Original"
    assert exifwrite._tag_value(record, "ImageDescription") == "first line\nsecond line"


# --- страницы ---------------------------------------------------------------

@pytest.fixture
def client(indexed, conn):
    conn.commit()
    for server in serve(indexed):
        session = Client(server)
        session.login()
        yield session


def test_web_write_is_two_pages_and_the_first_one_writes_nothing(
        client, conn, indexed, archive_dir, monkeypatch):
    media_id = media_id_of(conn, "tagged.jpg")
    source = archive_dir / FOLDER / "tagged.jpg"
    before_digest, _ = fileops.sha256_of(str(source))

    status, _, payload = client.post("/exif/plan", {
        "media": [str(media_id)], "kind": "tags", "tag_Artist": "Аня"})
    assert status == 200
    text = payload.decode("utf-8")
    assert "Записать в оригиналы" in text and "нет тега" in text
    signature = re.search(rb'name="preview_signature" value="([a-f0-9]+)"', payload)[1].decode()
    assert fileops.sha256_of(str(source))[0] == before_digest

    # Без отметки согласия запись отклоняется.
    status, _, _ = client.post("/exif/write", {
        "media": [str(media_id)], "kind": "tags",
        "payload": json.dumps({"Artist": "Аня"})})
    assert status == 400

    render_page = actions.page

    def unlocked_page(*args, **kwargs):
        assert not locking.is_locked(indexed.storage.lock_file)
        return render_page(*args, **kwargs)

    monkeypatch.setattr(actions, "page", unlocked_page)
    status, _, updated_plan = client.post("/exif/write", {
        "media": [str(media_id)], "kind": "tags", "understood": "1",
        "payload": json.dumps({"Artist": "Борис"}), "preview_signature": signature})
    assert status == 200 and "План записи изменился" in updated_plan.decode()
    assert fileops.sha256_of(str(source))[0] == before_digest

    status, _, _ = client.post("/exif/write", {
        "media": [str(media_id)], "kind": "tags", "understood": "1",
        "payload": json.dumps({"Artist": "Аня"}), "preview_signature": signature})
    assert status == 303
    record = read_tags(indexed, source, ("Artist",))
    assert exifwrite._tag_value(record, "Artist") == "Аня"

    status, _, payload = client.get("/exif")
    assert status == 200 and "Вернуть прежние значения" in payload.decode("utf-8")


def test_a_payload_that_is_not_an_object_is_a_form_error(tmp_path, archive_dir,
                                                         make_config):
    """Поле `payload` — JSON-объект тегов; всё остальное есть испорченная форма.

    Список, строка и число разбор JSON проходили и падали уже в `plan()` на
    `dict(values)` — пятисотой ошибкой с трассировкой в журнале, хотя правило
    разбора у интерфейса одно: значение от клиента либо проходит проверку
    формы, либо отклоняется ею (FINDINGS, 2026-10-10).

    Пятьдесят тысяч открывающих скобок — тот же отказ, а не третий путь к 500:
    в предел тела они укладываются и закодированными, а разбор отвечает на них
    `RecursionError`, который `ValueError` не наследует.

    ExifTool здесь не нужен: отказ обязан прийти раньше плана, поэтому архив —
    одна строка в базе, без сканирования и без файла.
    """
    root = tmp_path / "bare"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root, trash_path=tmp_path / "trash")
    settings = load(root / "config.toml", project_root=root)
    for path in writable_dirs(settings):
        path.mkdir(parents=True, exist_ok=True)
    handle = db.connect(settings.storage.database)
    try:
        db.apply_migrations(handle)
        handle.execute(
            "INSERT INTO archive_roots (unc_path, read_only, created_at) "
            "VALUES ('\\\\\\\\host\\\\share', 1, '2026-10-10T00:00:00+00:00')")
        media_id = handle.execute(
            "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
            "state, format, first_seen_at) VALUES (1, 'a.jpg', 'a.jpg', 1000, "
            "'indexed', 'jpeg', '2026-10-10T00:00:00+00:00')").lastrowid
        handle.commit()

        for server in serve(settings):
            session = Client(server)
            session.login()
            for broken in ("[1, 2]", '"Artist"', "7", "[" * 50_000):
                status, _, _ = session.post("/exif/write", {
                    "media": [str(media_id)], "kind": "tags", "understood": "1",
                    "payload": broken})
                assert status == 400, broken[:20]
        assert exifwrite.batches(handle) == []
    finally:
        handle.close()


def test_the_planned_payload_survives_the_html_attribute(client, conn):
    """Проверяется значение в DOM, а не исходная разметка.

    `tojson` экранирует `<`, `>` и `&`, но не кавычки, а payload стоял внутри
    двойного HTML-атрибута: собственные кавычки JSON закрывали атрибут, и до
    записи EXIF доезжала одна фигурная скобка (FINDINGS, 2026-08-12). В
    исходном тексте страницы это видно не было — только в разобранном DOM.
    """
    from html.parser import HTMLParser  # noqa: PLC0415

    media_id = media_id_of(conn, "tagged.jpg")
    _, _, payload = client.post("/exif/plan", {
        "media": [str(media_id)], "kind": "tags",
        "tag_Artist": 'Аня "Фотограф" & сын'})

    found: list[str] = []

    class Fields(HTMLParser):
        def handle_starttag(self, tag, attrs):
            values = dict(attrs)
            if tag == "input" and values.get("name") == "payload":
                found.append(values.get("value") or "")

    Fields().feed(payload.decode("utf-8"))
    assert found, "поля payload на странице нет вовсе"
    assert json.loads(found[0]) == {"Artist": 'Аня "Фотограф" & сын'}


def test_web_editor_opens_before_the_diff(client, conn):
    media_id = media_id_of(conn, "tagged.jpg")
    status, _, payload = client.post("/exif/plan", {
        "media": [str(media_id)], "kind": "tags"})
    assert status == 200
    assert "Редактор EXIF" in payload.decode("utf-8")


def test_web_exif_journal_shows_partial_rollback_and_open_plans(client, indexed, conn, monkeypatch):
    media_id = media_id_of(conn, "tagged.jpg")
    plan = exifwrite.plan(indexed, conn, [media_id], kind=exifwrite.KIND_TAGS,
                          values={"Artist": "Аня"})
    batch = exifwrite.apply(indexed, conn, plan)
    status, _, interrupted = client.get(f"/exif?batch={batch.batch_id}")
    assert status == 200 and "Проверить и вернуть прежние значения" in interrupted.decode("utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(exifwrite, "_run", lambda *args, **kwargs: (0, ""))
        status, _, payload = client.post("/exif/rollback", {"batch": batch.batch_id})
    text = payload.decode("utf-8")
    assert status == 409 and "tagged.jpg" in text and "Осталось проверить: 1" in text
    body = client.get(f"/exif?batch={batch.batch_id}&failures=1")[2].decode("utf-8")
    assert "откат не подтверждён" in body
    assert client.post("/exif/rollback", {"batch": batch.batch_id})[0] == 303

    conn.execute("UPDATE exif_write_batches SET status='planned', written=0, rolled_back_at=NULL "
                 "WHERE batch_id=?", (batch.batch_id,))
    conn.execute("UPDATE exif_write_items SET status='planned' WHERE batch_id=?", (batch.batch_id,))
    conn.commit()
    body = client.get(f"/exif?batch={batch.batch_id}")[2].decode("utf-8")
    assert "запись прервана" in body and "Проверить и вернуть прежние значения" in body
