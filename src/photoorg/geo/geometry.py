"""Расстояния на сфере и кластеризация точек (этап 7).

DBSCAN здесь свой, а не из sklearn: зависимость ради одного алгоритма на
20 тысячах точек не окупается, а `haversine` в sklearn всё равно требует
перевода в радианы и своей обёртки.

Соседи ищутся окном по широте в отсортированном массиве: разница широт больше
`eps` делает расстояние заведомо больше `eps` независимо от долготы, поэтому
кандидаты отсекаются двоичным поиском, а не перебором всех пар. На точках,
разбросанных по миру, это превращает квадрат в почти линейный проход.
"""

from __future__ import annotations

import bisect
import math

EARTH_RADIUS_M = 6_371_008.8

# Радиус кластера меньше бытовой погрешности GPS смысла не имеет: место
# схлопнулось бы в точку, и соседний кадр той же съёмки в него не попал бы.
MIN_RADIUS_M = 50.0

# Запас поверх самой дальней точки. Радиус, равный ровно максимуму, делает эту
# точку граничной, и на следующем прогоне она выпадает из собственного места:
# сравнение «расстояние <= радиус» проигрывает округлению последнего знака.
# Измерено на архиве 2026-08-04: без запаса второй прогон выбросил в шум 199
# точек и закрыл 23 места, которые остались без членов.
RADIUS_MARGIN_M = 10.0

NOISE = -1


def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Расстояние по большому кругу в метрах."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = phi2 - phi1
    dlambda = math.radians(lon2 - lon1)
    a = (math.sin(dphi / 2) ** 2
         + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2)
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def centroid(points: list[tuple[float, float]]) -> tuple[float, float]:
    """Центр набора координат через средний вектор.

    Среднее арифметическое по долготе неверно на 180-м меридиане: у точек
    +179 и −179 оно даёт 0, то есть Гвинейский залив вместо Тихого океана.
    """
    if not points:
        raise ValueError("пустой набор точек")
    x = y = z = 0.0
    for lat, lon in points:
        phi, lam = math.radians(lat), math.radians(lon)
        x += math.cos(phi) * math.cos(lam)
        y += math.cos(phi) * math.sin(lam)
        z += math.sin(phi)
    count = len(points)
    x, y, z = x / count, y / count, z / count
    hypotenuse = math.hypot(x, y)
    if hypotenuse < 1e-12 and abs(z) < 1e-12:
        # Точки равномерно окружают земной шар: осмысленного центра нет.
        return points[0]
    return math.degrees(math.atan2(z, hypotenuse)), math.degrees(math.atan2(y, x))


def radius_of(points: list[tuple[float, float]], center: tuple[float, float]) -> float:
    """Радиус, уверенно накрывающий все точки, но не меньше `MIN_RADIUS_M`."""
    if not points:
        return MIN_RADIUS_M
    far = max(haversine(center[0], center[1], lat, lon) for lat, lon in points)
    return max(MIN_RADIUS_M, far + RADIUS_MARGIN_M)


def _neighbors(points: list[tuple[float, float]], eps_m: float) -> list[list[int]]:
    order = sorted(range(len(points)), key=lambda index: points[index][0])
    latitudes = [points[index][0] for index in order]
    eps_deg = eps_m / (EARTH_RADIUS_M * math.pi / 180)

    result: list[list[int]] = [[] for _ in points]
    for position, index in enumerate(order):
        lat, lon = points[index]
        low = bisect.bisect_left(latitudes, lat - eps_deg, 0, position)
        high = bisect.bisect_right(latitudes, lat + eps_deg, position, len(latitudes))
        for other_position in range(low, high):
            other = order[other_position]
            if other == index:
                continue
            if other < index:
                continue   # пара уже рассмотрена с другой стороны
            other_lat, other_lon = points[other]
            if haversine(lat, lon, other_lat, other_lon) <= eps_m:
                result[index].append(other)
                result[other].append(index)
    return result


def dbscan(points: list[tuple[float, float]], *, eps_m: float,
           min_samples: int) -> list[int]:
    """Метки кластеров; `NOISE` — точка без места.

    Одиночная фотография кластера не образует: `min_samples` не меньше пяти по
    решению плана, поэтому случайная координата не превращается в «место».
    """
    neighbors = _neighbors(points, eps_m)
    labels = [NOISE] * len(points)
    visited = [False] * len(points)
    cluster = 0

    for index in range(len(points)):
        if visited[index]:
            continue
        visited[index] = True
        if len(neighbors[index]) + 1 < min_samples:
            continue

        labels[index] = cluster
        queue = list(neighbors[index])
        while queue:
            other = queue.pop()
            if labels[other] == NOISE:
                labels[other] = cluster
            if visited[other]:
                continue
            visited[other] = True
            if len(neighbors[other]) + 1 >= min_samples:
                queue.extend(item for item in neighbors[other]
                             if labels[item] == NOISE)
        cluster += 1

    return labels


def grid_key(lat: float, lon: float, *, step: float = 0.005) -> str:
    """Устойчивый пространственный ключ кэша геокодирования.

    Шаг 0.005° — около 550 м по широте: соседние кадры одной съёмки попадают в
    одну ячейку, а разные районы города — в разные. Ключ не зависит от порядка
    обработки и переживает перезапуск.
    """
    return f"{math.floor(lat / step) * step:.4f},{math.floor(lon / step) * step:.4f}"
