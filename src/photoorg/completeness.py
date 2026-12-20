r"""Полнота архива: что в нём есть по месяцам и чего в нём, похоже, не хватает.

Лента и галерея хорошо показывают найденное. Вопрос «а всё ли найдено» они не
задают вовсе: месяц, от которого не осталось ни кадра, выглядит в ленте ровно
как месяц, в который не снимали, — его там просто нет. Между тем неполная
синхронизация, забытая карта памяти и не разобранный диск выглядят именно так.

Модуль отвечает двумя вещами.

**Матрица год × месяц** — сколько кадров действующей даты попало в каждую
ячейку, с фильтром по камере, человеку и месту. Считается по
`media_effective_dates`, а не по сырому EXIF: коррекции дат — часть ответа, а не
помеха ему.

**Список пропусков** — детерминированное правило вместо статистики:

* месяц пуст, а тот же месяц в соседних годах снимался — «пусто, а обычно
  снимали»;
* месяц не пуст, но в нём меньше пятой части медианы того же месяца по другим
  годам — «необычно мало».

Никаких доверительных интервалов и порогов «в сигмах»: у личного архива
десятки лет, а не тысячи, и «аномалия по трём точкам» — это гадание, которое
выглядит как измерение. Правило намеренно грубое, зато его целиком видно на
экране, и человек может с ним спорить.

Спорить есть о чём: календарь не знает, что камера была в ремонте, а семья год
не выезжала. Для этого рядом лежат отметки человека (`calendar_notes`) — они не
удаляют пропуск из расчёта и не меняют чисел, а объясняют его. Флаг
«игнорировать» здесь был бы хуже: он прячет строку, и через год никто не помнит,
почему.

Куда идти искать — тоже не догадка: у каждого пропуска названы ближайшие папки
до и после него. Они и есть то место, где лежал бы недостающий материал, будь он
разобран.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median

MONTHS = ("", "янв", "фев", "мар", "апр", "май", "июн",
          "июл", "авг", "сен", "окт", "ноя", "дек")

#: Сколько соседних лет по обе стороны участвуют в сравнении. Два — потому что
#: одного мало (единственный сосед мог сам быть пустым), а пять размывают
#: сравнение до «когда-либо снимали в июле».
NEIGHBOURHOOD = 2

#: Месяц считается пропуском, только если в соседних годах он снимался
#: **не однажды**: один-единственный июль с фотографиями делает пропуском все
#: остальные июли, а это утверждение о привычке, а не о потере.
MIN_NEIGHBOURS = 2

#: Ниже какой доли от медианы месяц называется «необычно мало». Пятая часть —
#: это разница между «съездили на выходные» и «месяц пропал».
LOW_SHARE = 0.2

#: Минимальная медиана, при которой вообще имеет смысл говорить «мало». На
#: медиане 3 кадра «меньше пятой части» означает ноль или один, и такой сигнал
#: состоит из шума целиком.
LOW_MEDIAN = 10


@dataclass(frozen=True)
class Gap:
    """Один подозрительный месяц вместе с тем, из чего это следует."""
    year: int
    month: int
    kind: str          # empty | low
    count: int
    expected: float    # медиана того же месяца в других годах
    neighbours: tuple[int, ...]
    #: Отметка человека, накрывающая этот месяц, если она есть.
    note: str = ""
    #: Ближайшие папки до и после пропуска — где искать недостающее.
    before: dict | None = None
    after: dict | None = None

    @property
    def key(self) -> str:
        return f"{self.year:04d}-{self.month:02d}"

    @property
    def title(self) -> str:
        return f"{MONTHS[self.month]} {self.year}"


@dataclass
class Matrix:
    """Матрица год × месяц и всё, что нужно, чтобы её нарисовать."""
    years: list[int] = field(default_factory=list)
    counts: dict[tuple[int, int], int] = field(default_factory=dict)
    undated: int = 0
    total: int = 0

    def cell(self, year: int, month: int) -> int:
        return self.counts.get((year, month), 0)

    def year_total(self, year: int) -> int:
        return sum(self.counts.get((year, month), 0) for month in range(1, 13))

    @property
    def peak(self) -> int:
        """Самая полная ячейка — шкала тепловой карты. Ноль означает пустую карту."""
        return max(self.counts.values(), default=0)


# --- выборка -----------------------------------------------------------------

def _filters(*, camera: str | None, person_id: int | None,
             place_id: int | None) -> tuple[list[str], list]:
    """Условия фильтра. Те же три, что и в галерее, и по тем же таблицам."""
    conditions: list[str] = []
    params: list = []
    if camera:
        conditions.append("mm.camera_model = ?")
        params.append(camera)
    if person_id:
        conditions.append(
            "EXISTS (SELECT 1 FROM face_assignments a WHERE a.media_id = f.id "
            "AND a.person_id = ? AND a.status = 'confirmed')")
        params.append(person_id)
    if place_id:
        conditions.append(
            "EXISTS (SELECT 1 FROM place_memberships pm WHERE pm.media_id = f.id "
            "AND pm.place_id = ?)")
        params.append(place_id)
    return conditions, params


def matrix(conn, *, camera: str | None = None, person_id: int | None = None,
           place_id: int | None = None) -> Matrix:
    """Кадров по месяцам. Кадры без действующей даты считаются отдельно.

    Отдельно — потому что «дата неизвестна» не то же самое, что «снято в
    январе». Свалив их в первую ячейку, календарь показывал бы пик там, где на
    самом деле дыра в метаданных.
    """
    conditions, params = _filters(camera=camera, person_id=person_id,
                                  place_id=place_id)
    where = (" AND " + " AND ".join(conditions)) if conditions else ""
    rows = conn.execute(
        "SELECT substr(ed.effective_at, 1, 4) AS y, "
        "       substr(ed.effective_at, 6, 2) AS m, COUNT(*) AS n "
        "FROM media_files f "
        "JOIN media_effective_dates ed ON ed.media_id = f.id "
        "LEFT JOIN media_metadata mm ON mm.media_id = f.id "
        "WHERE f.state = 'indexed' AND ed.effective_at IS NOT NULL" + where +
        " GROUP BY y, m ORDER BY y, m", params).fetchall()

    found = Matrix()
    for row in rows:
        if not (row["y"] or "").isdigit() or not (row["m"] or "").isdigit():
            continue
        year, month = int(row["y"]), int(row["m"])
        if not 1 <= month <= 12:
            continue
        found.counts[(year, month)] = int(row["n"])
        found.total += int(row["n"])
    found.undated = conn.execute(
        "SELECT COUNT(*) AS n FROM media_files f "
        "JOIN media_effective_dates ed ON ed.media_id = f.id "
        "LEFT JOIN media_metadata mm ON mm.media_id = f.id "
        "WHERE f.state = 'indexed' AND ed.effective_at IS NULL" + where,
        params).fetchone()["n"]
    if found.counts:
        years = sorted({year for year, _ in found.counts})
        found.years = list(range(years[0], years[-1] + 1))
    return found


def cameras(conn) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT mm.camera_model AS name, COUNT(*) AS n FROM media_files f "
        "JOIN media_metadata mm ON mm.media_id = f.id "
        "WHERE f.state = 'indexed' AND mm.camera_model IS NOT NULL "
        "GROUP BY mm.camera_model ORDER BY n DESC")]


# --- пропуски ----------------------------------------------------------------

def notes(conn) -> list[dict]:
    try:
        return [dict(row) for row in conn.execute(
            "SELECT id, start_month, end_month, note, author, created_at "
            "FROM calendar_notes ORDER BY start_month")]
    except Exception:  # noqa: BLE001 — база старше приложения: миграции нет
        return []


def note_for(items: list[dict], key: str) -> str:
    for row in items:
        if row["start_month"] <= key <= row["end_month"]:
            return row["note"]
    return ""


def _neighbour_counts(found: Matrix, year: int, month: int) -> list[int]:
    """Тот же месяц в соседних годах — только там, где год вообще существует."""
    return [found.counts.get((other, month), 0)
            for other in range(year - NEIGHBOURHOOD, year + NEIGHBOURHOOD + 1)
            if other != year and other in found.years]


def gaps(conn, found: Matrix, *, limit: int = 60) -> list[Gap]:
    """Подозрительные месяцы по правилу, которое целиком видно на экране."""
    marks = notes(conn)
    result: list[Gap] = []
    for year in found.years:
        for month in range(1, 13):
            around = _neighbour_counts(found, year, month)
            filled = [value for value in around if value > 0]
            if len(filled) < MIN_NEIGHBOURS:
                continue
            expected = median(filled)
            count = found.cell(year, month)
            if count == 0:
                kind = "empty"
            elif expected >= LOW_MEDIAN and count < expected * LOW_SHARE:
                kind = "low"
            else:
                continue
            key = f"{year:04d}-{month:02d}"
            result.append(Gap(year=year, month=month, kind=kind, count=count,
                              expected=expected, neighbours=tuple(filled),
                              note=note_for(marks, key)))
    result.sort(key=lambda gap: (gap.kind != "empty", -gap.expected, gap.key))
    return _with_folders(conn, result[:limit])


#: Крайние кадры каждого месяца: первый и последний. Оконная функция вместо
#: запроса на каждый пропуск — не оптимизация ради красоты, а разница между
#: 11 секундами и одной. Прежний вариант делал по два запроса на пропуск, и
#: каждый был полным проходом с сортировкой по `media_effective_dates`:
#: представление индекса не имеет, а пропусков на живом архиве 59.
BOUNDARIES = """
SELECT month, rel_path, at, last_n, first_n FROM (
    SELECT substr(ed.effective_at, 1, 7) AS month, f.rel_path,
           ed.effective_at AS at,
           ROW_NUMBER() OVER (PARTITION BY substr(ed.effective_at, 1, 7)
                              ORDER BY ed.effective_at DESC, f.id DESC) AS last_n,
           ROW_NUMBER() OVER (PARTITION BY substr(ed.effective_at, 1, 7)
                              ORDER BY ed.effective_at, f.id) AS first_n
    FROM media_files f
    JOIN media_effective_dates ed ON ed.media_id = f.id
    WHERE f.state = 'indexed' AND ed.effective_at IS NOT NULL
)
WHERE last_n = 1 OR first_n = 1
ORDER BY month
"""


def _boundaries(conn) -> tuple[dict[str, dict], dict[str, dict]]:
    """Последний и первый кадр каждого месяца — одним проходом по архиву.

    У месяца с единственным кадром обе метки стоят на одной строке, и она
    попадает и в «первый», и в «последний»: это тот же кадр, и разделять его
    было бы неправдой.
    """
    last: dict[str, dict] = {}
    first: dict[str, dict] = {}
    for row in conn.execute(BOUNDARIES):
        path = row["rel_path"]
        entry = {"folder": path.rsplit("\\", 1)[0] if "\\" in path else "",
                 "at": row["at"][:10]}
        if row["last_n"] == 1:
            last[row["month"]] = entry
        if row["first_n"] == 1:
            first[row["month"]] = entry
    return first, last


def _with_folders(conn, items: list[Gap]) -> list[Gap]:
    """Дописывает к каждому пропуску соседние папки — где искать недостающее.

    Именно папка, а не кадр: недостающий материал ищут в дереве архива и в
    репликах, и ответ «между поездкой в Крым и днём рождения» полезнее, чем имя
    файла.
    """
    from dataclasses import replace  # noqa: PLC0415

    if not items:
        return items
    first, last = _boundaries(conn)
    months = sorted(set(first) | set(last))
    found: list[Gap] = []
    for gap in items:
        earlier = [month for month in months if month < gap.key]
        later = [month for month in months if month > gap.key]
        found.append(replace(
            gap,
            before=last.get(earlier[-1]) if earlier else None,
            after=first.get(later[0]) if later else None))
    return found


def add_note(conn, *, start_month: str, end_month: str, note: str,
             author: str) -> int:
    """Отметка «здесь не снимали» на диапазон месяцев. Пишет вызывающий."""
    from .db import utcnow  # noqa: PLC0415
    from .review import ReviewError  # noqa: PLC0415

    start, end = start_month.strip(), end_month.strip()
    for value in (start, end):
        if len(value) != 7 or value[4] != "-" or not value[:4].isdigit() \
                or not value[5:].isdigit() or not 1 <= int(value[5:]) <= 12:
            raise ReviewError(f"месяц пишется как ГГГГ-ММ, получено {value!r}")
    if start > end:
        raise ReviewError("начало периода позже его конца")
    text = (note or "").strip()
    if not text:
        raise ReviewError("отметка без пояснения бесполезна: через год никто не "
                          "вспомнит, почему этот период пуст")
    cursor = conn.execute(
        "INSERT INTO calendar_notes (start_month, end_month, note, author, "
        "created_at) VALUES (?,?,?,?,?)", (start, end, text, author, utcnow()))
    return int(cursor.lastrowid)


def drop_note(conn, note_id: int) -> None:
    conn.execute("DELETE FROM calendar_notes WHERE id = ?", (note_id,))
