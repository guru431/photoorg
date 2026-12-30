"""Места: ручные, вычисленные и операции над ними (этап 7).

Два правила, ради которых модуль существует отдельно от кластеризации:

* **ручное сильнее вычисленного.** Ручное место участвует в привязке первым и
  никогда не создаётся и не изменяется кластеризацией; ручное имя (`name_source
  = manual`) переживает любой пересчёт. Жилые места кластеризация раздувает — по
  ним человек задаёт центр и радиус сам;
* **идентификаторы стабильны.** Повторный прогон не пересоздаёт места, а
  сопоставляет новые кластеры со старыми по перекрытию центров. Иначе каждая
  переклассификация обнуляла бы названия, а «фотография сменила место»
  становилось бы неотличимо от «место получило новый id».
"""

from __future__ import annotations

import math
import uuid

from ..db import utcnow
from ..review import AUTHOR, ReviewError, audit
from .geometry import (MIN_RADIUS_M, RADIUS_MARGIN_M, SpatialGrid, centroid, haversine,
                       radius_of)

KIND_MANUAL = "manual"
KIND_CLUSTER = "cluster"

NAME_AUTO = "auto"
NAME_MANUAL = "manual"

# Как фотография попала в место. `manual-assign` — решение человека, оно
# переживает пересчёт; остальные три — вычисленная привязка.
SOURCE_MANUAL_ASSIGN = "manual-assign"
SOURCE_MANUAL_PLACE = "manual-place"
SOURCE_EXISTING_PLACE = "existing-place"
SOURCE_CLUSTER = "cluster"

STATUS_CONFIRMED = "confirmed"
STATUS_SUGGESTED = "suggested"


def _check_radius(radius_m: float) -> None:
    """Радиус проверяется через `isfinite`, а не только сравнением.

    Любое сравнение с `nan` ложно, поэтому `radius_m < MIN_RADIUS_M` его
    пропускало: место записывалось с радиусом, который потом не попадал ни в
    одно сравнение расстояний и не форматировался.
    """
    if not math.isfinite(radius_m):
        raise ReviewError(f"радиус не является числом: {radius_m}")
    if radius_m < MIN_RADIUS_M:
        raise ReviewError(f"радиус меньше {MIN_RADIUS_M:.0f} м — меньше бытовой "
                          "погрешности GPS, место схлопнулось бы в точку")


def _validate(lat: float, lon: float, radius_m: float) -> None:
    if not math.isfinite(lat) or not math.isfinite(lon):
        raise ReviewError(f"координаты не являются числами: {lat}, {lon}")
    if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        raise ReviewError(f"координаты вне диапазона: {lat}, {lon}")
    _check_radius(radius_m)


def add_place(conn, name: str, lat: float, lon: float, radius_m: float, *,
              exclude_from_clustering: bool = True, author: str = AUTHOR) -> int:
    """Ручное место. По умолчанию исключено из кластеризации (раздел «Этап 7»)."""
    title = (name or "").strip()
    if not title:
        raise ReviewError("название места пустое")
    _validate(lat, lon, radius_m)

    now = utcnow()
    cursor = conn.execute(
        "INSERT INTO places (name, name_source, kind, center_lat, center_lon, "
        "radius_m, exclude_from_clustering, author, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (title, NAME_MANUAL, KIND_MANUAL, float(lat), float(lon), float(radius_m),
         int(bool(exclude_from_clustering)), author, now, now))
    place_id = int(cursor.lastrowid)
    audit(conn, action="place-add", object_type="place", object_id=place_id,
          old_value=None, new_value=title, batch_id=uuid.uuid4().hex, author=author)
    return place_id


def rename(conn, place_id: int, name: str, *, author: str = AUTHOR) -> None:
    title = (name or "").strip()
    if not title:
        raise ReviewError("название места пустое")
    row = conn.execute("SELECT name FROM places WHERE id = ?", (place_id,)).fetchone()
    if row is None:
        raise ReviewError(f"места #{place_id} нет")
    conn.execute("UPDATE places SET name = ?, name_source = ?, updated_at = ? "
                 "WHERE id = ?", (title, NAME_MANUAL, utcnow(), place_id))
    audit(conn, action="place-rename", object_type="place", object_id=place_id,
          old_value=row["name"], new_value=title, batch_id=uuid.uuid4().hex,
          author=author)


def set_radius(conn, place_id: int, radius_m: float, *, author: str = AUTHOR) -> None:
    row = conn.execute("SELECT radius_m FROM places WHERE id = ?",
                       (place_id,)).fetchone()
    if row is None:
        raise ReviewError(f"места #{place_id} нет")
    _check_radius(radius_m)
    conn.execute("UPDATE places SET radius_m = ?, updated_at = ? WHERE id = ?",
                 (float(radius_m), utcnow(), place_id))
    audit(conn, action="place-radius", object_type="place", object_id=place_id,
          old_value=f"{row['radius_m']:.0f}", new_value=f"{radius_m:.0f}",
          batch_id=uuid.uuid4().hex, author=author)


def merge(conn, source_id: int, target_id: int, *, author: str = AUTHOR) -> int:
    """Сливает место в другое. Возвращает число перенесённых фотографий.

    Исходное место не удаляется, а помечается `merged_into`: без этого повторная
    кластеризация создала бы его заново, а история «куда делось место #17»
    исчезла бы.
    """
    if source_id == target_id:
        raise ReviewError("место сливается само с собой")
    for place_id in (source_id, target_id):
        if conn.execute("SELECT 1 FROM places WHERE id = ? AND active = 1",
                        (place_id,)).fetchone() is None:
            raise ReviewError(f"места #{place_id} нет или оно уже слито")

    target = conn.execute("SELECT center_lat, center_lon, radius_m FROM places "
                          "WHERE id = ?", (target_id,)).fetchone()
    members = list(conn.execute(
        "SELECT m.media_id, g.latitude, g.longitude FROM place_memberships m "
        "JOIN geo_points g ON g.media_id = m.media_id WHERE m.place_id = ?",
        (source_id,)))

    now = utcnow()
    batch = uuid.uuid4().hex
    far = 0.0
    for member in members:
        distance = haversine(target["center_lat"], target["center_lon"],
                             member["latitude"], member["longitude"])
        far = max(far, distance)
        conn.execute(
            "UPDATE place_memberships SET place_id = ?, distance_m = ?, "
            "updated_at = ? WHERE media_id = ?",
            (target_id, round(distance, 1), now, member["media_id"]))

    # Членства без координаты переносятся тем же слиянием, только без пересчёта
    # расстояния. Ручная привязка `assign` заводит их у кадров, где точки нет
    # вовсе: выборка выше их не видит (внутренний JOIN с geo_points), и такие
    # кадры оставались в месте, помеченном `active = 0`, — выпадали и из места,
    # и из счётчиков, сохраняя ссылку в никуда (FINDINGS, 2026-09-20).
    without_point = conn.execute(
        "UPDATE place_memberships SET place_id = ?, distance_m = NULL, "
        "updated_at = ? WHERE place_id = ?", (target_id, now, source_id)).rowcount

    # Радиус принимающего места расширяется до самой дальней принятой точки:
    # иначе фотографии оказались бы «в месте», лежа за его границей.
    if members:
        if far + RADIUS_MARGIN_M > target["radius_m"]:
            conn.execute("UPDATE places SET radius_m = ?, updated_at = ? WHERE id = ?",
                         (round(far + RADIUS_MARGIN_M, 1), now, target_id))

    conn.execute("UPDATE places SET active = 0, merged_into = ?, updated_at = ? "
                 "WHERE id = ?", (target_id, now, source_id))
    _refresh_counts(conn, (source_id, target_id))
    audit(conn, action="place-merge", object_type="place", object_id=source_id,
          old_value=str(source_id), new_value=str(target_id), batch_id=batch,
          author=author)
    return len(members) + max(0, without_point)


def split_input(conn, place_id: int):
    row = conn.execute("SELECT name, kind, name_source FROM places WHERE id = ? "
                       "AND active = 1", (place_id,)).fetchone()
    if row is None:
        raise ReviewError(f"места #{place_id} нет или оно слито")

    members = list(conn.execute(
        "SELECT m.media_id, g.latitude, g.longitude FROM place_memberships m "
        "JOIN geo_points g ON g.media_id = m.media_id WHERE m.place_id = ? "
        "ORDER BY m.media_id", (place_id,)))
    if len(members) < 2:
        raise ReviewError("в месте меньше двух фотографий — делить нечего")
    return row, members


def plan_split(snapshot, *, eps_m: float, min_samples: int = 2):
    from .geometry import dbscan  # noqa: PLC0415

    _, members = snapshot
    coordinates = [(member["latitude"], member["longitude"]) for member in members]
    labels = dbscan(coordinates, eps_m=eps_m, min_samples=min_samples)
    clusters: dict[int, list[int]] = {}
    for index, label in enumerate(labels):
        if label >= 0:
            clusters.setdefault(label, []).append(index)
    if len(clusters) < 2:
        raise ReviewError(f"при eps {eps_m:.0f} м место остаётся единым — "
                          "уменьшите порог")
    return coordinates, labels, clusters


def split(conn, place_id: int, *, eps_m: float, min_samples: int = 2,
          author: str = AUTHOR, prepared=None) -> list[int]:
    """Разбивает место, оставляя шумовые точки в исходном месте."""
    snapshot = split_input(conn, place_id)
    row, members = snapshot
    if prepared is None:
        coordinates, labels, clusters = plan_split(snapshot, eps_m=eps_m, min_samples=min_samples)
    else:
        previous, (coordinates, labels, clusters) = prepared
        if snapshot != previous:
            raise ReviewError("место изменилось при расчёте; повторите разделение")

    now = utcnow()
    batch = uuid.uuid4().hex
    created: list[int] = []
    noise = [index for index, label in enumerate(labels) if label < 0]
    # Первый кластер остаётся в исходном месте: его название и история
    # сохраняются, а «разделение» не выглядит как исчезновение места.
    ordered = sorted(clusters.items(), key=lambda item: -len(item[1]))
    for position, (_, indexes) in enumerate(ordered):
        # Шумовые точки остаются в исходном месте, поэтому в его состав они
        # входят и здесь: центр считается по кластеру, а радиус и расстояния —
        # вместе с шумом. Радиус по одному кластеру оставлял бы шумовые точки за
        # границей собственного места, и следующая кластеризация перестала бы
        # сопоставлять их с ним (FINDINGS, 2026-08-15).
        own = [*indexes, *noise] if position == 0 else indexes
        points = [coordinates[index] for index in indexes]
        center = centroid(points)
        radius = radius_of([coordinates[index] for index in own], center)
        if position == 0:
            target_id = place_id
            conn.execute(
                "UPDATE places SET center_lat = ?, center_lon = ?, radius_m = ?, "
                "updated_at = ? WHERE id = ?",
                (center[0], center[1], round(radius, 1), now, place_id))
        else:
            cursor = conn.execute(
                "INSERT INTO places (name, name_source, kind, center_lat, center_lon, "
                "radius_m, author, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (f"{row['name']} ({position + 1})", NAME_AUTO, row["kind"],
                 center[0], center[1], round(radius, 1), author, now, now))
            target_id = int(cursor.lastrowid)
            created.append(target_id)

        for index in own:
            member = members[index]
            distance = haversine(center[0], center[1], member["latitude"],
                                 member["longitude"])
            conn.execute(
                "UPDATE place_memberships SET place_id = ?, distance_m = ?, "
                "updated_at = ? WHERE media_id = ?",
                (target_id, round(distance, 1), now, member["media_id"]))

    _refresh_counts(conn, [place_id, *created])
    audit(conn, action="place-split", object_type="place", object_id=place_id,
          old_value=str(len(members)), new_value=",".join(str(i) for i in created),
          batch_id=batch, author=author)
    return created


def assign(conn, media_id: int, place_id: int, *, author: str = AUTHOR) -> None:
    """Ручная привязка фотографии к месту: факт, а не предположение."""
    place = conn.execute("SELECT center_lat, center_lon FROM places WHERE id = ? "
                         "AND active = 1", (place_id,)).fetchone()
    if place is None:
        raise ReviewError(f"места #{place_id} нет или оно слито")
    point = conn.execute("SELECT latitude, longitude FROM geo_points WHERE media_id = ?",
                         (media_id,)).fetchone()
    distance = None
    if point is not None:
        distance = round(haversine(place["center_lat"], place["center_lon"],
                                   point["latitude"], point["longitude"]), 1)

    previous = conn.execute("SELECT place_id FROM place_memberships WHERE media_id = ?",
                            (media_id,)).fetchone()
    conn.execute(
        "INSERT INTO place_memberships (media_id, place_id, distance_m, source, "
        "status, updated_at) VALUES (?,?,?,?,?,?) ON CONFLICT(media_id) DO UPDATE SET "
        "place_id=excluded.place_id, distance_m=excluded.distance_m, "
        "source=excluded.source, status=excluded.status, updated_at=excluded.updated_at",
        (media_id, place_id, distance, SOURCE_MANUAL_ASSIGN, STATUS_CONFIRMED,
         utcnow()))
    _refresh_counts(conn, {place_id, previous["place_id"] if previous else place_id})
    audit(conn, action="place-assign", object_type="media", object_id=media_id,
          old_value=str(previous["place_id"]) if previous else None,
          new_value=str(place_id), batch_id=uuid.uuid4().hex, author=author)


def _refresh_counts(conn, place_ids) -> None:
    for place_id in set(place_ids):
        conn.execute(
            "UPDATE places SET member_count = (SELECT COUNT(*) FROM place_memberships "
            "WHERE place_id = ?) WHERE id = ?", (place_id, place_id))


def refresh_all_counts(conn) -> None:
    conn.execute(
        "UPDATE places SET member_count = COALESCE((SELECT COUNT(*) "
        "FROM place_memberships m WHERE m.place_id = places.id), 0)")


def list_places(conn, *, include_merged: bool = False) -> list[dict]:
    query = ("SELECT p.id, p.name, p.name_source, p.kind, p.center_lat, p.center_lon, "
             "p.radius_m, p.exclude_from_clustering, p.country, p.region, p.city, "
             "p.geocode_distance_m, p.member_count, p.active, p.merged_into "
             "FROM places p")
    if not include_merged:
        query += " WHERE p.active = 1"
    query += " ORDER BY p.member_count DESC, p.id"
    return [dict(row) for row in conn.execute(query)]


def manual_places(conn) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT id, name, center_lat, center_lon, radius_m, exclude_from_clustering "
        "FROM places WHERE active = 1 AND kind = ? ORDER BY id", (KIND_MANUAL,))]


def cluster_places(conn) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT id, name, name_source, center_lat, center_lon, radius_m "
        "FROM places WHERE active = 1 AND kind = ? ORDER BY id", (KIND_CLUSTER,))]


def nearest(places: list[dict], lat: float, lon: float) -> tuple[dict | None, float]:
    """Ближайшее место, в радиус которого попадает точка."""
    best: dict | None = None
    best_distance = float("inf")
    for place in places:
        distance = haversine(place["center_lat"], place["center_lon"], lat, lon)
        if distance <= place["radius_m"] and distance < best_distance:
            best, best_distance = place, distance
    return best, best_distance if best else float("inf")


class PlaceIndex:
    def __init__(self, places: list[dict]) -> None:
        self.places = places
        self.grid = SpatialGrid([(place["center_lat"], place["center_lon"])
                                 for place in places],
                                max((place["radius_m"] for place in places), default=0))

    def nearest(self, lat: float, lon: float) -> tuple[dict | None, float]:
        keys = self.grid.nearby(self.grid.key((lat, lon)))
        indices = sorted(index for key in keys for index in self.grid.cells.get(key, ()))
        return nearest([self.places[index] for index in indices], lat, lon)
