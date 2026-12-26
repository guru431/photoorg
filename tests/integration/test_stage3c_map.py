"""Приёмка этапа 3 дашборда, шаг 3.1: карта, группировка точек и тайл-прокси.

Проверяется то, из-за чего этот шаг вообще устроен именно так:

* точки группирует сервер, и ответ ограничен потолком фигур, а усечение
  называется вслух — иначе «показано 2000» читалось бы как «здесь всего 2000»;
* окно, пересекающее 180-й меридиан, не оказывается пустым;
* при `[map].tiles = "none"` маршрут тайлов не доходит до сети вовсе, а не
  «доходит и получает отказ»;
* тайл из кэша отдаётся без обращения наружу, а ответ, не являющийся PNG, в кэш
  не попадает: иначе страница ошибки чужого сервера осела бы там навсегда.
"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import pytest

from photoorg import cli, db
from photoorg.config import MapConfig, load
from photoorg.geo import tiles
from photoorg.web import queries

from ..conftest import Client, serve

# Три кадра рядом (двор в Москве) и один далеко (Сочи). Разница нужна, чтобы
# группировка была видна: на мелком масштабе двор — одна фигура, на крупном три.
YARD = [(55.75, 37.61), (55.751, 37.611), (55.752, 37.612)]
FAR = (43.58, 39.72)

PNG = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)


def run_cli(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root)
    return root


@pytest.fixture
def mapped(archive_dir: Path, project_dir: Path, jpeg_factory):
    """Четыре кадра с координатами в индексе."""
    folder = archive_dir / "2020" / "Поездка (лето) & дача"
    for number, point in enumerate(YARD, start=1):
        jpeg_factory(folder / f"IMG_{number}.jpg", gps=point,
                     datetime_original=f"2020:07:04 12:0{number}:00")
    jpeg_factory(folder / "IMG_9.jpg", gps=FAR,
                 datetime_original="2020:07:09 10:00:00")

    assert run_cli(project_dir, "init") == cli.EXIT_OK
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    assert run_cli(project_dir, "geo", "extract") == cli.EXIT_OK
    return load(project_dir / "config.toml", project_root=project_dir)


@pytest.fixture
def conn(mapped):
    handle = db.connect(mapped.storage.database, read_only=True)
    try:
        yield handle
    finally:
        handle.close()


@pytest.fixture
def server(mapped):
    yield from serve(mapped)


@pytest.fixture
def client(server):
    session = Client(server)
    session.login()
    return session


def whole_world(**extra) -> dict:
    return {"west": -180.0, "east": 180.0, "south": -90.0, "north": 90.0, **extra}


# --- группировка -------------------------------------------------------------

def test_all_points_are_indexed(conn):
    assert queries.map_bounds(conn)["n"] == len(YARD) + 1


def test_nearby_frames_collapse_into_one_figure_at_small_scale(conn):
    result = queries.map_points(conn, zoom=2, **whole_world())
    counts = sorted(cell["n"] for cell in result["cells"])
    # Двор — одна фигура из трёх снимков, Сочи — вторая из одного.
    assert counts == [1, 3]
    assert result["photos"] == 4
    assert result["truncated"] is False


def test_the_same_frames_separate_at_large_scale(conn):
    result = queries.map_points(conn, zoom=19, **whole_world())
    assert sorted(cell["n"] for cell in result["cells"]) == [1, 1, 1, 1]


def test_cell_size_shrinks_with_zoom(conn):
    assert queries.map_cell_degrees(2) > queries.map_cell_degrees(12)
    # Клетка не может стать нулевой: на неё делят при группировке.
    assert queries.map_cell_degrees(99) > 0


def test_points_outside_the_window_are_not_returned(conn):
    result = queries.map_points(conn, zoom=8, west=37.0, east=38.0,
                                south=55.0, north=56.0)
    assert result["photos"] == len(YARD)


def test_window_across_the_antimeridian_is_not_empty(conn):
    """Запад больше востока — это шов, а не пустая область.

    Карта, прокрученная за 180-й меридиан, отдаёт именно такие границы, и
    наивное `BETWEEN` ответило бы «фотографий нет» вместо «их тут не искали».
    """
    # Окно от 170° на восток через шов до 40°: обе точки архива лежат в нём.
    result = queries.map_points(conn, zoom=2, west=170.0, east=400.0,
                                south=-90.0, north=90.0)
    assert result["photos"] == 4

    # То же окно, разобранное как `BETWEEN 170 AND 40`, дало бы пустой ответ.
    narrow = queries.map_points(conn, zoom=2, west=170.0, east=175.0,
                                south=-90.0, north=90.0)
    assert narrow["photos"] == 0


def test_truncation_is_named_out_loud(conn):
    """Потолок фигур не молчаливый: «показано не всё» обязано быть в ответе."""
    result = queries.map_points(conn, zoom=19, limit=2, **whole_world())
    assert len(result["cells"]) == 2
    assert result["truncated"] is True


# --- страница и её ресурсы ---------------------------------------------------

def test_map_page_loads_leaflet_from_its_own_static(client):
    body = client.get("/map")[2].decode("utf-8")
    assert 'src="/static/vendor-leaflet.js"' in body
    assert 'src="/static/map.js"' in body
    assert "openstreetmap.org" not in body

    for name, kind in [("vendor-leaflet.js", "text/javascript"),
                       ("vendor-leaflet.css", "text/css"),
                       ("map.js", "text/javascript")]:
        status, headers, payload = client.get(f"/static/{name}")
        assert status == 200, name
        assert headers["Content-Type"].startswith(kind), name
        assert payload, name


def test_points_endpoint_answers_geojson(client):
    status, headers, payload = client.get(
        "/map/points?west=-180&east=180&south=-90&north=90&z=2")
    assert status == 200
    assert headers["Content-Type"].startswith("application/json")
    data = json.loads(payload)
    assert data["type"] == "FeatureCollection"
    assert data["photos"] == 4
    for feature in data["features"]:
        longitude, latitude = feature["geometry"]["coordinates"]
        assert -180 <= longitude <= 180 and -90 <= latitude <= 90


def test_tag_filter_survives_map_and_gallery_navigation(mapped, client):
    from html import unescape
    import re
    from urllib.parse import parse_qs, urlencode, urlsplit

    from photoorg import review, search

    tag = "Лето & друзья"
    tagged = media_ids(mapped)[0]
    with closing(db.connect(mapped.storage.database)) as handle:
        review.add_tag(handle, tagged, tag)
        handle.commit()

    for key, value in (("tag", tag), ("tag_key", search.entity_key(tag))):
        filters = {"year": "2020", key: value, "sort": "blur"}
        gallery_url = "/gallery?" + urlencode({**filters, "bbox": "0,0,180,90"})
        status, _, page = client.get(gallery_url)
        assert status == 200
        match = re.search(r'href="([^"]+)">вернуться к карте', page.decode())
        assert match is not None
        query = unescape(match.group(1))
        assert parse_qs(urlsplit(query).query) == {k: [v] for k, v in filters.items()}

        status, _, page = client.get(query, raw=True)
        assert status == 200
        match = re.search(rb'data-filters="([^"]+)"', page)
        assert match is not None
        map_query = unescape(match.group(1).decode())
        assert parse_qs(map_query) == {k: [v] for k, v in filters.items()}

        status, _, payload = client.get("/map/points?" + map_query)
        assert status == 200
        data = json.loads(payload)
        assert data["photos"] == 1
        assert data["features"][0]["properties"]["media_id"] == tagged


def test_broken_window_is_a_refusal_not_a_guess(client):
    assert client.get("/map/points?west=nonsense&z=2")[0] == 400


# --- тайлы -------------------------------------------------------------------

def test_disabled_tiles_never_reach_the_network(client, monkeypatch):
    """`tiles = "none"` — это отсутствие функции, а не отказ после попытки."""
    def refuse(*args, **kwargs):
        raise AssertionError("маршрут тайлов пошёл в сеть при tiles = \"none\"")

    monkeypatch.setattr(tiles, "fetch", refuse)
    status, _, payload = client.get("/tiles/5/17/10.png")
    assert status == 404
    assert b"none" in payload


def test_zoom_and_coordinates_outside_the_grid_are_refused():
    assert tiles.valid(0, 0, 0)
    assert not tiles.valid(tiles.MAX_ZOOM + 1, 0, 0)
    assert not tiles.valid(1, 2, 0)
    assert not tiles.valid(1, 0, -1)


def test_cached_tile_is_served_without_a_network_call(tmp_path, monkeypatch):
    settings = MapConfig(tiles="osm", cache=tmp_path / "tiles")
    path = tiles.cache_path(settings.cache, 5, 17, 10)
    path.parent.mkdir(parents=True)
    path.write_bytes(PNG)

    def refuse(*args, **kwargs):
        raise AssertionError("тайл был в кэше, а запрос всё равно ушёл наружу")

    monkeypatch.setattr(tiles, "fetch", refuse)
    data, source = tiles.load(settings, 5, 17, 10)
    assert data == PNG
    assert source == tiles.SOURCE_CACHE


def test_fetched_tile_lands_in_the_cache_and_the_second_view_is_offline(
        tmp_path, monkeypatch):
    """«Утечка ограничена первым просмотром» — это про второй просмотр."""
    settings = MapConfig(tiles="osm", cache=tmp_path / "tiles")
    calls = []

    def once(url_template, z, x, y):
        calls.append((z, x, y))
        return PNG

    monkeypatch.setattr(tiles, "fetch", once)
    assert tiles.load(settings, 5, 17, 10)[1] == tiles.SOURCE_NETWORK
    assert tiles.load(settings, 5, 17, 10)[1] == tiles.SOURCE_CACHE
    assert calls == [(5, 17, 10)]
    assert tiles.stats(settings.cache) == {"tiles": 1, "bytes": len(PNG)}


def answering(monkeypatch, chunks, read: list | None = None):
    """Подменяет `httpx.stream` ответом из порций; `read` копит отданные."""
    import contextlib

    import httpx

    class Answer:
        status_code = 200

        def iter_bytes(self):
            for chunk in chunks:
                if read is not None:
                    read.append(chunk)
                yield chunk

    monkeypatch.setattr(httpx, "stream",
                        lambda *args, **kwargs: contextlib.nullcontext(Answer()))


def test_an_answer_that_is_not_a_png_never_reaches_the_cache(tmp_path, monkeypatch):
    """Иначе страница ошибки чужого сервера осела бы в кэше навсегда."""
    answering(monkeypatch, [b"<html>rate limited</html>"])
    settings = MapConfig(tiles="osm", cache=tmp_path / "tiles")
    with pytest.raises(tiles.TileError):
        tiles.load(settings, 5, 17, 10)
    assert tiles.stats(settings.cache) == {"tiles": 0, "bytes": 0}


def test_an_oversized_answer_is_dropped_without_reading_it_whole(tmp_path, monkeypatch):
    """Предел проверяется по ходу чтения, а не после него (FINDINGS, 2026-10-17)."""
    read: list[bytes] = []
    chunk = PNG + b"\0" * (256 * 1024)
    answering(monkeypatch, [chunk] * 100, read)
    settings = MapConfig(tiles="osm", cache=tmp_path / "tiles")

    with pytest.raises(tiles.TileError, match="это не тайл"):
        tiles.load(settings, 5, 17, 10)
    assert len(read) * len(chunk) <= tiles.MAX_TILE_BYTES + len(chunk)
    assert tiles.stats(settings.cache) == {"tiles": 0, "bytes": 0}


def test_disabled_tiles_are_refused_at_the_module_level():
    with pytest.raises(tiles.TileError):
        tiles.load(MapConfig(), 5, 17, 10)


def test_two_threads_writing_one_tile_both_finish(tmp_path, monkeypatch):
    """Две вкладки на одном непрогретом участке карты — это один ключ кэша.

    Обработчики синхронные и живут в пуле потоков, поэтому оба попадают в
    `_store` одновременно. На общем временном имени второй поток получал
    `FileNotFoundError` и 500 вместо тайла.
    """
    import os
    import threading

    path = tiles.cache_path(tmp_path / "tiles", 5, 17, 10)
    path.parent.mkdir(parents=True)
    barrier = threading.Barrier(2)
    replace = os.replace

    def synchronized(source, target):
        barrier.wait(timeout=10)
        return replace(source, target)

    monkeypatch.setattr(os, "replace", synchronized)

    failures: list[BaseException] = []

    def store() -> None:
        try:
            tiles._store(path, PNG)
        except BaseException as exc:  # noqa: BLE001 — тест ловит любой отказ
            failures.append(exc)

    threads = [threading.Thread(target=store) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert failures == []
    assert path.read_bytes() == PNG
    assert list(path.parent.glob("*.part")) == []


def test_a_tile_already_written_by_someone_else_is_not_a_failure(tmp_path, monkeypatch):
    """Windows отказывает в замене открытого файла: тайл на месте — значит, успех."""
    import os

    path = tiles.cache_path(tmp_path / "tiles", 5, 17, 10)
    path.parent.mkdir(parents=True)
    path.write_bytes(PNG)

    def refuse(source, target):
        raise PermissionError(32, "файл занят другим процессом")

    monkeypatch.setattr(os, "replace", refuse)
    tiles._store(path, PNG)
    assert list(path.parent.glob("*.part")) == []

    path.write_bytes("<html>не тайл</html>".encode("utf-8"))
    with pytest.raises(PermissionError):
        tiles._store(path, PNG)


# --- поиск места -------------------------------------------------------------
#
# Три вида ввода — это три отдельных обещания, и каждое проверяется само по
# себе. Общий тест «поиск что-то нашёл» не отличил бы «нашлось по названию» от
# «нашлось по координатам», а именно их различие тут и есть смысл.

CITIES = "\t".join([
    "524901", "Moscow", "Moscow", "Moskva,Москва,Moskwa,北京нет",
    "55.752", "37.616", "P", "PPLC", "RU", "", "48", "", "", "",
    "10381222", "", "144", "Europe/Moscow", "2026-01-01"]) + "\n" + "\t".join([
    "999001", "Moskva", "Moskva", "Москва",
    "51.100", "40.200", "P", "PPL", "RU", "", "31", "", "", "",
    "120", "", "90", "Europe/Moscow", "2026-01-01"]) + "\n" + "\t".join([
    "111000", "Beijing", "Beijing", "北京,Peking",
    "39.905", "116.397", "P", "PPLC", "CN", "", "22", "", "", "",
    "18960744", "", "50", "Asia/Shanghai", "2026-01-01"]) + "\n"


@pytest.fixture
def geodata(tmp_path: Path) -> Path:
    """Крошечный справочник GeoNames: три места вместо ста пятидесяти тысяч."""
    directory = tmp_path / "geodata"
    directory.mkdir()
    (directory / "cities1000.txt").write_text(CITIES, encoding="utf-8")
    (directory / "admin1CodesASCII.txt").write_text("RU.48\tMoscow\n", encoding="utf-8")
    (directory / "countryInfo.txt").write_text(
        "RU\tRUS\t643\tRU\tRussia\n", encoding="utf-8")
    return directory


@pytest.mark.parametrize("text,expected", [
    ("55.75, 37.61", (55.75, 37.61)),
    ("55.75 37.61", (55.75, 37.61)),
    ("55,75 37,61", (55.75, 37.61)),
    ("55°45'N 37°36'E", (55.75, 37.6)),
    ("55 45 N", None),
    ("Москва", None),
    ("55.75", None),
    ("0, 0", None),
    ("120.5, 37.6", None),
])
def test_coordinates_are_read_the_same_way_as_gps_tags(text, expected):
    """Разбор идёт через ту же функцию, что читает EXIF, — включая DMS и N/S/E/W.

    `0, 0` — точка в Гвинейском заливе и почти всегда обнулённый тег, а широта
    120° не существует: и то и другое — отказ, а не подстановка.
    """
    from photoorg.geo import gazetteer

    result = gazetteer.parse_point(text)
    if expected is None:
        assert result is None
        return
    assert result is not None
    assert result[0] == pytest.approx(expected[0], abs=1e-4)
    assert result[1] == pytest.approx(expected[1], abs=1e-4)


def test_index_reads_cyrillic_alternate_names(geodata):
    """«Москва» лежит в `alternatenames`; без них поиск на русском не работает."""
    from photoorg.geo import gazetteer

    result = gazetteer.build(geodata)
    assert result["built"] is True
    assert result["features"] == 3

    found = gazetteer.geonames(geodata, "Москва")
    assert [row["title"] for row in found] == ["Moscow", "Moskva"]


def test_the_bigger_city_comes_first(geodata):
    """Одноимённые места упорядочены населением: набравший «Москва» имел в виду её."""
    from photoorg.geo import gazetteer

    gazetteer.build(geodata)
    assert gazetteer.geonames(geodata, "Moskva")[0]["title"] == "Moscow"


def test_names_in_other_scripts_do_not_reach_the_index(geodata):
    """Иероглифы в индекс не идут: искать их этим вводом всё равно нельзя."""
    from photoorg.geo import gazetteer

    gazetteer.build(geodata)
    assert [row["title"] for row in gazetteer.geonames(geodata, "Peking")] == ["Beijing"]
    assert gazetteer.geonames(geodata, "北京") == []


def test_rebuild_is_skipped_while_the_dump_is_the_same(geodata):
    from photoorg.geo import gazetteer

    gazetteer.build(geodata)
    assert gazetteer.build(geodata)["built"] is False
    assert gazetteer.build(geodata, force=True)["built"] is True


def test_missing_index_is_named_not_silently_empty(tmp_path):
    from photoorg.geo import gazetteer

    with pytest.raises(gazetteer.IndexMissing):
        gazetteer.geonames(tmp_path, "Москва")


@pytest.fixture
def with_place(mapped):
    """Своё место с названием, которое есть и в справочнике мира."""
    from photoorg.geo import places

    handle = db.connect(mapped.storage.database)
    try:
        handle.execute("BEGIN IMMEDIATE")
        places.add_place(handle, "Moskva на даче", 55.9, 37.2, 300.0)
        handle.commit()
    finally:
        handle.close()
    return mapped


def test_own_places_come_before_geography(with_place, geodata):
    """«Дача» — это конкретный двор, а не одноимённый посёлок в трёхстах километрах."""
    from photoorg.geo import gazetteer

    gazetteer.build(geodata)
    handle = db.connect(with_place.storage.database, read_only=True)
    try:
        found = gazetteer.search(handle, geodata, "Moskva")["results"]
    finally:
        handle.close()

    assert found[0]["kind"] == gazetteer.KIND_PLACE
    assert found[0]["title"] == "Moskva на даче"
    assert any(row["kind"] == gazetteer.KIND_GEONAME for row in found)


def test_a_percent_sign_does_not_match_every_place(with_place):
    """Подстановочный знак в вводе — это текст, а не запрос «показать всё»."""
    from photoorg.geo import gazetteer

    handle = db.connect(with_place.storage.database, read_only=True)
    try:
        assert gazetteer.own_places(handle, "Moskva")
        assert gazetteer.own_places(handle, "%") == []
    finally:
        handle.close()


def test_coordinates_leave_no_room_for_names(client):
    status, _, payload = client.post("/map/search", {"q": "55.75, 37.61"})
    assert status == 200
    data = json.loads(payload)
    assert [row["kind"] for row in data["results"]] == ["point"]
    assert data["problem"] is None


def test_missing_index_is_reported_by_the_route_not_hidden(client):
    """Пустой список означал бы «такого места нет», а индекс просто не собран."""
    data = json.loads(client.post("/map/search", {"q": "Moskva"})[2])
    assert data["results"] == []
    assert data["problem"] and "build-index" in data["problem"]


@pytest.fixture
def index_project(tmp_path: Path, archive_dir: Path, make_config, geodata) -> Path:
    root = tmp_path / "index-project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root, geodata=geodata)
    return root


# --- ввод координат ----------------------------------------------------------

def media_ids(config) -> list[int]:
    handle = db.connect(config.storage.database, read_only=True)
    try:
        return [row["id"] for row in handle.execute(
            "SELECT id FROM media_files WHERE state = 'indexed' ORDER BY id")]
    finally:
        handle.close()


def point_of(config, media_id: int):
    handle = db.connect(config.storage.database, read_only=True)
    try:
        row = handle.execute(
            "SELECT latitude, longitude, accuracy_m, source FROM geo_points "
            "WHERE media_id = ?", (media_id,)).fetchone()
        return dict(row) if row else None
    finally:
        handle.close()


@pytest.fixture
def blank(archive_dir: Path, project_dir: Path, jpeg_factory):
    """Три кадра без координат: ровно то, ради чего ручной ввод и существует."""
    folder = archive_dir / "2008" / "Детство"
    for number in range(1, 4):
        jpeg_factory(folder / f"IMG_{number}.jpg",
                     datetime_original=f"2008:05:0{number} 12:00:00")
    assert run_cli(project_dir, "init") == cli.EXIT_OK
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    return load(project_dir / "config.toml", project_root=project_dir)


def test_a_selection_of_frames_gets_a_coordinate(blank):
    from photoorg.geo import candidates

    ids = media_ids(blank)
    handle = db.connect(blank.storage.database)
    try:
        handle.execute("BEGIN IMMEDIATE")
        result = candidates.place_media(handle, ids[:2], 55.75, 37.61,
                                        accuracy_m=800.0)
        handle.commit()
    finally:
        handle.close()

    assert result == {"chosen": 2, "placed": 2, "skipped": 0}
    placed = point_of(blank, ids[0])
    assert placed["source"] == "manual"
    assert placed["accuracy_m"] == 800.0
    assert point_of(blank, ids[2]) is None


def test_an_existing_coordinate_survives_by_default(blank):
    """GPS камеры точнее человека, ткнувшего в карту: молча заменять — потеря."""
    from photoorg.geo import candidates

    ids = media_ids(blank)
    handle = db.connect(blank.storage.database)
    try:
        handle.execute("BEGIN IMMEDIATE")
        candidates.place_media(handle, [ids[0]], 55.75, 37.61)
        result = candidates.place_media(handle, ids, 43.58, 39.72)
        handle.commit()
    finally:
        handle.close()

    assert result == {"chosen": 3, "placed": 2, "skipped": 1}
    assert point_of(blank, ids[0])["latitude"] == pytest.approx(55.75)


def test_replacement_is_possible_but_has_to_be_asked_for(blank):
    from photoorg.geo import candidates

    ids = media_ids(blank)
    handle = db.connect(blank.storage.database)
    try:
        handle.execute("BEGIN IMMEDIATE")
        candidates.place_media(handle, [ids[0]], 55.75, 37.61)
        candidates.place_media(handle, [ids[0]], 43.58, 39.72,
                               only_without_gps=False)
        handle.commit()
    finally:
        handle.close()
    assert point_of(blank, ids[0])["latitude"] == pytest.approx(43.58)


def test_a_selection_beyond_the_cap_is_refused(blank):
    """Пакет ставится одним нажатием, а разбирается по одному кадру."""
    from photoorg.geo import candidates
    from photoorg.review import ReviewError

    handle = db.connect(blank.storage.database)
    try:
        with pytest.raises(ReviewError, match="потолке"):
            candidates.place_media(handle, range(candidates.MAX_SELECTION + 1),
                                   55.75, 37.61)
    finally:
        handle.close()


def test_both_ways_of_placing_write_the_same_thing(blank):
    """Папка — частный случай области, и запись у них обязана быть одна."""
    from photoorg.geo import candidates

    ids = media_ids(blank)
    handle = db.connect(blank.storage.database)
    try:
        handle.execute("BEGIN IMMEDIATE")
        candidates.place_event(handle, "2008\\Детство", 55.75, 37.61,
                               accuracy_m=700.0)
        handle.commit()
    finally:
        handle.close()

    by_folder = point_of(blank, ids[0])
    assert by_folder["source"] == "manual"
    assert by_folder["accuracy_m"] == 700.0
    assert all(point_of(blank, media_id) is not None for media_id in ids)


@pytest.fixture
def blank_client(blank):
    for server_instance in serve(blank):
        session = Client(server_instance)
        session.login()
        yield session


def test_the_card_offers_a_coordinate_form(blank_client, blank):
    media_id = media_ids(blank)[0]
    body = blank_client.get(f"/media/{media_id}")[2].decode("utf-8")
    assert "Поставить координату" in body
    assert 'action="/a/main/geo/place-media"' in body

    status, headers, _ = blank_client.post(
        "/geo/place-media", {"media": str(media_id), "lat": "55.75", "lon": "37.61"})
    assert status == 303
    assert "/geo/manual?batch=" in headers["Location"]
    assert point_of(blank, media_id)["latitude"] == pytest.approx(55.75)


def test_placing_without_a_csrf_token_changes_nothing(blank_client, blank):
    media_id = media_ids(blank)[0]
    status, _, _ = blank_client.post(
        "/geo/place-media", {"media": str(media_id), "lat": "55.75", "lon": "37.61"},
        csrf=False)
    assert status == 403
    assert point_of(blank, media_id) is None


def test_the_gallery_lets_frames_be_picked(blank_client, blank):
    body = blank_client.get("/gallery")[2].decode("utf-8")
    assert 'name="media"' in body
    assert "Координата выбранным кадрам" in body

    ids = media_ids(blank)
    status, headers, _ = blank_client.post(
        "/geo/place-media",
        {"media": [str(ids[0]), str(ids[1])], "lat": "55.75", "lon": "37.61"})
    assert status == 303
    assert "/geo/manual?batch=" in headers["Location"]
    assert point_of(blank, ids[0]) is not None
    assert point_of(blank, ids[2]) is None

    batch = headers["Location"].split("batch=", 1)[1]
    status, _, payload = blank_client.get(f"/geo/manual?batch={batch}")
    assert status == 200
    assert "Новых привязок 2, заменено 0" in payload.decode("utf-8")
    status, _, _ = blank_client.post("/geo/manual/undo", {"batch": batch})
    assert status == 303
    assert point_of(blank, ids[0]) is None
    assert point_of(blank, ids[1]) is None


@pytest.mark.parametrize("radius", ["-1", "0", "nan", "inf", "-inf"])
def test_a_radius_that_is_not_a_distance_is_refused(blank_client, blank, radius):
    """Точность — расстояние: она не бывает отрицательной, нулевой и не числом.

    Ноль здесь отдельно от пустого поля: пока обе формы разбирались одной
    функцией, `coordinate(radius) or 500` превращал явный ноль в 500 метров
    молча, а `-1` и `nan` доезжали до `geo_points`.
    """
    media_id = media_ids(blank)[0]
    status, _, _ = blank_client.post(
        "/geo/place-media",
        {"media": str(media_id), "lat": "55.75", "lon": "37.61", "radius": radius})
    assert status == 400, radius
    assert point_of(blank, media_id) is None


def test_an_empty_radius_still_means_the_default(blank_client, blank):
    media_id = media_ids(blank)[0]
    status, _, _ = blank_client.post(
        "/geo/place-media",
        {"media": str(media_id), "lat": "55.75", "lon": "37.61", "radius": ""})
    assert status == 303
    assert point_of(blank, media_id)["accuracy_m"] == 500.0


@pytest.mark.parametrize("radius", ["-1", "0", "nan", "inf"])
def test_the_same_refusal_applies_to_folders_and_places(blank_client, blank, radius):
    status, _, _ = blank_client.post(
        "/geo/place-event",
        {"dir": "2008\\Детство", "lat": "55.75", "lon": "37.61", "radius": radius})
    assert status == 400, radius

    status, _, _ = blank_client.post(
        "/place/add",
        {"name": "Дача", "lat": "55.9", "lon": "37.2", "radius": radius})
    assert status == 400, radius


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_a_coordinate_that_is_not_a_number_is_refused(blank_client, blank, value):
    media_id = media_ids(blank)[0]
    status, _, _ = blank_client.post(
        "/geo/place-media", {"media": str(media_id), "lat": value, "lon": "37.61"})
    assert status == 400, value
    assert point_of(blank, media_id) is None


def test_the_domain_refuses_a_bad_accuracy_even_without_the_form(blank):
    """У ручной простановки два входа, и проверка обязана быть у обоих."""
    from photoorg.geo import candidates
    from photoorg.review import ReviewError

    ids = media_ids(blank)
    handle = db.connect(blank.storage.database)
    try:
        for bad in (-1.0, 0.0, float("nan"), float("inf")):
            with pytest.raises(ReviewError):
                candidates.place_media(handle, ids[:1], 55.75, 37.61, accuracy_m=bad)
        with pytest.raises(ReviewError):
            candidates.place_media(handle, ids[:1], float("nan"), 37.61)
    finally:
        handle.close()
    assert point_of(blank, ids[0]) is None


def test_a_place_radius_of_nan_no_longer_slips_past_the_comparison():
    from photoorg.geo import places
    from photoorg.review import ReviewError

    with pytest.raises(ReviewError, match="не является числом"):
        places._check_radius(float("nan"))


# --- прямоугольник с карты ---------------------------------------------------

def test_the_rectangle_narrows_the_gallery(client, conn):
    """Выделение на карте и галерея обязаны отвечать об одной и той же области."""
    yard = queries.gallery(conn, bbox=(37.0, 55.0, 38.0, 56.0))
    assert len(yard) == len(YARD)
    count = queries.gallery_count(conn, bbox=(37.0, 55.0, 38.0, 56.0))
    assert count == {"total": len(YARD), "truncated": False}
    assert queries.gallery(conn, bbox=(-10.0, -10.0, -9.0, -9.0)) == []

    body = client.get("/gallery?bbox=37.0,55.0,38.0,56.0")[2].decode("utf-8")
    assert "прямоугольника, выделенного на карте" in body
    # Прямоугольник переживает листание, иначе вторая страница показала бы
    # весь архив, ничего об этом не сказав.
    assert "Снять ограничение" in body


def test_swapped_latitudes_mean_the_same_window_on_the_map(conn):
    """Юг и север, поменянные местами, — то же окно, что и в галерее.

    Галерея упорядочивала широты, карта передавала их в `BETWEEN` как есть:
    одна и та же область давала кадры в галерее и пустую карту
    (FINDINGS, 2026-09-26). Долготу так не нормализуют: там «запад больше
    востока» означает шов через 180-й меридиан.
    """
    straight = queries.map_points(conn, zoom=8, west=37.0, east=38.0,
                                  south=55.0, north=56.0)
    swapped = queries.map_points(conn, zoom=8, west=37.0, east=38.0,
                                 south=56.0, north=55.0)
    assert swapped["photos"] == straight["photos"] == len(YARD)


def test_a_broken_rectangle_is_ignored_not_fatal(client):
    for value in ["nonsense", "1,2,3", "1,2,3,4,5", "1,999,3,4"]:
        status, _, payload = client.get(f"/gallery?bbox={value}")
        assert status == 200, value
        assert "прямоугольника" not in payload.decode("utf-8"), value


def test_the_map_page_explains_the_rectangle(client):
    body = client.get("/map")[2].decode("utf-8")
    assert "Shift" in body
    assert 'data-gallery="/a/main/gallery"' in body


# --- карта кандидатов --------------------------------------------------------

GROUP = "2008\\Детство|2008-05-01|Canon"


@pytest.fixture
def suggested(blank):
    """Съёмка с предложенными координатами и двумя опорными точками трека."""
    ids = media_ids(blank)
    handle = db.connect(blank.storage.database)
    try:
        handle.execute("BEGIN IMMEDIATE")
        run_id = handle.execute(
            "INSERT INTO analysis_runs (stage, app_version, model_name, started_at, "
            "status) VALUES ('geo-candidates', '0', 'test', '2026-01-01', "
            "'completed')").lastrowid
        source_id = handle.execute(
            "INSERT INTO track_sources (code, kind, priority, imported_at) "
            "VALUES ('test', 'gpx', 1, '2026-01-01')").lastrowid
        anchors = []
        for index, (ts, lat, lon) in enumerate([
                (1209600000, 55.75, 37.61), (1209601800, 55.76, 37.63)]):
            anchors.append(handle.execute(
                "INSERT INTO track_points (track_source_id, ts_utc, latitude, "
                "longitude) VALUES (?,?,?,?)", (source_id, ts, lat, lon)).lastrowid)
        for index, media_id in enumerate(ids):
            handle.execute(
                "INSERT INTO geo_candidates (media_id, analysis_run_id, latitude, "
                "longitude, track_source_id, before_point_id, after_point_id, "
                "gap_seconds, span_m, uncertainty_m, method, group_key, "
                "offset_seconds, offset_method, status, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (media_id, run_id, 55.752 + index / 1000, 37.615, source_id,
                 anchors[0], anchors[1], 120, 900.0, 200.0 + index * 50,
                 "interpolated", GROUP, 0, "solved", "suggested", "2026-01-01"))
        handle.commit()
    finally:
        handle.close()
    return blank


def test_the_candidate_map_carries_its_uncertainty(suggested):
    """Круг неопределённости невозможно построить без самого числа."""
    handle = db.connect(suggested.storage.database, read_only=True)
    try:
        data = queries.candidate_map(handle, GROUP)
    finally:
        handle.close()

    assert len(data["frames"]) == 3
    assert [round(frame["uncertainty_m"]) for frame in data["frames"]] == [200, 250, 300]
    # Опорные точки не дублируются: три кадра ссылаются на одну и ту же пару.
    assert len(data["anchors"]) == 2
    assert {anchor["role"] for anchor in data["anchors"]} == {"before", "after"}


def test_a_shoot_without_anchors_still_answers(suggested):
    handle = db.connect(suggested.storage.database)
    try:
        handle.execute("BEGIN IMMEDIATE")
        handle.execute("UPDATE geo_candidates SET before_point_id = NULL, "
                       "after_point_id = NULL")
        handle.commit()
        data = queries.candidate_map(handle, GROUP)
    finally:
        handle.close()
    assert data["anchors"] == []
    assert len(data["frames"]) == 3


@pytest.fixture
def suggested_client(suggested):
    for server_instance in serve(suggested):
        session = Client(server_instance)
        session.login()
        yield session


def test_the_shoot_page_shows_a_map_and_its_numbers(suggested_client):
    from urllib.parse import quote

    body = suggested_client.get(f"/geo/group?key={quote(GROUP)}")[2].decode("utf-8")
    assert 'id="geo-map"' in body
    assert 'src="/static/geo-map.js"' in body
    assert "200 м" in body
    assert "Принять для 3 кадров" in body

    payload = suggested_client.get(
        f"/geo/group/points?key={quote(GROUP)}")[2].decode("utf-8")
    data = json.loads(payload)
    assert len(data["frames"]) == 3
    assert data["frames"][0]["name"].endswith(".jpg")
    assert "rel_path" not in data["frames"][0]
    assert len(data["anchors"]) == 2


@pytest.mark.parametrize("action, expected", [("confirm", "confirmed"), ("reject", "rejected")])
def test_stale_session_geo_decision_is_rejected(suggested, suggested_client, action, expected):
    import re

    def revision():
        status, _, page = suggested_client.get("/session?kind=geo")
        assert status == 200
        match = re.search(rb'name="revision" value="([a-f0-9]{64})"', page)
        assert match is not None
        return match.group(1).decode()

    original_revision = revision()
    with closing(db.connect(suggested.storage.database)) as handle:
        handle.execute("UPDATE geo_candidates SET latitude=latitude+1")
        handle.commit()

    fields = {"kind": "geo", "action": action, "key": GROUP, "revision": original_revision}
    assert suggested_client.post("/session/decide", fields)[0] == 409
    fields["revision"] = revision()
    assert suggested_client.post("/session/decide", fields)[0] == 303
    with closing(db.connect(suggested.storage.database, read_only=True)) as handle:
        statuses = {row[0] for row in handle.execute("SELECT status FROM geo_candidates")}
    assert statuses == {expected}


def test_an_unknown_shoot_is_an_empty_page_not_a_failure(suggested_client):
    status, _, payload = suggested_client.get("/geo/group?key=nothing")
    assert status == 200
    assert "Кандидатов нет" in payload.decode("utf-8")


def test_large_mixed_shoot_supports_a_second_page_and_rechecks_the_decision(
        suggested, suggested_client):
    import re
    from urllib.parse import quote

    ids = media_ids(suggested)
    handle = db.connect(suggested.storage.database)
    try:
        handle.execute("UPDATE geo_candidates SET status='rejected' WHERE media_id=?", (ids[0],))
        for index in range(299):
            name = f"additional-{index}.jpg"
            frame_id = handle.execute(
                "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, state, "
                "first_seen_at) SELECT archive_root_id, ?, ?, 'indexed', 'then' "
                "FROM media_files WHERE id=?", (name, name, ids[0])).lastrowid
            handle.execute(
                "INSERT INTO geo_candidates (media_id, analysis_run_id, latitude, longitude, "
                "uncertainty_m, method, group_key, status, created_at) "
                "SELECT ?, analysis_run_id, latitude, longitude, 100, 'nearest', group_key, "
                "'suggested', 'then' FROM geo_candidates WHERE media_id=?", (frame_id, ids[0]))
        handle.commit()
    finally:
        handle.close()

    key = quote(GROUP)
    body = suggested_client.get(f"/geo/group?key={key}&offset=5")[2].decode("utf-8")
    assert "Отклонены (1)" in body
    assert "Принять для 301 кадров" in body
    assert "Следующие" in body
    assert "Предыдущие" not in body
    second = suggested_client.get(f"/geo/group?key={key}&offset=301")[2].decode("utf-8")
    assert 'offset=0">← Предыдущие' in second
    media = suggested_client.get(
        f"/geo/group/points?key={key}&status=suggested&offset=300")[2]
    assert len(json.loads(media)["frames"]) == 1
    revision = re.search(r'name="revision" value="([a-f0-9]+)"', body).group(1)

    handle = db.connect(suggested.storage.database)
    try:
        handle.execute("UPDATE geo_candidates SET latitude=10 WHERE media_id=?", (ids[1],))
        handle.commit()
    finally:
        handle.close()
    status, _, _ = suggested_client.post("/geo/decide", {
        "key": GROUP, "action": "confirm", "revision": revision,
    })
    assert status == 409
    status, _, current = suggested_client.get(f"/geo/group?key={key}")
    assert status == 200
    fresh_revision = re.search(rb'name="revision" value="([a-f0-9]+)"', current).group(1).decode()
    status, _, _ = suggested_client.post("/geo/decide", {
        "key": GROUP, "action": "confirm", "revision": fresh_revision,
    })
    assert status == 303
    handle = db.connect(suggested.storage.database, read_only=True)
    try:
        counts = dict(handle.execute("SELECT status, COUNT(*) FROM geo_candidates GROUP BY status"))
    finally:
        handle.close()
    assert counts == {"confirmed": 301, "rejected": 1}


def test_build_index_command_reports_what_it_built(index_project, capsys):
    assert run_cli(index_project, "geo", "build-index") == cli.EXIT_OK
    first = capsys.readouterr().out
    assert "3 мест" in first
    assert "Улиц и домов" in first

    assert run_cli(index_project, "geo", "build-index") == cli.EXIT_OK
    assert "уже собран" in capsys.readouterr().out
