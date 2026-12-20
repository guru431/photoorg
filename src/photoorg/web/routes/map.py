r"""Карта: страница, точки съёмки и тайл-прокси (этап 3 дашборда).

Три вещи, которые здесь сделаны не самым коротким способом, и каждая — намеренно:

* **точки группирует SQL, а не браузер.** Ответ ограничен двумя тысячами фигур
  при любом масштабе, поэтому «показать весь мир» стоит столько же, сколько
  «показать двор». Клиентская кластеризация требует прислать все точки — то
  есть ровно то, чего группировка избегает;
* **тайлы идут через своё приложение.** `img-src` остаётся `'self' data:`;
  адрес OSM в разметке страницы не появляется ни разу;
* **тайл-прокси общий, а точки — архивные.** Карта мира одна на рабочее
  пространство, а фотографии принадлежат конкретному архиву, и смешивать их
  в одном ответе значило бы потерять изоляцию, ради которой заведён префикс.
"""

from __future__ import annotations

import math

from fastapi import APIRouter, Form, Request
from starlette.responses import JSONResponse, Response

from ...geo import tiles as tiles_mod
from .. import queries
from ..deps import Application
from ..render import Denied, page
from .common import (application, archive_of, gallery_query, gallery_selection_of,
                     offset_of, sort_of)

router = APIRouter()
archive = APIRouter(prefix="/a/{archive_id}")

# Куда открывать карту, если у архива нет ни одной координаты. Показывать при
# этом «весь мир» бессмысленно, а падать — тем более.
FALLBACK_VIEW = {"lat": 55.75, "lon": 37.61, "zoom": 4}

PLAIN = "text/plain; charset=utf-8"


def _map_archive(request: Request):
    """Архив, чьи настройки карты действуют.

    Тайл-прокси один на всё рабочее пространство: карта мира не зависит от того,
    чьи фотографии на неё положили. Значит и переключатель у него один — второй
    архив со своим `[map].tiles` управлял бы чужим маршрутом.
    """
    app: Application = application(request)
    item = app.archive(app.default_id) or (app.ordered[0] if app.ordered else None)
    if item is None:
        raise Denied(503, "Ни одного архива не настроено")
    return item


def _map_config(request: Request):
    return _map_archive(request).config.map


def _float(request: Request, name: str, default: float) -> float:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise Denied(400, f"Параметр {name} — число") from exc
    if not math.isfinite(value):
        # `?z=nan` и `?z=1e999` проходили разбор и падали в `int()` пятисотой
        # ошибкой, а NaN в границе окна SQLite связывает как NULL, и окно карты
        # молча оказывалось пустым (FINDINGS, 2026-10-17). То же правило, что
        # у `common._number`.
        raise Denied(400, f"Параметр {name} — конечное число")
    return value


@router.get("/tiles/{z}/{x}/{y}.png")
def tile(request: Request, z: int, x: int, y: int) -> Response:
    """Один тайл: офлайн-пакет, затем кэш, и лишь потом сеть."""
    item = _map_archive(request)
    settings = item.config.map
    try:
        data, source = tiles_mod.load(settings, z, x, y,
                                      pack=application(request).map_pack(item))
    except tiles_mod.TileError as exc:
        # 404, когда тайла нет (выключены, нет такой клетки, нет в пакете), и 502
        # при недоступном сервере — разные состояния: первое следует из запроса
        # и настройки, второе случилось само. Решает класс отказа, а не режим
        # карты: при `tiles = "osm"` неверные координаты тоже 404.
        status = 404 if isinstance(exc, tiles_mod.TileMissing) else 502
        return Response(str(exc), status_code=status, media_type=PLAIN)
    # Заголовок для человека с открытой панелью разработчика: видно, ушёл ли
    # просмотр этой области наружу или обошёлся кэшем.
    return Response(data, media_type="image/png", headers={"X-Tile-Source": source})


@archive.get("/map")
def map_page(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    conn = item.read_only()
    try:
        bounds = queries.map_bounds(conn)
        selection, tag_key = gallery_selection_of(request, conn)
    finally:
        conn.close()
    if tag_key:
        selection.update(tag=None, tag_key=tag_key)
    if request.query_params.get("sort"):
        selection["sort"] = sort_of(request)
    # Происхождение подложки печатается рядом с картой, а не выясняется по
    # заголовкам ответа: «карта работает» и «просмотр этой области ушёл наружу»
    # выглядят на экране одинаково, и различить их обязана страница.
    app: Application = application(request)
    owner = _map_archive(request)
    pack = app.map_pack(owner)
    return page(request, "map.html", title="Карта", bounds=bounds,
                filters=gallery_query(selection),
                view=FALLBACK_VIEW,
                tiles=owner.config.map.tiles,
                pack_tiles=len(pack) if pack is not None else 0,
                pack_zooms=pack.zooms if pack is not None else (),
                pack_configured=bool(owner.config.map.pack),
                pack_problem=app.pack_problem(owner),
                max_features=queries.MAP_MAX_FEATURES)


@archive.get("/map/points")
def map_points(request: Request, archive_id: str) -> JSONResponse:
    """Точки съёмки в окне карты как GeoJSON.

    Фигура с `n = 1` — это одна фотография и ссылка на её карточку; фигура с
    большим `n` — клетка сетки, и `media_id` в ней лишь представитель, по
    которому показывается миниатюра.
    """
    item = archive_of(request, archive_id)
    conn = item.read_only()
    try:
        selection, _ = gallery_selection_of(request, conn)
        result = queries.map_points(
            conn,
            west=_float(request, "west", -180.0), east=_float(request, "east", 180.0),
            south=_float(request, "south", -90.0), north=_float(request, "north", 90.0),
            zoom=int(_float(request, "z", 2.0)), **selection)
    finally:
        conn.close()

    features = [{
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [cell["lon"], cell["lat"]]},
        "properties": {"n": cell["n"], "media_id": cell["media_id"]},
    } for cell in result["cells"]]
    return JSONResponse({
        "type": "FeatureCollection",
        "features": features,
        "photos": result["photos"],
        "truncated": result["truncated"],
        "cell_degrees": result["cell_degrees"],
    })


@archive.get("/geo/group/points")
def candidate_points(request: Request, archive_id: str) -> JSONResponse:
    """Одна съёмка: предложенные координаты и опорные точки трека."""
    item = archive_of(request, archive_id)
    key = request.query_params.get("key", "")
    status = request.query_params.get("status") or None
    conn = item.read_only()
    try:
        data = queries.candidate_map(conn, key, status=status, offset=offset_of(request))
    finally:
        conn.close()
    for frame in data["frames"]:
        frame["name"] = (frame.pop("rel_path") or "").rsplit("\\", 1)[-1]
    return JSONResponse(data)


@archive.post("/map/search")
def map_search(request: Request, archive_id: str, q: str = Form(""),
               csrf: str = Form("")) -> JSONResponse:
    """Три вида ввода: координаты, свои места, географические названия.

    Свои места идут раньше географии всегда: «Дача» — это конкретный двор, а не
    одноимённый посёлок в трёхстах километрах.
    """
    item = archive_of(request, archive_id)
    if not application(request).session.csrf_ok(csrf):
        raise Denied(403, "Отсутствует или неверен CSRF-токен")
    from ...geo import gazetteer  # noqa: PLC0415 — нужен только этому маршруту

    query = q.strip()
    if not query:
        return JSONResponse({"results": [], "problem": None})
    conn = item.read_only()
    try:
        found = gazetteer.search(conn, item.config.storage.geodata, query)
    finally:
        conn.close()
    return JSONResponse(found)


router.include_router(archive)
