"""Разбор параметров запроса и коды ответа тайл-прокси.

Шапка `web/routes/common.py` обещает: непонятное значение — это отсутствие
значения, а не пятисотая ошибка. `str.isdigit()` это обещание нарушал на
надстрочных цифрах: «²» он считает цифрой, а `int()` — нет.
"""

from __future__ import annotations

import asyncio
from io import BytesIO
from types import SimpleNamespace

import pytest

from photoorg.config import MapConfig
from photoorg.geo import tiles
from photoorg.web.render import Denied
from photoorg.web.routes import assets
from photoorg.web.routes import map as map_routes
from photoorg.web.routes.common import (bbox_of, digits_of, media_ids_of, number_of,
                                        offset_of, required_number)

NOT_ASCII = ["²", "³", "①", "٣"]


def request_with(**params) -> SimpleNamespace:
    return SimpleNamespace(query_params=params)


@pytest.mark.parametrize("raw", NOT_ASCII)
def test_superscript_digits_are_absent_values_not_a_crash(raw):
    assert offset_of(request_with(offset=raw)) == 0
    assert number_of(request_with(person=raw), "person") is None
    assert digits_of(request_with(year=raw * 4), "year", 4) is None
    assert media_ids_of([raw, "7"], limit=10) == [7]


@pytest.mark.parametrize("raw", NOT_ASCII)
def test_superscript_identifier_is_a_refusal(raw):
    with pytest.raises(Denied) as caught:
        required_number(raw, "места")
    assert caught.value.status == 400


@pytest.mark.parametrize("raw", ["9" * 5000, "1" * 30, "1234567890"])
def test_an_overlong_identifier_is_a_refusal_not_a_crash(raw):
    """Без потолка длины `int()` падал на 4300 знаках, SQLite — на 19 (2026-10-26)."""
    with pytest.raises(Denied) as caught:
        required_number(raw, "места")
    assert caught.value.status == 400


def test_plain_digits_still_pass():
    assert offset_of(request_with(offset="200")) == 200
    assert number_of(request_with(person="4"), "person") == 4
    assert digits_of(request_with(year="2019"), "year", 4) == "2019"
    assert required_number("12", "места") == 12


def test_a_reversed_latitude_window_is_ignored():
    assert bbox_of(request_with(bbox="37,56,38,55")) is None
    assert bbox_of(request_with(bbox="175,-10,185,10")) == (175, -10, 185, 10)


def test_a_shrinking_original_fails_the_stream(monkeypatch, tmp_path):
    row = {"rel_path": "frame.jpg", "size": 6, "format": "jpeg"}
    handle = BytesIO(b"abc")
    conn = SimpleNamespace(
        execute=lambda *_: SimpleNamespace(fetchone=lambda: row), close=lambda: None)
    item = SimpleNamespace(
        read_only=lambda: conn, config=SimpleNamespace(archive=SimpleNamespace(path=tmp_path)))
    monkeypatch.setattr(assets, "archive_of", lambda *_: item)
    monkeypatch.setattr(assets.archivegate.Gate, "open",
                        lambda *_: (handle, None, SimpleNamespace(st_size=6)))
    response = assets.full(request_with(), "test", 1)

    async def consume():
        return [chunk async for chunk in response.body_iterator]

    with pytest.raises(OSError, match="чтения"):
        asyncio.run(consume())
    assert handle.closed


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "1e999"])
def test_a_non_finite_map_window_is_a_refusal(raw):
    """`?z=nan` падал в `int()` пятисотой ошибкой (FINDINGS, 2026-10-17)."""
    with pytest.raises(Denied) as caught:
        map_routes._float(request_with(z=raw), "z", 2.0)
    assert caught.value.status == 400


def tile_request(settings: MapConfig) -> SimpleNamespace:
    """Запрос с минимальным приложением: один архив и карта без пакета."""
    item = SimpleNamespace(config=SimpleNamespace(map=settings))
    application = SimpleNamespace(default_id="main", ordered=[item],
                                  archive=lambda _id: item,
                                  map_pack=lambda _item: None)
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        application=application)))


def test_a_tile_outside_the_grid_is_404_even_with_network_tiles(tmp_path, monkeypatch):
    """Код ответа выбирался по режиму карты, и при `tiles = "osm"` клетка за
    пределами сетки отвечала 502 «сервер недоступен», хотя до сервера дело
    не доходило."""
    def refuse(*args, **kwargs):
        raise AssertionError("тайла с такими координатами нет, а запрос ушёл в сеть")

    monkeypatch.setattr(tiles, "fetch", refuse)
    request = tile_request(MapConfig(tiles="osm", cache=tmp_path / "tiles"))
    answer = map_routes.tile(request, tiles.MAX_ZOOM + 80, 0, 0)
    assert answer.status_code == 404


def test_an_unreachable_server_is_still_502(tmp_path, monkeypatch):
    def unreachable(*args, **kwargs):
        raise tiles.TileError("тайл-сервер недоступен: нет сети")

    monkeypatch.setattr(tiles, "fetch", unreachable)
    request = tile_request(MapConfig(tiles="osm", cache=tmp_path / "tiles"))
    assert map_routes.tile(request, 5, 17, 10).status_code == 502


def test_disabled_tiles_and_a_pack_miss_stay_404(tmp_path):
    assert map_routes.tile(tile_request(MapConfig()), 5, 17, 10).status_code == 404
    pack_only = MapConfig(tiles="pack", cache=tmp_path / "tiles")
    assert map_routes.tile(tile_request(pack_only), 5, 17, 10).status_code == 404
