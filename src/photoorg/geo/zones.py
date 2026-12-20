r"""Чувствительные геозоны: правило показа и выгрузки, а не правка архива.

Экспорт огрубляет координаты — одинаково для любого места. Для дома, школы,
дачи или медицинского учреждения этого мало: округлённая до километра точка
вместе с подписью «Дача» или «Поликлиника №3» говорит больше, чем точная
координата туристической достопримечательности. У последней тысячи посетителей,
у первой — один жилец, и «пять знаков после запятой выключены» здесь не защита,
а ложное ощущение защиты.

Три решения, каждое против очевидной альтернативы.

**Зона — круг, а не полигон.** Полигон точнее описывает участок, но требует
редактора на карте и порождает вопросы про самопересечения и дырки. Круг
задаётся тремя числами, проверяется одним сравнением и человеку понятен без
объяснений; там, где нужен второй участок, заводится вторая зона.

**Политика `allow` существует.** Иначе «зона заведена» означало бы «скрыто», и
человек не мог бы записать в систему знание «этот адрес не тайна» — ему
пришлось бы удалять зону, то есть терять и название, и границу.

**Оригинальный EXIF не меняется никогда.** Зона правит то, что выходит наружу:
выгрузки, карточку, историю. Правка самих файлов — отдельная команда с копией
оригинала и откатом, и подменять её молчаливым огрублением при экспорте значило
бы делать необратимое побочным следствием настройки показа.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .geometry import haversine

POLICY_HIDE = "hide"
POLICY_COARSEN = "coarsen"
POLICY_ALLOW = "allow"
POLICIES = (POLICY_HIDE, POLICY_COARSEN, POLICY_ALLOW)

#: Во сколько знаков огрубляется координата зоны `coarsen`, если своё число не
#: задано. Один знак — около одиннадцати километров: район виден, улица нет.
COARSE_PRECISION = 1

#: «Как есть»: семь знаков — это сантиметры, то есть точнее любого бытового GPS.
#: Нужно там, где общего огрубления нет вовсе (карта собственного архива), но
#: политика зоны действовать обязана.
EXACT_PRECISION = 7

#: Поля выгрузки, которые называют само место. `hide` не выпускает ни одного из
#: них: «Поликлиника №3» без координаты сообщает ровно то, что зона скрывает, а
#: город и область при `coarsen` того же порядка точности, что и огрублённая
#: координата, и остаются.
PRECISE_LABELS = ("place", "place_name", "name")


def visible_labels(zone: "Zone | None", values: dict) -> dict:
    """Подписи места так, как они уходят наружу.

    Выгрузки убирали координату и оставляли название: «Дача», «Поликлиника»,
    город и область — то есть ровно ту семантику, ради которой зона и заведена
    (воспроизведение 2026-08-09).
    """
    if zone is None or zone.policy == POLICY_ALLOW:
        return dict(values)
    if zone.policy == POLICY_HIDE:
        return dict.fromkeys(values)
    return {name: (None if name in PRECISE_LABELS else value)
            for name, value in values.items()}


@dataclass(frozen=True)
class Zone:
    id: int
    name: str
    center_lat: float
    center_lon: float
    radius_m: float
    policy: str
    precision: int | None = None
    note: str | None = None

    def covers(self, latitude: float, longitude: float) -> bool:
        return haversine(self.center_lat, self.center_lon,
                         latitude, longitude) <= self.radius_m


class ZoneError(Exception):
    """Зона задана непригодно. Текст уходит человеку, а не в трассировку."""


def load(conn) -> list[Zone]:
    """Все зоны. Порядок — по убыванию строгости, затем по радиусу.

    Строгость важнее площади: если дом попал внутрь большой зоны `allow`, а сам
    отмечен `hide`, действовать обязан `hide`. Обратный порядок означал бы, что
    широкое разрешение молча снимает точечный запрет.
    """
    order = {POLICY_HIDE: 0, POLICY_COARSEN: 1, POLICY_ALLOW: 2}
    rows = [Zone(id=int(row["id"]), name=row["name"],
                 center_lat=float(row["center_lat"]),
                 center_lon=float(row["center_lon"]),
                 radius_m=float(row["radius_m"]), policy=row["policy"],
                 precision=row["precision"], note=row["note"])
            for row in conn.execute(
                "SELECT id, name, center_lat, center_lon, radius_m, policy, "
                "precision, note FROM geo_zones ORDER BY id")]
    return sorted(rows, key=lambda zone: (order.get(zone.policy, 9),
                                          zone.radius_m, zone.id))


def policy_version(zones: list[Zone]) -> str:
    """Отпечаток действующего набора зон.

    По нему выпущенный экспорт узнаёт, что правила с тех пор изменились. Берётся
    всё, что влияет на выпуск: границы, политика и точность. Имя зоны — нет: оно
    наружу не идёт, и переименование не делает прежний файл небезопасным.
    """
    from hashlib import sha256  # noqa: PLC0415 — нужен только здесь

    body = "\n".join(
        f"{zone.center_lat!r}|{zone.center_lon!r}|{zone.radius_m!r}|"
        f"{zone.policy}|{zone.precision if zone.precision is not None else '-'}"
        for zone in sorted(zones, key=lambda item: (item.center_lat,
                                                    item.center_lon, item.id)))
    return sha256(body.encode("utf-8")).hexdigest()


def zone_for(zones: list[Zone], latitude, longitude) -> Zone | None:
    """Самое строгое правило из всех зон, которые накрывают точку."""
    if latitude is None or longitude is None:
        return None
    lat, lon = float(latitude), float(longitude)
    order = {POLICY_HIDE: 0, POLICY_COARSEN: 1, POLICY_ALLOW: 2}
    return min((zone for zone in zones if zone.covers(lat, lon)), default=None,
               key=lambda zone: (order.get(zone.policy, 9),
                                 output_precision(zone, EXACT_PRECISION),
                                 zone.radius_m, zone.id))


def output_precision(zone: Zone | None, precision: int) -> int:
    if zone is None or zone.policy != POLICY_COARSEN:
        return precision
    wanted = zone.precision if zone.precision is not None else COARSE_PRECISION
    return min(precision, wanted)


def apply(zones: list[Zone], latitude, longitude, *,
          precision: int) -> tuple[float | None, float | None, Zone | None]:
    """Координата, какой она уходит наружу, и зона, которая это решила.

    `precision` — общее правило выгрузки. Зона его ужесточает, но никогда не
    ослабляет: `allow` возвращает координату по общему правилу, а не точную.
    Ослабление здесь означало бы, что заведение зоны способно **раскрыть**
    больше, чем было без неё.
    """
    zone = zone_for(zones, latitude, longitude)
    if zone is None:
        return _round(latitude, precision), _round(longitude, precision), None
    if zone.policy == POLICY_HIDE:
        return None, None, zone
    precision = output_precision(zone, precision)
    return _round(latitude, precision), _round(longitude, precision), zone


def _round(value, precision: int) -> float | None:
    return None if value is None else round(float(value), precision)


def add(conn, *, name: str, latitude: float, longitude: float, radius_m: float,
        policy: str = POLICY_HIDE, precision: int | None = None,
        note: str | None = None, author: str = "human") -> int:
    """Заводит зону. Вызывающий держит транзакцию."""
    from ..db import utcnow  # noqa: PLC0415 — db тянет миграции

    text = (name or "").strip()
    if not text:
        raise ZoneError("у зоны обязано быть название: без него список зон "
                        "через год не читается")
    if policy not in POLICIES:
        raise ZoneError(f"политика {policy!r} неизвестна: "
                        f"{', '.join(POLICIES)}")
    if not math.isfinite(radius_m) or radius_m <= 0:
        raise ZoneError("радиус зоны обязан быть конечным и положительным")
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ZoneError(f"координата {latitude}, {longitude} вне допустимых границ")
    # Отрицательная точность округляет до десятков градусов — это уже не
    # огрубление, а другая величина; точность выше EXACT_PRECISION ничего не
    # уточняет, но выглядит как обещание «эта зона раскрывает больше», которого
    # apply() не исполняет. Оба значения — ошибка ввода, а не настройка.
    if precision is not None and not 0 <= precision <= EXACT_PRECISION:
        raise ZoneError(f"точность зоны {precision} вне допустимого: от 0 до "
                        f"{EXACT_PRECISION} знаков после запятой")
    cursor = conn.execute(
        "INSERT INTO geo_zones (name, center_lat, center_lon, radius_m, policy, "
        "precision, note, author, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (text, float(latitude), float(longitude), float(radius_m), policy,
         precision, note, author, utcnow()))
    return int(cursor.lastrowid)


def remove(conn, zone_id: int) -> bool:
    cursor = conn.execute("DELETE FROM geo_zones WHERE id = ?", (zone_id,))
    return cursor.rowcount > 0
