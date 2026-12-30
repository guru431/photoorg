r"""Оркестрация этапа 7: извлечение координат и построение базы мест.

Извлечение читает **только файлы, у которых координаты уже видел этап 2**: 20 120
из 47 814. Полный проход ради GPS не нужен — вопрос «есть ли координата» закрыт
индексом, а этот этап отвечает на другой вопрос: *чем* эта координата является
(раздел «Этап 7» плана и `points.py`).

Кластеризация выполняется в фиксированном порядке, и порядок здесь — не деталь
реализации, а требование плана: ручные места, затем ранее созданные
автоматические, и только оставшиеся точки идут в DBSCAN. Обратный порядок
означал бы, что кластеризация каждый раз заново решает, где чей дом.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .. import __version__, db, errors as err, fileops, paths
from .. import logging as applog
from ..config import Config
from ..metadata.exiftool import chunks
from ..scanner import Walker
from ..scanner.runner import ExifToolPool, record_error, utcnow
from . import places as places_mod
from . import points as points_mod
from . import reverse
from .geometry import NOISE, centroid, dbscan, haversine, radius_of

STAGE = "geo"
STAGE_PLACES = "geo-places"

# Версия разбора: смена правил происхождения делает прежние строки несравнимыми
# с новыми, и `pending` обязан их переотобрать.
EXTRACT_VERSION = "geo-extract-1"
CLUSTER_VERSION = "geo-cluster-1"

# eps 150 м — середина диапазона 100-200 м из плана; окончательное значение
# фиксируется по итогам пилота (этап 9).
DEFAULT_EPS_M = 150.0
DEFAULT_MIN_SAMPLES = 5

BLOCK_SIZE = 600

log = applog.get("geo")


@dataclass
class ExtractCounters:
    pending: int = 0
    read: int = 0
    imported: int = 0
    exif: int = 0
    legacy: int = 0
    without_gps: int = 0
    invalid: int = 0
    altitude_dropped: int = 0
    with_gps_datetime: int = 0
    manual_kept: int = 0
    errors: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class ClusterCounters:
    points: int = 0
    manual_places: int = 0
    in_manual_place: int = 0
    in_existing_place: int = 0
    clustered: int = 0
    noise: int = 0
    new_places: int = 0
    reused_places: int = 0
    retired_places: int = 0
    moved: int = 0
    geocoded: int = 0
    manual_memberships: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class GeoResult:
    run_id: int
    status: str
    counters: object
    notes: list[str] = field(default_factory=list)


def open_run(conn, *, stage: str, version: str, params: dict) -> int:
    conn.execute(
        "UPDATE analysis_runs SET status = 'interrupted', finished_at = ? "
        "WHERE stage = ? AND status = 'running'", (utcnow(), stage))
    cursor = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, model_name, params_json, "
        "started_at, status) VALUES (?, ?, ?, ?, ?, 'running')",
        (stage, __version__, version, json.dumps(params, ensure_ascii=False),
         utcnow()))
    return int(cursor.lastrowid)


def close_run(conn, run_id: int, status: str) -> None:
    conn.execute("UPDATE analysis_runs SET status = ?, finished_at = ? WHERE id = ?",
                 (status, utcnow(), run_id))
    conn.commit()


# --- извлечение координат ---------------------------------------------------

PENDING_QUERY = """
SELECT f.id, f.rel_path, g.media_id AS done, g.source AS current_source,
       r.model_name AS done_version
FROM media_files f
JOIN media_metadata mm ON mm.media_id = f.id
LEFT JOIN geo_points g ON g.media_id = f.id
LEFT JOIN analysis_runs r ON r.id = g.analysis_run_id
WHERE f.state = 'indexed' AND mm.gps_latitude IS NOT NULL
ORDER BY f.id
"""

# Источники, которые извлечение имеет право перезаписывать. Ручная привязка и
# подбор по треку принадлежат человеку и этапу 7б — их этот этап не трогает
# (раздел 2.3 плана: производное пересчитывается, ручное не теряется).
OWNED_SOURCES = (points_mod.SOURCE_EXIF, points_mod.SOURCE_LEGACY)


def extract(config: Config, conn, *, restart: bool = False,
            progress=None) -> GeoResult:
    """Читает GPS-теги, определяет происхождение координаты и пишет `geo_points`."""
    started = time.perf_counter()
    counters = ExtractCounters()
    run_id = open_run(conn, stage=STAGE, version=EXTRACT_VERSION,
                      params={"restart": bool(restart)})
    conn.commit()

    items: list[dict] = []
    try:
        for row in conn.execute(PENDING_QUERY):
            if row["done"] is not None and row["current_source"] not in OWNED_SOURCES:
                counters.manual_kept += 1
                continue
            current = (row["done"] is not None
                       and row["done_version"] == EXTRACT_VERSION)
            if current and not restart:
                continue
            items.append({"id": row["id"], "rel_path": row["rel_path"]})
    except BaseException as exc:
        # Отказ выбора очереди закрывает прогон, а не оставляет его `running`
        # (FINDINGS, 2026-09-26; тот же порядок был у детекции лиц).
        close_run(conn, run_id, "interrupted" if isinstance(exc, KeyboardInterrupt)
                  else "failed")
        raise
    counters.pending = len(items)

    walker = Walker(config.archive.path)
    status = "completed"
    processed = 0

    if items:
        pool_size = max(1, min(4, config.processing.io_workers))
        try:
            with ExifToolPool(config.exiftool_path, size=pool_size) as pool:
                for block in chunks(items, BLOCK_SIZE):
                    # ExifTool получает обычный UNC-путь: префиксную форму
                    # `\\?\UNC\…` он не понимает.
                    by_path = {paths.path_key(walker.plain(item["rel_path"])):
                               item for item in block}
                    records, failed = pool.read(
                        [walker.plain(item["rel_path"]) for item in block],
                        tags=points_mod.TAGS, duplicates=True)
                    counters.read += len(records)
                    # Файл, на который ExifTool не ответил, считается ошибкой в
                    # цикле по `failed` ниже, и только ею: записи у него нет, и
                    # ветка «записи нет» относила его ещё и к файлам без
                    # координат — один отказ попадал в отчёт дважды и под чужим
                    # именем (FINDINGS, 2026-09-26).
                    failed_keys = {paths.path_key(path) for path in failed}

                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        for key, item in by_path.items():
                            record = records.get(key)
                            if record is None:
                                if key not in failed_keys:
                                    counters.without_gps += 1
                                continue
                            _store(conn, run_id, item, record, counters)
                        for path in failed:
                            item = by_path.get(paths.path_key(path))
                            counters.errors += 1
                            record_error(
                                conn, media_id=item["id"] if item else None,
                                run_id=None, rel_path=item["rel_path"] if item else path,
                                stage=STAGE,
                                classified=err.Classified(
                                    err.METADATA_TIMEOUT, True, None,
                                    "ExifTool не ответил на пачку"))
                        conn.commit()
                    except BaseException:
                        # Не `Exception`: Ctrl+C проходил мимо отката, а
                        # `close_run` следом коммитил соединение — наполовину
                        # записанный блок geo_points попадал в базу вопреки
                        # `BEGIN IMMEDIATE`, ради которого он тут и открыт. Тот
                        # же дефект разобран в quality/runner.py::_store
                        # (FINDINGS, 2026-09-19, здесь — 2026-09-20).
                        conn.rollback()
                        raise

                    processed += len(block)
                    if progress:
                        progress(processed, len(items))
        except KeyboardInterrupt:
            status = "interrupted"
        except BaseException:
            status = "failed"
            counters.seconds = round(time.perf_counter() - started, 1)
            close_run(conn, run_id, status)
            raise

    counters.seconds = round(time.perf_counter() - started, 1)
    close_run(conn, run_id, status)
    db.checkpoint(conn)
    applog.event(log, logging.INFO, "geo extract finished", run_id=run_id,
                 **counters.as_dict())
    return GeoResult(run_id=run_id, status=status, counters=counters)


def _store(conn, run_id: int, item: dict, record: dict,
           counters: ExtractCounters) -> None:
    try:
        point = points_mod.parse(record)
    except points_mod.GeoValueError as exc:
        counters.invalid += 1
        record_error(conn, media_id=item["id"], run_id=None,
                     rel_path=item["rel_path"], stage=STAGE,
                     classified=err.Classified(err.GEO_INVALID, False, None, str(exc)))
        return

    changed = conn.execute(
        "INSERT INTO geo_points (media_id, analysis_run_id, latitude, longitude, "
        "altitude, accuracy_m, source, status, legacy_signals, tagger, gps_datetime, "
        "altitude_suspect, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(media_id) DO UPDATE SET analysis_run_id=excluded.analysis_run_id, "
        "latitude=excluded.latitude, longitude=excluded.longitude, "
        "altitude=excluded.altitude, accuracy_m=excluded.accuracy_m, "
        "source=excluded.source, status=excluded.status, "
        "legacy_signals=excluded.legacy_signals, tagger=excluded.tagger, "
        "gps_datetime=excluded.gps_datetime, "
        "altitude_suspect=excluded.altitude_suspect, updated_at=excluded.updated_at "
        "WHERE geo_points.source IN (?,?)",
        (item["id"], run_id, point.latitude, point.longitude, point.altitude,
         point.accuracy_m, point.source, point.status,
         ",".join(point.signals) or None, point.tagger, point.gps_datetime,
         int(point.altitude_suspect), utcnow(), *OWNED_SOURCES)).rowcount

    if not changed:
        counters.manual_kept += 1
        return

    counters.imported += 1
    if point.legacy:
        counters.legacy += 1
    else:
        counters.exif += 1
    if point.altitude_suspect:
        counters.altitude_dropped += 1
    if point.gps_datetime:
        counters.with_gps_datetime += 1


# --- места ------------------------------------------------------------------

def cluster(config: Config, conn, *, eps_m: float = DEFAULT_EPS_M,
            min_samples: int = DEFAULT_MIN_SAMPLES, progress=None) -> GeoResult:
    """Привязывает точки к местам и пересобирает автоматические места."""
    started = time.perf_counter()
    counters = ClusterCounters()
    notes: list[str] = []
    run_id = open_run(conn, stage=STAGE_PLACES, version=CLUSTER_VERSION,
                      params={"eps_m": eps_m, "min_samples": min_samples})
    conn.commit()

    status = "completed"
    # Подготовка — под тем же `try`, что и запись: чтение точек и `dbscan` стояли
    # между коммитом строки прогона и защищённым блоком, и отказ или Ctrl+C там
    # оставлял прогон `running` (FINDINGS, 2026-09-26). Строка прогона открыта
    # до подготовки намеренно: `dbscan` бывает долгим, и карточка здоровья
    # должна видеть идущий этап.
    try:
        gazetteer = None
        try:
            gazetteer = reverse.load(config.storage.geodata)
        except reverse.GazetteerMissing as exc:
            notes.append(f"Справочник GeoNames не загружен: {exc}. Места получили "
                         "координатные названия и не имеют страны, региона и города.")

        rows = list(conn.execute(
            "SELECT media_id, latitude, longitude FROM geo_points ORDER BY media_id"))
        counters.points = len(rows)

        manual = places_mod.manual_places(conn)
        counters.manual_places = len(manual)
        existing = places_mod.cluster_places(conn)
        manual_index = places_mod.PlaceIndex(manual)
        existing_index = places_mod.PlaceIndex(existing)

        # Ручная привязка человека переживает пересчёт: она факт, а не предположение.
        keep = {row["media_id"] for row in conn.execute(
            "SELECT media_id FROM place_memberships WHERE source = ?",
            (places_mod.SOURCE_MANUAL_ASSIGN,))}
        counters.manual_memberships = len(keep)
        before = {row["media_id"]: row["place_id"] for row in conn.execute(
            "SELECT media_id, place_id FROM place_memberships")}

        assignments: dict[int, tuple[int, float, str]] = {}
        unresolved: list[dict] = []
        for row in rows:
            if row["media_id"] in keep:
                continue
            place, distance = manual_index.nearest(row["latitude"], row["longitude"])
            if place is not None:
                assignments[row["media_id"]] = (place["id"], distance,
                                                places_mod.SOURCE_MANUAL_PLACE)
                counters.in_manual_place += 1
                continue
            place, distance = existing_index.nearest(row["latitude"], row["longitude"])
            if place is not None:
                assignments[row["media_id"]] = (place["id"], distance,
                                                places_mod.SOURCE_EXISTING_PLACE)
                counters.in_existing_place += 1
                continue
            unresolved.append(dict(row))

        labels: list[int] = []
        if unresolved:
            if progress:
                progress(0, len(unresolved))
            coordinates = [(row["latitude"], row["longitude"]) for row in unresolved]
            labels = dbscan(coordinates, eps_m=eps_m, min_samples=min_samples)
            if progress:
                progress(len(unresolved), len(unresolved))

        clusters: dict[int, list[int]] = {}
        for index, label in enumerate(labels):
            if label == NOISE:
                counters.noise += 1
                continue
            clusters.setdefault(label, []).append(index)

        conn.execute("BEGIN IMMEDIATE")

        # Занятые места сохраняют геометрию: соседний кластер не вытесняет их
        # текущие кадры и ручные привязки.
        taken = {place_id for place_id, _, _ in assignments.values()}
        taken.update(before[media_id] for media_id in keep if media_id in before)
        for indexes in clusters.values():
            members = [unresolved[index] for index in indexes]
            points = [(row["latitude"], row["longitude"]) for row in members]
            center = centroid(points)
            radius = radius_of(points, center)

            place_id = _match_existing(existing, center, radius, taken)
            if place_id is None:
                place_id = _create_place(conn, run_id, center, radius, gazetteer)
                counters.new_places += 1
                counters.geocoded += 1 if gazetteer else 0
            else:
                taken.add(place_id)
                counters.reused_places += 1
                conn.execute(
                    "UPDATE places SET center_lat = ?, center_lon = ?, radius_m = ?, "
                    "analysis_run_id = ?, updated_at = ? WHERE id = ?",
                    (center[0], center[1], round(radius, 1), run_id, utcnow(),
                     place_id))
                if gazetteer is not None:
                    _geocode(conn, place_id, center, gazetteer)
                    counters.geocoded += 1

            for row in members:
                distance = haversine(center[0], center[1], row["latitude"],
                                     row["longitude"])
                assignments[row["media_id"]] = (place_id, distance,
                                                places_mod.SOURCE_CLUSTER)
                counters.clustered += 1

        # Привязки пересобираются целиком: место — производный результат, и
        # частичное обновление оставило бы фотографии в местах, которых больше нет.
        conn.execute("DELETE FROM place_memberships WHERE source <> ?",
                     (places_mod.SOURCE_MANUAL_ASSIGN,))
        now = utcnow()
        conn.executemany(
            "INSERT INTO place_memberships (media_id, place_id, distance_m, source, "
            "status, analysis_run_id, updated_at) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(media_id) DO UPDATE SET place_id=excluded.place_id, "
            "distance_m=excluded.distance_m, source=excluded.source, "
            "status=excluded.status, analysis_run_id=excluded.analysis_run_id, "
            "updated_at=excluded.updated_at",
            [(media_id, place_id, round(distance, 1), source,
              places_mod.STATUS_CONFIRMED
              if source == places_mod.SOURCE_MANUAL_PLACE
              else places_mod.STATUS_SUGGESTED, run_id, now)
             for media_id, (place_id, distance, source) in assignments.items()])

        # Автоматическое место без фотографий больше не место. Ручные остаются:
        # человек мог завести «Дачу» заранее, до появления там снимков.
        counters.retired_places = conn.execute(
            "UPDATE places SET active = 0, updated_at = ? WHERE active = 1 "
            "AND kind = ? AND id NOT IN (SELECT place_id FROM place_memberships)",
            (now, places_mod.KIND_CLUSTER)).rowcount
        places_mod.refresh_all_counts(conn)

        after = {row["media_id"]: row["place_id"] for row in conn.execute(
            "SELECT media_id, place_id FROM place_memberships")}
        counters.moved = sum(1 for media_id, place_id in after.items()
                             if media_id in before and before[media_id] != place_id)
        conn.commit()
    except BaseException as exc:
        conn.rollback()
        status = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
        close_run(conn, run_id, status)
        raise

    counters.seconds = round(time.perf_counter() - started, 1)
    close_run(conn, run_id, status)
    db.checkpoint(conn)
    applog.event(log, logging.INFO, "geo cluster finished", run_id=run_id,
                 **counters.as_dict())
    return GeoResult(run_id=run_id, status=status, counters=counters, notes=notes)


def _match_existing(existing: list[dict], center: tuple[float, float],
                    radius: float, taken: set[int]) -> int | None:
    """Старое место для нового кластера — по перекрытию, а не по номеру.

    Совпадением считается расстояние центров меньше большего из двух радиусов:
    кластер, слегка сместившийся от добавления новых кадров, обязан остаться тем
    же местом, иначе ручное название и история потерялись бы при каждом прогоне.
    """
    best_id = None
    best_distance = float("inf")
    for place in existing:
        if place["id"] in taken:
            continue
        distance = haversine(place["center_lat"], place["center_lon"],
                             center[0], center[1])
        if distance <= max(radius, place["radius_m"]) and distance < best_distance:
            best_id, best_distance = place["id"], distance
    return best_id


def _create_place(conn, run_id: int, center: tuple[float, float], radius: float,
                  gazetteer) -> int:
    now = utcnow()
    cursor = conn.execute(
        "INSERT INTO places (name, name_source, kind, center_lat, center_lon, "
        "radius_m, analysis_run_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (f"{center[0]:.4f}, {center[1]:.4f}", places_mod.NAME_AUTO,
         places_mod.KIND_CLUSTER, center[0], center[1], round(radius, 1), run_id,
         now, now))
    place_id = int(cursor.lastrowid)
    if gazetteer is not None:
        _geocode(conn, place_id, center, gazetteer)
    return place_id


def _geocode(conn, place_id: int, center: tuple[float, float], gazetteer) -> None:
    location = reverse.cached_lookup(conn, gazetteer, center[0], center[1])
    row = conn.execute("SELECT name_source FROM places WHERE id = ?",
                       (place_id,)).fetchone()
    fields = [location.country_code, location.country, location.region,
              location.city, location.distance_m, location.dataset]
    conn.execute(
        "UPDATE places SET country_code = ?, country = ?, region = ?, city = ?, "
        "geocode_distance_m = ?, geocode_dataset = ? WHERE id = ?",
        (*fields, place_id))
    # Название, данное человеком, геокодер не трогает.
    if row is not None and row["name_source"] == places_mod.NAME_AUTO:
        conn.execute("UPDATE places SET name = ? WHERE id = ?",
                     (location.title(), place_id))


# --- сводка -----------------------------------------------------------------

COVERAGE_QUERY = """
SELECT substr(ed.effective_at, 1, 4) AS year,
       COUNT(*) AS total,
       SUM(CASE WHEN g.media_id IS NOT NULL THEN 1 ELSE 0 END) AS with_gps,
       SUM(CASE WHEN g.source = 'legacy-manual' THEN 1 ELSE 0 END) AS legacy
FROM media_files f
JOIN media_effective_dates ed ON ed.media_id = f.id
LEFT JOIN geo_points g ON g.media_id = f.id
WHERE f.state = 'indexed'
GROUP BY year ORDER BY year
"""


def coverage(conn) -> list[dict]:
    return [dict(row) for row in conn.execute(COVERAGE_QUERY)]


def status_summary(conn) -> dict:
    totals = conn.execute(
        "SELECT (SELECT COUNT(*) FROM media_files WHERE state = 'indexed') AS files, "
        "(SELECT COUNT(*) FROM geo_points) AS points, "
        "(SELECT COUNT(*) FROM geo_points WHERE source = 'legacy-manual') AS legacy, "
        "(SELECT COUNT(*) FROM geo_points WHERE altitude_suspect = 1) AS altitude, "
        "(SELECT COUNT(*) FROM geo_points WHERE gps_datetime IS NOT NULL) AS gps_time, "
        "(SELECT COUNT(*) FROM places WHERE active = 1) AS places, "
        "(SELECT COUNT(*) FROM places WHERE active = 1 AND kind = 'manual') AS manual, "
        "(SELECT COUNT(*) FROM place_memberships) AS memberships").fetchone()
    return dict(totals)


# --- отчёты -----------------------------------------------------------------

def write_extract_report(config: Config, conn, result: GeoResult) -> Path:
    counters = result.counters
    summary = status_summary(conn)
    signals = list(conn.execute(
        "SELECT legacy_signals AS signals, COUNT(*) AS n FROM geo_points "
        "WHERE source = 'legacy-manual' GROUP BY legacy_signals ORDER BY n DESC"))
    taggers = list(conn.execute(
        "SELECT tagger, COUNT(*) AS n FROM geo_points WHERE tagger IS NOT NULL "
        "GROUP BY tagger ORDER BY n DESC LIMIT 10"))
    cameras = list(conn.execute(
        "SELECT mm.camera_model AS camera, g.source, COUNT(*) AS n "
        "FROM geo_points g JOIN media_metadata mm ON mm.media_id = g.media_id "
        "GROUP BY camera, g.source ORDER BY n DESC LIMIT 20"))

    lines = [
        f"# Координаты, прогон #{result.run_id} — "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        f"Версия разбора: **{EXTRACT_VERSION}**  ",
        f"Статус: **{result.status}**, длительность {counters.seconds} с",
        "", "## Счётчики прогона", "", "| Величина | Значение |", "|---|---|",
    ]
    lines += [f"| {name} | {value} |" for name, value in counters.as_dict().items()]

    lines += ["", "## Архив целиком", "", "| Величина | Значение |", "|---|---|",
              f"| файлов проиндексировано | {summary['files']} |",
              f"| с координатами | {summary['points']} |",
              f"| из них геотегированы постфактум (2018) | {summary['legacy']} |",
              f"| высот отброшено как недостоверные | {summary['altitude']} |",
              f"| с временем GPS (нужно этапу 7б) | {summary['gps_time']} |"]

    if signals:
        lines += ["", "## Признаки постфактум-геотеггинга", "",
                  "| Сработавшие сигналы | Файлов |", "|---|---|"]
        lines += [f"| {row['signals'] or '—'} | {row['n']} |" for row in signals]

    if taggers:
        lines += ["", "## XMPToolkit", "", "| Значение | Файлов |", "|---|---|"]
        lines += [f"| `{row['tagger']}` | {row['n']} |" for row in taggers]

    if cameras:
        lines += ["", "## Камеры и происхождение координат", "",
                  "| Камера | Источник | Файлов |", "|---|---|---|"]
        lines += [f"| {row['camera'] or '—'} | {row['source']} | {row['n']} |"
                  for row in cameras]

    lines += ["", "## Покрытие по годам", "",
              "| Год | Файлов | С координатами | Из них 2018 |", "|---|---|---|---|"]
    for row in coverage(conn):
        lines.append(f"| {row['year'] or '—'} | {row['total']} | "
                     f"{row['with_gps'] or 0} | {row['legacy'] or 0} |")

    lines += ["", "---", "",
              "Высота файлов кампании 2018 не импортирована: измерено "
              "−9879…+10711 м. Оригиналы не изменялись — запись координат в файлы "
              "относится к этапу 7б.4 и выполняется отдельной командой человека.",
              "", "Отчёт содержит реальные пути и в Git не попадает."]

    return write_lines(config, f"geo-{result.run_id:04d}.md", lines)


def write_cluster_report(config: Config, conn, result: GeoResult) -> Path:
    counters = result.counters
    summary = status_summary(conn)
    top = list(conn.execute(
        "SELECT id, name, kind, name_source, member_count, radius_m, country, city, "
        "geocode_distance_m FROM places WHERE active = 1 "
        "ORDER BY member_count DESC LIMIT 25"))
    dataset = conn.execute(
        "SELECT geocode_dataset AS dataset FROM places WHERE geocode_dataset "
        "IS NOT NULL LIMIT 1").fetchone()

    lines = [
        f"# Места, прогон #{result.run_id} — "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        f"Версия кластеризации: **{CLUSTER_VERSION}**  ",
        f"Статус: **{result.status}**, длительность {counters.seconds} с",
        "", "## Счётчики прогона", "", "| Величина | Значение |", "|---|---|",
    ]
    lines += [f"| {name} | {value} |" for name, value in counters.as_dict().items()]

    lines += ["", "## Итог", "", "| Величина | Значение |", "|---|---|",
              f"| активных мест | {summary['places']} |",
              f"| из них ручных | {summary['manual']} |",
              f"| фотографий привязано | {summary['memberships']} |",
              f"| точек без места (шум) | {counters.noise} |"]

    if top:
        lines += ["", "## Двадцать пять крупнейших мест", "",
                  "| id | Место | Тип | Фото | Радиус, м | До населённого пункта, м |",
                  "|---|---|---|---|---|---|"]
        for row in top:
            kind = "ручное" if row["kind"] == places_mod.KIND_MANUAL else "кластер"
            if row["name_source"] == places_mod.NAME_MANUAL:
                kind += ", имя вручную"
            distance = (f"{row['geocode_distance_m']:.0f}"
                        if row["geocode_distance_m"] is not None else "—")
            lines.append(f"| {row['id']} | {row['name']} | {kind} | "
                         f"{row['member_count']} | {row['radius_m']:.0f} | "
                         f"{distance} |")

    for note in result.notes:
        lines += ["", f"> {note}"]

    if dataset and dataset["dataset"]:
        lines += ["", f"Справочник: `{dataset['dataset']}`. Данные GeoNames, "
                      "лицензия CC BY 4.0."]

    lines += ["", "---", "",
              "Привязка к вычисленному месту — предположение (`suggested`); "
              "подтверждённым считается только попадание в ручное место и ручная "
              "привязка. Ручные названия и ручные привязки пересчёт не затрагивает.",
              "", "Отчёт содержит реальные пути и в Git не попадает."]

    return write_lines(config, f"places-{result.run_id:04d}.md", lines)


def write_lines(config: Config, name: str, lines: list[str]) -> Path:
    """Отчёт этапа в `data/reports`. Общая точка для всех прогонов geo."""
    return fileops.publish_text(Path(config.storage.reports) / name, "\n".join(lines) + "\n")
