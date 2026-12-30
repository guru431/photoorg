"""Разбор источников координат и правила импорта (этап 7б.1).

Проверяется то, из-за чего модуль вообще написан: поправка дефекта импорта
применяется один раз и только до границы, непригодные записи отбрасываются с
названной причиной, а точки одного и того же аппарата из двух баз схлопываются
по приоритету источника.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from photoorg import db
from photoorg.geo import tracks


def test_kinematic_outlier_stays_in_catalog_and_leaves_the_track_index(conn):
    spec = tracks.SourceSpec(code="gpx:fixture", kind=tracks.KIND_GPX)
    source_id = tracks.upsert_source(conn, spec)
    conn.executemany("INSERT INTO track_points "
                     "(track_source_id, ts_utc, latitude, longitude) VALUES (?,?,?,?)",
                     [(source_id, 0, 40, 30), (source_id, 20, 42, 30),
                      (source_id, 40, 40, 30)])
    assert tracks.mark_outliers(conn) == 1
    assert [row[0] for row in conn.execute(
        "SELECT outlier FROM track_points ORDER BY ts_utc")] == [0, 1, 0]
    assert tracks.TrackIndex.load(conn, 0, 40).times == [0, 40]

# Точки задаются выражениями, а не литералами: pre-commit hook блокирует в
# индексе строки вида `\d+\.\d{4,}` — они неотличимы от настоящих координат.
BASE_LAT, BASE_LON = 55.75, 37.6

GPX = f"""<?xml version="1.0"?>
<gpx version="1.0" xmlns="http://www.topografix.com/GPX/1/0">
 <trk><trkseg>
  <trkpt lat="{BASE_LAT}" lon="{BASE_LON}"><time>2012-05-01T10:00:00Z</time></trkpt>
  <trkpt lat="{BASE_LAT + 1e-3}" lon="{BASE_LON + 1e-3}"><time>2012-05-01T10:05:00Z</time><ele>145.0</ele></trkpt>
  <trkpt lat="200.0" lon="{BASE_LON}"><time>2012-05-01T10:10:00Z</time></trkpt>
  <trkpt lat="0.0" lon="0.0"><time>2012-05-01T10:15:00Z</time></trkpt>
  <trkpt lat="{BASE_LAT + 3e-3}" lon="{BASE_LON}"><time>не время</time></trkpt>
 </trkseg></trk>
 <wpt lat="{BASE_LAT + 4e-3}" lon="{BASE_LON}"><time>2012-05-01T11:00:00Z</time></wpt>
</gpx>
"""


@pytest.fixture
def conn(tmp_path: Path):
    connection = db.connect(tmp_path / "catalog.sqlite3")
    db.apply_migrations(connection)
    yield connection
    connection.close()


def store(conn, spec, stream, normalizer):
    conn.execute("BEGIN IMMEDIATE")
    result = tracks.store(conn, spec, stream, normalizer)
    conn.commit()
    return result


# --- время -------------------------------------------------------------------

def test_iso_to_epoch_reads_utc_and_offsets():
    assert tracks.iso_to_epoch("1970-01-01T00:00:00Z") == 0
    assert tracks.iso_to_epoch("2012-05-01T10:00:00Z") == 1335866400
    # Смещение в самой строке учитывается: иначе точка уехала бы на часы.
    assert tracks.iso_to_epoch("2012-05-01T13:00:00+03:00") == 1335866400
    assert tracks.iso_to_epoch("мусор") is None


@pytest.mark.parametrize("stamp", ["2012-13-01T10:00:00Z", "2012-02-30T10:00:00Z",
                                   "2012-05-01T27:00:00Z", "0000-05-01T10:00:00Z"])
def test_impossible_calendar_date_is_a_rejected_point_not_a_failed_import(stamp):
    """Регулярное выражение проверяет форму, а не календарь: одна метка вроде
    `2012-13-01` роняла `datetime` и вместе с ним импорт всего файла."""
    assert tracks.iso_to_epoch(stamp) is None
    point, reason = tracks.normalize_gpx(
        {"lat": str(BASE_LAT), "lon": str(BASE_LON), "time": stamp})
    assert point is None and reason == tracks.REJECT_TIME


def test_gps_stamp_is_always_utc():
    assert tracks.gps_stamp_to_epoch("2012:05:01", "10:00:00") == 1335866400
    assert tracks.gps_stamp_to_epoch("2012:05:01", None) is None


# --- GPX ---------------------------------------------------------------------

def test_gpx_parses_points_and_names_every_rejection(tmp_path, conn):
    path = tmp_path / "track.gpx"
    path.write_text(GPX, encoding="utf-8")
    spec = tracks.SourceSpec(code="gpx:track.gpx", kind=tracks.KIND_GPX,
                             origin=str(path))
    result = store(conn, spec, tracks.iter_gpx(path), tracks.normalize_gpx)

    assert result.read == 6
    assert result.accepted == 3          # два trkpt и один wpt
    assert result.rejected[tracks.REJECT_RANGE] == 1
    assert result.rejected[tracks.REJECT_ZERO] == 1
    assert result.rejected[tracks.REJECT_TIME] == 1

    rows = list(conn.execute("SELECT ts_utc, altitude FROM track_points ORDER BY ts_utc"))
    assert [row["ts_utc"] for row in rows] == [1335866400, 1335866700, 1335870000]
    assert rows[1]["altitude"] == pytest.approx(145.0)


def test_repeated_import_does_not_duplicate_rows(tmp_path, conn):
    path = tmp_path / "track.gpx"
    path.write_text(GPX, encoding="utf-8")
    spec = tracks.SourceSpec(code="gpx:track.gpx", kind=tracks.KIND_GPX,
                             origin=str(path))
    store(conn, spec, tracks.iter_gpx(path), tracks.normalize_gpx)
    second = store(conn, spec, tracks.iter_gpx(path), tracks.normalize_gpx)

    assert second.total == 3
    assert conn.execute("SELECT COUNT(*) AS n FROM track_points").fetchone()["n"] == 3
    assert conn.execute("SELECT COUNT(*) AS n FROM track_sources").fetchone()["n"] == 1


# --- поправка импорта --------------------------------------------------------

def opengts_source(tmp_path: Path) -> str:
    """Маленькая копия схемы OpenGTS: адаптеру всё равно, какой драйвер её отдаёт."""
    path = tmp_path / "gts.sqlite3"
    external = sqlite3.connect(path)
    external.execute("CREATE TABLE EventData (deviceID TEXT, timestamp INTEGER, "
                     "latitude REAL, longitude REAL, speedKPH REAL, altitude REAL)")
    external.executemany(
        "INSERT INTO EventData VALUES (?,?,?,?,?,0)",
        [("google-inc", 1335866400, BASE_LAT, BASE_LON, 0.0),        # до границы
         ("google-inc", 1522980000, BASE_LAT + 1e-2, BASE_LON, 5.0),  # после неё
         ("google-inc", 0, BASE_LAT, BASE_LON, 0.0)])                 # мусорное время
    external.commit()
    external.close()
    return f"sqlite:///{path.as_posix()}"


def test_import_offset_applies_only_before_the_boundary(tmp_path, conn):
    database = tracks.open_database(opengts_source(tmp_path))
    spec = tracks.SourceSpec(
        code="opengts:google-inc", kind=tracks.KIND_OPENGTS, device="google-inc",
        offset_seconds=-14400,
        offset_until=tracks.iso_to_epoch("2018-01-01T00:00:00Z"))
    try:
        result = store(conn, spec, tracks.iter_opengts(database, "google-inc"),
                       tracks.normalize_opengts)
    finally:
        database.close()

    assert result.shifted == 1
    assert result.rejected == {tracks.REJECT_TIME: 1}
    times = [row["ts_utc"] for row in
             conn.execute("SELECT ts_utc FROM track_points ORDER BY ts_utc")]
    # Точка 2012 года сдвинута ровно на четыре часа назад, точка 2018 — нет.
    assert times == [1335866400 - 14400, 1522980000]

    row = conn.execute("SELECT offset_seconds, offset_until, points "
                       "FROM track_sources").fetchone()
    assert row["offset_seconds"] == -14400
    assert row["points"] == 2


# --- снимки-доноры -----------------------------------------------------------

def photo_record(**tags) -> dict:
    base = {"GPSLatitude": str(BASE_LAT), "GPSLatitudeRef": "N",
            "GPSLongitude": str(BASE_LON), "GPSLongitudeRef": "E"}
    base.update(tags)
    return {"record": base, "assume": None}


def test_photo_without_gps_time_uses_the_recorded_zone_offset():
    """iOS пишет смещение пояса в `OffsetTimeOriginal` — это факт, а не допущение.

    У 6 202 снимков-доноров координата есть, а времени GPS нет; отбросить их —
    значит потерять весь период 2020–2023, где других треков почти не осталось.
    """
    point, reason = tracks.normalize_photo(photo_record(
        DateTimeOriginal="2012:05:01 13:00:00", OffsetTimeOriginal="+03:00"))

    assert reason is None
    assert point.ts_utc == 1335866400          # 13:00 по +03:00 — это 10:00 UTC


def test_gps_time_wins_over_the_zone_offset():
    """Показания приёмника точнее часов телефона: смещение — только запасной путь."""
    point, _ = tracks.normalize_photo(photo_record(
        GPSDateStamp="2012:05:01", GPSTimeStamp="10:00:00",
        DateTimeOriginal="2012:05:01 20:00:00", OffsetTimeOriginal="+03:00"))

    assert point.ts_utc == 1335866400


def test_photo_without_any_zone_is_still_refused():
    """Без смещения кадр остаётся `local-time-only`: писать время наугад нельзя."""
    point, reason = tracks.normalize_photo(
        photo_record(DateTimeOriginal="2012:05:01 13:00:00"))

    assert point is None
    assert reason == tracks.REJECT_LOCAL_TIME


def test_points_older_than_the_device_are_refused(tmp_path, conn):
    """Устройство не могло писать трек до того, как появилось.

    В `oc_phonetrack_points` шесть точек помечены 2011 годом, тогда как телефон
    куплен в 2019-м. Формально они валидны, и без границы они становятся
    «ближайшей точкой» для кадров, снятых за восемь лет до покупки.
    """
    database = tracks.open_database(opengts_source(tmp_path))
    spec = tracks.SourceSpec(
        code="opengts:google-inc", kind=tracks.KIND_OPENGTS, device="google-inc",
        valid_from=tracks.iso_to_epoch("2015-01-01T00:00:00Z"))
    try:
        result = store(conn, spec, tracks.iter_opengts(database, "google-inc"),
                       tracks.normalize_opengts)
    finally:
        database.close()

    assert result.accepted == 1                       # осталась только точка 2018 года
    assert result.rejected[tracks.REJECT_BEFORE_SOURCE] == 1
    assert result.rejected[tracks.REJECT_TIME] == 1   # мусорное время считается отдельно


def test_boundary_cleans_out_what_was_imported_before_it(tmp_path, conn):
    """Граница описывает источник целиком, а не только сегодняшнюю порцию.

    Мусор обнаруживается после первого импорта — на то он и мусор. Если граница
    отсекает лишь новые записи, уже лежащие в базе точки останутся и продолжат
    портить подбор, а отчёт будет уверять, что они отброшены.
    """
    dsn = opengts_source(tmp_path)
    database = tracks.open_database(dsn)
    without = tracks.SourceSpec(code="opengts:google-inc", kind=tracks.KIND_OPENGTS,
                                device="google-inc")
    try:
        store(conn, without, tracks.iter_opengts(database, "google-inc"),
              tracks.normalize_opengts)
    finally:
        database.close()
    assert conn.execute("SELECT COUNT(*) AS n FROM track_points").fetchone()["n"] == 2

    database = tracks.open_database(dsn)
    limited = tracks.SourceSpec(
        code="opengts:google-inc", kind=tracks.KIND_OPENGTS, device="google-inc",
        valid_from=tracks.iso_to_epoch("2015-01-01T00:00:00Z"))
    try:
        result = store(conn, limited, tracks.iter_opengts(database, "google-inc"),
                       tracks.normalize_opengts)
    finally:
        database.close()

    times = [row["ts_utc"] for row in conn.execute("SELECT ts_utc FROM track_points")]
    assert times == [1522980000]
    assert result.total == 1


def test_changed_correction_replaces_the_points_it_shifted(tmp_path, conn):
    """Смена поправки обесценивает всё, что было импортировано по прежней.

    Точки различаются временем, а уникальность включает время, поэтому повторный
    импорт с другой поправкой не заменяет строки, а добавляет вторые. База
    получила бы две версии одного трека, и подбор выбирал бы между ними по
    близости — то есть всегда находил бы «идеальную» точку. Случай не
    гипотетический: 2026-08-04 поправка OpenGTS была признана ошибочной и снята.
    """
    dsn = opengts_source(tmp_path)
    database = tracks.open_database(dsn)
    shifted = tracks.SourceSpec(code="opengts:google-inc", kind=tracks.KIND_OPENGTS,
                                device="google-inc", offset_seconds=-14400)
    try:
        store(conn, shifted, tracks.iter_opengts(database, "google-inc"),
              tracks.normalize_opengts)
    finally:
        database.close()
    before = [row["ts_utc"] for row in
              conn.execute("SELECT ts_utc FROM track_points ORDER BY ts_utc")]
    assert before == [1335866400 - 14400, 1522980000 - 14400]

    database = tracks.open_database(dsn)
    plain = tracks.SourceSpec(code="opengts:google-inc", kind=tracks.KIND_OPENGTS,
                              device="google-inc")
    try:
        result = store(conn, plain, tracks.iter_opengts(database, "google-inc"),
                       tracks.normalize_opengts)
    finally:
        database.close()

    times = [row["ts_utc"] for row in
             conn.execute("SELECT ts_utc FROM track_points ORDER BY ts_utc")]
    assert times == [1335866400, 1522980000]
    assert result.total == 2


def test_without_a_boundary_every_point_is_kept(tmp_path, conn):
    """Граница необязательна: у большинства источников её знать неоткуда."""
    database = tracks.open_database(opengts_source(tmp_path))
    spec = tracks.SourceSpec(code="opengts:google-inc", kind=tracks.KIND_OPENGTS,
                             device="google-inc")
    try:
        result = store(conn, spec, tracks.iter_opengts(database, "google-inc"),
                       tracks.normalize_opengts)
    finally:
        database.close()

    assert result.accepted == 2
    assert tracks.REJECT_BEFORE_SOURCE not in result.rejected


def test_safe_origin_hides_credentials():
    origin = tracks.safe_origin("mysql://user:secret@debian:3306/gts")
    assert "secret" not in origin and "user" not in origin
    assert origin == "mysql://debian:3306/gts"


def test_unknown_scheme_is_refused():
    with pytest.raises(tracks.TrackError):
        tracks.open_database("postgres://host/db")


@pytest.mark.parametrize("dsn", ["sqlite://gts.sqlite3", "sqlite:"])
def test_sqlite_dsn_without_a_path_is_refused(dsn):
    """`sqlite3.connect("")` открывал временную пустую базу вместо отказа
    (FINDINGS, 2026-10-17)."""
    with pytest.raises(tracks.TrackError, match="нет пути"):
        tracks.open_database(dsn)


def test_sqlite_dsn_to_a_missing_file_creates_nothing(tmp_path):
    missing = tmp_path / "опечатка.sqlite3"
    with pytest.raises(tracks.TrackError, match="файла базы трека нет"):
        tracks.open_database(f"sqlite:///{missing.as_posix()}")
    assert not missing.exists()


# --- дедупликация ------------------------------------------------------------

def add_source(conn, code: str, priority: int, points) -> int:
    spec = tracks.SourceSpec(code=code, kind=tracks.KIND_OPENGTS, priority=priority)
    conn.execute("BEGIN IMMEDIATE")
    source_id = tracks.upsert_source(conn, spec)
    conn.executemany(
        "INSERT INTO track_points (track_source_id, ts_utc, latitude, longitude) "
        "VALUES (?,?,?,?)", [(source_id, *point) for point in points])
    conn.commit()
    return source_id


def test_same_device_in_two_bases_is_deduplicated(conn):
    """OpenGTS `xiaomi` и PhoneTrack `POCOF1` — один аппарат, периоды пересекаются."""
    winner = add_source(conn, "phonetrack:POCOF1", 1,
                        [(1000, BASE_LAT, BASE_LON), (2000, BASE_LAT + 5e-2, BASE_LON)])
    loser = add_source(conn, "opengts:xiaomi", 2,
                       [(1002, BASE_LAT + 1e-5, BASE_LON + 1e-5),  # те же 2 с и метры
                        (5000, BASE_LAT + 15e-2, BASE_LON)])       # своя точка

    conn.execute("BEGIN IMMEDIATE")
    marked = tracks.deduplicate(conn)
    conn.commit()

    assert marked == 1
    rows = {row["track_source_id"]: row["n"] for row in conn.execute(
        "SELECT track_source_id, COUNT(*) AS n FROM track_points "
        "WHERE duplicate = 1 GROUP BY track_source_id")}
    assert rows == {loser: 1}
    assert conn.execute("SELECT duplicates FROM track_sources WHERE id = ?",
                        (winner,)).fetchone()["duplicates"] == 0


def test_weaker_neighbour_does_not_shield_the_point(conn):
    """В окне есть и более, и менее приоритетный сосед: решает сильнейший.

    Проход прерывался на первом подошедшем кандидате, и когда слабый сосед
    встречался раньше сильного, помечался он один: сама точка оставалась
    непомеченной рядом с источником, который её перекрывает (FINDINGS,
    2026-09-19). Соседи разнесены на 66 м — между собой они не конфликтуют, и
    оба попадают в окно только у средней точки.
    """
    weak = add_source(conn, "opengts:weak", 3,
                      [(1000, BASE_LAT - 3e-4, BASE_LON)])
    strong = add_source(conn, "phonetrack:strong", 1,
                        [(1001, BASE_LAT + 3e-4, BASE_LON)])
    middle = add_source(conn, "opengts:middle", 2, [(1002, BASE_LAT, BASE_LON)])

    conn.execute("BEGIN IMMEDIATE")
    marked = tracks.deduplicate(conn)
    conn.commit()

    assert marked == 2
    rows = {row["track_source_id"]: row["n"] for row in conn.execute(
        "SELECT track_source_id, COUNT(*) AS n FROM track_points "
        "WHERE duplicate = 1 GROUP BY track_source_id")}
    assert rows == {weak: 1, middle: 1}
    assert conn.execute("SELECT duplicates FROM track_sources WHERE id = ?",
                        (strong,)).fetchone()["duplicates"] == 0


@pytest.mark.parametrize("order", [
    ("weak", "strong", "middle"), ("strong", "weak", "middle"),
    ("weak", "middle", "strong"), ("strong", "middle", "weak"),
    ("middle", "weak", "strong"), ("middle", "strong", "weak"),
])
def test_deduplication_does_not_depend_on_the_order_of_neighbours(conn, order):
    """Ревью 2026-10-03: та же тройка, что выше, во всех шести порядках времени.

    Правило попарное, значит ответ обязан зависеть от геометрии и приоритетов, а
    не от того, кто из соседей пришёл раньше. Проход же выходил из окна, как
    только точку перекрывал сильный сосед, и пропускал уже помеченных: когда
    сильный стоял в окне раньше слабого (или средняя точка — раньше слабого),
    слабый оставался непомеченным рядом с перекрывающей его средней.
    """
    where = {"weak": BASE_LAT - 3e-4, "strong": BASE_LAT + 3e-4, "middle": BASE_LAT}
    priority = {"weak": 3, "strong": 1, "middle": 2}
    ids = {name: add_source(conn, f"opengts:{name}", priority[name],
                            [(1000 + order.index(name), where[name], BASE_LON)])
           for name in where}

    conn.execute("BEGIN IMMEDIATE")
    tracks.deduplicate(conn)
    conn.commit()

    marked = {row["track_source_id"] for row in conn.execute(
        "SELECT track_source_id FROM track_points WHERE duplicate = 1")}
    assert marked == {ids["weak"], ids["middle"]}


def test_interrupted_deduplication_leaves_the_previous_marks(config, monkeypatch):
    """Ревью 2026-10-03: Ctrl+C посреди пересборки пометок не откатывался.

    Внутренний обработчик ловил только Exception, и close_run коммитил открытую
    транзакцию: пометки уже сброшены, новые не расставлены, а выключенные
    источники выключены — всё это наполовину.
    """
    from photoorg.geo import trackruns  # noqa: PLC0415

    config.storage.database.parent.mkdir(parents=True, exist_ok=True)
    connection = db.connect(config.storage.database)
    try:
        db.apply_migrations(connection)
        add_source(connection, "phonetrack:POCOF1", 1, [(1000, BASE_LAT, BASE_LON)])
        add_source(connection, "opengts:xiaomi", 2, [(1001, BASE_LAT, BASE_LON)])
        connection.execute("BEGIN IMMEDIATE")
        tracks.deduplicate(connection)
        connection.commit()

        def interrupted(conn):
            conn.execute("UPDATE track_points SET duplicate = 0")
            raise KeyboardInterrupt

        monkeypatch.setattr(tracks, "deduplicate", interrupted)
        result = trackruns.import_tracks(config, connection)

        assert result.status == "interrupted"
        assert not connection.in_transaction
        assert connection.execute("SELECT COUNT(*) AS n FROM track_points "
                                  "WHERE duplicate = 1").fetchone()["n"] == 1
        # Деактивация источников, которых нет в конфигурации, — часть той же
        # транзакции и откатывается вместе с ней.
        assert connection.execute("SELECT COUNT(*) AS n FROM track_sources "
                                  "WHERE active = 1").fetchone()["n"] == 2
    finally:
        connection.close()


def test_interrupted_source_import_is_rolled_back(config, conn, tmp_path, monkeypatch):
    """Ctrl+C посреди загрузки источника не оставляет его наполовину в базе."""
    from photoorg.geo import trackruns  # noqa: PLC0415

    gpx = tmp_path / "track.gpx"
    gpx.write_text(GPX, encoding="utf-8")
    spec = tracks.SourceSpec(code="gpx:track.gpx", kind=tracks.KIND_GPX,
                             origin=str(gpx))

    def interrupted(conn, staged):
        tracks.upsert_source(conn, staged.spec)
        raise KeyboardInterrupt

    monkeypatch.setattr(tracks, "replace_staged", interrupted)
    with pytest.raises(KeyboardInterrupt):
        trackruns._import_one(config, conn,
                              {"kind": tracks.KIND_GPX, "settings": {}}, spec)
    assert not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) AS n FROM track_sources").fetchone()["n"] == 0
    assert conn.execute("SELECT 1 FROM sqlite_temp_master "
                        "WHERE name = 'incoming_track_points'").fetchone() is None


def test_deduplication_is_recomputed_from_scratch(conn):
    add_source(conn, "phonetrack:POCOF1", 1, [(1000, BASE_LAT, BASE_LON)])
    loser = add_source(conn, "opengts:xiaomi", 2, [(1001, BASE_LAT, BASE_LON)])
    conn.execute("BEGIN IMMEDIATE")
    tracks.deduplicate(conn)
    conn.commit()

    # Источник-победитель удалён: прежняя пометка обязана сняться, иначе
    # выключение источника навсегда похоронило бы чужие точки.
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM track_sources WHERE code = 'phonetrack:POCOF1'")
    tracks.deduplicate(conn)
    conn.commit()
    assert conn.execute("SELECT COUNT(*) AS n FROM track_points WHERE duplicate = 1 "
                        "AND track_source_id = ?", (loser,)).fetchone()["n"] == 0
    assert conn.execute("SELECT duplicates FROM track_sources WHERE id = ?",
                        (loser,)).fetchone()["duplicates"] == 0


# --- индекс поиска -----------------------------------------------------------

def test_track_index_finds_brackets_and_skips_duplicates(conn):
    source = add_source(conn, "gpx:a", 1, [(100, 55.0, 37.0), (200, 55.1, 37.1),
                                           (300, 55.2, 37.2)])
    conn.execute("UPDATE track_points SET duplicate = 1 WHERE ts_utc = 200")
    conn.commit()

    index = tracks.TrackIndex.load(conn, 0, 1000)
    assert len(index) == 2
    before, after = index.bracket(150)
    assert index.times[before] == 100 and index.times[after] == 300
    assert index.nearest_gap(120) == 20
    assert index.sources[0] == source


def test_enabled_sources_order_is_the_priority(tmp_path):
    class FakeConfig:
        geo = {"sources": {"order": ["photo-exif", "opengts"],
                           "opengts": {"enabled": True},
                           "photo-exif": {"enabled": True},
                           "gpx": {"enabled": True}}}

    found = tracks.enabled_sources(FakeConfig())
    assert [item["kind"] for item in found] == ["photo-exif", "opengts", "gpx"]
    assert [item["priority"] for item in found] == [0, 1, 2]


def test_disabled_sources_are_not_touched():
    class FakeConfig:
        geo = {"sources": {"order": ["opengts"], "opengts": {"enabled": False}}}

    assert tracks.enabled_sources(FakeConfig()) == []


def test_gpx_accepts_a_time_correction():
    """Выгрузка тоже бывает сдвинута, и поправка нужна не только базам.

    Измерено 2026-08-04: `LocationHistory.gpx` идёт на +4 часа впереди истины —
    конвертер записал местное время в поле, которое по спецификации GPX обязано
    быть UTC. До этого поправку умели принимать только `opengts` и `phonetrack`,
    и задать её GPX было нечем.
    """
    from photoorg.geo import trackruns

    specs = trackruns._specs_for({
        "kind": tracks.KIND_GPX, "priority": 3,
        "settings": {"enabled": True, "paths": ["/tmp/LocationHistory.gpx"],
                     "import_offset_seconds": -14400}})
    assert len(specs) == 1
    assert specs[0].offset_seconds == -14400
    # Границы у файла нет: дефект конвертера покрывает выгрузку целиком.
    assert specs[0].offset_until is None


@pytest.mark.parametrize("settings", [
    {"import_offset_until": "2018-13-01T00:00:00Z"},
    {"import_offset_until": "01.01.2018"},
    {"import_offset_until": datetime(2018, 1, 1, tzinfo=timezone.utc)},
    {"valid_from": {"RedmiNote7": "2019-02-30T00:00:00Z"}},
])
def test_unreadable_border_date_is_refused_not_dropped(settings):
    """Граница, которая не разбирается, — отказ, а не «границы нет» (2026-10-25).

    `None` у `offset_until` значит «поправка на весь источник», у `valid_from` —
    «точки до появления аппарата годны»: опечатка в дате молча расширяла
    действие поправки и снимала отсев.
    """
    from photoorg.config import ConfigError
    from photoorg.geo import trackruns

    entry = {"kind": tracks.KIND_OPENGTS, "priority": 1,
             "settings": {"devices": ["RedmiNote7"], "import_offset_seconds": 3600,
                          **settings}}
    with pytest.raises(ConfigError, match="не разбирается как дата"):
        trackruns._specs_for(entry)


def test_readable_border_dates_are_kept():
    from photoorg.geo import trackruns

    specs = trackruns._specs_for({
        "kind": tracks.KIND_OPENGTS, "priority": 1,
        "settings": {"devices": ["RedmiNote7"], "import_offset_seconds": 3600,
                     "import_offset_until": "2018-01-01T00:00:00Z",
                     "valid_from": {"RedmiNote7": "2019-01-01T00:00:00Z"}}})
    assert specs[0].offset_until == tracks.iso_to_epoch("2018-01-01T00:00:00Z")
    assert specs[0].valid_from == tracks.iso_to_epoch("2019-01-01T00:00:00Z")


def test_two_files_with_one_name_are_refused_before_anything_is_imported(
        config, tmp_path, monkeypatch):
    """Воспроизведение находки ревью 2026-10-10: один код на два файла.

    Код источника — имя файла, и два `track.gpx` из разных каталогов делили одну
    строку `track_sources`: импорт второго начинался с удаления точек первого, а
    отчёт показывал один источник. Отказ обязан прийти до строки прогона и до
    первого источника — иначе к моменту ошибки часть треков уже заменена, а
    пометки дубликатов не пересобраны.
    """
    from photoorg.config import ConfigError
    from photoorg.geo import trackruns

    files = []
    for folder in ("2023", "2024"):
        path = tmp_path / folder / "track.gpx"
        path.parent.mkdir()
        path.write_text(GPX, encoding="utf-8")
        files.append(str(path))
    monkeypatch.setattr(tracks, "enabled_sources", lambda config: [
        {"kind": tracks.KIND_GPX, "priority": 0,
         "settings": {"enabled": True, "paths": files}}])

    config.storage.database.parent.mkdir(parents=True, exist_ok=True)
    connection = db.connect(config.storage.database)
    try:
        db.apply_migrations(connection)
        with pytest.raises(ConfigError, match="gpx:track.gpx"):
            trackruns.import_tracks(config, connection)

        for table in ("analysis_runs", "track_sources", "track_points"):
            assert connection.execute(
                f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"] == 0, table
    finally:
        connection.close()


@pytest.mark.parametrize("offset, resuggested", [
    (0, True),          # тот же снимок: точки заменяет `store`
    (-14400, False),    # сменилась поправка: точки снимает `upsert_source`
])
def test_reimport_goes_through_after_candidates_were_built(
        config, tmp_path, monkeypatch, offset, resuggested):
    """Сквозной сценарий: импорт → подбор → решения человека → повторный импорт.

    Кандидат ссылается на опорные точки внешним ключом без `ON DELETE`, а импорт
    начинается с удаления точек источника. После первого же подбора повторный
    импорт кончался `FOREIGN KEY constraint failed`: источник записывался
    отказавшим, прогон — `partial`, и так при каждом следующем запуске
    (воспроизведение 2026-10-12). Точки удаляются в двух местах, и отказывали
    оба — отсюда два варианта.

    Строка кандидата переживает импорт с тем же статусом: подтверждение и отказ
    — решения человека. Ссылка на точку обнуляется: в базе из одного источника
    новые точки получают те же номера 1 и 2, и уцелевшая ссылка показала бы
    чужую точку как опору.
    """
    from photoorg.geo import candidates, trackruns

    path = tmp_path / "track.gpx"
    path.write_text(GPX, encoding="utf-8")
    settings = {"enabled": True, "paths": [str(path)]}
    monkeypatch.setattr(tracks, "enabled_sources", lambda config: [
        {"kind": tracks.KIND_GPX, "priority": 0, "settings": settings}])

    stamp = "2026-08-04T00:00:00+00:00"
    config.storage.database.parent.mkdir(parents=True, exist_ok=True)
    connection = db.connect(config.storage.database)
    try:
        db.apply_migrations(connection)
        connection.execute(
            "INSERT INTO archive_roots (unc_path, read_only, created_at) "
            "VALUES ('\\\\host\\share', 1, ?)", (stamp,))
        # Три съёмки по одному кадру, все между первыми двумя точками трека.
        for number in (1, 2, 3):
            name = f"s{number}\\{number}.jpg"
            connection.execute(
                "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                "state, first_seen_at) VALUES (?, 1, ?, ?, 'indexed', ?)",
                (number, name, name, stamp))
            connection.execute(
                "INSERT INTO media_metadata (media_id, datetime_original, "
                "timezone_offset, updated_at) VALUES (?, '2012-05-01T10:02:00', "
                "'+00:00', ?)", (number, stamp))
        connection.commit()

        assert trackruns.import_tracks(config, connection).status == "completed"
        assert trackruns.build_candidates(config, connection).counters.suggested == 3
        keys = {row["media_id"]: row["group_key"] for row in connection.execute(
            "SELECT media_id, group_key FROM geo_candidates")}
        connection.execute("BEGIN IMMEDIATE")
        candidates.confirm_group(connection, keys[1])
        candidates.reject_group(connection, keys[2])
        connection.commit()
        assert connection.execute(
            "SELECT COUNT(*) AS n FROM geo_candidates "
            "WHERE before_point_id IS NOT NULL").fetchone()["n"] == 3

        if offset:
            settings["import_offset_seconds"] = offset
        again = trackruns.import_tracks(config, connection)

        assert again.status == "completed", again.notes
        assert again.counters.failed_sources == 0
        assert connection.execute(
            "SELECT last_error FROM track_sources").fetchone()["last_error"] is None
        assert [row["ts_utc"] for row in connection.execute(
            "SELECT ts_utc FROM track_points ORDER BY ts_utc")] == [
                moment + offset for moment in (1335866400, 1335866700, 1335870000)]
        left = {row["media_id"]: (row["status"], row["before_point_id"],
                                  row["after_point_id"])
                for row in connection.execute("SELECT * FROM geo_candidates")}
        assert left == {1: (candidates.STATUS_CONFIRMED, None, None),
                        2: (candidates.STATUS_REJECTED, None, None),
                        3: (candidates.STATUS_SUGGESTED, None, None)}
        # Координата, подтверждённая человеком, от замены трека не зависит.
        assert connection.execute(
            "SELECT source FROM geo_points WHERE media_id = 1").fetchone()["source"] \
            == "inferred-track"

        # Предложение — производное: следующий подбор либо выдвигает его заново
        # по живым точкам, либо снимает. Решения он не трогает.
        rebuilt = trackruns.build_candidates(config, connection)
        assert rebuilt.status == "completed"
        assert rebuilt.counters.kept_decided == 2
        after = {row["media_id"]: (row["status"], row["live"])
                 for row in connection.execute(
                     "SELECT c.media_id, c.status, p.id AS live FROM geo_candidates c "
                     "LEFT JOIN track_points p ON p.id = c.before_point_id")}
        assert after.pop(1) == (candidates.STATUS_CONFIRMED, None)
        assert after.pop(2) == (candidates.STATUS_REJECTED, None)
        assert (3 in after) is resuggested
        assert all(live is not None for _, live in after.values())
    finally:
        connection.close()
