r"""Чувствительные геозоны: правило показа, а не правка архива.

Экспорт огрублял координаты одинаково для любого места. Здесь проверяется, что
зона решает раньше общего правила и **только в сторону строгости**: заведение
зоны не должно раскрывать больше, чем было без неё.
"""

from __future__ import annotations

import pytest

from photoorg.geo import zones as zones_mod

#: Условный «дом» теста. Два знака после запятой — около километра: этого
#: хватает и кругу зоны, и проверке, что радиус считается в метрах, а точность
#: выше в тест не попадает намеренно (`scripts/check_staged.py`).
HOME = (55.75, 37.60)


def zone(policy: str, *, radius_m: float = 500.0, precision=None,
         center=HOME, zone_id: int = 1) -> zones_mod.Zone:
    return zones_mod.Zone(id=zone_id, name="зона", center_lat=center[0],
                          center_lon=center[1], radius_m=radius_m,
                          policy=policy, precision=precision)


def test_a_point_outside_every_zone_follows_the_general_rule():
    lat, lon, found = zones_mod.apply([zone("hide")], 60.0, 30.0, precision=2)
    assert found is None
    assert (lat, lon) == (60.0, 30.0)


def test_hide_removes_the_coordinate_entirely():
    lat, lon, found = zones_mod.apply([zone("hide")], *HOME, precision=6)
    assert (lat, lon) == (None, None)
    assert found.policy == "hide"


def test_coarsen_is_stricter_than_the_general_rule():
    lat, lon, found = zones_mod.apply([zone("coarsen")], *HOME, precision=6)
    assert found.policy == "coarsen"
    assert (lat, lon) == (round(HOME[0], 1), round(HOME[1], 1))


def test_a_zone_never_reveals_more_than_the_general_rule():
    """Иначе заведение зоны раскрывало бы больше, чем было без неё."""
    for policy in ("coarsen", "allow"):
        lat, lon, _ = zones_mod.apply([zone(policy, precision=6)], *HOME,
                                      precision=2)
        assert (lat, lon) == (round(HOME[0], 2), round(HOME[1], 2)), policy


def test_allow_is_an_explicit_decision_not_an_absence_of_one():
    lat, lon, found = zones_mod.apply([zone("allow")], *HOME, precision=4)
    assert found.policy == "allow"
    assert (lat, lon) == (round(HOME[0], 4), round(HOME[1], 4))


def test_a_strict_zone_wins_over_a_wide_permissive_one():
    """Широкое разрешение не должно молча снимать точечный запрет."""
    wide = zone("allow", radius_m=50_000.0, zone_id=1)
    narrow = zone("hide", radius_m=200.0, zone_id=2)
    ordered = sorted([wide, narrow],
                     key=lambda item: ({"hide": 0, "coarsen": 1, "allow": 2}
                                       [item.policy], item.radius_m, item.id))
    lat, lon, found = zones_mod.apply(ordered, *HOME, precision=6)
    assert found.policy == "hide"
    assert (lat, lon) == (None, None)


def test_overlapping_coarsen_zones_keep_the_strictest_precision():
    narrow = zone("coarsen", radius_m=100, precision=4)
    wide = zone("coarsen", radius_m=500, precision=0, zone_id=2)
    for rules in ([narrow, wide], [wide, narrow]):
        assert zones_mod.apply(rules, *HOME, precision=6) == (
            round(HOME[0]), round(HOME[1]), wide)


def test_a_missing_coordinate_is_not_a_zone_hit():
    assert zones_mod.zone_for([zone("hide")], None, None) is None
    assert zones_mod.apply([zone("hide")], None, None, precision=2) \
        == (None, None, None)


def test_the_radius_is_metres_not_degrees():
    """Полкилометра — это полкилометра, а не полградуса."""
    near = (HOME[0] + 0.002, HOME[1])       # ~220 м
    far = (HOME[0] + 0.05, HOME[1])         # ~5.5 км
    assert zones_mod.zone_for([zone("hide")], *near) is not None
    assert zones_mod.zone_for([zone("hide")], *far) is None


@pytest.mark.parametrize("policy", ["hide", "coarsen", "allow"])
def test_every_policy_is_accepted(policy):
    assert policy in zones_mod.POLICIES


@pytest.mark.parametrize("radius", [float("nan"), float("inf")])
def test_a_nonfinite_radius_is_refused_before_writing(radius):
    with pytest.raises(zones_mod.ZoneError, match="радиус"):
        zones_mod.add(None, name="зона", latitude=HOME[0], longitude=HOME[1],
                      radius_m=radius, policy="hide")


def test_zone_precision_outside_the_meaningful_range_is_refused(tmp_path):
    """Воспроизведение находки ревью: `add` пропускал любую точность.

    `-1` округлял до десятков градусов, `8` записывал зону, которая на бумаге
    раскрывает больше общего правила. Границы 0 и EXACT_PRECISION допустимы.
    """
    from photoorg import db  # noqa: PLC0415

    conn = db.connect(tmp_path / "catalog.sqlite3")
    try:
        db.apply_migrations(conn)
        for wrong in (-1, zones_mod.EXACT_PRECISION + 1):
            with pytest.raises(zones_mod.ZoneError, match="точность"):
                zones_mod.add(conn, name="дача", latitude=HOME[0], longitude=HOME[1],
                              radius_m=300.0, policy="coarsen", precision=wrong)
        for right in (0, zones_mod.EXACT_PRECISION, None):
            zones_mod.add(conn, name="дача", latitude=HOME[0], longitude=HOME[1],
                          radius_m=300.0, policy="coarsen", precision=right)
        assert [zone.precision for zone in zones_mod.load(conn)] == [
            0, zones_mod.EXACT_PRECISION, None]
    finally:
        conn.close()
