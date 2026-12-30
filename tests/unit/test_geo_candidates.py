"""Оценка неопределённости кандидата (этап 7б.3).

Кандидат — предположение, и его цена выражена в метрах. Занизить оценку значит
выдать догадку за факт; завысить — отсечь порогом верную координату и заодно
заставить человека не доверять тому, что подобрано правильно.
"""

from __future__ import annotations

import pytest

from photoorg.geo import candidates as mod

# Точки задаются выражениями, а не литералами: pre-commit hook блокирует в
# индексе строки вида `\d+\.\d{4,}` — они неотличимы от настоящих координат.
BASE_LAT, BASE_LON = 55.75, 37.6


def candidate(media_id: int, latitude: float, longitude: float,
              uncertainty_m: float, drift_m: float | None = None) -> mod.Candidate:
    """Кандидат с оценкой `uncertainty_m`; по умолчанию всё сверх 50 м — уход."""
    return mod.Candidate(
        media_id=media_id, latitude=latitude, longitude=longitude,
        track_source_id=1, before_point_id=1, after_point_id=2,
        gap_seconds=1000, span_m=0.0, uncertainty_m=uncertainty_m,
        method=mod.METHOD_NEAREST, group_key="съёмка", offset_seconds=10800,
        offset_method="manual",
        drift_m=(uncertainty_m - mod.DEFAULT_ACCURACY_M if drift_m is None
                 else drift_m))


def test_static_group_is_not_charged_for_a_walk_it_did_not_take():
    """Съёмка признана статичной — значит гипотеза «человек ушёл» опровергнута.

    Индивидуальная оценка закладывает уход пешком на всё время до ближайшей
    точки: при редком треке это полтора километра. Но статичной группа стала
    именно потому, что все её точки уложились в радиус, и держать в оценке уже
    опровергнутую гипотезу — значит противоречить собственным данным.
    """
    items = [candidate(1, BASE_LAT, BASE_LON, 1550.0),
             candidate(2, BASE_LAT + 3e-4, BASE_LON, 1550.0)]

    collapsed = mod.collapse_static(items, radius_m=300.0)

    assert {item.method for item in collapsed} == {mod.METHOD_STATIC}
    assert collapsed[0].uncertainty_m < 400.0


def test_static_estimate_still_covers_the_whole_shoot():
    """Одна точка на всех обязана накрывать разброс: занижать нельзя."""
    items = [candidate(1, BASE_LAT, BASE_LON, 60.0),
             candidate(2, BASE_LAT + 18e-4, BASE_LON, 60.0)]

    collapsed = mod.collapse_static(items, radius_m=300.0)
    spread = mod.haversine(collapsed[0].latitude, collapsed[0].longitude,
                           BASE_LAT, BASE_LON)

    assert collapsed[0].uncertainty_m >= spread


def test_static_estimate_keeps_the_source_accuracy():
    """Статичность опровергает уход, но не точность источника.

    Граница группы стояла на 50 м умолчания: при точности источника в
    километр одна точка на всех выходила точнее любого своего кадра
    (FINDINGS, 2026-10-17).
    """
    accuracy = 1000.0
    items = [candidate(1, BASE_LAT, BASE_LON, accuracy + 1500.0, drift_m=1500.0),
             candidate(2, BASE_LAT + 3e-4, BASE_LON, accuracy + 1500.0, drift_m=1500.0)]

    collapsed = mod.collapse_static(items, radius_m=300.0)

    assert {item.method for item in collapsed} == {mod.METHOD_STATIC}
    assert accuracy + 300.0 <= collapsed[0].uncertainty_m < accuracy + 1500.0


def test_match_frame_reports_the_walk_separately():
    """`drift_m` — ровно слагаемое ухода внутри `uncertainty_m`."""
    index = mod.TrackIndex([
        {"id": point, "ts_utc": moment, "latitude": BASE_LAT, "longitude": BASE_LON,
         "accuracy_m": 400.0, "track_source_id": 1}
        for point, moment in ((1, 0), (2, 3600))])
    settings = {"max_gap_seconds": 1800, "interpolate_below": 300,
                "max_uncertainty_m": 10_000.0}

    found, reason = mod.match_frame(index, 600, settings, offset_seconds=0,
                                    offset_method="manual", group_key="k",
                                    media_id=1)

    assert reason == ""
    assert found.drift_m == 600 * mod.DEFAULT_SPEED_MPS
    assert found.uncertainty_m == 400.0 + found.drift_m


@pytest.mark.parametrize(("west", "east", "middle"), [
    (180 - 1e-3, -180 + 1e-3, -180),
    (-180 + 1e-3, 180 - 1e-3, -180),
    (30, 30 + 2e-3, 30 + 1e-3),
])
def test_interpolates_along_the_short_arc(west, east, middle):
    index = mod.TrackIndex([
        {"id": point, "ts_utc": moment, "latitude": 0, "longitude": longitude,
         "accuracy_m": 5, "track_source_id": 1}
        for point, moment, longitude in ((1, 0, west), (2, 100, east))])
    settings = {"max_gap_seconds": 100, "interpolate_below": 100,
                "max_uncertainty_m": 1_000}
    found, _ = mod.match_frame(index, 50, settings, offset_seconds=0,
                               offset_method="manual", group_key="k", media_id=1)
    assert found.method == mod.METHOD_INTERPOLATED
    assert found.longitude == pytest.approx(middle)


def test_nearest_when_the_bracketing_track_points_belong_to_different_sources():
    index = mod.TrackIndex([
        {"id": point, "ts_utc": moment, "latitude": 0, "longitude": longitude,
         "accuracy_m": 5, "track_source_id": point}
        for point, moment, longitude in ((1, 0, 30), (2, 100, 30 + 2e-3))])
    settings = {"max_gap_seconds": 100, "interpolate_below": 100,
                "max_uncertainty_m": 1_000}
    found, _ = mod.match_frame(index, 60, settings, offset_seconds=0,
                               offset_method="manual", group_key="k", media_id=1)
    assert found.method == mod.METHOD_NEAREST
    assert found.track_source_id == 2
    assert (found.before_point_id, found.after_point_id) == (None, 2)


def test_moving_shoot_is_left_alone():
    """Разброс больше радиуса — это перемещение, и группировать его нечестно."""
    items = [candidate(1, BASE_LAT, BASE_LON, 100.0),
             candidate(2, BASE_LAT + 4e-2, BASE_LON, 100.0)]

    assert mod.collapse_static(items, radius_m=300.0) == items


def test_stale_suggestions_disappear_but_decisions_stay(tmp_path):
    """Пересчёт обязан убирать предложения, которые он больше не выдвигает.

    Кандидаты обновляются по `media_id`. Кадр, переставший получать предложение
    (уточнился сдвиг часов, изменился трек), сохранял бы прежнее навсегда — и в
    интерфейсе оно выглядело бы результатом последнего прогона.
    """
    from photoorg import db

    conn = db.connect(tmp_path / "catalog.sqlite3")
    try:
        db.apply_migrations(conn)
        conn.execute(
            "INSERT INTO archive_roots (unc_path, read_only, created_at) "
            "VALUES ('\\\\host\\share', 1, '2026-08-04T00:00:00+00:00')")
        for number in (1, 2, 3):
            conn.execute(
                "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                "state, first_seen_at) VALUES (?, 1, ?, ?, 'indexed', "
                "'2026-08-04T00:00:00+00:00')",
                (number, f"a\\{number}.jpg", f"a\\{number}.jpg"))
        for run in (7, 8):
            conn.execute(
                "INSERT INTO analysis_runs (id, stage, app_version, started_at, status) "
                "VALUES (?, 'geo', '0.1.0', '2026-08-04T00:00:00+00:00', 'completed')",
                (run,))
        rows = [(1, 7, mod.STATUS_SUGGESTED),      # устарел: прогон 8 его не выдвинул
                (2, 7, mod.STATUS_CONFIRMED),      # решение человека
                (3, 8, mod.STATUS_SUGGESTED)]      # свежий
        for media_id, run, status in rows:
            conn.execute(
                "INSERT INTO geo_candidates (media_id, analysis_run_id, latitude, "
                "longitude, uncertainty_m, method, status, created_at) "
                "VALUES (?,?,?,?,100.0,'nearest',?,'2026-08-04T00:00:00+00:00')",
                (media_id, run, BASE_LAT, BASE_LON, status))
        conn.commit()

        removed = mod.drop_stale(conn, run_id=8)
        conn.commit()

        assert removed == 1
        left = {row["media_id"]: row["status"] for row in
                conn.execute("SELECT media_id, status FROM geo_candidates")}
        assert left == {2: mod.STATUS_CONFIRMED, 3: mod.STATUS_SUGGESTED}
    finally:
        conn.close()


@pytest.mark.parametrize("error, status", [
    (RuntimeError("отказ отметки реестра"), "failed"),
    (KeyboardInterrupt(), "interrupted"),
])
def test_a_failure_after_the_loop_still_closes_the_run(config, tmp_path, monkeypatch,
                                                       error, status):
    """Воспроизведение находки ревью 2026-10-10: отказ в завершающем блоке.

    Снятие устаревших предложений и отметка реестра стоят после защищённого
    цикла, и их собственный обработчик откатывал транзакцию, но прогон не
    закрывал: строка оставалась `running`, а карточка здоровья видела идущий
    этап. Ctrl+C там же оставлял ещё и открытую транзакцию.
    """
    from photoorg import db, dependencies
    from photoorg.geo import trackruns

    def broken(conn, key, *, run_id=None, prepared=None):
        raise error

    monkeypatch.setattr(dependencies, "stamp", broken)
    conn = db.connect(tmp_path / "catalog.sqlite3")
    try:
        db.apply_migrations(conn)
        with pytest.raises(type(error)):
            trackruns.build_candidates(config, conn)

        assert not conn.in_transaction
        row = conn.execute(
            "SELECT status, finished_at FROM analysis_runs WHERE stage = ?",
            (trackruns.STAGE_CANDIDATES,)).fetchone()
        assert row["status"] == status
        assert row["finished_at"] is not None
    finally:
        conn.close()
