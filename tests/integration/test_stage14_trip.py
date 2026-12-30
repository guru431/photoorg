r"""Поездка за диапазон дат: маршрут по подтверждённым точкам и остановки.

Три свойства, каждое из которых легко нарушить незаметно:

* линия строится **только** по подтверждённым координатам: маршрут, проведённый
  через подобранную по треку точку, выглядит ровно как измеренный;
* точка внутри скрытой геозоны из линии убирается — маршрут рвётся, а не
  заворачивает к дому;
* на остановку показываются единицы кадров, и выбор объясним: лучший кадр серии,
  затем резкость.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import db, trips
from photoorg.config import load, writable_dirs

from ..conftest import Client, serve, write_config

NOW = "2026-08-09T00:00:00+00:00"
#: Условные точки теста, два знака после запятой — около километра. Точность
#: выше сюда не попадает намеренно: координаты в репозиторий не коммитятся
#: (`scripts/check_staged.py`).
HOME = (55.75, 37.60)
ROUTE = [(55.80, 37.70), (56.20, 38.10), (56.60, 38.50)]


@pytest.fixture
def journey(tmp_path: Path):
    """Три подтверждённые точки маршрута, одна предположенная и одна дома."""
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
    conn.execute("INSERT INTO analysis_runs (id, stage, app_version, started_at, "
                 "status) VALUES (1,'geo','test',?,'succeeded')", (NOW,))
    conn.execute(
        "INSERT INTO places (id, name, name_source, kind, center_lat, center_lon, "
        "radius_m, member_count, created_at, updated_at) "
        "VALUES (1,'Переславль','manual','manual',?,?,50000,3,?,?)",
        (ROUTE[1][0], ROUTE[1][1], NOW, NOW))

    #: (кадр, день, точка, статус координаты, резкость)
    frames = [
        (1, "2020-07-01", ROUTE[0], "confirmed", 0.2),
        (2, "2020-07-02", ROUTE[1], "confirmed", 0.9),
        (3, "2020-07-03", ROUTE[2], "confirmed", 0.5),
        (4, "2020-07-04", (56.0, 38.0), "suggested", 0.4),
        (5, "2020-07-05", HOME, "confirmed", 0.7),
        # Вне диапазона: в поездку попасть не должен.
        (6, "2021-01-01", ROUTE[0], "confirmed", 0.8),
    ]
    for media_id, day, point, status, score in frames:
        rel = f"2020\\Поездка\\IMG_{media_id}.jpg"
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, "
            "rel_path_key, size, state, format, first_seen_at) "
            "VALUES (?,1,?,?,1000,'indexed','jpeg',?)",
            (media_id, rel, rel.lower(), NOW))
        conn.execute(
            "INSERT INTO media_metadata (media_id, datetime_original, "
            "datetime_source, datetime_confidence, updated_at) "
            "VALUES (?,?,'exif','high',?)", (media_id, f"{day}T12:00:00", NOW))
        conn.execute(
            "INSERT INTO geo_points (media_id, analysis_run_id, latitude, "
            "longitude, source, status, updated_at) "
            "VALUES (?,1,?,?,'manual',?,?)",
            (media_id, point[0], point[1], status, NOW))
        conn.execute(
            "INSERT INTO quality_results (media_id, analysis_run_id, score, "
            "updated_at) VALUES (?,1,?,?)", (media_id, score, NOW))
        if media_id in (1, 2, 3):
            conn.execute(
                "INSERT INTO place_memberships (media_id, place_id, source, "
                "status, updated_at) VALUES (?,1,'manual-place','confirmed',?)",
                (media_id, NOW))
    conn.commit()
    yield {"config": config, "conn": conn, "root": root}
    conn.close()


def test_only_confirmed_points_make_the_route(journey):
    trip = trips.build(journey["conn"], "2020-07-01", "2020-07-05")
    assert [point["media_id"] for point in trip.points] == [1, 2, 3, 5]
    assert trip.uncertain == 1
    assert trip.has_route
    assert trips.guarded_route(journey["conn"], trip) == [
        [{**point, "zone": None} for point in trip.points]]


def test_the_range_is_a_boundary_not_a_hint(journey):
    trip = trips.build(journey["conn"], "2020-07-01", "2020-07-03")
    assert trip.media == 3
    assert [point["media_id"] for point in trip.points] == [1, 2, 3]


def test_one_point_is_not_a_route(journey):
    trip = trips.build(journey["conn"], "2020-07-01", "2020-07-01")
    assert len(trip.points) == 1
    assert not trip.has_route


def test_a_stop_shows_a_few_explainable_frames(journey):
    trip = trips.build(journey["conn"], "2020-07-01", "2020-07-05")
    assert [stop["name"] for stop in trip.stops] == ["Переславль"]
    frames = trip.stops[0]["frames"]
    assert len(frames) <= trips.FRAMES_PER_STOP
    # Самый резкий кадр первым: выбор объясним, «самые красивые» система не знает.
    assert frames[0]["id"] == 2


def test_a_hidden_zone_breaks_the_line_instead_of_leading_home(journey):
    from photoorg.geo import zones as zones_mod                  # noqa: PLC0415

    conn = journey["conn"]
    conn.execute("BEGIN IMMEDIATE")
    zones_mod.add(conn, name="Дом", latitude=HOME[0], longitude=HOME[1],
                  radius_m=500, policy="hide")
    conn.commit()

    trip = trips.build(conn, "2020-07-01", "2020-07-05")
    segments = trips.guarded_route(conn, trip)
    kept = trips.route_points(segments)
    assert [point["media_id"] for point in kept] == [1, 2, 3]
    assert len(trip.points) == 4, "сама поездка о точке помнит"


def test_a_hidden_zone_in_the_middle_splits_the_line(journey):
    """Одна ломаная соединяла соседей прямой линией сквозь скрытую зону.

    Точки в данных не было, а линия шла прямо к дому — то есть зона не скрывала
    ничего (воспроизведение 2026-08-09).
    """
    from photoorg.geo import zones as zones_mod                  # noqa: PLC0415

    conn = journey["conn"]
    conn.execute("BEGIN IMMEDIATE")
    zones_mod.add(conn, name="Дом", latitude=ROUTE[1][0], longitude=ROUTE[1][1],
                  radius_m=500, policy="hide")
    conn.commit()

    trip = trips.build(conn, "2020-07-01", "2020-07-05")
    segments = trips.guarded_route(conn, trip)
    assert [[point["media_id"] for point in segment] for segment in segments] \
        == [[1], [3, 5]]


def test_a_coarsened_zone_reaches_the_route_too(journey):
    """Зона, огрубляющая координату в выгрузке, не отдаёт её точной на карте."""
    from photoorg.geo import zones as zones_mod                  # noqa: PLC0415

    conn = journey["conn"]
    conn.execute("BEGIN IMMEDIATE")
    zones_mod.add(conn, name="Дом", latitude=HOME[0], longitude=HOME[1],
                  radius_m=500, policy="coarsen")
    conn.commit()

    trip = trips.build(conn, "2020-07-01", "2020-07-05")
    points = {point["media_id"]: point
              for point in trips.route_points(trips.guarded_route(conn, trip))}
    assert points[5]["lat"] == round(HOME[0], zones_mod.COARSE_PRECISION)
    assert points[5]["zone"] == "coarsen"
    assert points[1]["lat"] == ROUTE[0][0], "чужая точка не огрубляется"


def test_a_broken_range_is_refused(journey):
    with pytest.raises(trips.TripError, match="позже"):
        trips.build(journey["conn"], "2020-07-05", "2020-07-01")
    with pytest.raises(trips.TripError, match="ГГГГ-ММ-ДД"):
        trips.build(journey["conn"], "2020", "2021")
    # Десять символов и правильный порядок — но такого дня не существует.
    with pytest.raises(trips.TripError, match="ГГГГ-ММ-ДД"):
        trips.build(journey["conn"], "2020-13-45", "2020-14-45")
    # Компактную запись `date.fromisoformat` принимает с Python 3.11, но в SQL
    # она сравнивается строкой с `ГГГГ-ММ-ДД` и не пересекается ни с одной датой
    # архива: поездка выходила пустой вместо отказа (FINDINGS, 2026-08-15).
    with pytest.raises(trips.TripError, match="ГГГГ-ММ-ДД"):
        trips.build(journey["conn"], "20200701", "20200710")


def test_a_suggested_membership_is_not_a_stop(journey):
    """Остановка — утверждение «мы там были», а кластеризация его не делала."""
    conn = journey["conn"]
    conn.execute("UPDATE place_memberships SET status = 'suggested' "
                 "WHERE media_id = 1")
    conn.commit()
    trip = trips.build(conn, "2020-07-01", "2020-07-05")
    assert trip.stops[0]["media"] == 2
    assert 1 not in [frame["id"] for frame in trip.stops[0]["frames"]]


def test_a_merged_place_is_not_a_stop(journey):
    """У слитого места имя осталось прежним, а место теперь другое."""
    conn = journey["conn"]
    conn.execute(
        "INSERT INTO places (id, name, name_source, kind, center_lat, center_lon, "
        "radius_m, member_count, created_at, updated_at) "
        "VALUES (2,'Переславль (общее)','manual','manual',?,?,50000,3,?,?)",
        (ROUTE[1][0], ROUTE[1][1], NOW, NOW))
    conn.execute("UPDATE places SET merged_into = 2, active = 0 WHERE id = 1")
    conn.commit()
    assert trips.build(conn, "2020-07-01", "2020-07-05").stops == []


def test_a_truncated_route_says_so(journey):
    """Тихое обрезание выглядит как «поездка кончилась здесь»."""
    trip = trips.build(journey["conn"], "2020-07-01", "2020-07-05", limit=2)
    assert len(trip.points) == 2 and trip.truncated == 2


def test_the_page_draws_the_range_and_says_what_it_dropped(journey):
    journey["conn"].commit()
    for server in serve(journey["config"]):
        client = Client(server)
        client.login()
        status, _, payload = client.get("/trip?from=2020-07-01&to=2020-07-05")
        assert status == 200
        text = payload.decode("utf-8")
        assert "Переславль" in text
        assert "предположениями" in text, "пропущенные точки обязаны быть названы"
        assert journey["conn"].execute("SELECT COUNT(*) FROM curated_events").fetchone()[0] == 0

        status, _, _ = client.get("/trip?from=2020&to=2021")
        assert status == 400
