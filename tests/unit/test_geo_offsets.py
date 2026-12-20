"""Поправки часов камер (этап 7б.2).

Ключевые утверждения плана, которые здесь проверяются:

* сдвиг кампании 2018 постоянен внутри дня съёмки — нулевой разброс и есть
  признак пакетной операции;
* кадры с родным GPS дают ненулевой разброс и поправкой часов не считаются;
* численный подбор сходится к известному ответу на съёмке в движении;
* на статичной съёмке подбор отказывается давать ответ, а не выдаёт случайное
  значение.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import db, review
from photoorg.geo import offsets, trackruns, tracks


@pytest.fixture
def conn(tmp_path: Path):
    connection = db.connect(tmp_path / "catalog.sqlite3")
    db.apply_migrations(connection)
    connection.execute(
        "INSERT INTO archive_roots (unc_path, read_only, created_at) "
        "VALUES ('\\\\\\\\host\\\\share', 1, '2026-08-04T00:00:00+00:00')")
    connection.execute(
        "INSERT INTO analysis_runs (stage, app_version, started_at, status) "
        "VALUES ('geo', '0.1.0', '2026-08-04T00:00:00+00:00', 'completed')")
    connection.commit()
    yield connection
    connection.close()


def add_media(conn, rel_path: str, taken_at: str, camera: str, *,
              gps_datetime: str | None = None, source: str = "legacy-manual",
              latitude: float = 55.0, longitude: float = 37.0) -> int:
    cursor = conn.execute(
        "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, state, "
        "first_seen_at) VALUES (1, ?, ?, 'indexed', '2026-08-04T00:00:00+00:00')",
        (rel_path, rel_path.lower()))
    media_id = int(cursor.lastrowid)
    conn.execute(
        "INSERT INTO media_metadata (media_id, datetime_original, camera_model, "
        "updated_at) VALUES (?,?,?,'2026-08-04T00:00:00+00:00')",
        (media_id, taken_at, camera))
    if gps_datetime:
        conn.execute(
            "INSERT INTO geo_points (media_id, analysis_run_id, latitude, longitude, "
            "source, status, gps_datetime, updated_at) "
            "VALUES (?,1,?,?,?, 'confirmed', ?, '2026-08-04T00:00:00+00:00')",
            (media_id, latitude, longitude, source, gps_datetime))
    conn.commit()
    return media_id


# --- восстановление ----------------------------------------------------------

def test_campaign_offset_is_constant_within_a_day(conn):
    """Пакетная операция 2018 года применила один сдвиг ко всем кадрам дня."""
    for minute in range(3):
        add_media(conn, f"2012\\Поездка\\IMG_{minute}.jpg",
                  f"2012-08-14T10:0{minute}:30", "Canon EOS 500D",
                  gps_datetime=f"2012-08-14T06:0{minute}:30Z")

    found = offsets.recover(conn)
    assert len(found) == 1
    group = found[0]
    assert group.seconds == 4 * 3600
    assert group.spread == 0
    assert group.samples == 3
    assert group.native_gps is False
    assert group.camera == "Canon EOS 500D"
    assert group.day == "2012-08-14"


def test_recovered_offset_applies_to_the_corrected_day(conn):
    folder = "2012\\Поездка"
    first = f"{folder}\\a.jpg"
    add_media(conn, first, "2012-08-13T10:00:00", "500D",
              gps_datetime="2012-08-14T06:00:00Z")
    add_media(conn, f"{folder}\\b.jpg", "2012-08-13T10:10:00", "500D",
              gps_datetime="2012-08-14T06:10:00Z")
    review.add_override(conn, scope_type=review.SCOPE_FOLDER, scope_value=folder,
                        kind=review.KIND_SHIFT, seconds=24 * 3600)

    group, = offsets.recover(conn)
    assert group.day == "2012-08-14"
    assert group.seconds == 4 * 3600
    assert offsets.frames_in_scope(conn, group.scope_value) == 2
    offsets.save(conn, scope_value=group.scope_value, seconds=group.seconds,
                 method=offsets.METHOD_RECOVERED, run_id=1)
    found = offsets.offset_for(offsets.active(conn), first, "2012-08-14T10:00:00", "500D")
    assert found["seconds"] == group.seconds


def test_native_gps_is_not_recorded_as_a_clock_offset(conn):
    """Nikon D5300 пишет своё время сам: расхождение плавает от кадра к кадру."""
    for index, second in enumerate((1, 2, 1)):
        add_media(conn, f"2015\\Лес\\DSC_{index}.jpg",
                  f"2015-06-01T12:0{index}:0{second}", "NIKON D5300",
                  gps_datetime=f"2015-06-01T09:0{index}:00Z", source="exif")

    found = offsets.recover(conn)
    assert len(found) == 1
    assert found[0].spread > 0
    assert found[0].native_gps is True


def test_group_without_a_single_legacy_file_is_not_a_campaign_trace(conn):
    add_media(conn, "2016\\Дом\\a.jpg", "2016-01-01T12:00:00", "iPhone",
              gps_datetime="2016-01-01T09:00:00Z", source="exif")
    add_media(conn, "2016\\Дом\\b.jpg", "2016-01-01T12:10:00", "iPhone",
              gps_datetime="2016-01-01T09:10:00Z", source="exif")

    found = offsets.recover(conn)
    assert found[0].native_gps is True


def test_build_offsets_does_not_save_a_mixed_gps_group(config, conn):
    add_media(conn, "2016\\Дом\\a.jpg", "2016-01-01T12:00:00", "Canon",
              gps_datetime="2016-01-01T08:00:00Z")
    add_media(conn, "2016\\Дом\\b.jpg", "2016-01-01T12:10:00", "Canon",
              gps_datetime="2016-01-01T09:10:00Z", source="exif")

    result = trackruns.build_offsets(config, conn, solve=False)
    group, = result.recovered
    assert group.native_gps and group.spread == 3600
    assert result.counters.recovered == 0
    assert offsets.active(conn) == {}


def test_equal_priority_offsets_use_the_newest_row(conn):
    for method, seconds in (("old-import", 3600), ("old-manual", 7200)):
        offsets.save(conn, scope_value="test", seconds=seconds, method=method, run_id=1)
    key = f"{offsets.SCOPE_FOLDER_DAY}:test"
    assert offsets.active(conn)[key]["seconds"] == 7200


def test_group_key_separates_folders_days_and_cameras():
    first = offsets.group_key("2012\\Поездка\\a.jpg", "2012-08-14T10:00:00", "500D")
    same = offsets.group_key("2012\\Поездка\\b.jpg", "2012-08-14T23:59:00", "500D")
    other_day = offsets.group_key("2012\\Поездка\\c.jpg", "2012-08-15T00:01:00", "500D")
    other_camera = offsets.group_key("2012\\Поездка\\d.jpg", "2012-08-14T10:00:00",
                                     "D300")
    assert first == same
    assert other_day != first and other_camera != first


# --- численный подбор --------------------------------------------------------

def moving_track(start: int = 1_335_866_400, count: int = 240) -> tracks.TrackIndex:
    """Трек в движении: точка раз в минуту, шаг около ста метров."""
    rows = [{"id": index + 1, "ts_utc": start + index * 60,
             "latitude": 55.0 + index * 0.001, "longitude": 37.0,
             "accuracy_m": None, "track_source_id": 1} for index in range(count)]
    return tracks.TrackIndex(rows)


def static_track(start: int = 1_335_866_400, count: int = 240) -> tracks.TrackIndex:
    """Трек стоящего человека: координата одна и та же весь день."""
    rows = [{"id": index + 1, "ts_utc": start + index * 60,
             "latitude": 55.0, "longitude": 37.0, "accuracy_m": None,
             "track_source_id": 1} for index in range(count)]
    return tracks.TrackIndex(rows)


def test_solver_recovers_a_known_offset_on_a_moving_shoot():
    index = moving_track()
    true_offset = 3 * 3600
    # Кадры сняты в известных точках трека, но часы камеры врут на три часа.
    positions = range(20, 200, 10)
    times = [index.times[position] + true_offset for position in positions]
    coordinates = [(index.latitudes[position], index.longitudes[position])
                   for position in positions]

    result = offsets.solve_group(index, times, coordinates)
    assert result is not None
    assert result.accepted is True
    assert result.seconds == true_offset
    assert result.contrast >= offsets.MIN_CONTRAST


def test_solver_refuses_a_flat_minimum_on_a_static_shoot():
    index = static_track()
    times = [index.times[position] + 7200 for position in range(20, 200, 10)]
    coordinates = [(55.0, 37.0)] * len(times)

    result = offsets.solve_group(index, times, coordinates)
    assert result is not None
    assert result.accepted is False, "стоящая съёмка не даёт информации о сдвиге"
    assert result.contrast < offsets.MIN_CONTRAST


def test_solver_refuses_a_plateau_even_with_a_distant_bad_shift():
    index = tracks.TrackIndex([
        {"id": number, "ts_utc": moment, "latitude": 56.0 if number == 1 else 55.0,
         "longitude": 37.0, "accuracy_m": None, "track_source_id": 1}
        for number, moment in enumerate(range(-600, 601, 300), 1)])
    times = [0] * 20
    result = offsets.solve_group(index, times, [(55.0, 37.0)] * 20,
                                 step=300, span=600)
    assert result is not None
    assert result.accepted is False
    assert result.contrast < offsets.MIN_CONTRAST


def test_solver_refuses_a_second_separate_good_minimum():
    index = moving_track(start=0, count=11)
    index.latitudes[0] = index.latitudes[10]
    result = offsets.solve_group(index, [300] * 20,
                                 [(index.latitudes[0], 37.0)] * 20,
                                 step=300, span=300)
    assert result is not None
    assert result.accepted is False


def test_solver_returns_nothing_without_a_track():
    empty = tracks.TrackIndex([])
    assert offsets.solve_group(empty, [1, 2, 3]) is None


# --- сверка чужой шкалы времени ---------------------------------------------

def campaign_frames(index, scale_shift: int, camera_offset: int, positions):
    """Кадры кампании: место взято с трека, время GPS записано по чужой шкале.

    `camera_offset` — истинный сдвиг часов камеры относительно настоящего UTC,
    то есть та величина, которую и требуется восстановить. В самом файле её нет:
    разность `DateTimeOriginal − GPSDateTime` даёт `camera_offset − scale_shift`.
    """
    return [(index.times[position] + camera_offset,        # часы камеры
             index.times[position] + scale_shift,          # GPSDateTime кампании
             index.latitudes[position], index.longitudes[position])
            for position in positions]


def test_shifted_foreign_scale_is_detected_and_corrected(conn, monkeypatch):
    """Оператор писал время из своей выгрузки, и она шла на четыре часа впереди.

    Места он брал оттуда же, поэтому они совпадают с треком точно, а записанное
    рядом время — нет. Гипотеза проверяется, а не подбирается: на статичной
    съёмке свободный поиск минимума неустойчив, а выбор из двух вариантов — нет.
    """
    index = moving_track()
    anchors = campaign_frames(index, offsets.LEGACY_SCALE_SHIFT_SECONDS,
                              camera_offset=3600, positions=range(20, 200, 10))
    monkeypatch.setattr(offsets.TrackIndex, "load",
                        classmethod(lambda cls, *args, **kwargs: index))

    seconds, scale, verified = offsets._measure_against_track(conn, anchors)
    assert scale == offsets.LEGACY_SCALE_SHIFT_SECONDS
    assert verified is True
    assert seconds == 3600, "сдвиг часов считается от трека, а не от чужого времени"


def test_unshifted_scale_is_left_alone(conn, monkeypatch):
    index = moving_track()
    anchors = campaign_frames(index, 0, camera_offset=3600,
                              positions=range(20, 200, 10))
    monkeypatch.setattr(offsets.TrackIndex, "load",
                        classmethod(lambda cls, *args, **kwargs: index))

    seconds, scale, verified = offsets._measure_against_track(conn, anchors)
    assert scale == 0
    assert verified is True
    assert seconds == 3600


def test_static_shoot_keeps_the_correction_but_marks_it_unverified(conn, monkeypatch):
    """Простоявшая на месте съёмка одинаково хороша при обеих гипотезах.

    Различить их там нечем — но инструмент у кампании был один, и на всех
    съёмках, где сверка удалась, сдвиг оказался одним и тем же. Поэтому поправка
    применяется и здесь, а отчёт называет её непроверенной: молча оставить
    заведомо смещённую величину хуже, чем применить общее правило и сказать об
    этом вслух.
    """
    index = static_track()
    anchors = campaign_frames(index, offsets.LEGACY_SCALE_SHIFT_SECONDS,
                              camera_offset=3600, positions=range(20, 200, 10))
    monkeypatch.setattr(offsets.TrackIndex, "load",
                        classmethod(lambda cls, *args, **kwargs: index))

    seconds, scale, verified = offsets._measure_against_track(conn, anchors)
    assert seconds == 3600
    assert scale == offsets.LEGACY_SCALE_SHIFT_SECONDS
    assert verified is False


# --- хранение и приоритет ----------------------------------------------------

def test_manual_offset_outranks_solved_and_recovered(conn):
    key = offsets.group_key("2012\\Поездка\\a.jpg", "2012-08-14T10:00:00", "500D")
    conn.execute("BEGIN IMMEDIATE")
    offsets.save(conn, scope_value=key, seconds=3600,
                 method=offsets.METHOD_RECOVERED, run_id=1)
    offsets.save(conn, scope_value=key, seconds=7200,
                 method=offsets.METHOD_SOLVED, run_id=1)
    offsets.save(conn, scope_value=key, seconds=10800,
                 method=offsets.METHOD_MANUAL, run_id=1)
    conn.commit()

    active = offsets.active(conn)
    found = offsets.offset_for(active, "2012\\Поездка\\a.jpg", "2012-08-14T10:00:00",
                               "500D")
    assert found["seconds"] == 10800
    assert found["method"] == offsets.METHOD_MANUAL


def test_only_a_human_decision_cancels_solving():
    """Восстановленное из EXIF — показание чужого инструмента, а не решение.

    `GPSDateTime` кампании записал GeoSetter из своей выгрузки; та шла на
    +4 часа впереди истины, и восстановленная величина унаследовала сдвиг молча.
    Трек обязан иметь право её опровергнуть, иначе ошибка источника становится
    неопровержимой: съёмка со сдвигом «уже известным» на подбор не отправлялась.
    """
    assert offsets.blocks_solving(offsets.METHOD_MANUAL) is True
    assert offsets.blocks_solving(offsets.METHOD_RECOVERED) is False
    assert offsets.blocks_solving(offsets.METHOD_SOLVED) is False


def test_frames_in_scope_counts_only_that_shoot(conn, monkeypatch):
    """Ручная поправка ставится на съёмку, и съёмка обязана существовать.

    Ключ вводится руками с экрана кандидатов; опечатка в нём создала бы поправку,
    которая никогда ни к чему не применится, — и это молчаливая потеря работы
    человека, а не ошибка, которую видно.
    """
    add_media(conn, "2022\\Школа\\a.jpg", "2022-10-28T09:10:00", "600D")
    add_media(conn, "2022\\Школа\\b.jpg", "2022-10-28T09:20:00", "600D")
    add_media(conn, "2022\\Школа\\c.jpg", "2022-10-29T09:20:00", "600D")  # другой день
    add_media(conn, "2022\\Школа\\d.jpg", "2022-10-28T09:30:00", "5D")    # другая камера
    add_media(conn, "2022/Школа|А/e.jpg", "2022-10-28T09:40:00", "600D|II")
    add_media(conn, "2022\\Школа\\Соседи\\f.jpg", "2022-10-28T09:50:00", "600D")

    key = offsets.group_key("2022\\Школа\\a.jpg", "2022-10-28T09:10:00", "600D")
    visits = []
    folder_of = offsets.folder_of

    def track_folder(rel_path):
        visits.append(rel_path)
        return folder_of(rel_path)

    monkeypatch.setattr(offsets, "folder_of", track_folder)
    assert offsets.frames_in_scope(conn, key) == 2
    assert len(visits) <= 3
    assert offsets.frames_in_scope(conn, "2022\\опечатка\\|2022-10-28|600D") == 0
    assert offsets.frames_in_scope(conn, "2022\\школа|а\\|2022-10-28|600D|II") == 1


def test_frames_in_scope_uses_the_effective_day_even_without_an_exif_date(conn):
    shifted = add_media(conn, "day\\a.jpg", "2022-10-28T23:50:00", "600D")
    undated = add_media(conn, "day\\b.jpg", None, "600D")
    conn.executemany(
        "INSERT INTO media_dates (media_id, effective_at, source, updated_at) "
        "VALUES (?, '2022-10-29T00:10:00', 'manual', 'then')",
        [(shifted,), (undated,)])
    assert offsets.frames_in_scope(conn, "day\\|2022-10-29|600D") == 2
    assert offsets.frames_in_scope(conn, "day\\|2022-10-28|600D") == 0


def test_saving_the_same_scope_updates_instead_of_duplicating(conn):
    key = offsets.group_key("2013\\Море\\a.jpg", "2013-07-01T10:00:00", "D300")
    conn.execute("BEGIN IMMEDIATE")
    offsets.save(conn, scope_value=key, seconds=3600,
                 method=offsets.METHOD_SOLVED, run_id=1)
    offsets.save(conn, scope_value=key, seconds=5400,
                 method=offsets.METHOD_SOLVED, run_id=1)
    conn.commit()

    rows = list(conn.execute("SELECT seconds FROM geo_time_offsets"))
    assert len(rows) == 1
    assert rows[0]["seconds"] == 5400
