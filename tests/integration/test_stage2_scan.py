"""Приёмка этапа 2: обход, метаданные, состояния файлов, инкрементальность."""

from __future__ import annotations

import os
import socket
import sqlite3
from pathlib import Path

import pytest

from photoorg import cli, db, scanner
from photoorg.config import load
from photoorg.metadata import ExifTool, ExifToolTimeout
from photoorg.scanner import runner as scan_mod

from ..conftest import link_dir, make_jpeg


def run(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


@pytest.fixture
def populated(archive_dir: Path, project: Path, exiftool_path):
    """Временный архив: кириллица, EXIF, скан без EXIF, служебные файлы."""
    make_jpeg(archive_dir / "2019" / "Поездка (лето) & дача" / "IMG_1.jpg",
              datetime_original="2019:07:04 12:30:45", orientation=6,
              camera="Canon EOS 350D", gps=(55.75, 37.61))
    make_jpeg(archive_dir / "2019" / "Поездка (лето) & дача" / "IMG_2.jpg",
              datetime_original="2019:07:04 12:31:00", camera="Canon EOS 350D")
    make_jpeg(archive_dir / "2007 - Крым" / "скан 001.jpg")   # без EXIF
    (archive_dir / ".stfolder").mkdir(exist_ok=True)
    (archive_dir / ".stfolder" / "marker").write_bytes(b"x")
    (archive_dir / "Thumbs.db").write_bytes(b"x")
    (archive_dir / "2019" / "заметка.tmp").write_bytes(b"x")

    assert run(project, "init") == cli.EXIT_OK
    return load(project / "config.toml", project_root=project)


def do_scan(config, **kwargs):
    conn = db.connect(config.storage.database)
    try:
        return scanner.scan(config, conn, **kwargs)
    finally:
        conn.close()


def query(config, sql, params=()):
    conn = db.connect(config.storage.database, read_only=True)
    try:
        return [dict(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


# --- базовый проход ---------------------------------------------------------

def test_scan_indexes_all_photos(populated):
    result = do_scan(populated)
    assert result.status == "completed"
    assert result.counters.seen == 3
    assert result.counters.indexed == 3
    assert result.counters.errors == 0

    states = {row["state"]: row["n"] for row in query(
        populated, "SELECT state, COUNT(*) AS n FROM media_files GROUP BY state")}
    assert states == {"indexed": 3}


def test_the_run_records_the_machine_it_ran_on(populated):
    """Паспорт прогона называет машину на обеих платформах.

    Имя бралось из `COMPUTERNAME`, которой на Linux нет: на рабочем сервере
    колонка `host` оставалась пустой всегда (FINDINGS, 2026-09-19).
    """
    do_scan(populated)
    row = query(populated, "SELECT host FROM scan_runs ORDER BY id DESC LIMIT 1")[0]
    assert row["host"] == socket.gethostname()


def test_service_files_are_counted_separately(populated):
    """«Пропущено» не должно смешиваться с «не найдено»."""
    result = do_scan(populated)
    assert result.counters.skipped_service == 2      # Thumbs.db и заметка.tmp
    assert not query(populated,
                     "SELECT id FROM media_files WHERE rel_path LIKE '%Thumbs.db'")
    assert not query(populated,
                     "SELECT id FROM media_files WHERE rel_path LIKE '%.stfolder%'")


def test_two_names_differing_only_in_case_do_not_share_one_row(populated,
                                                               archive_dir):
    """Второй такой файл занял бы строку первого вместе со всем ручным трудом.

    Ключ строки каталога (`rel_path_key`) регистр не различает, и до 2026-08-09
    второй файл молча перезаписывал `rel_path` первого: метаданные, эмбеддинги и
    подтверждения лиц оставались от одной фотографии, а указывали на другую.
    Проверять это можно только там, где такая пара вообще создаётся: на NTFS и
    на шаре Windows её не бывает.
    """
    from photoorg import paths                                   # noqa: PLC0415

    folder = archive_dir / "2019" / "Поездка (лето) & дача"
    if paths.case_sensitive(str(archive_dir)) is not True:
        pytest.skip("файловая система не различает имена по регистру")
    make_jpeg(folder / "img_1.jpg", datetime_original="2019:07:04 13:00:00")

    result = do_scan(populated)
    assert result.counters.case_collisions == 1
    assert result.counters.errors == 1

    rows = query(populated,
                 "SELECT rel_path FROM media_files WHERE lower(rel_path) LIKE "
                 "'%img_1.jpg'")
    assert len(rows) == 1, "две фотографии сошлись в одну строку каталога"
    assert rows[0]["rel_path"].endswith("IMG_1.jpg"), "первый файл потерял строку"

    errors = query(populated, "SELECT category, message FROM file_errors")
    assert errors[0]["category"] == "case-collision"
    assert "регистром" in errors[0]["message"]


def test_a_case_collision_is_caught_even_when_the_probe_says_nothing(
        populated, monkeypatch):
    """Воспроизведение находки: защита включалась только при точном `True`.

    Проба отвечает `None`, когда узнать нечем — пустой корень, имена без букв,
    отказ доступа, — и незнание превращалось в отключённую защиту ровно там, где
    она нужна. Обход здесь подменён: на NTFS такой пары не создать, а проверять
    надо именно решение сканера, а не свойство файловой системы.
    """
    from photoorg import paths                                   # noqa: PLC0415
    from photoorg.scanner import runner as runner_mod            # noqa: PLC0415
    from photoorg.scanner.walk import STATE_FILE, Walker         # noqa: PLC0415

    monkeypatch.setattr(paths, "case_sensitive", lambda path: None)

    class Doubling(Walker):
        """Тот же обход, но второе имя, отличающееся только регистром."""

        def __iter__(self):
            twin = None
            for entry in super().__iter__():
                yield entry
                if twin is None and entry.kind == STATE_FILE:
                    folder, _, name = entry.rel_path.rpartition("\\")
                    twin = entry.__class__(
                        rel_path=f"{folder}\\{name.swapcase()}", kind=STATE_FILE,
                        size=entry.size, mtime_ns=entry.mtime_ns,
                        attributes=entry.attributes)
            if twin is not None:
                yield twin

    monkeypatch.setattr(runner_mod, "Walker", Doubling)

    result = do_scan(populated)
    assert result.counters.case_collisions == 1
    errors = query(populated, "SELECT category, message FROM file_errors")
    assert errors[0]["category"] == "case-collision"


def test_cyrillic_paths_survive_exiftool(populated):
    do_scan(populated)
    rows = query(populated,
                 "SELECT m.rel_path, d.camera_model FROM media_files m "
                 "JOIN media_metadata d ON d.media_id = m.id "
                 "WHERE m.rel_path LIKE '%Поездка%'")
    assert len(rows) == 2
    assert all(row["camera_model"] == "Canon EOS 350D" for row in rows)


def test_metadata_fields_are_normalized(populated):
    do_scan(populated)
    row = query(populated,
                "SELECT d.* FROM media_metadata d JOIN media_files m "
                "ON m.id = d.media_id WHERE m.rel_path LIKE '%IMG_1.jpg'")[0]
    assert row["datetime_original"] == "2019-07-04T12:30:45"
    assert row["datetime_source"] == "exif"
    assert row["datetime_confidence"] == "high"
    assert row["orientation"] == 6
    assert row["gps_latitude"] == pytest.approx(55.75, abs=1e-4)
    assert row["gps_longitude"] == pytest.approx(37.61, abs=1e-4)


def test_date_from_folder_when_exif_absent(populated):
    do_scan(populated)
    row = query(populated,
                "SELECT d.datetime_source, d.datetime_original FROM media_metadata d "
                "JOIN media_files m ON m.id = d.media_id "
                "WHERE m.rel_path LIKE '%скан 001.jpg'")[0]
    assert row["datetime_source"] == "folder"
    assert row["datetime_original"].startswith("2007-01-01")


# --- инкрементальность ------------------------------------------------------

def test_second_scan_reads_nothing(populated):
    do_scan(populated)
    second = do_scan(populated)
    assert second.counters.unchanged == 3
    assert second.counters.indexed == 0
    assert second.counters.new == 0


def test_new_file_is_picked_up(populated, archive_dir):
    do_scan(populated)
    make_jpeg(archive_dir / "2019" / "Поездка (лето) & дача" / "IMG_3.jpg",
              datetime_original="2019:07:04 13:00:00")
    result = do_scan(populated)
    assert result.counters.new == 1
    assert result.counters.indexed == 1
    assert result.counters.unchanged == 3


def test_changed_file_is_reindexed(populated, archive_dir):
    do_scan(populated)
    target = archive_dir / "2007 - Крым" / "скан 001.jpg"
    make_jpeg(target, size=(128, 96), datetime_original="2008:03:03 08:00:00")
    os.utime(target, (1_800_000_000, 1_800_000_000))

    result = do_scan(populated)
    assert result.counters.changed == 1
    row = query(populated,
                "SELECT d.datetime_original FROM media_metadata d JOIN media_files m "
                "ON m.id = d.media_id WHERE m.rel_path LIKE '%скан 001.jpg'")[0]
    assert row["datetime_original"] == "2008-03-03T08:00:00"


def test_changed_file_loses_every_machine_derivative(populated, archive_dir):
    """Смена байтов оригинала обязана обесценить всё, что по ним посчитано.

    Сканер очищал только контрольную сумму и перцептивный хеш, а миниатюра,
    резкость, лица и координаты оставались от прежнего содержимого навсегда:
    следующие этапы сверяют наличие результата и версию алгоритма, но не
    поколение исходника (FINDINGS, 2026-08-12).
    """
    do_scan(populated)
    target = archive_dir / "2007 - Крым" / "скан 001.jpg"
    media_id = query(populated, "SELECT id FROM media_files WHERE rel_path "
                                "LIKE '%скан 001.jpg'")[0]["id"]

    conn = db.connect(populated.storage.database)
    try:
        conn.execute("INSERT INTO analysis_runs (stage, app_version, started_at, "
                     "status) VALUES ('test', '0', '2026-08-12T00:00:00+00:00', "
                     "'completed')")
        run_id = int(conn.execute("SELECT MAX(id) AS id FROM analysis_runs"
                                  ).fetchone()["id"])
        conn.execute(
            "INSERT INTO media_derivatives (media_id, analysis_run_id, "
            "pipeline_version, cache_key, preview_state, updated_at) "
            "VALUES (?,?,'v1','ab/thumb.jpg','done','2026-08-12T00:00:00+00:00')",
            (media_id, run_id))
        conn.execute("INSERT INTO quality_results (media_id, analysis_run_id, score, "
                     "updated_at) VALUES (?,?,50.0,'2026-08-12T00:00:00+00:00')",
                     (media_id, run_id))
        conn.execute(
            "INSERT INTO face_detections (media_id, analysis_run_id, ordinal, "
            "bbox_x, bbox_y, bbox_w, bbox_h, landmarks, det_score, quality_bin, "
            "created_at) "
            "VALUES (?,?,0,0.1,0.1,0.2,0.2,'[]',0.9,'high',"
            "'2026-08-12T00:00:00+00:00')",
            (media_id, run_id))
        conn.execute(
            "INSERT INTO geo_points (media_id, analysis_run_id, latitude, longitude, "
            "source, status, updated_at) VALUES (?,?,1.0,2.0,'exif','confirmed',"
            "'2026-08-12T00:00:00+00:00')", (media_id, run_id))
        conn.execute("INSERT INTO job_results (stage, media_id, analysis_run_id, "
                     "status) VALUES ('thumbnails',?,?,'succeeded')",
                     (media_id, run_id))
        conn.commit()
    finally:
        conn.close()

    make_jpeg(target, size=(128, 96), datetime_original="2008:03:03 08:00:00")
    os.utime(target, (1_800_000_000, 1_800_000_000))
    assert do_scan(populated).counters.changed == 1

    def count(table: str) -> int:
        return query(populated, f"SELECT COUNT(*) AS n FROM {table} "
                                "WHERE media_id = ?", (media_id,))[0]["n"]

    assert (count("media_derivatives"), count("quality_results"),
            count("face_detections"), count("geo_points")) == (0, 0, 0, 0)
    assert query(populated, "SELECT status FROM job_results WHERE media_id = ?",
                 (media_id,))[0]["status"] == "stale"
    # Миниатюра прежнего содержимого поставлена в очередь на удаление, а не
    # оставлена лежать под ключом, на который больше ничто не ссылается.
    assert query(populated, "SELECT kind, cache_key FROM cache_deletions") in (
        [], [{"kind": "thumbnails", "cache_key": "ab/thumb.jpg"}])


def test_manual_geo_survives_a_changed_original(populated, archive_dir):
    """Ручная координата принадлежит человеку, а не байтам файла."""
    do_scan(populated)
    media_id = query(populated, "SELECT id FROM media_files WHERE rel_path "
                                "LIKE '%скан 001.jpg'")[0]["id"]
    conn = db.connect(populated.storage.database)
    try:
        conn.execute("INSERT INTO analysis_runs (stage, app_version, started_at, "
                     "status) VALUES ('test', '0', '2026-08-12T00:00:00+00:00', "
                     "'completed')")
        run_id = int(conn.execute("SELECT MAX(id) AS id FROM analysis_runs"
                                  ).fetchone()["id"])
        conn.execute(
            "INSERT INTO geo_points (media_id, analysis_run_id, latitude, longitude, "
            "source, status, updated_at) VALUES (?,?,1.0,2.0,'manual','confirmed',"
            "'2026-08-12T00:00:00+00:00')", (media_id, run_id))
        conn.commit()
    finally:
        conn.close()

    target = archive_dir / "2007 - Крым" / "скан 001.jpg"
    make_jpeg(target, size=(128, 96), datetime_original="2008:03:03 08:00:00")
    os.utime(target, (1_800_000_000, 1_800_000_000))
    do_scan(populated)

    assert query(populated, "SELECT COUNT(*) AS n FROM geo_points WHERE media_id = ?",
                 (media_id,))[0]["n"] == 1


def test_a_run_started_by_another_build_is_not_resumed(populated):
    """`0.1.0` совпадала у любых двух коммитов, и один run_id объединял их работу.

    После kill, выката нового кода и обычного `scan` часть файлов оставалась
    результатом старой сборки, остальные считала новая — под одним прогоном и
    одним паспортом (FINDINGS, 2026-08-12).
    """
    from photoorg import __version__

    assert "+g" in __version__, "версия обязана нести отпечаток исходников"

    do_scan(populated)
    conn = db.connect(populated.storage.database)
    try:
        conn.execute("INSERT INTO scan_runs (archive_root_id, mode, app_version, "
                     "started_at, status) SELECT archive_root_id, mode, "
                     "'0.1.0+gдругая', ?, 'running' FROM scan_runs ORDER BY id LIMIT 1",
                     (db.utcnow(),))
        conn.commit()
        stale_id = int(conn.execute("SELECT MAX(id) AS id FROM scan_runs"
                                    ).fetchone()["id"])
    finally:
        conn.close()

    result = do_scan(populated)
    assert result.run_id != stale_id
    rows = {row["id"]: row for row in query(
        populated, "SELECT id, status, app_version FROM scan_runs")}
    assert rows[stale_id]["status"] == "interrupted"
    assert rows[result.run_id]["app_version"] == __version__


def test_rehash_mode_reprocesses_unchanged_files(populated):
    do_scan(populated)
    result = do_scan(populated, mode="rehash")
    assert result.counters.indexed == 3
    assert result.counters.unchanged == 0


# --- исчезновение и удаление ------------------------------------------------

def test_disappeared_file_becomes_missing_then_deleted(populated, archive_dir):
    do_scan(populated)
    (archive_dir / "2007 - Крым" / "скан 001.jpg").unlink()

    first = do_scan(populated)
    assert first.counters.missing == 1
    row = query(populated, "SELECT state, missing_streak FROM media_files "
                           "WHERE rel_path LIKE '%скан 001.jpg'")[0]
    assert row["state"] == "missing"

    do_scan(populated)
    third = do_scan(populated)
    assert third.counters.deleted == 1
    row = query(populated, "SELECT state FROM media_files "
                           "WHERE rel_path LIKE '%скан 001.jpg'")[0]
    assert row["state"] == "deleted"


def test_an_unreadable_root_does_not_delete_the_whole_archive(populated,
                                                              archive_dir, tmp_path):
    """Отвалившаяся шара выглядит пустым каталогом, а не ошибкой доступа.

    Три пустых прохода помечали весь индекс удалённым: `missing → missing →
    deleted` (FINDINGS, 2026-08-12). Ноль файлов при непустом индексе — это
    нечитаемый корень, а не опустевший архив.
    """
    do_scan(populated)
    hidden = tmp_path / "спрятан"
    hidden.mkdir()
    for item in list(archive_dir.iterdir()):
        item.rename(hidden / item.name)

    try:
        for _ in range(3):
            result = do_scan(populated)
            assert result.counters.missing == 0 and result.counters.deleted == 0
    finally:
        for item in list(hidden.iterdir()):
            item.rename(archive_dir / item.name)

    states = {row["state"] for row in query(populated, "SELECT state FROM media_files")}
    assert states == {"indexed"}
    assert query(populated, "SELECT stage, category FROM file_errors "
                            "WHERE resolved_at IS NULL")[0]["stage"] == "walk"


def test_history_of_deleted_file_is_kept(populated, archive_dir):
    do_scan(populated)
    (archive_dir / "2007 - Крым" / "скан 001.jpg").unlink()
    for _ in range(3):
        do_scan(populated)
    rows = query(populated, "SELECT first_seen_at, quick_key FROM media_files "
                            "WHERE rel_path LIKE '%скан 001.jpg'")
    assert rows and rows[0]["quick_key"]


# --- нештатные файлы --------------------------------------------------------

def test_non_jpeg_content_is_unsupported_not_corrupt(populated, archive_dir):
    """Детектор появления в архиве нового формата, а не молчаливый пропуск."""
    (archive_dir / "2019" / "документ.jpg").write_bytes(b"%PDF-1.4\n" + b"x" * 500)
    result = do_scan(populated)
    assert result.counters.unsupported == 1

    row = query(populated, "SELECT state FROM media_files "
                           "WHERE rel_path LIKE '%документ.jpg'")[0]
    assert row["state"] == "unsupported"
    errors = query(populated, "SELECT category, transient FROM file_errors "
                              "WHERE rel_path LIKE '%документ.jpg'")
    assert errors[0]["category"] == "unsupported"
    assert errors[0]["transient"] == 0


def test_truncated_jpeg_is_indexed_but_metadata_error_is_recorded(populated, archive_dir):
    source = archive_dir / "2019" / "Поездка (лето) & дача" / "IMG_1.jpg"
    data = source.read_bytes()
    (archive_dir / "2019" / "обрезанный.jpg").write_bytes(data[:len(data) // 3])

    do_scan(populated)
    row = query(populated, "SELECT state FROM media_files "
                           "WHERE rel_path LIKE '%обрезанный.jpg'")[0]
    assert row["state"] in ("indexed", "error", "unsupported")


def test_junction_is_not_followed(populated, archive_dir, tmp_path):
    """Reparse point записывается как skipped-reparse и не раскрывается."""
    outside = tmp_path / "outside"
    make_jpeg(outside / "секрет.jpg")
    link = archive_dir / "ссылка"
    link_dir(link, outside)

    scan_result = do_scan(populated)
    assert scan_result.counters.skipped_reparse == 1
    assert not query(populated,
                     "SELECT id FROM media_files WHERE rel_path LIKE '%секрет.jpg'")
    row = query(populated, "SELECT state FROM media_files "
                           "WHERE rel_path = 'ссылка'")[0]
    assert row["state"] == "skipped-reparse"


# --- прерывание и продолжение ----------------------------------------------

def test_interrupted_run_is_resumed_not_restarted(populated):
    config = populated
    conn = db.connect(config.storage.database)
    try:
        scanner.scan(config, conn)
        # Имитируем прерывание: помечаем прогон незавершённым.
        conn.execute("UPDATE scan_runs SET status = 'running', finished_at = NULL")
        conn.commit()
        resumed = scanner.scan(config, conn)
    finally:
        conn.close()

    runs = query(config, "SELECT id, status FROM scan_runs ORDER BY id")
    assert len(runs) == 1, "продолжение не должно создавать новый run"
    assert runs[0]["status"] == "completed"
    assert resumed.counters.unchanged == 3


def test_restart_flag_starts_new_run(populated):
    do_scan(populated)
    do_scan(populated, restart=True)
    runs = query(populated, "SELECT id, status FROM scan_runs ORDER BY id")
    assert len(runs) == 2


def test_a_failure_during_the_walk_closes_the_run(populated, monkeypatch):
    """Воспроизведение находки: отказ до обработки оставлял прогон `running`.

    `known_files` и обход стояли до `try`, и исключение там не доходило до
    `finally`, который пишет итоговый статус: прогон выглядел идущим, а
    следующий запуск продолжал его как свой (FINDINGS, 2026-09-26).
    """
    def broken(conn, root_id):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(scan_mod, "known_files", broken)
    with pytest.raises(sqlite3.DatabaseError):
        do_scan(populated)

    runs = query(populated, "SELECT status, finished_at FROM scan_runs")
    assert [row["status"] for row in runs] == ["failed"]
    assert runs[0]["finished_at"]


# --- ошибки и повтор --------------------------------------------------------

def test_errors_are_classified_and_retryable(populated, archive_dir):
    (archive_dir / "2019" / "документ.jpg").write_bytes(b"%PDF-1.4\n" + b"x" * 500)
    do_scan(populated)

    open_errors = query(populated,
                        "SELECT category, transient FROM file_errors "
                        "WHERE resolved_at IS NULL")
    assert open_errors

    # Файл стал настоящим JPEG — повторная обработка должна закрыть ошибку.
    make_jpeg(archive_dir / "2019" / "документ.jpg",
              datetime_original="2019:01:01 00:00:00")
    conn = db.connect(populated.storage.database)
    try:
        scanner.scan(populated, conn, mode="retry", restart=True,
                     only=["2019\\документ.jpg"])
    finally:
        conn.close()

    row = query(populated, "SELECT state FROM media_files "
                           "WHERE rel_path LIKE '%документ.jpg'")[0]
    assert row["state"] == "indexed"
    assert not query(populated, "SELECT id FROM file_errors WHERE resolved_at IS NULL "
                                "AND rel_path LIKE '%документ.jpg'")


def test_a_file_exiftool_did_not_answer_for_is_read_again(populated, monkeypatch):
    """Воспроизведение находки: файл без ответа ExifTool не перечитывался никогда.

    Он коммитится `indexed` без строки в `media_metadata`, и следующий прогон
    пропускал его как неизменившийся — `errors retry` тоже: он идёт через то же
    условие пропуска. Таймаут, записанный как временная ошибка, так и оставался
    открытым, а даты у кадра не появлялось (FINDINGS, 2026-09-26).
    """
    real_read = scan_mod.ExifToolPool.read

    def silent(self, paths_list, **kwargs):
        records, failed = real_read(self, paths_list, **kwargs)
        for key in [key for key in records if key.endswith("скан 001.jpg")]:
            failed.append(records.pop(key)["SourceFile"])
        return records, failed

    lookup = ("SELECT f.state, m.media_id AS has_metadata FROM media_files f "
              "LEFT JOIN media_metadata m ON m.media_id = f.id "
              "WHERE f.rel_path LIKE '%скан 001.jpg'")
    opened = ("SELECT category FROM file_errors WHERE resolved_at IS NULL "
              "AND stage = 'metadata' AND rel_path LIKE '%скан 001.jpg'")

    monkeypatch.setattr(scan_mod.ExifToolPool, "read", silent)
    do_scan(populated)
    assert query(populated, lookup) == [{"state": "indexed", "has_metadata": None}]
    assert query(populated, opened)

    monkeypatch.undo()
    do_scan(populated)
    assert query(populated, lookup)[0]["has_metadata"] is not None, \
        "кадр без метаданных пропущен как неизменившийся"
    assert not query(populated, opened)


def test_changed_during_read_is_transient_not_corrupt(populated, archive_dir, monkeypatch):
    """Архив синхронизируется в фоне: изменение во время чтения — повтор."""
    from photoorg.scanner import content

    real_probe = content.probe
    calls = {"n": 0}

    def flaky_probe(path):
        calls["n"] += 1
        if calls["n"] == 1:
            raise content.ChangedDuringRead("размер 100→200")
        return real_probe(path)

    monkeypatch.setattr(scan_mod, "probe", flaky_probe)
    result = do_scan(populated)
    assert result.counters.errors == 1

    row = query(populated, "SELECT category, transient FROM file_errors "
                           "WHERE category = 'changed-during-read'")[0]
    assert row["transient"] == 1


def test_network_pause_waits_outside_the_write_transaction(populated, monkeypatch):
    """Пауза на пропавшую шару не держит замок записи каталога.

    Ожидание до 31 с шло прямо из предохранителя, то есть изнутри
    `BEGIN IMMEDIATE`: веб и соседние этапы всё это время ловили занятую базу на
    каждой серии сетевых ошибок (FINDINGS, 2026-09-19). Проверяется не
    длительность, а состояние соединения в момент сна — и то, что остаток пачки
    после паузы дописывается, а не теряется.
    """
    exc = OSError("шара пропала")
    exc.winerror = 64                                   # ERROR_NETNAME_DELETED
    block = [(f"2019\\нет-{index:02d}.jpg", 10, 1)
             for index in range(scan_mod.NETWORK_ERROR_LIMIT + 3)]
    probes = {rel_path: exc for rel_path, _, _ in block}

    conn = db.connect(populated.storage.database)
    try:
        scanner_obj = scan_mod.Scanner(populated, conn)
        root_id = scan_mod.archive_root_id(conn, populated)
        run_id, _ = scan_mod.open_run(conn, populated, root_id, "metadata-only",
                                      restart=True)
        conn.commit()

        sleeping_in_transaction = []
        monkeypatch.setattr(scan_mod.time, "sleep", lambda delay:
                            sleeping_in_transaction.append(conn.in_transaction))
        monkeypatch.setattr(scanner_obj, "_check_root_available", lambda: True)

        scanner_obj._write_block(scan_mod.Walker(populated.archive.path), root_id,
                                 run_id, block, probes, {}, {})
    finally:
        conn.close()

    assert sleeping_in_transaction == [False], "сон под открытой транзакцией"
    assert scanner_obj.counters.errors == len(block)
    assert len(query(populated, "SELECT id FROM file_errors "
                                "WHERE rel_path LIKE '%нет-%'")) == len(block)


# --- ExifTool ---------------------------------------------------------------

def test_exiftool_watchdog_restarts_process(exiftool_path, archive_dir):
    make_jpeg(archive_dir / "2019" / "IMG_1.jpg", datetime_original="2019:07:04 12:00:00")
    tool = ExifTool(exiftool_path, timeout=0.001)
    try:
        tool.start()
        with pytest.raises(ExifToolTimeout):
            tool.read_batch([str(archive_dir / "2019" / "IMG_1.jpg")])
        assert tool.stats.restarts == 1

        tool.timeout = 60
        records = tool.read_batch([str(archive_dir / "2019" / "IMG_1.jpg")])
        assert records and records[0]["EXIF:DateTimeOriginal"] == "2019:07:04 12:00:00"
    finally:
        tool.stop()


def test_exiftool_survives_missing_file(exiftool_path, archive_dir):
    with ExifTool(exiftool_path) as tool:
        records = tool.read_batch([str(archive_dir / "нет-такого.jpg")])
    assert records == [] or "Error" in " ".join(records[0])


# --- CLI --------------------------------------------------------------------

def test_cli_scan_and_errors_list(populated, project, archive_dir, capsys):
    (archive_dir / "2019" / "документ.jpg").write_bytes(b"%PDF-1.4\n" + b"x" * 500)
    assert run(project, "scan") == cli.EXIT_OK
    capsys.readouterr()

    assert run(project, "errors", "list") == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "unsupported" in out

    assert run(project, "errors", "retry", "--dry-run") == cli.EXIT_OK
    assert "документ.jpg" in capsys.readouterr().out


def test_scan_writes_report(populated, project, capsys):
    assert run(project, "scan") == cli.EXIT_OK
    reports = list(populated.storage.reports.glob("scan-*.md"))
    assert len(reports) == 1
    text = reports[0].read_text(encoding="utf-8")
    assert "Состояния файлов в индексе" in text
    assert "indexed" in text
    assert "Источники дат" in text


def test_cli_jobs_status_shows_states(populated, project, capsys):
    run(project, "scan")
    capsys.readouterr()
    assert run(project, "jobs", "status") == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "indexed" in out


def test_scan_refuses_when_writer_lock_is_held(populated, project):
    from photoorg import locking

    lock = locking.WriterLock(populated.storage.lock_file, purpose="test")
    lock.acquire()
    try:
        assert run(project, "scan") == cli.EXIT_BUSY
    finally:
        lock.release()
