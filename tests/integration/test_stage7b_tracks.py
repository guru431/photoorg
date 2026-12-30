r"""Приёмка этапа 7б: восстановление координат из внешних треков.

Проверки взяты из раздела «Этап 7б» плана:

* импорт каждого источника даёт ожидаемое число точек, отброшенное объяснено;
* повторный импорт не увеличивает число строк;
* механизм ограниченной по времени поправки: до границы сдвиг применяется, после
  — нет; тест фиксирует обе стороны. Источник для этого синтетический, а адресат
  поправки в рабочих настройках проверяется отдельным тестом;
* точки одного аппарата из двух баз дедуплицируются;
* сдвиг кампании 2018 восстанавливается из файлов и выгружается в отчёт;
* статичная съёмка получает одну координату на группу, а не по одной на кадр;
* кадры, снятые до появления треков, не получают ни одного кандидата;
* `export-write-job` без резервной копии завершается отказом;
* конвейер при выключенных источниках проходит с заблокированными сокетами;
* **в оригиналы не выполнено ни одной записи.**
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from photoorg import cli, db
from photoorg.config import load
from photoorg.geo import candidates as candidates_mod
from photoorg.geo import offsets as offsets_mod

from ..conftest import make_jpeg

# Трек 2015 года: точка раз в минуту, движение на север примерно по 110 м.
TRACK_START = int(datetime(2015, 6, 1, 6, 0, 0, tzinfo=timezone.utc).timestamp())
TRACK_POINTS = 180

# Школьная съёмка 2022 года: телефон весь день пишет одну и ту же точку.
SCHOOL_START = int(datetime(2022, 5, 20, 6, 0, 0, tzinfo=timezone.utc).timestamp())
SCHOOL_LAT, SCHOOL_LON = 55.73, 37.59

# Часы зеркалки врут: местное время кадра на три часа впереди UTC.
CAMERA_OFFSET = 3 * 3600


def real_backup(archive_dir: Path, tmp_path: Path, name: str = "backup") -> Path:
    """Настоящая копия оригиналов.

    Задание требует копию для каждого затрагиваемого файла, а не непустой
    каталог: один посторонний файл копией шести оригиналов не является.
    """
    target = tmp_path / name
    shutil.copytree(archive_dir, target)
    return target


def run_cli(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


def query(config, sql, params=()):
    conn = db.connect(config.storage.database, read_only=True)
    try:
        return [dict(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


def local_of(epoch: int, offset: int = CAMERA_OFFSET) -> str:
    """Время, которое записала бы камера с таким сдвигом часов."""
    moment = datetime.fromtimestamp(epoch + offset, tz=timezone.utc)
    return moment.strftime("%Y:%m:%d %H:%M:%S")


def write_gpx(path: Path) -> None:
    """Трек 2015 года. Вне интервала точек нет — это и есть разрыв, по которому
    подбор отличает верный сдвиг от неверного."""
    rows = []
    for index in range(TRACK_POINTS):
        moment = datetime.fromtimestamp(TRACK_START + index * 60, tz=timezone.utc)
        rows.append(
            f'<trkpt lat="{55.0 + index * 0.001:.3f}" lon="{37.0:.1f}">'
            f'<time>{moment.strftime("%Y-%m-%dT%H:%M:%SZ")}</time></trkpt>')
    path.write_text(
        '<?xml version="1.0"?>\n<gpx version="1.0">\n<trk><trkseg>\n'
        + "\n".join(rows)
        # Заведомо непригодные записи: их обязано отбросить с названной причиной.
        + '\n<trkpt lat="91.0" lon="37.0"><time>2015-06-01T07:00:00Z</time></trkpt>'
        + '\n<trkpt lat="0.0" lon="0.0"><time>2015-06-01T07:01:00Z</time></trkpt>'
        + "\n</trkseg></trk>\n</gpx>\n", encoding="utf-8")


def write_opengts(path: Path) -> str:
    """Копия схемы OpenGTS со школьным днём 2022 года и точкой 2012 года.

    Точка 2012 года нужна ради границы поправки импорта: до неё сдвиг
    применяется, после — нет.
    """
    external = sqlite3.connect(path)
    external.execute("CREATE TABLE EventData (deviceID TEXT, timestamp INTEGER, "
                     "latitude REAL, longitude REAL, speedKPH REAL)")
    rows = [("xiaomi", SCHOOL_START + index * 300, SCHOOL_LAT + index * 2e-5,
             SCHOOL_LON, 0.0) for index in range(60)]
    rows.append(("xiaomi", int(datetime(2012, 8, 14, 6, 0, 0,
                                        tzinfo=timezone.utc).timestamp()),
                 59.9, 30.3, 0.0))
    external.executemany("INSERT INTO EventData VALUES (?,?,?,?,?)", rows)
    external.commit()
    external.close()
    return f"sqlite:///{path.as_posix()}"


def write_phonetrack(path: Path) -> str:
    """PhoneTrack с тем же аппаратом и теми же секундами: проверка дедупликации."""
    external = sqlite3.connect(path)
    external.executescript(
        "CREATE TABLE oc_phonetrack_sessions (id INTEGER, name TEXT);"
        # session_id, а не sessionid: имя столбца сверено с рабочей базой
        # nextcloud 2026-08-04, расхождение схемы роняло источник на реальных данных.
        "CREATE TABLE oc_phonetrack_devices (id INTEGER, session_id INTEGER, name TEXT);"
        "CREATE TABLE oc_phonetrack_points (id INTEGER, deviceid INTEGER, "
        " timestamp INTEGER, lat REAL, lon REAL, altitude REAL, accuracy REAL, "
        " speed REAL);"
        "INSERT INTO oc_phonetrack_sessions VALUES (1, 'my');"
        "INSERT INTO oc_phonetrack_devices VALUES (4, 1, 'POCOF1');")
    external.executemany(
        "INSERT INTO oc_phonetrack_points VALUES (?,4,?,?,?,?,?,NULL)",
        [(index, SCHOOL_START + index * 300, SCHOOL_LAT + index * 2e-5,
          SCHOOL_LON, 140.0, 12.0) for index in range(60)])
    external.commit()
    external.close()
    return f"sqlite:///{path.as_posix()}"


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root)

    gpx = tmp_path / "LocationHistory.gpx"
    write_gpx(gpx)
    os.environ["PHOTOORG_TEST_OPENGTS"] = write_opengts(tmp_path / "gts.sqlite3")
    os.environ["PHOTOORG_TEST_PHONETRACK"] = write_phonetrack(tmp_path / "nc.sqlite3")

    with open(root / "config.toml", "a", encoding="utf-8") as handle:
        handle.write(f"""
[geo.sources]
order = ["phonetrack", "opengts", "gpx"]

[geo.sources.gpx]
enabled = true
paths = ["{str(gpx).replace(chr(92), chr(92) * 2)}"]

# Поправка задана синтетическому источнику: проверяется механизм ограниченного
# по времени сдвига, а не утверждение о конкретной выгрузке. У реального OpenGTS
# поправки нет — измерение 2026-08-04 показало, что сдвинут GPX.
[geo.sources.opengts]
enabled = true
dsn_env = "PHOTOORG_TEST_OPENGTS"
devices = ["xiaomi"]
owners = {{ xiaomi = "я" }}
import_offset_seconds = -14400
import_offset_until = "2018-01-01T00:00:00Z"

[geo.sources.phonetrack]
enabled = true
dsn_env = "PHOTOORG_TEST_PHONETRACK"
session = "my"
devices = ["POCOF1"]

[geo.matching]
max_gap_seconds = 1800
interpolate_below = 300
max_uncertainty_m = 5000
static_radius_m = 300
""")
    return root


@pytest.fixture
def archive(archive_dir: Path, project_dir: Path):
    """Четыре съёмки: с якорями, статичная, до появления треков и вне трека."""
    # 2015: восемь кадров, у трёх есть родной GPS — они и служат якорями подбора.
    shoot = archive_dir / "2015" / "Прогулка"
    for index in range(8):
        moment = TRACK_START + (20 + index * 10) * 60
        latitude = 55.0 + (20 + index * 10) * 0.001
        make_jpeg(shoot / f"DSC_{index}.jpg", datetime_original=local_of(moment),
                  camera="NIKON D5300",
                  gps=(latitude, 37.0) if index < 3 else None)

    # 2022: статичная школьная съёмка, координат нет ни у одного кадра.
    school = archive_dir / "2022" / "Школа"
    for index in range(6):
        make_jpeg(school / f"IMG_{index}.jpg",
                  datetime_original=local_of(SCHOOL_START + 600 + index * 300),
                  camera="Canon EOS 600D")

    # 2008: треков за эти годы не существует ни в одном источнике.
    childhood = archive_dir / "2008" / "Детство"
    for index in range(3):
        make_jpeg(childhood / f"scan_{index}.jpg",
                  datetime_original=f"2008:07:0{index + 1} 12:00:00",
                  camera="Canon PowerShot")

    assert run_cli(project_dir, "init") == cli.EXIT_OK
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    assert run_cli(project_dir, "geo", "extract") == cli.EXIT_OK
    return load(project_dir / "config.toml", project_root=project_dir)


@pytest.fixture
def imported(archive, project_dir: Path):
    assert run_cli(project_dir, "geo", "import-tracks") == cli.EXIT_OK
    return archive


@pytest.fixture
def matched(imported, project_dir: Path):
    assert run_cli(project_dir, "geo", "offsets") == cli.EXIT_OK
    assert run_cli(project_dir, "geo", "candidates") == cli.EXIT_OK
    return imported


# --- 7б.1 импорт -------------------------------------------------------------

def test_every_source_is_imported_with_its_own_row(imported):
    rows = query(imported, "SELECT code, kind, points, owner FROM track_sources "
                           "ORDER BY code")
    codes = {row["code"] for row in rows}
    assert codes == {"gpx:LocationHistory.gpx", "opengts:xiaomi",
                     "phonetrack:POCOF1"}
    by_code = {row["code"]: row for row in rows}
    assert by_code["gpx:LocationHistory.gpx"]["points"] == TRACK_POINTS
    assert by_code["opengts:xiaomi"]["owner"] == "я"


def test_impossible_records_are_rejected_by_named_reason(imported):
    row = query(imported, "SELECT rejected_json FROM track_sources "
                          "WHERE code = 'gpx:LocationHistory.gpx'")[0]
    rejected = json.loads(row["rejected_json"])
    assert rejected["coordinates-out-of-range"] == 1
    assert rejected["coordinates-zero"] == 1


def test_import_is_idempotent(imported, project_dir):
    before = query(imported, "SELECT COUNT(*) AS n FROM track_points")[0]["n"]
    assert run_cli(project_dir, "geo", "import-tracks") == cli.EXIT_OK
    after = query(imported, "SELECT COUNT(*) AS n FROM track_points")[0]["n"]
    assert after == before


def test_import_replaces_the_source_snapshot(imported, project_dir, tmp_path):
    """Импорт заменяет точки источника, а не докладывает к прежним.

    `ON CONFLICT DO NOTHING` делал идемпотентным только повтор того же набора:
    исчезнувшая у поставщика точка оставалась навсегда, а исправленная координата
    в ту же секунду ложилась рядом со старой.
    """
    def points_of(code: str) -> set[tuple[int, float]]:
        return {(row["ts_utc"], row["latitude"]) for row in query(
            imported, "SELECT p.ts_utc, p.latitude FROM track_points p "
                      "JOIN track_sources s ON s.id = p.track_source_id "
                      "WHERE s.code = ?", (code,))}

    before = points_of("gpx:LocationHistory.gpx")
    assert len(before) == TRACK_POINTS

    # Поставщик отдал короче и с исправленной координатой в ту же секунду.
    gpx = tmp_path / "LocationHistory.gpx"
    moment = datetime.fromtimestamp(TRACK_START, tz=timezone.utc)
    gpx.write_text(
        '<?xml version="1.0"?>\n<gpx version="1.0">\n<trk><trkseg>\n'
        f'<trkpt lat="60.500" lon="37.0"><time>'
        f'{moment.strftime("%Y-%m-%dT%H:%M:%SZ")}</time></trkpt>\n'
        "</trkseg></trk>\n</gpx>\n", encoding="utf-8")

    assert run_cli(project_dir, "geo", "import-tracks", "--only", "gpx") == cli.EXIT_OK
    after = points_of("gpx:LocationHistory.gpx")
    assert after == {(TRACK_START, 60.5)}, "старый срез обязан быть заменён целиком"


def test_disabled_source_stops_being_used(imported, project_dir):
    """«Источник выключен» обязано означать «его точки не используются»."""
    text = (project_dir / "config.toml").read_text(encoding="utf-8")
    text = text.replace("[geo.sources.gpx]\nenabled = true",
                        "[geo.sources.gpx]\nenabled = false")
    (project_dir / "config.toml").write_text(text, encoding="utf-8")

    assert run_cli(project_dir, "geo", "import-tracks") == cli.EXIT_OK
    row = query(imported, "SELECT active, points FROM track_sources "
                          "WHERE code = 'gpx:LocationHistory.gpx'")[0]
    assert row["active"] == 0
    # Строка источника остаётся историей импорта, но в подборе её больше нет.
    assert row["points"] == TRACK_POINTS
    used = query(imported,
                 "SELECT COUNT(*) AS n FROM track_points p "
                 "JOIN track_sources s ON s.id = p.track_source_id "
                 "WHERE s.active = 1 AND p.duplicate = 0 "
                 "AND p.ts_utc BETWEEN ? AND ?",
                 (TRACK_START, TRACK_START + TRACK_POINTS * 60))[0]["n"]
    assert used == 0


def test_failed_source_makes_the_run_partial(imported, project_dir, tmp_path):
    """Прогон с отказавшим источником не имеет права выглядеть завершённым."""
    (tmp_path / "LocationHistory.gpx").unlink()

    assert run_cli(project_dir, "geo", "import-tracks") == cli.EXIT_ERROR
    row = query(imported, "SELECT last_error, points FROM track_sources "
                          "WHERE code = 'gpx:LocationHistory.gpx'")[0]
    assert row["last_error"]
    # Прежние точки остались в работе — именно поэтому статус не «completed».
    assert row["points"] == TRACK_POINTS
    assert run_cli(project_dir, "geo", "import-tracks",
                   "--allow-stale") == cli.EXIT_OK


def test_import_offset_applies_before_the_boundary_only(imported):
    """Механизм ограниченной поправки: до границы сдвиг есть, после — нет.

    Источник здесь синтетический, и поправка ему задана фикстурой. Какая выгрузка
    сдвинута на самом деле, этот тест не утверждает — это свойство настроек, и
    оно проверяется отдельно (`test_working_configuration_shifts_gpx_not_opengts`).
    """
    rows = query(imported,
                 "SELECT p.ts_utc FROM track_points p JOIN track_sources s "
                 "ON s.id = p.track_source_id WHERE s.code = 'opengts:xiaomi' "
                 "ORDER BY p.ts_utc")
    old = int(datetime(2012, 8, 14, 6, 0, 0, tzinfo=timezone.utc).timestamp())
    assert rows[0]["ts_utc"] == old - 14400
    assert rows[-1]["ts_utc"] == SCHOOL_START + 59 * 300   # 2022 год не тронут


def test_working_configuration_shifts_gpx_not_opengts():
    """Регрессия на рабочих настройках: сдвинута выгрузка GPX, а не OpenGTS.

    Измерение 2026-08-04 по снимкам с родным GPS: для OpenGTS медиана расхождения
    без поправки 7–50 м, с поправкой — километры; для GPX наоборот (6174 м против
    109 м). Прежнее объяснение приписывало сдвиг OpenGTS, и вернуть его — значит
    вернуть четырёхчасовую ошибку на всех кадрах до 2018 года.
    """
    import tomllib

    config_path = Path(__file__).resolve().parents[2] / "config.toml"
    if not config_path.is_file():
        pytest.skip("рабочий config.toml отсутствует (чистая копия репозитория)")
    sources = tomllib.loads(config_path.read_text(encoding="utf-8")) \
        .get("geo", {}).get("sources", {})

    assert sources.get("gpx", {}).get("import_offset_seconds") == -14400
    assert "import_offset_until" not in sources.get("gpx", {}), \
        "дефект конвертера покрывает выгрузку целиком, границы у него нет"
    assert not sources.get("opengts", {}).get("import_offset_seconds"), \
        "время OpenGTS верно на всём протяжении — поправка ему не нужна"


def test_overlapping_devices_are_deduplicated(imported):
    """`opengts:xiaomi` и `phonetrack:POCOF1` — один аппарат."""
    rows = {row["code"]: row for row in query(
        imported, "SELECT code, points, duplicates FROM track_sources")}
    assert rows["phonetrack:POCOF1"]["duplicates"] == 0
    assert rows["opengts:xiaomi"]["duplicates"] == 60
    # В подборе участвует ровно один источник на этот интервал.
    active = query(imported, "SELECT COUNT(*) AS n FROM track_points "
                             "WHERE duplicate = 0 AND ts_utc BETWEEN ? AND ?",
                   (SCHOOL_START, SCHOOL_START + 60 * 300))
    assert active[0]["n"] == 60


def test_report_names_the_applied_offset(imported, project_dir):
    """Отчёт обязан называть и величину поправки, и её обоснование.

    Через год «−14400 с» без объяснения выглядит как произвол, и проверить его
    будет нечем. Само объяснение при этом не должно называть виновником OpenGTS:
    измерение 2026-08-04 показало, что сдвинута выгрузка GPX.
    """
    reports = sorted((project_dir / "data" / "reports").glob("geo-tracks-*.md"))
    text = reports[-1].read_text(encoding="utf-8")
    assert "-14400 с" in text
    assert "2026-08-04" in text
    assert "run.php:68" not in text


# --- 7б.2 поправки часов -----------------------------------------------------

def test_solver_finds_the_camera_offset_from_anchors(matched):
    rows = query(matched, "SELECT scope_value, seconds, method, fit_quality "
                          "FROM geo_time_offsets WHERE revoked_at IS NULL")
    solved = [row for row in rows if row["method"] == offsets_mod.METHOD_SOLVED]
    assert solved, "съёмка с якорями обязана получить подобранный сдвиг"
    assert abs(solved[0]["seconds"] - CAMERA_OFFSET) <= offsets_mod.SEARCH_STEP_SECONDS
    assert solved[0]["fit_quality"] >= offsets_mod.MIN_CONTRAST


def test_shoot_without_anchors_gets_no_invented_offset(matched):
    """У школьной съёмки координат нет ни у одного кадра — мерить нечем."""
    rows = query(matched, "SELECT scope_value FROM geo_time_offsets")
    assert not any("школа" in row["scope_value"].lower() for row in rows)


def test_offsets_are_written_to_a_report(matched, project_dir):
    reports = sorted((project_dir / "data" / "reports").glob("geo-legacy-offsets-*.md"))
    assert reports, "восстановленные сдвиги обязаны покидать файлы (раздел 15 плана)"
    text = reports[-1].read_text(encoding="utf-8")
    assert "Поправки часов камер" in text


def test_two_offset_runs_keep_two_reports(config):
    """Воспроизведение находки: имя отчёта называло только день.

    Второй прогон того же дня молча заменял отчёт первого — а отчёт существует
    ровно затем, чтобы величины кампании 2018 не терялись (FINDINGS, 2026-09-26).
    """
    from photoorg.geo import trackruns                           # noqa: PLC0415

    written = {trackruns.write_offsets_report(
        config, None, offsets_mod.OffsetResult(
            run_id=run_id, status="completed",
            counters=offsets_mod.OffsetCounters())).name
        for run_id in (7, 8)}
    assert len(written) == 2
    assert all(name.startswith("geo-legacy-offsets-") for name in written)
    assert len(list(config.storage.reports.glob("geo-legacy-offsets-*.md"))) == 2


def test_offsets_never_touch_the_recorded_date(matched):
    """Сдвиг применяется только к времени сопоставления (раздел 7б.2)."""
    rows = query(matched, "SELECT COUNT(*) AS n FROM date_overrides")
    assert rows[0]["n"] == 0
    original = query(matched, "SELECT datetime_original FROM media_metadata mm "
                              "JOIN media_files f ON f.id = mm.media_id "
                              "WHERE f.rel_path LIKE '%DSC_3.jpg'")[0]
    assert original["datetime_original"].startswith("2015-06-01T")


# --- 7б.3 кандидаты ----------------------------------------------------------

def test_frames_before_any_track_get_no_candidates(matched):
    rows = query(matched,
                 "SELECT COUNT(*) AS n FROM geo_candidates c "
                 "JOIN media_files f ON f.id = c.media_id "
                 "WHERE f.rel_path LIKE '2008%'")
    assert rows[0]["n"] == 0


def test_static_shoot_gets_one_coordinate_for_the_whole_group(matched):
    rows = query(matched,
                 "SELECT c.latitude, c.longitude, c.method, c.group_key "
                 "FROM geo_candidates c JOIN media_files f ON f.id = c.media_id "
                 "WHERE f.rel_path LIKE '%Школа%'")
    assert len(rows) == 6
    assert {row["method"] for row in rows} == {candidates_mod.METHOD_STATIC}
    assert len({(round(row["latitude"], 6), round(row["longitude"], 6))
                for row in rows}) == 1
    assert len({row["group_key"] for row in rows}) == 1


def test_candidate_keeps_its_provenance(matched):
    row = query(matched,
                "SELECT c.uncertainty_m, c.gap_seconds, c.offset_method, "
                "c.track_source_id, c.status FROM geo_candidates c "
                "JOIN media_files f ON f.id = c.media_id "
                "WHERE f.rel_path LIKE '%Школа%' LIMIT 1")[0]
    assert row["status"] == candidates_mod.STATUS_SUGGESTED
    assert row["uncertainty_m"] > 0
    assert row["track_source_id"] is not None
    assert row["offset_method"] in ("none", "exif-timezone", "solved",
                                    "recovered-from-exif", "manual")


def test_confirmation_creates_a_point_with_its_own_source(matched, project_dir):
    key = query(matched, "SELECT group_key FROM geo_candidates c "
                         "JOIN media_files f ON f.id = c.media_id "
                         "WHERE f.rel_path LIKE '%Школа%' LIMIT 1")[0]["group_key"]
    assert run_cli(project_dir, "geo", "confirm", key) == cli.EXIT_OK

    rows = query(matched,
                 "SELECT g.source, g.status, g.accuracy_m FROM geo_points g "
                 "JOIN media_files f ON f.id = g.media_id "
                 "WHERE f.rel_path LIKE '%Школа%'")
    assert len(rows) == 6
    assert {row["source"] for row in rows} == {"inferred-track"}
    assert all(row["accuracy_m"] > 0 for row in rows)
    assert query(matched, "SELECT COUNT(*) AS n FROM geo_candidates "
                          "WHERE status = 'confirmed'")[0]["n"] == 6


def test_rejected_shoot_is_not_offered_again(matched, project_dir):
    key = query(matched, "SELECT group_key FROM geo_candidates c "
                         "JOIN media_files f ON f.id = c.media_id "
                         "WHERE f.rel_path LIKE '%Школа%' LIMIT 1")[0]["group_key"]
    assert run_cli(project_dir, "geo", "reject", key) == cli.EXIT_OK
    assert run_cli(project_dir, "geo", "candidates") == cli.EXIT_OK
    rows = query(matched, "SELECT status, COUNT(*) AS n FROM geo_candidates "
                          "GROUP BY status")
    statuses = {row["status"]: row["n"] for row in rows}
    assert statuses.get("rejected") == 6
    assert statuses.get("suggested", 0) >= 0


# --- 7б.5 ручная привязка ----------------------------------------------------

def test_manual_event_placement_covers_the_period_without_tracks(matched, project_dir, capsys):
    assert run_cli(project_dir, "geo", "place-event", "--dir", "2008\\Детство",
                   "--lat", "55.75", "--lon", "37.62", "--radius", "800") == cli.EXIT_OK
    rows = query(matched,
                 "SELECT g.source, g.status, g.accuracy_m FROM geo_points g "
                 "JOIN media_files f ON f.id = g.media_id "
                 "WHERE f.rel_path LIKE '2008%'")
    assert len(rows) == 3
    assert {row["source"] for row in rows} == {"manual"}
    assert {row["accuracy_m"] for row in rows} == {800.0}
    assert query(matched, "SELECT COUNT(*) AS n FROM audit_log "
                          "WHERE action = 'geo-place-event'")[0]["n"] == 1
    batch = query(matched, "SELECT id FROM geo_place_batches")[0]["id"]
    assert batch in capsys.readouterr().out
    assert run_cli(project_dir, "geo", "undo-place", batch) == cli.EXIT_OK
    assert "Можно отменить привязку 3 кадров" in capsys.readouterr().out
    assert query(matched, "SELECT COUNT(*) AS n FROM geo_points WHERE source='manual'")[0]["n"] == 3
    assert run_cli(project_dir, "geo", "undo-place", batch, "--apply") == cli.EXIT_OK
    assert query(matched, "SELECT COUNT(*) AS n FROM geo_points WHERE source='manual'")[0]["n"] == 0


# --- 7б.4 запись в оригиналы -------------------------------------------------

def test_write_job_refuses_without_a_backup(matched, project_dir):
    key = query(matched, "SELECT group_key FROM geo_candidates LIMIT 1")[0]["group_key"]
    assert run_cli(project_dir, "geo", "confirm", key) == cli.EXIT_OK
    assert run_cli(project_dir, "geo", "export-write-job") == cli.EXIT_ERROR


def test_write_job_produces_args_and_manifest(matched, project_dir, tmp_path,
                                              archive_dir):
    key = query(matched, "SELECT group_key FROM geo_candidates c "
                         "JOIN media_files f ON f.id = c.media_id "
                         "WHERE f.rel_path LIKE '%Школа%' LIMIT 1")[0]["group_key"]
    assert run_cli(project_dir, "geo", "confirm", key) == cli.EXIT_OK

    backup = real_backup(archive_dir, tmp_path)
    assert run_cli(project_dir, "geo", "export-write-job",
                   "--backup", str(backup)) == cli.EXIT_OK

    exports = project_dir / "data" / "exports"
    args_files = sorted(exports.glob("exiftool-gps-write-*.args"))
    manifests = sorted(exports.glob("exiftool-gps-write-*.manifest.json"))
    assert args_files and manifests

    text = args_files[-1].read_text(encoding="utf-8")
    assert "-overwrite_original_in_place" in text
    assert "-GPSMapDatum=WGS-84" in text
    assert "-P" in text.split("\n")
    # Высота не пишется ни при каких условиях: достоверного источника нет.
    assert "-GPSAltitude=" not in text

    manifest = json.loads(manifests[-1].read_text(encoding="utf-8"))
    assert manifest["kind"] == "gps-write"
    assert len(manifest["items"]) == 6
    assert all(len(item["sha256"]) == 64 for item in manifest["items"])


def test_written_gps_time_is_utc_not_the_camera_clock(matched, project_dir, tmp_path,
                                                      archive_dir):
    """`GPSDateStamp` означает UTC, а часы камеры врали на три часа."""
    key = query(matched, "SELECT group_key FROM geo_candidates c "
                         "JOIN media_files f ON f.id = c.media_id "
                         "WHERE f.rel_path LIKE '%Прогулка%' LIMIT 1")[0]["group_key"]
    assert run_cli(project_dir, "geo", "confirm", key) == cli.EXIT_OK

    backup = real_backup(archive_dir, tmp_path, "backup-utc")
    assert run_cli(project_dir, "geo", "export-write-job",
                   "--backup", str(backup)) == cli.EXIT_OK

    manifest = json.loads(
        sorted((project_dir / "data" / "exports").glob("*.manifest.json"))[-1]
        .read_text(encoding="utf-8"))
    item = manifest["items"][0]
    local = datetime.fromisoformat(item["taken_at"])
    written = datetime.fromisoformat(item["gps_utc"])
    assert abs((local - written).total_seconds() - CAMERA_OFFSET) <= 300

    args = sorted((project_dir / "data" / "exports").glob("*.args"))[-1] \
        .read_text(encoding="utf-8")
    assert f"-GPSTimeStamp={written:%H:%M:%S}" in args
    assert f"-GPSTimeStamp={local:%H:%M:%S}" not in args


def test_verify_before_excludes_files_changed_after_the_job(matched, project_dir,
                                                            tmp_path, archive_dir):
    key = query(matched, "SELECT group_key FROM geo_candidates c "
                         "JOIN media_files f ON f.id = c.media_id "
                         "WHERE f.rel_path LIKE '%Школа%' LIMIT 1")[0]["group_key"]
    assert run_cli(project_dir, "geo", "confirm", key) == cli.EXIT_OK
    backup = real_backup(archive_dir, tmp_path)
    assert run_cli(project_dir, "geo", "export-write-job",
                   "--backup", str(backup)) == cli.EXIT_OK

    manifest = sorted((project_dir / "data" / "exports").glob("*.manifest.json"))[-1]
    from photoorg.geo import writejob

    # Синхронизация подменила файл между формированием задания и записью.
    victim = archive_dir / "2022" / "Школа" / "IMG_0.jpg"
    victim.write_bytes(victim.read_bytes() + b"\x00")

    job = writejob.load_manifest(manifest)
    result = writejob.verify_before(matched, job)
    assert len(result.changed_before_write) == 1
    assert result.excluded == 1
    remaining = Path(job.args_path).read_text(encoding="utf-8")
    assert "IMG_0.jpg" not in remaining
    assert "IMG_1.jpg" in remaining


def test_write_job_refuses_a_backup_without_a_copy_of_every_file(matched, project_dir,
                                                                 tmp_path, archive_dir):
    """Непустой каталог копией не является: один посторонний файл ничего не спасёт."""
    key = query(matched, "SELECT group_key FROM geo_candidates c "
                         "JOIN media_files f ON f.id = c.media_id "
                         "WHERE f.rel_path LIKE '%Школа%' LIMIT 1")[0]["group_key"]
    assert run_cli(project_dir, "geo", "confirm", key) == cli.EXIT_OK

    stranger = tmp_path / "backup-stranger"
    stranger.mkdir()
    (stranger / "copy.jpg").write_bytes(b"x")
    assert run_cli(project_dir, "geo", "export-write-job",
                   "--backup", str(stranger)) == cli.EXIT_ERROR
    assert not list((project_dir / "data" / "exports").glob("*.args"))

    # Копия, отставшая от оригинала на один байт, тоже не копия.
    stale = real_backup(archive_dir, tmp_path, "backup-stale")
    victim = stale / "2022" / "Школа" / "IMG_0.jpg"
    victim.write_bytes(victim.read_bytes() + b"\x00")
    assert run_cli(project_dir, "geo", "export-write-job",
                   "--backup", str(stale)) == cli.EXIT_ERROR

    good = real_backup(archive_dir, tmp_path, "backup-good")
    assert run_cli(project_dir, "geo", "export-write-job",
                   "--backup", str(good)) == cli.EXIT_OK


def test_manifest_records_the_matched_backup_of_every_file(matched, project_dir,
                                                           tmp_path, archive_dir):
    key = query(matched, "SELECT group_key FROM geo_candidates c "
                         "JOIN media_files f ON f.id = c.media_id "
                         "WHERE f.rel_path LIKE '%Школа%' LIMIT 1")[0]["group_key"]
    assert run_cli(project_dir, "geo", "confirm", key) == cli.EXIT_OK
    backup = real_backup(archive_dir, tmp_path)
    assert run_cli(project_dir, "geo", "export-write-job",
                   "--backup", str(backup)) == cli.EXIT_OK

    manifest = json.loads(
        sorted((project_dir / "data" / "exports").glob("*.manifest.json"))[-1]
        .read_text(encoding="utf-8"))
    assert all(item["backup_path"] for item in manifest["items"])
    assert all(item["mtime_ns"] for item in manifest["items"])
    # Задание само отказывается писать в файл другого размера.
    args = sorted((project_dir / "data" / "exports").glob("*.args"))[-1] \
        .read_text(encoding="utf-8").split("\n")
    assert args.count("-if") == len(manifest["items"])


def test_survivors_are_recorded_apart_from_the_manifest(matched, project_dir,
                                                        tmp_path, archive_dir):
    """Постпроверка обязана сверять записанное, а не задуманное."""
    from photoorg.geo import writejob

    key = query(matched, "SELECT group_key FROM geo_candidates c "
                         "JOIN media_files f ON f.id = c.media_id "
                         "WHERE f.rel_path LIKE '%Школа%' LIMIT 1")[0]["group_key"]
    assert run_cli(project_dir, "geo", "confirm", key) == cli.EXIT_OK
    backup = real_backup(archive_dir, tmp_path)
    assert run_cli(project_dir, "geo", "export-write-job",
                   "--backup", str(backup)) == cli.EXIT_OK

    manifest = sorted((project_dir / "data" / "exports").glob("*.manifest.json"))[-1]
    victim = archive_dir / "2022" / "Школа" / "IMG_0.jpg"
    victim.write_bytes(victim.read_bytes() + b"\x00")

    job = writejob.load_manifest(manifest)
    writejob.verify_before(matched, job)

    # Исходный манифест не переписан: он — свидетельство исходного состояния.
    assert len(writejob.load_manifest(manifest).items) == len(job.items)
    survivors = writejob.written_items(writejob.load_manifest(manifest))
    assert len(survivors) == len(job.items) - 1
    assert all("IMG_0.jpg" not in item.path for item in survivors)


def test_a_damaged_survivors_list_is_refused_not_widened(tmp_path):
    """Воспроизведение находки: битый список доживших молча расширялся до всех.

    Постпроверка шла тогда и по файлам, которые preflight из задания исключил:
    ExifTool их не писал, и сверка объявляла у них «координат нет» — отказ с
    чужой причиной вместо настоящей (FINDINGS, 2026-09-26). Отсутствие файла —
    другое дело: preflight не запускался, и записывалось всё задание.
    """
    from photoorg import review                                  # noqa: PLC0415
    from photoorg.geo import writejob                            # noqa: PLC0415

    manifest = tmp_path / "gps-write.manifest.json"
    job = writejob.Job(kind=writejob.KIND_WRITE, created_at="2026-09-26T00:00:00",
                       backup="", args_path="", manifest_path=str(manifest))
    job.items = [writejob.JobItem(media_id=number, path=f"IMG_{number}.jpg",
                                  sha256="0" * 64, size=1) for number in (1, 2)]

    assert [item.media_id for item in writejob.written_items(job)] == [1, 2]

    survivors = writejob.survivors_path(manifest)
    survivors.write_text('{"checked_at": "2026-09-26T00:00:00", "media_', encoding="utf-8")
    with pytest.raises(review.ReviewError, match="повреждён"):
        writejob.written_items(job)

    survivors.write_text('{"checked_at": "2026-09-26T00:00:00"}', encoding="utf-8")
    with pytest.raises(review.ReviewError, match="повреждён"):
        writejob.written_items(job)


def test_date_correction_blocks_the_write_job_until_geo_is_recomputed(
        matched, project_dir, tmp_path, archive_dir):
    """Новая дата со старой координатой дала бы несогласованные GPS-время и точку."""
    from photoorg import db as db_mod
    from photoorg import review

    key = query(matched, "SELECT group_key FROM geo_candidates c "
                         "JOIN media_files f ON f.id = c.media_id "
                         "WHERE f.rel_path LIKE '%Школа%' LIMIT 1")[0]["group_key"]
    assert run_cli(project_dir, "geo", "confirm", key) == cli.EXIT_OK
    media_id = query(matched, "SELECT media_id FROM geo_candidates "
                              "WHERE status = 'confirmed' LIMIT 1")[0]["media_id"]

    conn = db_mod.connect(matched.storage.database)
    try:
        review.add_override(conn, scope_type=review.SCOPE_MEDIA,
                            scope_value=str(media_id), kind=review.KIND_SHIFT,
                            seconds=7200, reason="часы камеры")
        conn.commit()
    finally:
        conn.close()

    assert query(matched, "SELECT date_stale FROM geo_candidates "
                          "WHERE media_id = ?", (media_id,))[0]["date_stale"] == 1

    backup = real_backup(archive_dir, tmp_path)
    assert run_cli(project_dir, "geo", "export-write-job",
                   "--backup", str(backup)) == cli.EXIT_ERROR
    assert not list((project_dir / "data" / "exports").glob("*.args"))

    # Подтверждение снимается явной командой человека, а не автоматикой,
    # после чего подбор пересчитывает кандидата из действующей даты.
    assert run_cli(project_dir, "geo", "revoke-stale") == cli.EXIT_OK
    assert run_cli(project_dir, "geo", "candidates") == cli.EXIT_OK
    assert query(matched, "SELECT date_stale FROM geo_candidates "
                          "WHERE media_id = ?", (media_id,))[0]["date_stale"] == 0
    assert query(matched, "SELECT status FROM geo_candidates "
                          "WHERE media_id = ?", (media_id,))[0]["status"] == "suggested"


def test_originals_are_never_written_by_the_pipeline(matched, archive_dir: Path):
    """Полный прогон этапа 7б не изменяет ни одного оригинала."""
    for path in archive_dir.rglob("*.jpg"):
        assert path.stat().st_mtime < os.path.getmtime(
            matched.storage.database), path


# --- офлайн ------------------------------------------------------------------

def test_pipeline_runs_offline_when_sources_are_disabled(archive, project_dir,
                                                         monkeypatch):
    """Выключенные источники — единственное сетевое взаимодействие проекта.

    С заблокированным `socket.socket` конвейер обязан пройти целиком: офлайн
    проверяется тестом, а не настройкой.
    """
    text = (project_dir / "config.toml").read_text(encoding="utf-8")
    text = text.replace("enabled = true", "enabled = false")
    (project_dir / "config.toml").write_text(text, encoding="utf-8")

    def refuse(*args, **kwargs):
        raise AssertionError("конвейер попытался открыть сокет")

    monkeypatch.setattr(socket, "socket", refuse)
    assert run_cli(project_dir, "geo", "import-tracks") == cli.EXIT_OK
    assert run_cli(project_dir, "geo", "offsets") == cli.EXIT_OK
    assert run_cli(project_dir, "geo", "candidates") == cli.EXIT_OK


def test_results_reference_an_analysis_run(matched):
    orphans = query(matched,
                    "SELECT COUNT(*) AS n FROM geo_candidates c "
                    "LEFT JOIN analysis_runs r ON r.id = c.analysis_run_id "
                    "WHERE r.id IS NULL")
    assert orphans[0]["n"] == 0


# --- покрытие архива треком ---------------------------------------------------
#
# Пропущенный импорт треков виден не сразу, а месяцами позже: кандидаты для
# свежих кадров просто не строятся, и выглядит это как «у этих фотографий нет
# геопривязки», а не как «трек не забран» (IDEAS, 2026-08-15). Порог на возраст
# импорта откалибровать было нечем, поэтому проверяется следствие: горизонт
# трека против кадров архива за ним.

def test_track_coverage_is_quiet_while_the_track_reaches_past_the_archive(imported):
    from photoorg import doctor  # noqa: PLC0415

    check = doctor.check_track_coverage(imported)
    assert check.status == doctor.OK
    assert "2022" in check.message           # горизонт назван датой, а не «свежий»
    assert check.details["without_gps"] == 0


def test_a_frame_past_the_track_horizon_is_named_with_numbers(imported, archive_dir,
                                                              project_dir):
    from photoorg import doctor  # noqa: PLC0415

    make_jpeg(archive_dir / "2026" / "Новое" / "IMG_9000.jpg",
              datetime_original="2026:07:01 12:00:00", camera="Canon EOS 600D")
    assert run_cli(project_dir, "scan") == cli.EXIT_OK

    check = doctor.check_track_coverage(imported)
    assert check.status == doctor.WARN
    assert check.details["beyond"] == 1 and check.details["without_gps"] == 1
    assert "import-tracks" in check.message


def test_coverage_is_not_reported_where_stage_7b_is_unused(archive):
    """Архив без единой точки трека строки о покрытии не получает вовсе."""
    from photoorg import doctor  # noqa: PLC0415

    assert doctor.check_track_coverage(archive) is None
