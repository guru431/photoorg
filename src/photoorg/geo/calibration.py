r"""Кусочная шкала поправок часов камеры: отчёт, а не решение.

`offsets.py` считает поправку **на группу** — папка, день, камера — и это верно
для одного дня. Но человек смотрит на камеру целиком и мысленно держит один
сдвиг: «эта Canon отстаёт на три часа». Реальная камера за годы сбрасывала часы
после смены батареи, переезжала между поясами и меняла ошибку несколько раз.
Единственное число хорошо выглядит в среднем и ошибается именно там, где важнее
всего, — на поездках, где кадры и снимаются, и привязываются к треку.

Модуль ничего не применяет и ничего не записывает. Он берёт уже посчитанные
подневные поправки, ищет в них **отрезки со стабильным сдвигом** и показывает
три вещи: границы отрезков, сколько наблюдений каждый из них опирает и какие
кадры изменились бы, если принять кусочную шкалу вместо одного числа.

Три решения, каждое против очевидной альтернативы.

**Сегменты ищутся по уже посчитанным поправкам, а не по трекам заново.** Полный
перебор по трекам для каждой пары границ стоил бы часов и повторил бы работу,
которая уже сделана и записана в `geo_time_offsets`. Здесь эта работа
переиспользуется: каждая подневная поправка — одно наблюдение сдвига с
известным числом опорных пар.

**Число отрезков ограничено сверху и мало.** Разрешить их сколько угодно значит
получить по отрезку на каждый день — то есть ту же таблицу подневных поправок,
только под другим названием. Смысл кусочной шкалы в том, что отрезков единицы и
их можно прочитать глазами; поэтому граница ставится там, где сдвиг меняется
заметно, а не там, где он дрогнул на минуту.

**Отчёт называет и то, что не изменится.** Кадры, у которых кусочная шкала
совпала с единым сдвигом, перечисляются числом отдельно: «изменится 340 кадров»
без «а 12 000 останутся как были» читается как оценка масштаба правки, которой
она не является.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field

#: Насколько сдвиг соседних дней должен разойтись, чтобы это считалось сменой
#: режима, а не шумом подбора. Шаг самого перебора — 5 минут
#: (`offsets.SEARCH_STEP_SECONDS`), поэтому меньшее расхождение выражает только
#: сетку, а не поведение часов.
BREAK_SECONDS = 15 * 60

#: Сколько отрезков показывать. Больше трёх человек уже не держит в голове, а
#: смысл шкалы именно в том, чтобы её можно было прочитать.
MAX_SEGMENTS = 3

#: Наблюдений в отрезке меньше этого — отрезок не выделяется. Один день с
#: подобранной поправкой это не «камера жила в другом поясе», а один день.
MIN_OBSERVATIONS = 2


@dataclass(frozen=True)
class Observation:
    """Одна подневная поправка: день, сдвиг и на скольких кадрах он получен."""
    day: str
    seconds: int
    samples: int
    method: str
    scope_value: str


@dataclass(frozen=True)
class Segment:
    """Отрезок со стабильным сдвигом."""
    first_day: str
    last_day: str
    seconds: int
    #: Сколько подневных поправок вошло в отрезок.
    observations: int
    #: Сколько кадров опирают его суммарно — это и есть «поддерживающие пары».
    samples: int
    #: Максимальное отклонение наблюдения внутри отрезка от его сдвига.
    spread: int


@dataclass
class Report:
    camera: str
    observations: list = field(default_factory=list)
    #: Единый сдвиг — то, чем камера описывается сейчас.
    single: int | None = None
    segments: list = field(default_factory=list)
    #: Кадры, у которых кусочная шкала даёт другой сдвиг, чем единый. Список
    #: урезан для показа, а `changed_total` — полный: «изменится 50 кадров»,
    #: означающее предел показа, а не масштаб правки, — это ложное число.
    changed: list = field(default_factory=list)
    changed_total: int = 0
    unchanged: int = 0
    #: Наблюдения (не кадры), не попавшие ни в один отрезок: одиночные дни,
    #: которых меньше `MIN_OBSERVATIONS`. Кадры этих дней считаются в
    #: `unchanged` — для них действует прежний единый сдвиг, — но шкала о них
    #: молчит, а не соглашается, и одно `unchanged` этого различия не показывает.
    uncovered: int = 0

    @property
    def worth_it(self) -> bool:
        """Стоит ли кусочная шкала того. Один отрезок — не стоит: это тот же
        единый сдвиг, только записанный длиннее."""
        return len(self.segments) > 1


def observations(conn, camera: str) -> list[Observation]:
    """Подневные поправки одной камеры, по возрастанию дня.

    Отозванные (`revoked_at`) не берутся: отозванная поправка — это решение
    человека о том, что ей верить нельзя, и учитывать её в шкале значило бы
    отменять это решение молча.

    На одну область бывает несколько активных строк — `manual`, `solved` и
    `recovered` живут в таблице рядом, — но конвейер применяет из них ровно
    одну, сильнейшую (`offsets.active`). Пока сюда попадали все, одна и та же
    область входила в шкалу двумя-тремя наблюдениями: вес удваивался, а
    отвергнутое конвейером значение сдвигало медиану наравне с действующим
    (воспроизведение 2026-08-09). Поэтому здесь берётся тот же выбор, что и
    там, а метод остаётся в наблюдении как происхождение.
    """
    from . import offsets as offsets_mod  # noqa: PLC0415 — общий приоритет методов

    rows = conn.execute(
        "SELECT scope_type, scope_value, shoot_day, seconds, samples, method "
        "FROM geo_time_offsets "
        "WHERE revoked_at IS NULL AND camera_model = ? AND shoot_day IS NOT NULL "
        "ORDER BY shoot_day, scope_value", (camera,))
    strongest: dict[tuple[str, str], Observation] = {}
    for row in rows:
        item = Observation(day=row["shoot_day"], seconds=int(row["seconds"]),
                           samples=int(row["samples"] or 0), method=row["method"],
                           scope_value=row["scope_value"])
        key = (row["scope_type"], row["scope_value"])
        current = strongest.get(key)
        if current is None or offsets_mod.METHOD_PRIORITY.get(item.method, 9) < \
                offsets_mod.METHOD_PRIORITY.get(current.method, 9):
            strongest[key] = item
    return sorted(strongest.values(), key=lambda item: (item.day,
                                                        item.scope_value))


def _weighted_median(items: list[Observation]) -> int:
    """Медиана сдвигов, взвешенная числом кадров.

    Медиана, а не среднее: один день с диким подбором сдвинул бы среднее на всю
    камеру, а медиану — нет. Вес — число кадров: день из сорока кадров говорит о
    ходе часов больше, чем день из пяти.
    """
    if not items:
        raise ValueError("медиана пустого набора не определена")
    spread: list[int] = []
    for item in items:
        spread.extend([item.seconds] * max(1, item.samples))
    return int(statistics.median(spread))


def _split(items: list[Observation]) -> list[list[Observation]]:
    """Режет последовательность наблюдений там, где сдвиг меняется заметно."""
    groups: list[list[Observation]] = []
    current: list[Observation] = []
    for item in items:
        if current and abs(item.seconds - current[-1].seconds) > BREAK_SECONDS:
            groups.append(current)
            current = []
        current.append(item)
    if current:
        groups.append(current)
    return groups


def _segment_of(items: list[Observation]) -> Segment:
    seconds = _weighted_median(items)
    return Segment(first_day=items[0].day, last_day=items[-1].day,
                   seconds=seconds, observations=len(items),
                   samples=sum(item.samples for item in items),
                   spread=max(abs(item.seconds - seconds) for item in items))


def _weight(group: list[Observation]) -> int:
    """Чем отрезок опёрт: числом кадров, а не длиной в днях.

    Неделя поездки с плотным треком говорит о ходе часов больше, чем полгода
    редких кадров у дома.
    """
    return sum(item.samples for item in group)


def segments(items: list[Observation], *,
             limit: int = MAX_SEGMENTS) -> list[Segment]:
    """Отрезки со стабильным сдвигом, по возрастанию дня.

    Отрезков не больше `limit`, и лишние **сливаются с соседом**, а не
    отбрасываются. Отбрасывание оставляло дыру: дни выпавшего отрезка выпадали
    из шкалы вовсе, `seconds_for` отвечал по ним `None`, и отчёт молча объявлял
    их «не изменится» (воспроизведение 2026-08-09). Слияние даёт для них худший
    ответ — усреднённый сдвиг соседа, — но это ответ, и он виден в `spread`.
    """
    groups = [group for group in _split(items)
              if len(group) >= MIN_OBSERVATIONS]
    while len(groups) > limit:
        # Сливается самый слабо опёртый отрезок — с тем соседом, который опёрт
        # сильнее: его сдвиг и продолжит действовать на этих днях.
        index = min(range(len(groups)), key=lambda position: _weight(groups[position]))
        left = index - 1 if index > 0 else None
        right = index + 1 if index + 1 < len(groups) else None
        target = left if right is None else (
            right if left is None else
            (left if _weight(groups[left]) >= _weight(groups[right]) else right))
        merged = sorted(groups[index] + groups[target], key=lambda item: item.day)
        groups[min(index, target)] = merged
        del groups[max(index, target)]
    return [_segment_of(group) for group in groups]


def seconds_for(found: list[Segment], day: str) -> int | None:
    """Сдвиг кусочной шкалы на этот день. `None` — день вне всех отрезков."""
    for item in found:
        if item.first_day <= day <= item.last_day:
            return item.seconds
    return None


CHANGED = """
SELECT f.id, f.rel_path, substr(ed.effective_at, 1, 10) AS day
FROM media_files f
JOIN media_effective_dates ed ON ed.media_id = f.id
LEFT JOIN media_metadata mm ON mm.media_id = f.id
WHERE f.state = 'indexed' AND mm.camera_model = ?
  AND ed.effective_at IS NOT NULL
ORDER BY ed.effective_at, f.id
"""


def report(conn, camera: str, *, limit: int = MAX_SEGMENTS,
           shown: int = 50) -> Report:
    """Полный отчёт по одной камере. Ничего не применяет и не записывает."""
    found = Report(camera=camera, observations=observations(conn, camera))
    if not found.observations:
        return found

    found.single = _weighted_median(found.observations)
    found.segments = segments(found.observations, limit=limit)
    found.uncovered = sum(1 for item in found.observations
                          if seconds_for(found.segments, item.day) is None)

    for row in conn.execute(CHANGED, (camera,)):
        seconds = seconds_for(found.segments, row["day"])
        if seconds is None or seconds == found.single:
            # День вне отрезков — тоже «не изменится»: шкала о нём молчит, и
            # действует прежний единый сдвиг.
            found.unchanged += 1
            continue
        found.changed_total += 1
        if len(found.changed) < shown:
            found.changed.append({"id": row["id"], "rel_path": row["rel_path"],
                                  "day": row["day"], "was": found.single,
                                  "becomes": seconds,
                                  "delta": seconds - found.single})
    return found


def cameras(conn) -> list[dict]:
    """Камеры, у которых вообще есть подневные поправки."""
    return [dict(row) for row in conn.execute(
        "SELECT camera_model AS camera, COUNT(*) AS days, "
        "SUM(samples) AS samples, MIN(shoot_day) AS first_day, "
        "MAX(shoot_day) AS last_day FROM geo_time_offsets "
        "WHERE revoked_at IS NULL AND camera_model IS NOT NULL "
        "AND shoot_day IS NOT NULL GROUP BY camera_model "
        "ORDER BY days DESC, camera_model")]
