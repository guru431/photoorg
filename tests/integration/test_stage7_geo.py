"""Приёмка этапа 7: координаты и база мест.

Проверки плана:

* известные координаты импортируются с заданной точностью, перепутанные
  направления и невозможные значения ловятся;
* родной GPS и координата, дописанная в 2018 году, различаются, а её высота не
  импортируется;
* ручное место имеет приоритет над кластеризацией, одиночная фотография места
  не образует;
* повторный прогон не пересоздаёт места и не теряет ручные названия и ручные
  привязки;
* merge, split, rename и изменение радиуса работают;
* геокодирование выполняется по локальному справочнику и кэшируется;
* оригиналы не изменяются.
"""

from __future__ import annotations

import json
import math
import os
import socket
import subprocess
from pathlib import Path

import pytest

from photoorg import cli, db, geo
from photoorg.config import load
from photoorg.geo import places as places_mod

from ..conftest import Client, make_jpeg, serve

MOSCOW = (55.756, 37.617)
SAINT_PETERSBURG = (59.939, 30.315)
SOCHI = (43.585, 39.723)

# Маленький справочник в формате GeoNames: три города, которых достаточно, чтобы
# проверить и попадание, и порог «слишком далеко».
CITIES = [
    ("524901", "Moscow", 55.752, 37.616, "RU", "48"),
    ("498817", "Saint Petersburg", 59.939, 30.314, "RU", "66"),
]


def run_cli(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


def query(config, sql, params=()):
    conn = db.connect(config.storage.database, read_only=True)
    try:
        return [dict(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


def offset(base: tuple[float, float], north_m: float, east_m: float):
    degree = 111_320.0
    return (base[0] + north_m / degree,
            base[1] + east_m / (degree * math.cos(math.radians(base[0]))))


def write_gazetteer(geodata: Path) -> None:
    geodata.mkdir(parents=True, exist_ok=True)
    lines = []
    for geoname_id, name, lat, lon, country, admin1 in CITIES:
        row = [geoname_id, name, name, "", f"{lat}", f"{lon}", "P", "PPLC",
               country, "", admin1] + [""] * 8
        lines.append("\t".join(row))
    (geodata / "cities1000.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (geodata / "admin1CodesASCII.txt").write_text(
        "RU.48\tMoscow\tMoscow\t524894\nRU.66\tSaint Petersburg\tSankt-Peterburg\t536203\n",
        encoding="utf-8")
    (geodata / "countryInfo.txt").write_text(
        "#ISO\tISO3\tISO-Numeric\tfips\tCountry\n"
        "RU\tRUS\t643\tRS\tRussia\n", encoding="utf-8")


def make_legacy(path: Path, exiftool: Path, coordinates: tuple[float, float]) -> None:
    """Файл кампании 2018: GPS продублирован в XMP, mtime внутри тех пяти дней.

    Это подготовка фикстуры, а не работа приложения: приложение в оригиналы не
    пишет (раздел 2.1 плана).
    """
    make_jpeg(path, datetime_original="2012:08:14 10:20:30", camera="Canon EOS 500D")
    result = subprocess.run(
        [str(exiftool), "-overwrite_original",
         f"-XMP-exif:GPSLatitude={coordinates[0]}",
         f"-XMP-exif:GPSLongitude={coordinates[1]}",
         f"-EXIF:GPSLatitude={coordinates[0]}", "-EXIF:GPSLatitudeRef=N",
         f"-EXIF:GPSLongitude={coordinates[1]}", "-EXIF:GPSLongitudeRef=E",
         "-EXIF:GPSMapDatum=WGS-84", "-XMP-exif:GPSMapDatum=WGS-84",
         "-EXIF:GPSAltitude=2629.9", "-EXIF:GPSAltitudeRef=0",
         "-EXIF:GPSDateStamp=2012:08:14", "-EXIF:GPSTimeStamp=06:20:30",
         str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert result.returncode == 0, result.stderr
    stamp = 1522962000.0   # 2018-04-06 в UTC — середина дней кампании
    os.utime(path, (stamp, stamp))


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root)
    write_gazetteer(root / "data" / "geodata")
    return root


@pytest.fixture
def archive(archive_dir: Path, project_dir: Path, exiftool_path):
    """Две съёмки, одиночный кадр, файл кампании 2018 и кадр без координат."""
    folder = archive_dir / "2019" / "Поездка"
    # Две кучки по три кадра в сотне метров друг от друга: при eps 150 м они
    # связаны в одно место, при 50 м — распадаются (нужно тесту split).
    for index in range(6):
        base = 0 if index < 3 else 100
        step = index % 3
        make_jpeg(folder / f"spb_{index}.jpg",
                  datetime_original=f"2019:06:0{index + 1} 10:00:00",
                  camera="Canon EOS 5D",
                  gps=offset(SAINT_PETERSBURG, base + step * 10, base + step * 8))
    home = archive_dir / "2020" / "Дома"
    for index in range(6):
        make_jpeg(home / f"home_{index}.jpg",
                  datetime_original=f"2020:01:0{index + 1} 09:00:00",
                  camera="iPhone 15", gps=offset(MOSCOW, index * 20, index * 10))
    make_jpeg(archive_dir / "2021" / "lonely.jpg",
              datetime_original="2021:05:05 12:00:00", gps=SOCHI)
    make_jpeg(archive_dir / "2021" / "nogps.jpg",
              datetime_original="2021:05:06 12:00:00")
    make_legacy(archive_dir / "2012" / "legacy.jpg", exiftool_path,
                offset(SAINT_PETERSBURG, 40, 40))

    assert run_cli(project_dir, "init") == cli.EXIT_OK
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    return load(project_dir / "config.toml", project_root=project_dir)


@pytest.fixture
def extracted(archive, project_dir: Path):
    assert run_cli(project_dir, "geo", "extract") == cli.EXIT_OK
    return archive


# --- извлечение --------------------------------------------------------------

def test_coordinates_imported_with_precision(extracted):
    rows = query(extracted, "SELECT g.latitude, g.longitude FROM geo_points g "
                            "JOIN media_files f ON f.id = g.media_id "
                            "WHERE f.rel_path LIKE '%home_0.jpg'")
    assert len(rows) == 1
    # Точность записи EXIF в градусах/минутах/секундах — доли метра.
    assert geo.haversine(rows[0]["latitude"], rows[0]["longitude"], *MOSCOW) < 1.0


def test_file_without_gps_gets_no_point(extracted):
    rows = query(extracted, "SELECT 1 FROM geo_points g JOIN media_files f "
                            "ON f.id = g.media_id WHERE f.rel_path LIKE '%nogps.jpg'")
    assert rows == []


def test_legacy_file_is_marked_and_altitude_dropped(extracted):
    rows = query(extracted,
                 "SELECT g.source, g.altitude, g.altitude_suspect, g.legacy_signals, "
                 "g.gps_datetime FROM geo_points g JOIN media_files f "
                 "ON f.id = g.media_id WHERE f.rel_path LIKE '%legacy.jpg'")
    assert len(rows) == 1
    row = rows[0]
    assert row["source"] == "legacy-manual"
    assert row["altitude"] is None
    assert row["altitude_suspect"] == 1
    assert "exiftool-xmp" in row["legacy_signals"]
    # Время GPS сохранено: на нём этап 7б восстанавливает сдвиг часов камеры.
    assert row["gps_datetime"] == "2012-08-14T06:20:30Z"


def test_native_gps_is_not_marked_legacy(extracted):
    rows = query(extracted, "SELECT source FROM geo_points g JOIN media_files f "
                            "ON f.id = g.media_id WHERE f.rel_path LIKE '%home_%'")
    assert {row["source"] for row in rows} == {"exif"}


def test_extract_is_idempotent(extracted, project_dir):
    before = query(extracted, "SELECT COUNT(*) AS n FROM geo_points")[0]["n"]
    assert run_cli(project_dir, "geo", "extract") == cli.EXIT_OK
    after = query(extracted, "SELECT COUNT(*) AS n, "
                             "COUNT(DISTINCT media_id) AS unique_media FROM geo_points")
    assert after[0]["n"] == before
    assert after[0]["unique_media"] == before


def test_a_read_failure_is_an_error_not_a_file_without_coordinates(archive,
                                                                   monkeypatch):
    """Воспроизведение находки: отказ ExifTool засчитывался дважды.

    Файла, на который ExifTool не ответил, нет в `records`, и ветка «записи нет»
    относила его к «координат уже нет в файле», а цикл по `failed` следом —
    ещё и к ошибкам (FINDINGS, 2026-09-26).
    """
    from photoorg.geo import runner as geo_runner              # noqa: PLC0415

    real_read = geo_runner.ExifToolPool.read

    def silent(self, paths_list, **kwargs):
        records, failed = real_read(self, paths_list, **kwargs)
        for key in [key for key in records if key.endswith("lonely.jpg")]:
            failed.append(records.pop(key)["SourceFile"])
        return records, failed

    monkeypatch.setattr(geo_runner.ExifToolPool, "read", silent)
    conn = db.connect(archive.storage.database)
    try:
        result = geo_runner.extract(archive, conn)
    finally:
        conn.close()
    assert result.counters.errors == 1
    assert result.counters.without_gps == 0


def test_manual_point_survives_extract(extracted, project_dir):
    """Ручная координата принадлежит человеку: пересчёт её не трогает."""
    media_id = query(extracted, "SELECT id FROM media_files WHERE rel_path "
                                "LIKE '%home_0.jpg'")[0]["id"]
    conn = db.connect(extracted.storage.database)
    try:
        conn.execute("UPDATE geo_points SET source = 'manual', latitude = 1.5, "
                     "longitude = 2.5 WHERE media_id = ?", (media_id,))
        conn.commit()
    finally:
        conn.close()

    assert run_cli(project_dir, "geo", "extract", "--restart") == cli.EXIT_OK
    row = query(extracted, "SELECT source, latitude FROM geo_points WHERE media_id = ?",
                (media_id,))[0]
    assert row["source"] == "manual"
    assert row["latitude"] == pytest.approx(1.5)


# --- места -------------------------------------------------------------------

@pytest.fixture
def clustered(extracted, project_dir):
    assert run_cli(project_dir, "geo", "cluster") == cli.EXIT_OK
    return extracted


def test_two_shoots_become_two_places_and_lonely_frame_none(clustered):
    places = query(clustered, "SELECT id, name, member_count FROM places "
                              "WHERE active = 1 ORDER BY member_count DESC")
    assert len(places) == 2
    assert {place["member_count"] for place in places} == {6, 7}

    lonely = query(clustered, "SELECT 1 FROM place_memberships m JOIN media_files f "
                              "ON f.id = m.media_id WHERE f.rel_path LIKE '%lonely.jpg'")
    assert lonely == []


def test_places_are_geocoded_from_local_gazetteer(clustered):
    rows = query(clustered, "SELECT city, country, region, geocode_distance_m, "
                            "geocode_dataset FROM places WHERE active = 1")
    cities = {row["city"] for row in rows}
    assert cities == {"Moscow", "Saint Petersburg"}
    assert all(row["country"] == "Russia" for row in rows)
    assert all(row["geocode_distance_m"] < 5000 for row in rows)
    assert all(row["geocode_dataset"].startswith("geonames:") for row in rows)


def test_geocoding_is_cached_by_spatial_key(clustered):
    rows = query(clustered, "SELECT key, city FROM geo_reverse_cache")
    assert rows
    assert len({row["key"] for row in rows}) == len(rows)


# --- офлайн геокодера ----------------------------------------------------------
#
# Утверждение «офлайн проверяется тестом с заблокированными сокетами» до
# 2026-08-09 не выполнялось для геокодера: единственная подмена `socket.socket`
# в наборе жила в `test_stage7b_tracks.py` и гоняла `import-tracks`, `offsets` и
# `candidates` — ни одна из них не доходит до `geo/reverse.py`. Обратное
# геокодирование зовётся только из `geo cluster`, а её в том тесте нет. Дефекта в
# поведении не было, отказывала проверка: появись в `cached_lookup` обращение к
# внешнему API, набор остался бы зелёным. Справочник GeoNames разложен именно
# здесь, поэтому проверка живёт здесь же.

def blocked_socket(monkeypatch) -> None:
    def refuse(*args, **kwargs):
        raise AssertionError("геокодер попытался открыть сокет")

    monkeypatch.setattr(socket, "socket", refuse)


def test_reverse_geocoding_never_opens_a_socket(extracted, project_dir, monkeypatch):
    """Попадание в справочник: имя города берётся с диска, а не из сети."""
    blocked_socket(monkeypatch)
    assert run_cli(project_dir, "geo", "cluster") == cli.EXIT_OK

    rows = query(extracted, "SELECT city FROM places WHERE active = 1")
    assert {row["city"] for row in rows} == {"Moscow", "Saint Petersburg"}


def test_a_gazetteer_miss_stays_offline(extracted, project_dir, monkeypatch):
    """Промах справочника — это промах, а не повод спросить у сети.

    Ближайшая ветка, в которой сетевой fallback выглядел бы уместно: города
    рядом нет, ответить нечем. Справочник подменяется одним далёким городом,
    чтобы обе съёмки гарантированно не нашли ничего.
    """
    (project_dir / "data" / "geodata" / "cities1000.txt").write_text(
        "\t".join(["491422", "Sochi", "Sochi", "", f"{SOCHI[0]}", f"{SOCHI[1]}",
                   "P", "PPL", "RU", "", "48"] + [""] * 8) + "\n",
        encoding="utf-8")
    blocked_socket(monkeypatch)
    assert run_cli(project_dir, "geo", "cluster") == cli.EXIT_OK

    rows = query(extracted, "SELECT city, country FROM places WHERE active = 1")
    assert rows
    assert all(row["city"] is None for row in rows)


def test_manual_place_wins_over_clustering(extracted, project_dir):
    assert run_cli(project_dir, "places", "add", "Дом", str(MOSCOW[0]),
                   str(MOSCOW[1]), "--radius", "400") == cli.EXIT_OK
    assert run_cli(project_dir, "geo", "cluster") == cli.EXIT_OK

    rows = query(extracted,
                 "SELECT p.name, p.kind, m.source, COUNT(*) AS n "
                 "FROM place_memberships m JOIN places p ON p.id = m.place_id "
                 "JOIN media_files f ON f.id = m.media_id "
                 "WHERE f.rel_path LIKE '%home_%' GROUP BY p.name, p.kind, m.source")
    assert len(rows) == 1
    assert rows[0]["name"] == "Дом"
    assert rows[0]["kind"] == places_mod.KIND_MANUAL
    assert rows[0]["source"] == places_mod.SOURCE_MANUAL_PLACE
    assert rows[0]["n"] == 6


def test_membership_status_separates_fact_from_guess(extracted, project_dir):
    assert run_cli(project_dir, "places", "add", "Дом", str(MOSCOW[0]),
                   str(MOSCOW[1]), "--radius", "400") == cli.EXIT_OK
    assert run_cli(project_dir, "geo", "cluster") == cli.EXIT_OK
    rows = query(extracted, "SELECT source, status, COUNT(*) AS n "
                            "FROM place_memberships GROUP BY source, status")
    statuses = {row["source"]: row["status"] for row in rows}
    assert statuses[places_mod.SOURCE_MANUAL_PLACE] == places_mod.STATUS_CONFIRMED
    assert statuses[places_mod.SOURCE_CLUSTER] == places_mod.STATUS_SUGGESTED


def test_second_run_keeps_place_ids_and_manual_names(clustered, project_dir):
    before = {row["id"]: row["member_count"] for row in
              query(clustered, "SELECT id, member_count FROM places WHERE active = 1")}
    target = min(before)
    assert run_cli(project_dir, "places", "rename", str(target),
                   "Питер, набережная") == cli.EXIT_OK

    assert run_cli(project_dir, "geo", "cluster") == cli.EXIT_OK

    after = {row["id"]: row["name"] for row in
             query(clustered, "SELECT id, name FROM places WHERE active = 1")}
    assert set(after) == set(before)
    assert after[target] == "Питер, набережная"


def test_second_run_does_not_lose_memberships(clustered, project_dir):
    """Точка на границе своего места обязана остаться в нём и на втором прогоне."""
    before = {row["id"]: row["member_count"] for row in
              query(clustered, "SELECT id, member_count FROM places WHERE active = 1")}
    assert run_cli(project_dir, "geo", "cluster") == cli.EXIT_OK
    after = {row["id"]: row["member_count"] for row in
             query(clustered, "SELECT id, member_count FROM places WHERE active = 1")}
    assert after == before


def test_manual_assignment_survives_reclustering(clustered, project_dir):
    media_id = query(clustered, "SELECT id FROM media_files WHERE rel_path "
                                "LIKE '%lonely.jpg'")[0]["id"]
    place_id = query(clustered, "SELECT id FROM places WHERE active = 1 "
                                "ORDER BY id LIMIT 1")[0]["id"]
    conn = db.connect(clustered.storage.database)
    try:
        conn.execute("BEGIN IMMEDIATE")
        places_mod.assign(conn, media_id, place_id)
        conn.commit()
    finally:
        conn.close()

    assert run_cli(project_dir, "geo", "cluster") == cli.EXIT_OK
    rows = query(clustered, "SELECT place_id, source FROM place_memberships "
                            "WHERE media_id = ?", (media_id,))
    assert rows[0]["place_id"] == place_id
    assert rows[0]["source"] == places_mod.SOURCE_MANUAL_ASSIGN


def test_merge_moves_members_and_keeps_history(clustered, project_dir):
    ids = [row["id"] for row in query(clustered, "SELECT id FROM places "
                                                 "WHERE active = 1 ORDER BY id")]
    assert run_cli(project_dir, "places", "merge", str(ids[0]),
                   str(ids[1])) == cli.EXIT_OK

    rows = query(clustered, "SELECT active, merged_into, member_count FROM places "
                            "WHERE id = ?", (ids[0],))
    assert rows[0]["active"] == 0
    assert rows[0]["merged_into"] == ids[1]
    assert query(clustered, "SELECT COUNT(*) AS n FROM place_memberships "
                            "WHERE place_id = ?", (ids[0],))[0]["n"] == 0
    assert query(clustered, "SELECT COUNT(*) AS n FROM audit_log "
                            "WHERE action = 'place-merge'")[0]["n"] == 1


def test_split_divides_a_place(clustered, project_dir):
    # Место Петербурга собрано из двух кучек, разнесённых на сотню метров: при
    # eps 50 м оно распадается на части.
    place_id = query(clustered, "SELECT id FROM places WHERE active = 1 "
                                "ORDER BY member_count DESC LIMIT 1")[0]["id"]
    assert run_cli(project_dir, "places", "split", str(place_id),
                   "--eps", "50") == cli.EXIT_OK
    rows = query(clustered, "SELECT COUNT(*) AS n FROM places WHERE active = 1")
    assert rows[0]["n"] > 2


def test_radius_change_is_audited(clustered, project_dir):
    place_id = query(clustered, "SELECT id FROM places WHERE active = 1 "
                                "ORDER BY id LIMIT 1")[0]["id"]
    assert run_cli(project_dir, "places", "radius", str(place_id),
                   "900") == cli.EXIT_OK
    assert query(clustered, "SELECT radius_m FROM places WHERE id = ?",
                 (place_id,))[0]["radius_m"] == pytest.approx(900.0)
    assert query(clustered, "SELECT COUNT(*) AS n FROM audit_log "
                            "WHERE action = 'place-radius'")[0]["n"] == 1


def test_results_reference_an_analysis_run(clustered):
    orphans = query(clustered,
                    "SELECT COUNT(*) AS n FROM geo_points g "
                    "LEFT JOIN analysis_runs r ON r.id = g.analysis_run_id "
                    "WHERE r.id IS NULL")
    assert orphans[0]["n"] == 0


def test_originals_are_not_modified(clustered, archive_dir: Path):
    """Этап 7 читает архив и не пишет в него ни байта."""
    for path in archive_dir.rglob("*.jpg"):
        assert path.stat().st_mtime < os.path.getmtime(
            clustered.storage.database), path


@pytest.fixture
def client(clustered):
    """Живой интерфейс поверх кластеризованного архива.

    Фикстура ленива: сервер поднимается только для проверок, которым он нужен.
    """
    for instance in serve(clustered):
        session = Client(instance)
        session.login()
        yield session


def test_interface_separates_fact_from_guess(client, clustered):
    """Интерфейс обязан различать точное, ручное и предполагаемое (этап 7).

    Проверяется настоящая страница, а не функция разметки: с этапа 7 плана
    дашборда разметка живёт в шаблоне, и вызывать по отдельности нечего.
    Утверждения те же — сменилось только то, откуда берётся текст.
    """
    conn = db.connect(clustered.storage.database, read_only=True)
    try:
        legacy_id = conn.execute("SELECT id FROM media_files WHERE rel_path "
                                 "LIKE '%legacy.jpg'").fetchone()["id"]
        native_id = conn.execute("SELECT id FROM media_files WHERE rel_path "
                                 "LIKE '%home_0.jpg'").fetchone()["id"]
    finally:
        conn.close()

    legacy = client.get(f"/media/{legacy_id}")[2].decode("utf-8")
    native = client.get(f"/media/{native_id}")[2].decode("utf-8")

    assert "дописано по треку в 2018 году" in legacy
    assert "не импортирована" in legacy
    assert "родной GPS камеры" in native
    assert "предположение" in native   # место вычислено кластеризацией


def test_missing_gazetteer_does_not_stop_clustering(extracted, project_dir):
    for name in ("cities1000.txt", "admin1CodesASCII.txt", "countryInfo.txt"):
        (project_dir / "data" / "geodata" / name).unlink()
    assert run_cli(project_dir, "geo", "cluster") == cli.EXIT_OK
    rows = query(extracted, "SELECT name, city FROM places WHERE active = 1")
    assert rows
    assert all(row["city"] is None for row in rows)


def test_incomplete_gazetteer_is_a_refusal_not_a_silent_gap(project_dir):
    """Раньше без двух файлов регион и страна молча становились пустыми."""
    from photoorg.geo import reverse

    geodata = project_dir / "data" / "geodata"
    (geodata / "admin1CodesASCII.txt").unlink()
    with pytest.raises(reverse.GazetteerMissing, match="admin1CodesASCII.txt"):
        reverse.load(geodata)


def test_dataset_id_changes_when_any_file_changes(project_dir):
    """Идентификатор по mtime одного cities1000 не замечал подмену admin/country."""
    from photoorg.geo import reverse

    geodata = project_dir / "data" / "geodata"
    before = reverse.load(geodata).dataset

    country = geodata / "countryInfo.txt"
    country.write_text(country.read_text(encoding="utf-8")
                       + "BY\tBLR\t112\tBO\tBelarus\n", encoding="utf-8")
    after = reverse.load(geodata).dataset
    assert after != before, "замена справочника стран обязана менять набор данных"


def test_gazetteer_refuses_files_replaced_after_installation(project_dir):
    from photoorg.geo import reverse

    geodata = project_dir / "data" / "geodata"
    (geodata / reverse.MANIFEST_FILE).write_text(
        json.dumps(reverse.build_manifest(geodata), ensure_ascii=False),
        encoding="utf-8")
    assert reverse.load(geodata).dataset

    cities = geodata / "cities1000.txt"
    cities.write_text(cities.read_text(encoding="utf-8"), encoding="utf-8")
    admin = geodata / "admin1CodesASCII.txt"
    admin.write_text(admin.read_text(encoding="utf-8") + "RU.99\tДругой\tX\t1\n",
                     encoding="utf-8")
    with pytest.raises(reverse.GazetteerMissing, match="не совпадает с манифестом"):
        reverse.load(geodata)
