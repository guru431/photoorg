"""Расстояния на сфере и кластеризация точек (этап 7).

DBSCAN здесь свой, а не из sklearn: зависимость ради одного алгоритма на
20 тысячах точек не окупается, а `haversine` в sklearn всё равно требует
перевода в радианы и своей обёртки.

Сферическая сетка ограничивает поиск соседей по обеим координатам.
Рёбра не материализуются: память пропорциональна числу точек даже в плотных
группах.
"""

from __future__ import annotations

import math
from itertools import product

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


def _vector(lat: float, lon: float) -> tuple[float, float, float]:
    phi, lam = math.radians(lat), math.radians(lon)
    return math.cos(phi) * math.cos(lam), math.cos(phi) * math.sin(lam), math.sin(phi)


def slerp(first: tuple[float, float], last: tuple[float, float],
          fraction: float) -> tuple[float, float]:
    a, b = _vector(*first), _vector(*last)
    dot = max(-1.0, min(1.0, sum(x * y for x, y in zip(a, b))))
    tangent = tuple(y - dot * x for x, y in zip(a, b))
    length = math.hypot(*tangent)
    angle = math.atan2(length, dot) * fraction
    if length < 1e-12 and dot >= 0:
        return first
    if length < 1e-12:
        # У антиподов направлений бесконечно много. Фиксируем одну дугу.
        axis = min(range(3), key=lambda index: abs(a[index]))
        tangent = tuple(float(i == axis) - a[axis] * x for i, x in enumerate(a))
        length = math.hypot(*tangent)
    x, y, z = (math.cos(angle) * value + math.sin(angle) * direction / length
               for value, direction in zip(a, tangent))
    longitude = (math.degrees(math.atan2(y, x)) + 180) % 360 - 180
    return math.degrees(math.atan2(z, math.hypot(x, y))), longitude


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


class SpatialGrid:
    """Поиск кандидатов по хорде. Работает у полюсов и на антимеридиане."""

    def __init__(self, points, radius_m: float) -> None:
        self.step = max(1e-9, radius_m / EARTH_RADIUS_M * (1 + 1e-12))
        self.keys = [self.key(point) for point in points]
        self.cells: dict[tuple[int, ...], list[int]] = {}
        for index, key in enumerate(self.keys):
            self.cells.setdefault(key, []).append(index)

    def key(self, point) -> tuple[int, ...]:
        return tuple(math.floor(value / self.step) for value in _vector(*point))

    @staticmethod
    def nearby(key):
        return product(*(range(value - 1, value + 2) for value in key))


def dbscan(points: list[tuple[float, float]], *, eps_m: float,
           min_samples: int) -> list[int]:
    """Метки кластеров; `NOISE` — точка без места.

    Одиночная фотография кластера не образует: `min_samples` не меньше пяти по
    решению плана, поэтому случайная координата не превращается в «место».
    """
    if not math.isfinite(eps_m) or eps_m < 0 or min_samples < 1:
        raise ValueError("eps должен быть конечным и неотрицательным, min_samples >= 1")
    grid = SpatialGrid(points, eps_m)
    unknown = {key: set(indices) for key, indices in grid.cells.items()}
    labels = [NOISE] * len(points)
    visited = [False] * len(points)
    cluster = 0

    def is_core(index):
        count = 0
        point = points[index]
        for key in grid.nearby(grid.keys[index]):
            for other in grid.cells.get(key, ()):
                if haversine(*point, *points[other]) <= eps_m:
                    count += 1
                    if count >= min_samples:
                        return True
        return False

    for index in range(len(points)):
        if visited[index]:
            continue
        visited[index] = True
        if not is_core(index):
            continue

        labels[index] = cluster
        unknown[grid.keys[index]].remove(index)
        queue = [index]
        while queue:
            core = queue.pop()
            for key in grid.nearby(grid.keys[core]):
                pending = unknown.get(key)
                if not pending:
                    continue
                reached = {other for other in pending
                           if haversine(*points[core], *points[other]) <= eps_m}
                pending.difference_update(reached)
                for other in reached:
                    labels[other] = cluster
                    if not visited[other]:
                        visited[other] = True
                        if is_core(other):
                            queue.append(other)
        cluster += 1

    return labels


def grid_key(lat: float, lon: float, *, step: float = 0.005) -> str:
    """Устойчивый пространственный ключ кэша геокодирования.

    Шаг 0.005° — около 550 м по широте: соседние кадры одной съёмки попадают в
    одну ячейку, а разные районы города — в разные. Ключ не зависит от порядка
    обработки и переживает перезапуск.
    """
    return f"{math.floor(lat / step) * step:.4f},{math.floor(lon / step) * step:.4f}"
