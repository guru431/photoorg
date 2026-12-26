r"""Поездка за диапазон дат: маршрут, остановки и кадры. Только чтение.

В базе уже есть события, люди, подтверждённые точки, треки и лучшие кадры серий,
но карта, лента и истории показывают их тремя разными способами. Вопрос «где мы
были в тот июль и с кем» ни на одном из этих экранов не задаётся целиком.

Три решения, каждое против очевидной альтернативы.

**Маршрут строится только по подтверждённым координатам.** Предположение
(`suggested`) — это координата, подобранная по треку, и линия, проведённая через
такие точки, выглядит ровно как измеренный маршрут. Их число возвращается
отдельно, чтобы «маршрут короче, чем поездка» было объяснимо, а не загадочно.

**Остановка — это место, а не кластер точек.** Места уже посчитаны и, что важнее,
уже названы человеком; собирать здесь второй, свой кластер значило бы завести
второе множество мест с другими границами и другими именами.

**Кадров на остановку — единицы, и выбор объясним.** Берётся лучший кадр серии,
а при равенстве — резкость и время. Не «самые красивые»: этого система не знает,
а объяснить выбор она обязана.
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: Сколько кадров показывать на остановку. Три — верхняя граница того, что
#: человек рассматривает, не пролистывая.
FRAMES_PER_STOP = 3

#: Предел точек маршрута. Поездка на две недели с телефоном — это тысячи кадров,
#: и линия из них не читается, а страница весит мегабайты.
MAX_POINTS = 2000


@dataclass
class Trip:
    first_day: str
    last_day: str
    #: Подтверждённые точки маршрута по возрастанию времени.
    points: list = field(default_factory=list)
    #: Точки, оставшиеся предположениями: в линию не идут, но названы числом.
    uncertain: int = 0
    #: Точки, не поместившиеся в предел. Тихое обрезание выглядело на карте как
    #: «поездка кончилась здесь», а кончился предел.
    truncated: int = 0
    stops: list = field(default_factory=list)
    people: list = field(default_factory=list)
    events: list = field(default_factory=list)
    media: int = 0

    @property
    def has_route(self) -> bool:
        """Линия имеет смысл от двух точек: одна точка — это не маршрут."""
        return len(self.points) >= 2


POINTS = """
SELECT gp.media_id, gp.latitude, gp.longitude, gp.status,
       ed.effective_at AS taken_at
FROM geo_points gp
JOIN media_files f ON f.id = gp.media_id
JOIN media_effective_dates ed ON ed.media_id = f.id
WHERE f.state = 'indexed'
  AND substr(ed.effective_at, 1, 10) BETWEEN ? AND ?
ORDER BY ed.effective_at, gp.media_id
"""

# Остановка — это подтверждённая привязка к действующему месту. Предположение
# (`suggested`) поездкой не является: страница читается как «мы там были», а
# кластеризация ещё ничего не утверждала. Слитые и отключённые места исключены
# по той же причине: у слитого имя осталось прежним, а место теперь другое.
STOPS = """
SELECT p.id, p.name, p.center_lat, p.center_lon, COUNT(*) AS media,
       MIN(ed.effective_at) AS first_at, MAX(ed.effective_at) AS last_at
FROM place_memberships pm
JOIN places p ON p.id = pm.place_id
JOIN media_files f ON f.id = pm.media_id
JOIN media_effective_dates ed ON ed.media_id = f.id
WHERE f.state = 'indexed'
  AND pm.status = 'confirmed'
  AND p.active = 1 AND p.merged_into IS NULL
  AND substr(ed.effective_at, 1, 10) BETWEEN ? AND ?
GROUP BY p.id
ORDER BY first_at, p.id
"""

FRAMES = """
SELECT f.id, md.cache_key, ed.effective_at AS taken_at,
       COALESCE(qf.score, q.score) AS score,
       (SELECT s.best_media_id FROM series_members sm JOIN series s
         ON s.id = sm.series_id WHERE sm.media_id = f.id) AS series_best
FROM place_memberships pm
JOIN media_files f ON f.id = pm.media_id
JOIN media_effective_dates ed ON ed.media_id = f.id
LEFT JOIN media_derivatives md ON md.media_id = f.id
LEFT JOIN quality_results q ON q.media_id = f.id
LEFT JOIN quality_face_results qf ON qf.media_id = f.id
WHERE f.state = 'indexed' AND pm.place_id = ? AND pm.status = 'confirmed'
  AND substr(ed.effective_at, 1, 10) BETWEEN ? AND ?
ORDER BY (f.id = COALESCE((SELECT s.best_media_id FROM series_members sm
          JOIN series s ON s.id = sm.series_id WHERE sm.media_id = f.id), -1)) DESC,
         COALESCE(qf.score, q.score) IS NULL, COALESCE(qf.score, q.score) DESC,
         ed.effective_at, f.id
LIMIT ?
"""

PEOPLE = """
SELECT pe.id, pe.name, COUNT(DISTINCT a.media_id) AS media
FROM face_assignments a
JOIN people pe ON pe.id = a.person_id
JOIN media_files f ON f.id = a.media_id
JOIN media_effective_dates ed ON ed.media_id = f.id
WHERE a.status = 'confirmed' AND f.state = 'indexed'
  AND substr(ed.effective_at, 1, 10) BETWEEN ? AND ?
GROUP BY pe.id
ORDER BY media DESC, pe.name
"""

EVENTS = """
SELECT rtrim(rtrim(f.rel_path, replace(f.rel_path, '\\', '')), '\\') AS rel_dir,
       COUNT(*) AS media, MIN(ed.effective_at) AS first_at
FROM media_files f
JOIN media_effective_dates ed ON ed.media_id = f.id
WHERE f.state = 'indexed'
  AND substr(ed.effective_at, 1, 10) BETWEEN ? AND ?
GROUP BY rel_dir
ORDER BY first_at, rel_dir
"""


class TripError(Exception):
    """Диапазон задан непригодно. Текст уходит человеку."""


def _days(first_day: str, last_day: str) -> tuple[str, str]:
    """Границы диапазона. Проверяются календарно, а не длиной строки.

    `2020-13-45` состоит из десяти символов и лексикографически сравнивается с
    остальными датами без ошибки, поэтому проверка длины пропускала его молча —
    и поездка строилась по диапазону, которого не существует.

    Одного календарного разбора мало: с Python 3.11 `date.fromisoformat`
    принимает и компактную запись `ГГГГММДД`. Такая дата проходит проверку, но в
    SQL сравнивается строкой с `ГГГГ-ММ-ДД`, и диапазон `20240701`–`20240710` не
    пересекается ни с одной датой архива — поездка молча выходила пустой вместо
    отказа (FINDINGS, 2026-08-15). Поэтому форма проверяется отдельно.
    """
    from datetime import date  # noqa: PLC0415 — нужен только здесь

    first, last = (first_day or "").strip(), (last_day or "").strip()
    for value in (first, last):
        if len(value) != 10 or value[4] != "-" or value[7] != "-":
            raise TripError(f"даты пишутся как ГГГГ-ММ-ДД: {value!r}")
        try:
            date.fromisoformat(value)
        except ValueError as exc:
            raise TripError(f"даты пишутся как ГГГГ-ММ-ДД: {value!r}") from exc
    if first > last:
        raise TripError(f"начало {first} позже конца {last}")
    return first, last


def build(conn, first_day: str, last_day: str, *,
          frames: int = FRAMES_PER_STOP, limit: int = MAX_POINTS) -> Trip:
    """Собирает поездку за диапазон. Ничего не записывает и не решает."""
    first, last = _days(first_day, last_day)
    trip = Trip(first_day=first, last_day=last)

    for row in conn.execute(POINTS, (first, last)):
        if row["status"] != "confirmed":
            # Подобранная по треку координата в линию не идёт: проведённая через
            # неё, она выглядела бы измеренным маршрутом.
            trip.uncertain += 1
            continue
        if len(trip.points) < limit:
            trip.points.append({"media_id": row["media_id"],
                                "lat": row["latitude"], "lon": row["longitude"],
                                "taken_at": row["taken_at"]})
        else:
            trip.truncated += 1

    for row in conn.execute(STOPS, (first, last)):
        stop = dict(row)
        stop["frames"] = [dict(item) for item in conn.execute(
            FRAMES, (row["id"], first, last, frames))]
        trip.stops.append(stop)

    trip.people = [dict(row) for row in conn.execute(PEOPLE, (first, last))]
    trip.events = [dict(row) for row in conn.execute(EVENTS, (first, last))]
    trip.media = int(conn.execute(
        "SELECT COUNT(*) AS n FROM media_files f "
        "JOIN media_effective_dates ed ON ed.media_id = f.id "
        "WHERE f.state = 'indexed' "
        "AND substr(ed.effective_at, 1, 10) BETWEEN ? AND ?",
        (first, last)).fetchone()["n"])
    return trip


def guarded_route(conn, trip: Trip) -> list[list[dict]]:
    """Маршрут отрезками: обе политики применены, разрывы явные.

    Страница показывает собственный архив, и координату дома скрывать от
    владельца незачем, — но `hide` означает «этой точки быть не должно там, где
    её могут увидеть», и линия, ведущая прямо к дому, это ровно тот случай.

    Отрезками, а не плоским списком, потому что плоский список карта соединяла
    одной ломаной: точки скрытой зоны исчезали, а прямая от предыдущей точки к
    следующей проходила прямо через неё — и указывала на дом тем же способом,
    каким указывала бы удалённая точка (воспроизведение 2026-08-09). Разрыв в
    данных обязан быть разрывом на экране.

    `coarsen` применяется тоже: зона, которая в выгрузке огрубляет координату до
    района, не может отдавать её точной на карте — это две разные строгости для
    одного и того же места.
    """
    from .geo import zones as zones_mod  # noqa: PLC0415 — geo тянет геометрию

    rules = zones_mod.load(conn)
    if not rules:
        return [[{**point, "zone": None} for point in trip.points]] if trip.points else []

    segments: list[list[dict]] = []
    current: list[dict] = []
    for point in trip.points:
        latitude, longitude, zone = zones_mod.apply(
            rules, point["lat"], point["lon"],
            precision=zones_mod.EXACT_PRECISION)
        if latitude is None or longitude is None:
            if current:
                segments.append(current)
                current = []
            continue
        current.append({**point, "lat": latitude, "lon": longitude,
                        "zone": zone.policy if zone is not None else None})
    if current:
        segments.append(current)
    return segments


def route_points(segments: list[list[dict]]) -> list[dict]:
    """Все точки маршрута подряд — для счётчиков, а не для линии."""
    return [point for segment in segments for point in segment]
