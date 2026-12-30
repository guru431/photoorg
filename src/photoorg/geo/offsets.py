r"""Поправки часов камеры (этап 7б.2).

Часы зеркалок врали, и без поправки сопоставление с треком даёт координату
другого места. Величина поправки — это разность между тем, что записала камера,
и настоящим временем UTC; в ней слиты часовой пояс и ход часов, и разделять их
не нужно: сопоставлению важна сумма.

Два способа получить её и один способ отказаться:

* **`recovered-from-exif`** — из 2 600 файлов, которым координаты дописала
  кампания 2018 года. Из действующей даты съёмки вычитается `GPSDateTime`.
  Полученный сдвиг переводит действующую дату на шкалу GPS кампании, которую
  при наличии трека можно сверить с UTC. Исходное время GPS теряется при
  перезаписи этих файлов, поэтому восстановление выгружается в отчёт заранее;

* **`solved`** — численный перебор для съёмок, которых кампания не касалась:
  сдвиг ищется по минимуму медианного расстояния до ближайшей точки трека;

* **отказ.** Если человек весь день стоял на месте, любой сдвиг даёт одинаковое
  расстояние, и найденный минимум ничего не значит. Такая группа остаётся без
  поправки — с честно увеличенной неопределённостью, а не с выдуманным числом.
  Отдельная плохая гипотеза не доказывает единственность хорошей: плато и
  несколько раздельных минимумов требуют отказа даже при большом разбросе.

`date_overrides` задают действующую дату съёмки, а поправки переводят её на
шкалу трека. Поле `datetime_original` остаётся исходным.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field

from ..db import utcnow
from ..review import AUTHOR
from .geometry import haversine
from .tracks import TrackIndex, iso_to_epoch

METHOD_RECOVERED = "recovered-from-exif"
METHOD_SOLVED = "solved"
METHOD_MANUAL = "manual"

SCOPE_FOLDER_DAY = "folder-day"
SCOPE_MEDIA = "media"

# Пакетная операция 2018 года применяла один сдвиг ко всем кадрам дня, поэтому
# разброс внутри группы обязан быть нулевым. Ненулевой разброс — отпечаток
# родного GPS-модуля (Nikon D5300: 1-2 секунды, разные от кадра к кадру), и
# такая группа поправкой часов не является.
MAX_SPREAD_SECONDS = 0

# Диапазон и шаг перебора. ±14 часов покрывают любой часовой пояс вместе с
# ходом часов; шаг 5 минут достаточен, потому что дальше решает не точность
# сетки, а плотность трека.
SEARCH_RANGE_SECONDS = 14 * 3600
SEARCH_STEP_SECONDS = 300

# Во сколько раз лучший сдвиг должен превосходить ближайшую по оценке
# альтернативу на сетке: далёкая плохая гипотеза не устраняет неоднозначность.
MIN_CONTRAST = 3.0

# Группе меньше этого размера численный подбор не делается: по трём кадрам
# медиана — это одно значение, и минимум найдётся у любого шума.
MIN_GROUP_SIZE = 5

# Сколько кадров группы должны иметь известную координату, чтобы подбор вообще
# запускался. Это не перестраховка, а следствие того, как устроена задача: если
# координат нет ни у одного кадра, единственная доступная мера — плотность трека,
# а она одинакова при любом сдвиге внутри записанного интервала. Минимум тогда
# оказывается плато шириной в весь трек, и «найденное» значение — просто левый
# край диапазона. Съёмка без единого якоря остаётся без поправки: сдвиг для неё
# берётся из часового пояса EXIF, а неопределённость кандидатов увеличивается.
MIN_ANCHORS = 3

# Кадр, для которого при этом сдвиге трека нет вовсе, штрафуется фиксированной
# величиной. Без штрафа сдвиг, уносящий всю съёмку в пустоту, выглядел бы
# идеальным: расстояний нет — значит и медианы нет.
OUTSIDE_PENALTY_M = 100_000.0


@dataclass
class RecoveredGroup:
    scope_value: str
    folder: str
    day: str
    camera: str | None
    seconds: int
    spread: int
    samples: int
    native_gps: bool = False
    # На сколько шкала времени кампании расходится с нашим треком. `None` —
    # трека на эти дни нет вовсе, и величина осталась такой, как в файле.
    source_scale_shift: int | None = None
    # Подтверждена ли эта величина местами кадров. Ложь означает, что поправка
    # применена по общему правилу: различить гипотезы на этой съёмке нечем.
    scale_verified: bool = False


@dataclass
class SolvedGroup:
    scope_value: str
    folder: str
    day: str
    camera: str | None
    seconds: int | None
    contrast: float
    best_median_m: float
    worst_median_m: float
    samples: int
    accepted: bool


@dataclass
class OffsetCounters:
    legacy_files: int = 0
    groups: int = 0
    recovered: int = 0
    native_gps: int = 0
    solved_groups: int = 0
    solved: int = 0
    flat_minimum: int = 0
    no_track: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class OffsetResult:
    run_id: int
    status: str
    counters: OffsetCounters
    recovered: list = field(default_factory=list)
    solved: list = field(default_factory=list)


# --- ключи групп ------------------------------------------------------------

def folder_of(rel_path: str) -> str:
    """Папка файла с завершающим разделителем, в нижнем регистре."""
    text = (rel_path or "").replace("/", "\\")
    return text.rsplit("\\", 1)[0].lower() + "\\" if "\\" in text else ""


def group_key(rel_path: str, taken_at: str | None, camera: str | None) -> str:
    """Ключ группы: папка, день съёмки и модель камеры.

    Камера в ключе обязательна: в одной папке лежат кадры двух аппаратов, и часы
    у них врут по-разному. День — потому что внутри дня сдвиг постоянен, а между
    днями меняется (часы переводили при перелётах).
    """
    return f"{folder_of(rel_path)}|{(taken_at or '')[:10]}|{camera or ''}"


def parts_of(scope_value: str) -> tuple[str, str, str | None]:
    folder, _, rest = scope_value.partition("|")
    day, _, camera = rest.partition("|")
    return folder, day, camera or None


SCOPE_COUNT_QUERY = """
WITH candidates AS (
    SELECT f.rel_path, '|' || substr(ed.effective_at, 1, 10) || '|' ||
           coalesce(mm.camera_model, '') AS suffix
    FROM media_files f
    JOIN media_metadata mm ON mm.media_id = f.id
    JOIN media_effective_dates ed ON ed.media_id = f.id
    WHERE f.state = 'indexed' AND ed.effective_at IS NOT NULL
)
SELECT rel_path, suffix FROM candidates WHERE substr(:scope, -length(suffix)) = suffix
"""


def frames_in_scope(conn, scope_value: str) -> int:
    """Сколько кадров накроет поправка этой съёмки.

    Ноль означает, что ключ введён с ошибкой: поправка сохранится, но никогда ни
    к чему не применится, и человек об этом не узнает.
    """
    # День и камера отбираются в SQLite. Папку сверяет тот же код, что строит
    # ключ группы: встроенный lower SQLite не приводит к нижнему регистру кириллицу.
    return sum(1 for row in conn.execute(SCOPE_COUNT_QUERY, {"scope": scope_value})
               if folder_of(row["rel_path"]) + row["suffix"] == scope_value)


# --- восстановление из EXIF -------------------------------------------------

LEGACY_QUERY = """
SELECT f.rel_path, ed.effective_at, mm.camera_model,
       g.gps_datetime, g.source, g.latitude, g.longitude
FROM geo_points g
JOIN media_files f ON f.id = g.media_id
JOIN media_metadata mm ON mm.media_id = g.media_id
JOIN media_effective_dates ed ON ed.media_id = f.id
WHERE g.gps_datetime IS NOT NULL AND mm.datetime_original IS NOT NULL
ORDER BY f.rel_path
"""


def _measure_against_track(conn, anchors) -> tuple[int | None, int | None, bool]:
    """Сдвиг часов камеры по нашему треку, сдвиг чужой шкалы и был ли он сверен.

    Кампания записала в файл и координату, и время — но время по своей шкале.
    Места настоящие: они взяты из трека и совпадают с ним до метров. Поэтому
    гипотеза о сдвиге шкалы проверяется по местам: при верной величине они
    садятся на трек, при неверной уезжают на километры.

    Сверить удаётся не всегда: съёмка, простоявшая на одном месте, одинаково
    хороша при обеих гипотезах. Поправка там всё равно применяется — инструмент
    у кампании был один, и на всех сверенных съёмках сдвиг оказался тем же, —
    но помечается как непроверенная. Возвращается `(None, None, False)`, только
    если трека нет вовсе.
    """
    if not anchors:
        return None, None, False
    moments = [item[1] for item in anchors]
    margin = LEGACY_SCALE_SHIFT_SECONDS + SEARCH_STEP_SECONDS
    index = TrackIndex.load(conn, min(moments) - margin, max(moments) + margin)
    if len(index) == 0:
        return None, None, False

    def fit(shift: int) -> float | None:
        """Медианное расстояние от записанных мест до трека при этой шкале."""
        distances = []
        for _, satellite, latitude, longitude in anchors:
            found = index.nearest_distance(satellite - shift, latitude, longitude)
            if found is not None:
                distances.append(found)
        return statistics.median(distances) if distances else None

    plain, shifted = fit(0), fit(LEGACY_SCALE_SHIFT_SECONDS)
    written = [item[0] - item[1] for item in anchors]
    base = int(statistics.median(written))
    if plain is None or shifted is None:
        return base + LEGACY_SCALE_SHIFT_SECONDS, LEGACY_SCALE_SHIFT_SECONDS, False

    # Побеждает та гипотеза, при которой места садятся на трек, — и с запасом.
    if shifted <= LEGACY_SCALE_MAX_M and plain > shifted * LEGACY_SCALE_RATIO:
        return base + LEGACY_SCALE_SHIFT_SECONDS, LEGACY_SCALE_SHIFT_SECONDS, True
    if plain <= LEGACY_SCALE_MAX_M and shifted > plain * LEGACY_SCALE_RATIO:
        return base, 0, True
    return base + LEGACY_SCALE_SHIFT_SECONDS, LEGACY_SCALE_SHIFT_SECONDS, False


def recover(conn) -> list[RecoveredGroup]:
    """Сдвиги кампании 2018, восстановленные по самим файлам.

    Рассматриваются все файлы, у которых есть и исходная дата, и время GPS, — в
    том числе кадры с родным GPS-модулем. Отличает их разброс: у пакетной
    операции он равен нулю, у приёмника — нет. Иначе часовой пояс, вычисленный по
    кадрам Nikon D5300, попал бы в базу как «поправка часов».
    """
    groups: dict[str, dict] = {}
    for row in conn.execute(LEGACY_QUERY):
        # Поправка затем вычитается из действующей даты. Та же дата задаёт
        # день съёмки и время для расчёта разности с GPS.
        local = iso_to_epoch(row["effective_at"])
        satellite = iso_to_epoch((row["gps_datetime"] or "").rstrip("Z"))
        if local is None or satellite is None:
            continue
        key = group_key(row["rel_path"], row["effective_at"], row["camera_model"])
        item = groups.setdefault(key, {"offsets": [], "legacy": 0, "anchors": []})
        item["offsets"].append(local - satellite)
        if row["source"] == "legacy-manual":
            item["legacy"] += 1
            if row["latitude"] is not None and row["longitude"] is not None:
                item["anchors"].append((local, satellite, row["latitude"],
                                        row["longitude"]))

    found: list[RecoveredGroup] = []
    for key, item in sorted(groups.items()):
        offsets = item["offsets"]
        spread = max(offsets) - min(offsets)
        folder, day, camera = parts_of(key)
        measured, scale_shift, verified = _measure_against_track(conn, item["anchors"])
        found.append(RecoveredGroup(
            scope_value=key, folder=folder, day=day, camera=camera,
            seconds=measured if measured is not None
            else int(statistics.median(offsets)),
            source_scale_shift=scale_shift, scale_verified=verified,
            spread=int(spread),
            samples=len(offsets),
            # Кампания не трогала смартфоны и камеры с приёмником: группа без
            # единого legacy-файла — это чужой след, а не её работа.
            native_gps=(spread > MAX_SPREAD_SECONDS or item["legacy"] == 0)))
    return found


# --- численный подбор -------------------------------------------------------

def solve_group(index: TrackIndex, local_times: list[int], coordinates=None,
                *, step: int = SEARCH_STEP_SECONDS,
                span: int = SEARCH_RANGE_SECONDS) -> SolvedGroup | None:
    """Перебор сдвига по минимуму медианного расстояния, в метрах.

    Мера зависит от того, что о съёмке известно, и это не уловка, а разные
    задачи:

    * **координаты кадров известны** (съёмка с родным GPS или уже обработанная
      кампанией) — меряется расстояние между координатой кадра и позицией трека
      в сдвинутое время. Это калибровочный случай: правильный ответ существует, и
      метод обязан к нему сойтись;
    * **координат нет** — меряется расстояние между опорными точками трека,
      окружающими сдвинутое время. Эта мера различает только «попал в записанный
      участок» и «попал в разрыв», поэтому сама по себе сдвиг не определяет:
      группа без якорей (`MIN_ANCHORS`) на подбор не отправляется вовсе, а внутри
      группы с якорями безкоординатные кадры лишь уточняют медиану.

    Контраст сравнивает лучший сдвиг со вторым по оценке, включая соседей
    на сетке. Критерий консервативен: широкая область похожих ответов не даёт
    оснований сохранять один её край как найденную поправку.
    """
    if not local_times or len(index) == 0:
        return None

    # Две меры в одной медиане не смешиваются. Кадр с известной координатой даёт
    # расстояние до трека — величину, которая при верном сдвиге падает до нуля;
    # кадр без координаты даёт лишь плотность трека, почти постоянную внутри
    # записанного интервала. Смешав их, мы получили бы медиану, где половина
    # значений не зависит от сдвига вовсе: минимум растянулся бы в плато шириной
    # во весь трек, и «найденным» оказался бы его левый край.
    anchors = [(position, coordinates[position])
               for position in range(len(local_times))
               if coordinates and coordinates[position] is not None]

    def median_for(offset: int) -> float | None:
        distances = []
        if anchors:
            for position, known in anchors:
                shifted = local_times[position] - offset
                distance = (index.nearest_distance(shifted, known[0], known[1])
                            if index.times[0] <= shifted <= index.times[-1] else None)
                distances.append(OUTSIDE_PENALTY_M if distance is None else distance)
        else:
            for moment in local_times:
                before, after = index.bracket(moment - offset)
                if before is None or after is None:
                    distances.append(OUTSIDE_PENALTY_M)
                    continue
                distances.append(span_between(index, before, after))
        return statistics.median(distances) if distances else None

    scores = []
    for offset in range(-span, span + 1, step):
        value = median_for(offset)
        if value is None:
            continue
        scores.append((value, offset))

    if not scores:
        return None
    scores.sort()
    best_value, best_offset = scores[0]
    worst_value = scores[-1][0]
    alternative = scores[1][0] if len(scores) > 1 else best_value
    # Два нуля означают два равноправных ответа, даже если остальные сдвиги
    # дают огромное расстояние. При единственной проверенной гипотезе сравнить
    # её не с чем, и бесконечная уверенность тоже была бы выдумкой.
    if best_value <= 0:
        contrast = 1.0 if alternative <= 0 else float("inf")
    else:
        contrast = alternative / best_value
    return SolvedGroup(scope_value="", folder="", day="", camera=None,
                       seconds=best_offset, contrast=contrast,
                       best_median_m=best_value, worst_median_m=worst_value,
                       samples=len(local_times), accepted=contrast >= MIN_CONTRAST)


# Сдвиг шкалы времени, по которой работала кампания 2018. Величина не подбирается,
# а проверяется: инструмент оператора брал точки из той же выгрузки Google, что и
# `LocationHistory.gpx`, а её конвертер записывал местное московское время в поле,
# обязанное быть UTC. Поправка GPX в конфигурации и это число — один и тот же
# дефект, поэтому здесь константа, а не свободный поиск: подбор минимума на
# статичной съёмке неустойчив (человек весь день в одной точке, и ноль даёт любой
# сдвиг), а выбор из двух гипотез устойчив.
LEGACY_SCALE_SHIFT_SECONDS = 4 * 3600

# Насколько уверенно одна гипотеза должна побеждать другую, чтобы её принять.
LEGACY_SCALE_MAX_M = 200.0
LEGACY_SCALE_RATIO = 3.0


def span_between(index: TrackIndex, before: int, after: int) -> float:
    if before == after:
        return 0.0
    return haversine(index.latitudes[before], index.longitudes[before],
                     index.latitudes[after], index.longitudes[after])


# --- хранение ---------------------------------------------------------------

def save(conn, *, scope_value: str, seconds: int, method: str, run_id: int | None,
         camera: str | None = None, day: str | None = None,
         fit_quality: float | None = None, samples: int | None = None,
         spread_seconds: int | None = None, scope_type: str = SCOPE_FOLDER_DAY,
         author: str = AUTHOR) -> int:
    """Записывает поправку. Повторный расчёт обновляет строку, а не плодит её."""
    now = utcnow()
    conn.execute(
        "INSERT INTO geo_time_offsets (scope_type, scope_value, camera_model, "
        "shoot_day, seconds, method, fit_quality, samples, spread_seconds, "
        "analysis_run_id, author, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(scope_type, scope_value, method) DO UPDATE SET "
        "seconds=excluded.seconds, fit_quality=excluded.fit_quality, "
        "samples=excluded.samples, spread_seconds=excluded.spread_seconds, "
        "analysis_run_id=excluded.analysis_run_id, created_at=excluded.created_at, "
        "revoked_at=NULL",
        (scope_type, scope_value, camera, day, int(seconds), method, fit_quality,
         samples, spread_seconds, run_id, author, now))
    row = conn.execute(
        "SELECT id FROM geo_time_offsets WHERE scope_type = ? AND scope_value = ? "
        "AND method = ?", (scope_type, scope_value, method)).fetchone()
    return int(row["id"])


# Ручное решение сильнее подобранного, подобранное — сильнее восстановленного:
# `manual` поставил человек, `solved` посчитан по треку этой же съёмки, а
# `recovered` перенесён с соседних кадров той же папки и дня.
METHOD_PRIORITY = {METHOD_MANUAL: 0, METHOD_SOLVED: 1, METHOD_RECOVERED: 2}


def blocks_solving(method: str) -> bool:
    """Отменяет ли уже известная поправка численный подбор для этой съёмки.

    Отменяет только решение человека: оно и есть ответ, проверять его треком
    незачем. Восстановленное из EXIF — не решение, а показание чужого
    инструмента: `GPSDateTime` в файл записал GeoSetter из своей выгрузки, и
    если та шла со сдвигом, величина унаследует его молча. Измерено 2026-08-04:
    так и вышло — координаты кампании ложатся на трек ровно при −4 часах.
    Поэтому подбор по треку выполняется и там, где сдвиг «уже известен», а
    приоритет методов решает, чьё значение возьмёт конвейер.
    """
    return method == METHOD_MANUAL


def active(conn) -> dict[str, dict]:
    """Действующие поправки по ключу области, сильнейшая для каждой области."""
    found: dict[str, dict] = {}
    # Одинаковый метод в области уникален. У старых или ручных записей с разными
    # неизвестными методами приоритет равен, поэтому первой читается новая строка.
    for row in conn.execute(
            "SELECT scope_type, scope_value, seconds, method, fit_quality "
            "FROM geo_time_offsets WHERE revoked_at IS NULL ORDER BY id DESC"):
        item = dict(row)
        key = f"{row['scope_type']}:{row['scope_value']}"
        current = found.get(key)
        if current is None or METHOD_PRIORITY.get(item["method"], 9) < \
                METHOD_PRIORITY.get(current["method"], 9):
            found[key] = item
    return found


def offset_for(offsets: dict[str, dict], rel_path: str, taken_at: str | None,
               camera: str | None, media_id: int | None = None) -> dict | None:
    """Поправка, применимая к файлу: сначала его личная, затем группа съёмки."""
    if media_id is not None:
        personal = offsets.get(f"{SCOPE_MEDIA}:{media_id}")
        if personal:
            return personal
    return offsets.get(f"{SCOPE_FOLDER_DAY}:{group_key(rel_path, taken_at, camera)}")
