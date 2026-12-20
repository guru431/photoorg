"""Расстояния на сфере, центр набора и DBSCAN (этап 7)."""

from __future__ import annotations

import pytest

from photoorg.geo import geometry

MOSCOW = (55.756, 37.617)
SAINT_PETERSBURG = (59.939, 30.315)


def test_haversine_known_distance():
    """Москва — Петербург: 634 км по большому кругу."""
    distance = geometry.haversine(*MOSCOW, *SAINT_PETERSBURG)
    assert distance == pytest.approx(634_000, rel=0.01)


def test_haversine_is_symmetric_and_zero_on_same_point():
    assert geometry.haversine(*MOSCOW, *MOSCOW) == pytest.approx(0.0, abs=1e-6)
    assert geometry.haversine(*MOSCOW, *SAINT_PETERSBURG) == pytest.approx(
        geometry.haversine(*SAINT_PETERSBURG, *MOSCOW))


def test_centroid_crosses_antimeridian():
    """Среднее арифметическое здесь дало бы Гвинейский залив."""
    lat, lon = geometry.centroid([(0.0, 179.0), (0.0, -179.0)])
    assert lat == pytest.approx(0.0, abs=1e-6)
    assert abs(lon) == pytest.approx(180.0, abs=1e-6)


def test_radius_covers_the_farthest_point_with_a_margin():
    """Радиус ровно по максимуму делает дальнюю точку граничной — и она выпадает."""
    points = [MOSCOW, _offset(MOSCOW, 400, 0)]
    center = geometry.centroid(points)
    radius = geometry.radius_of(points, center)
    for lat, lon in points:
        assert geometry.haversine(center[0], center[1], lat, lon) < radius


def test_radius_never_below_minimum():
    points = [MOSCOW, _offset(MOSCOW, 5, 5)]
    center = geometry.centroid(points)
    assert geometry.radius_of(points, center) == geometry.MIN_RADIUS_M


def _offset(base: tuple[float, float], meters_north: float, meters_east: float):
    degree = 111_320.0
    import math  # noqa: PLC0415
    return (base[0] + meters_north / degree,
            base[1] + meters_east / (degree * math.cos(math.radians(base[0]))))


def test_dbscan_separates_two_places_and_marks_noise():
    cluster_a = [_offset(MOSCOW, index * 20, index * 15) for index in range(6)]
    cluster_b = [_offset(SAINT_PETERSBURG, index * 20, index * 15) for index in range(6)]
    lonely = [(43.585, 39.720)]           # одиночный кадр в Сочи

    labels = geometry.dbscan(cluster_a + cluster_b + lonely, eps_m=150,
                             min_samples=5)

    assert len(set(labels[:6])) == 1
    assert len(set(labels[6:12])) == 1
    assert labels[0] != labels[6]
    assert labels[-1] == geometry.NOISE


def test_dbscan_min_samples_prevents_single_photo_place():
    labels = geometry.dbscan([MOSCOW, _offset(MOSCOW, 30, 0)], eps_m=150,
                             min_samples=5)
    assert labels == [geometry.NOISE, geometry.NOISE]


def test_dbscan_result_does_not_depend_on_input_order():
    points = [_offset(MOSCOW, index * 25, 0) for index in range(8)]
    forward = geometry.dbscan(points, eps_m=150, min_samples=5)
    backward = geometry.dbscan(list(reversed(points)), eps_m=150, min_samples=5)
    assert len(set(forward)) == len(set(backward)) == 1
    assert geometry.NOISE not in forward


def test_grid_key_is_stable_within_cell():
    first = geometry.grid_key(55.756, 37.617)
    assert first == geometry.grid_key(55.757, 37.618)
    assert first != geometry.grid_key(55.761, 37.617)
