r"""Семейные истории: компактная подборка кадров события (этап 8, раздел 12.3).

Итогом всей предыдущей работы остаётся каталог. Каталог отвечает на вопросы «где
это снято» и «кто здесь», но не отвечает на единственный вопрос, ради которого
архив вообще существует: «покажи, как мы съездили». Тысяча кадров папки — это не
показ, это работа, которую человек откладывает.

Отбор устроен как ответ на четыре разных вопроса сразу, и каждый из них снимает
свою слепоту предыдущего:

* **резкость** отбирает технически годное, но одна она даёт десять почти
  одинаковых лучших кадров подряд;
* **непохожесть** по перцептивному хешу разводит сцены, но сама по себе любит
  случайный мусор: смазанный кадр «непохож» на всё;
* **люди** добавляют тех, кого иначе не будет в подборке вовсе: технически
  лучший кадр события легко оказывается пейзажем;
* **время** не даёт подборке сгрудиться в первый час поездки.

Ни один из четырёх не работает без остальных, поэтому вес есть у каждого, а
итоговая ценность кадра считается на каждом шаге заново — относительно уже
выбранного. Это жадный отбор, а не сортировка: «лучшие двадцать по сумме баллов»
дали бы двадцать кадров одной сцены, потому что баллы у соседей по серии
одинаковы.

**Значимость кадра здесь не приговор остальным.** Подборка ничего не удаляет и
ни на что не влияет: невыбранный кадр остаётся ровно тем, чем был. Это записано
в разделе 12.3 плана прямо, и код не даёт этому размыться — `stories` не пишет
ни в `media_files`, ни в корзину.

**Выбор человека переживает пересчёт.** Заменённый вручную кадр помечен
`manual`, и повторная сборка его не трогает: она пересобирает только
автоматическую часть и обходит ручные кадры стороной. Иначе «заменить кадр»
означало бы «заменить до следующего пересчёта», то есть ничего.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from . import curated
from .db import utcnow
from .review import ReviewError, audit, folder_key

#: Версия правила отбора. Пишется в манифест: подборка, собранная другим
#: правилом, — это другая подборка, и молча считать её той же нельзя.
ALGORITHM = "story-greedy-v2"

SCOPE_EVENT = "event"
SCOPE_DAY = "day"
SCOPE_PLACE = "place"
SCOPE_CURATED = "curated"
SCOPES = (SCOPE_EVENT, SCOPE_DAY, SCOPE_PLACE, SCOPE_CURATED)

SCOPE_TITLES = {
    SCOPE_EVENT: "папка события",
    SCOPE_DAY: "день",
    SCOPE_PLACE: "место",
    SCOPE_CURATED: "курируемое событие",
}

DEFAULT_LIMIT = 24
MAX_LIMIT = 200

#: Веса четырёх вопросов. Подобраны так, чтобы ни один не мог перебить остальные
#: в одиночку: резкость важна, но кадр, отличающийся от всего выбранного и
#: приносящий нового человека, обязан обходить чуть более резкого дубля соседа.
W_QUALITY = 1.0
W_DISTINCT = 1.2
W_PEOPLE = 1.5
W_TIME = 0.8

#: Штраф за каждый уже выбранный почти-дубль этого кадра. **Больше, чем весь
#: вклад резкости**, и это главное свойство отбора, а не подобранное число: без
#: него после того, как каждая сцена представлена, оставшиеся места забирают
#: самые резкие кадры — то есть вторые и третьи снимки одной сцены. Один
#: почти-дубль в подборке — выбор, три подряд — подборка одного мгновения.
W_CROWD = 1.2

#: Расстояние по перцептивному хешу, начиная с которого кадры считаются разными
#: сценами. Дальше расти нечему: 64-битный хеш на несвязанных снимках даёт около
#: тридцати бит, и разница между 30 и 40 уже ни о чём не говорит.
DISTINCT_SATURATION = 24


@dataclass
class Frame:
    """Кадр-кандидат вместе со всем, что участвует в отборе."""
    media_id: int
    rel_path: str
    taken_at: str | None
    cache_key: str | None
    score: float | None
    phash: str | None
    series_id: int | None
    series_size: int
    people: tuple[int, ...] = ()
    circle: tuple[int, ...] = ()
    flat: bool = False


@dataclass
class Pick:
    media_id: int
    reason: str
    source: str = "auto"
    first_people: tuple[int, ...] = ()


@dataclass
class Story:
    scope_type: str
    scope_value: str
    title: str
    limit: int
    picks: list[Pick] = field(default_factory=list)
    #: Сколько кадров было в области и сколько осталось после свёртки серий.
    total: int = 0
    considered: int = 0
    manifest_id: int = 0

    @property
    def media_ids(self) -> list[int]:
        return [item.media_id for item in self.picks]


# --- кандидаты ---------------------------------------------------------------

_CANDIDATES = """
SELECT f.id, f.rel_path, f.phash, f.phash_algo, md.cache_key,
       ed.effective_at AS taken_at,
       COALESCE(qf.score, q.score) AS score,
       sm.series_id, sm.rank AS series_rank,
       COALESCE(s.member_count, 1) AS series_size,
       COALESCE(s.best_media_id, f.id) AS series_best
FROM media_files f
JOIN media_effective_dates ed ON ed.media_id = f.id
LEFT JOIN media_derivatives md ON md.media_id = f.id
LEFT JOIN quality_results q ON q.media_id = f.id
LEFT JOIN quality_face_results qf ON qf.media_id = f.id
LEFT JOIN series_members sm ON sm.media_id = f.id
LEFT JOIN series s ON s.id = sm.series_id
WHERE f.state = 'indexed' AND {condition}
ORDER BY ed.effective_at, f.id
"""

#: Область передаётся как фильтр. Список всех кадров большой папки может
#: превысить лимит параметров SQLite. Связь с кадром хранится в самом решении
#: и остаётся доступной после сброса производной привязки к детекции.
_CANDIDATE_PEOPLE = """
SELECT a.media_id, a.person_id, p.inner_circle
FROM face_assignments a
JOIN people p ON p.id = a.person_id
WHERE a.status = 'confirmed' AND a.media_id IN (
    SELECT f.id FROM media_files f
    JOIN media_effective_dates ed ON ed.media_id = f.id
    WHERE f.state = 'indexed' AND {condition}
)
ORDER BY a.media_id, a.person_id
"""

_SCOPE_CONDITIONS = {
    SCOPE_EVENT: "substr(f.rel_path_key, 1, ?) = ?",
    SCOPE_DAY: "substr(ed.effective_at, 1, 10) = ?",
    SCOPE_PLACE: "f.id IN (SELECT media_id FROM place_memberships WHERE place_id = ?)",
    SCOPE_CURATED: curated.MEDIA_CONDITION,
}


def _scope_params(scope_type: str, scope_value: str) -> list:
    if scope_type == SCOPE_EVENT:
        # Папку вводит человек (`--event`, форма веба), и на debian он пишет её
        # через `/`. Собственная нормализация здесь знала только хвостовой `\`:
        # «2020/Поездка» давала пустую подборку, хотя коррекция дат по той же
        # строке находила папку (ревью 2026-10-03). Ключ папки в проекте один.
        key = folder_key(scope_value)
        if not key:
            raise ReviewError("папка события не указана: пустой путь означал бы "
                              "весь архив, а не событие")
        return [len(key), key]
    if scope_type == SCOPE_PLACE:
        # Место в форме веба — то же текстовое поле, что папка и день. Название
        # вместо номера давало `ValueError` мимо `ReviewError`, то есть 500 с
        # «подробности в журнале» вместо отказа (FINDINGS, 2026-10-10).
        try:
            return [int(scope_value)]
        except ValueError as exc:
            raise ReviewError(f"место задаётся номером, а не названием: "
                              f"{scope_value!r}") from exc
    if scope_type == SCOPE_CURATED:
        if not (scope_value.isascii() and scope_value.isdecimal() and len(scope_value) <= 18):
            raise ReviewError("курируемое событие задаётся номером")
        return [int(scope_value)]
    return [scope_value]


def candidates(conn, scope_type: str, scope_value: str) -> list[Frame]:
    """Кадры области вместе с подтверждёнными людьми на каждом.

    Серии не сворачиваются здесь: свёртка — часть отбора, и её причина попадает
    в объяснение выбора. Запрос отдаёт всё, что есть, включая кадры без резкости
    и без миниатюры: «не посчитано» — это не «плохо», и выбрасывать такой кадр
    молча значило бы прятать необработанную часть архива.
    """
    if scope_type not in SCOPES:
        raise ReviewError(f"неизвестная область истории: {scope_type!r}")
    return _frames(conn, _SCOPE_CONDITIONS[scope_type],
                   _scope_params(scope_type, scope_value), best_only=True)


def _frames(conn, condition: str, params: list, *, best_only: bool) -> list[Frame]:
    """Кадры по условию вместе с подтверждёнными людьми.

    `best_only=False` нужен ровно для ручных кадров: человек вправе поставить в
    подборку и не лучший кадр серии, и кадр из другой папки, и отбор такого
    кандидатом не сделает никогда.
    """
    query = _CANDIDATES.format(condition=condition)
    rows = [dict(row) for row in conn.execute(query, params)]
    if not rows:
        return []

    if best_only:
        best: dict[int, tuple] = {}
        for row in rows:
            series_id = row["series_id"]
            if series_id is None:
                continue
            key = (row["id"] != row["series_best"], row["series_rank"], row["id"])
            if series_id not in best or key < best[series_id]:
                best[series_id] = key
        rows = [row for row in rows if row["series_id"] is None
                or best[row["series_id"]][-1] == row["id"]]

    people: dict[int, list[int]] = {}
    circle: dict[int, list[int]] = {}
    for item in conn.execute(_CANDIDATE_PEOPLE.format(condition=condition), params):
        people.setdefault(item["media_id"], []).append(item["person_id"])
        if item["inner_circle"]:
            circle.setdefault(item["media_id"], []).append(item["person_id"])

    return [Frame(media_id=row["id"], rel_path=row["rel_path"],
                  taken_at=row["taken_at"], cache_key=row["cache_key"],
                  score=row["score"], phash=row["phash"],
                  series_id=row["series_id"],
                  series_size=int(row["series_size"] or 1),
                  people=tuple(dict.fromkeys(people.get(row["id"], ()))),
                  circle=tuple(dict.fromkeys(circle.get(row["id"], ()))),
                  flat=row["phash"] is None and row["phash_algo"] is not None)
            for row in rows]


# --- отбор -------------------------------------------------------------------

def _seconds(value: str | None) -> float | None:
    """Календарные секунды по локальному времени съёмки."""
    if not value or len(value) < 19:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return ((moment.toordinal() * 24 + moment.hour) * 60 + moment.minute) * 60 + moment.second


def _quality_ranks(frames: list[Frame]) -> dict[int, float]:
    """Резкость как место в очереди, а не как значение.

    Оценка робастная и относительная: у одного события её разброс — десятые, у
    другого — единицы, и сравнивать её с расстоянием по хешу напрямую нельзя.
    Место в отсортированном списке сравнимо всегда. Кадр без оценки получает
    середину: «не посчитано» не должно ни поощряться, ни наказываться.
    """
    measured = sorted((frame for frame in frames if frame.score is not None),
                      key=lambda frame: (frame.score, frame.media_id))
    ranks = {frame.media_id: (index / (len(measured) - 1) if len(measured) > 1 else 1.0)
             for index, frame in enumerate(measured)}
    for frame in frames:
        ranks.setdefault(frame.media_id, 0.5)
    return ranks


@dataclass
class _Candidate:
    frame: Frame
    hash_value: int | None
    moment: float | None
    min_distance: int = DISTINCT_SATURATION
    crowd: int = 0
    min_gap: float = float("inf")

    @classmethod
    def of(cls, frame: Frame) -> _Candidate:
        return cls(frame, int(frame.phash, 16) if frame.phash is not None else None,
                   _seconds(frame.taken_at))

    def observe(self, selected: _Candidate) -> None:
        if self.hash_value is not None and selected.hash_value is not None:
            distance = (self.hash_value ^ selected.hash_value).bit_count()
            self.min_distance = min(self.min_distance, distance)
            self.crowd += distance <= DISTINCT_SATURATION // 2
        if self.moment is not None and selected.moment is not None:
            self.min_gap = min(self.min_gap, abs(self.moment - selected.moment))

    @property
    def distinct(self) -> float:
        if self.hash_value is not None:
            return self.min_distance / DISTINCT_SATURATION
        return 0.0 if self.frame.flat else 0.5

    def gap(self, span: float) -> float:
        if self.moment is None or span <= 0:
            return 0.5
        return min(1.0, self.min_gap / (span / 4))


def _reason(frame: Frame, distinct: float, gap: float, fresh: list[int]) -> str:
    """Объяснение отбора без имён. Имена появляются при чтении манифеста."""
    parts = []
    if fresh:
        parts.append("первое появление")
    if frame.series_size > 1:
        parts.append(f"лучший кадр серии из {frame.series_size}")
    if distinct >= 0.9:
        parts.append("новая сцена")
    if gap >= 0.9:
        parts.append("отдельный момент события")
    if not parts:
        parts.append("резкость и непохожесть на уже выбранное")
    return "; ".join(parts)


def compose(frames: list[Frame], *, limit: int = DEFAULT_LIMIT,
            pinned: list[Frame] | None = None) -> list[Pick]:
    """Жадный отбор: на каждом шаге берётся кадр, дающий подборке больше всего.

    `pinned` — кадры, поставленные человеком. Они входят в подборку до начала
    отбора и участвуют в расчёте непохожести наравне с остальными: иначе рядом с
    ручным кадром автоматика поставила бы его же почти-копию.

    Ручные кадры передаются самими кадрами, а не номерами для поиска среди
    `frames`: кандидатом ручной кадр быть не обязан (не лучший в серии, другая
    папка), и поиск среди кандидатов молча выбрасывал его при пересборке
    (FINDINGS, 2026-09-26). В ранги резкости и размах времени они не входят —
    автоматическая часть считается по области, как и раньше.
    """
    ranks = _quality_ranks(frames)
    available = [_Candidate.of(frame) for frame in frames]
    moments = [candidate.moment for candidate in available if candidate.moment is not None]
    span = (max(moments) - min(moments)) if len(moments) > 1 else 0.0

    picks: list[Pick] = []
    seen_people: set[int] = set()
    for frame in (pinned or []):
        seen_people.update(frame.people)
        picks.append(Pick(frame.media_id, "выбран человеком", source="manual"))

    pinned_ids = {item.media_id for item in picks}
    remaining = [candidate for candidate in available
                 if candidate.frame.media_id not in pinned_ids]
    for frame in pinned or []:
        selected = _Candidate.of(frame)
        for candidate in remaining:
            candidate.observe(selected)
    while remaining and len(picks) < limit:
        best = None
        for index, candidate in enumerate(remaining):
            frame = candidate.frame
            distinct = candidate.distinct
            gap = candidate.gap(span)
            fresh = [person for person in frame.people if person not in seen_people]
            # Близкий круг весит больше прочих: подборка делается для семьи, и
            # «кто на снимке» для неё важнее, чем «сколько там людей».
            weight = sum(1.5 if person in frame.circle else 1.0 for person in fresh)
            value = (W_QUALITY * ranks[frame.media_id] + W_DISTINCT * distinct
                     + W_PEOPLE * min(weight, 3.0) / 3.0 + W_TIME * gap
                     - W_CROWD * candidate.crowd
                     - (W_DISTINCT if frame.flat else 0))
            # Ничья разрешается меньшим идентификатором: отбор обязан быть
            # воспроизводимым, иначе «пересобрать» означало бы «получить другое».
            key = (-value, frame.media_id)
            if best is None or key < best[0]:
                best = (key, index, distinct, gap, fresh)

        _, index, distinct, gap, fresh = best
        selected = remaining.pop(index)
        frame = selected.frame
        picks.append(Pick(frame.media_id, _reason(frame, distinct, gap, fresh),
                          first_people=tuple(fresh)))
        seen_people.update(frame.people)
        for candidate in remaining:
            candidate.observe(selected)
    return picks


# --- манифест ----------------------------------------------------------------

def build(conn, scope_type: str, scope_value: str, *, title: str | None = None,
          limit: int = DEFAULT_LIMIT, author: str = "user") -> Story:
    """Собирает подборку и сохраняет её манифестом. Ручные кадры сохраняются.

    Сохранение обязательно: подборка, которую нельзя открыть завтра той же, не
    подборка, а разовый вывод команды. Именно манифест позволяет заменить в ней
    кадр и рассчитывать, что замена переживёт пересчёт.
    """
    story = plan(conn, scope_type, scope_value, title=title, limit=limit)
    story.manifest_id = save(conn, story, author=author)
    return story


def plan(conn, scope_type: str, scope_value: str, *, title: str | None = None,
         limit: int = DEFAULT_LIMIT) -> Story:
    """Рассчитывает будущий манифест по одному снимку каталога."""
    if not 1 <= limit <= MAX_LIMIT:
        raise ReviewError(f"размер подборки вне диапазона 1…{MAX_LIMIT}: {limit}")
    if scope_type in (SCOPE_PLACE, SCOPE_CURATED):
        # Кадры места ищутся по числу, а манифест — по строке области. Пока
        # строка сохранялась как введена, «12» и «012» были одним местом и
        # двумя подборками: пересборка второй не видела ручных замен первой.
        scope_value = str(_scope_params(scope_type, scope_value)[0])
    frames = candidates(conn, scope_type, scope_value)
    if not frames:
        raise ReviewError(
            f"в области {scope_type} {scope_value!r} нет проиндексированных кадров")

    manifest = _manifest_row(conn, scope_type, scope_value)
    if manifest is not None:
        # Пересборка идёт под тем написанием, под которым область создана:
        # манифест папки найден по ключу, и сохранение обязано попасть в ту же
        # строку, а не завести соседнюю с другим слэшем или регистром.
        scope_value = manifest["scope_value"]
    pinned_ids = [] if manifest is None else [
        row["media_id"] for row in conn.execute(
            "SELECT media_id FROM story_items WHERE manifest_id = ? "
            "AND source = 'manual' ORDER BY position", (manifest["id"],))]
    pinned = _pinned(conn, frames, pinned_ids)
    if len(pinned) > limit:
        raise ReviewError(f"минимальный размер подборки — {len(pinned)}: "
                          "увеличьте размер или снимите закрепление кадров")

    picks = compose(frames, limit=limit, pinned=pinned)
    return Story(scope_type=scope_type, scope_value=scope_value,
                 title=title or (manifest["title"] if manifest else scope_value),
                 limit=limit, picks=picks,
                 total=_scope_total(conn, scope_type, scope_value),
                 considered=len(frames))


def _pinned(conn, frames: list[Frame], media_ids: list[int]) -> list[Frame]:
    """Ручные кадры подборки в порядке позиций, в том числе не кандидаты.

    Кадр, который отбор больше не предлагает (не лучший в серии, другая папка,
    другая дата), остаётся: выбор человека не зависит от того, согласен ли с ним
    отбор. Выпадает только кадр, ушедший из индекса, — в корзину или с диска:
    показать его подборка уже не может, и это следствие другого решения
    человека, а не пересборки.
    """
    known = {frame.media_id: frame for frame in frames}
    outside = [media_id for media_id in media_ids if media_id not in known]
    if outside:
        known.update((frame.media_id, frame) for frame in _frames(
            conn, f"f.id IN ({','.join('?' * len(outside))})", outside,
            best_only=False))
    return [known[media_id] for media_id in media_ids if media_id in known]


def _scope_total(conn, scope_type: str, scope_value: str) -> int:
    query = ("SELECT COUNT(*) AS n FROM media_files f "
             "JOIN media_effective_dates ed ON ed.media_id = f.id "
             "WHERE f.state = 'indexed' AND "
             + _SCOPE_CONDITIONS[scope_type])
    return int(conn.execute(query, _scope_params(scope_type, scope_value)).fetchone()["n"])


def _manifest_row(conn, scope_type: str, scope_value: str) -> dict | None:
    if scope_type == SCOPE_EVENT:
        # Папка сравнивается ключом, как и при поиске её кадров: «2020/Поездка»,
        # «2020\Поездка» и «\2020\ПОЕЗДКА\» — одна область, и строка как введена
        # давала каждой свой манифест. Хранится по-прежнему введённое при
        # создании — его видит человек, — поэтому сравнение идёт здесь, а не в
        # запросе: манифестов единицы, и перебор ничего не стоит.
        key = folder_key(scope_value)
        for row in conn.execute("SELECT * FROM story_manifests WHERE scope_type = ? "
                                "ORDER BY id", (scope_type,)):
            if folder_key(row["scope_value"]) == key:
                return dict(row)
        return None
    row = conn.execute("SELECT * FROM story_manifests WHERE scope_type = ? "
                       "AND scope_value = ?", (scope_type, scope_value)).fetchone()
    return dict(row) if row else None


def save(conn, story: Story, *, author: str = "user") -> int:
    now = utcnow()
    conn.execute(
        "INSERT INTO story_manifests (scope_type, scope_value, title, limit_frames, "
        "algorithm, created_at, updated_at) VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(scope_type, scope_value) DO UPDATE SET title = excluded.title, "
        "limit_frames = excluded.limit_frames, algorithm = excluded.algorithm, "
        "updated_at = excluded.updated_at",
        (story.scope_type, story.scope_value, story.title, story.limit,
         ALGORITHM, now, now))
    manifest_id = _manifest_row(conn, story.scope_type, story.scope_value)["id"]
    conn.execute("DELETE FROM story_items WHERE manifest_id = ?", (manifest_id,))
    for position, pick in enumerate(story.picks, start=1):
        conn.execute(
            "INSERT INTO story_items (manifest_id, position, media_id, source, "
            "reason) VALUES (?,?,?,?,?)",
            (manifest_id, position, pick.media_id, pick.source, pick.reason))
        conn.executemany(
            "INSERT INTO story_item_people (manifest_id, position, person_id, ordinal) "
            "VALUES (?,?,?,?)",
            ((manifest_id, position, person_id, ordinal)
             for ordinal, person_id in enumerate(pick.first_people)))
    audit(conn, action="story-build", object_type="story", object_id=manifest_id,
          old_value=None, new_value=f"{story.scope_type}:{story.scope_value}",
          batch_id=None, author=author)
    return manifest_id


def manifests(conn) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT m.*, (SELECT COUNT(*) FROM story_items i "
        "             WHERE i.manifest_id = m.id) AS frames, "
        "(SELECT COUNT(*) FROM story_items i WHERE i.manifest_id = m.id "
        " AND i.source = 'manual') AS manual "
        "FROM story_manifests m ORDER BY m.updated_at DESC, m.id DESC")]


def manifest(conn, manifest_id: int) -> dict | None:
    row = conn.execute(
        "SELECT m.*, (SELECT COUNT(*) FROM story_items i "
        "             WHERE i.manifest_id = m.id) AS frames "
        "FROM story_manifests m WHERE m.id = ?", (manifest_id,)).fetchone()
    return dict(row) if row else None


def items(conn, manifest_id: int) -> list[dict]:
    """Кадры подборки вместе с тем, что нужно, чтобы их показать."""
    rows = [dict(row) for row in conn.execute(
        "SELECT i.position, i.media_id, i.source, i.reason, f.rel_path, "
        "       md.cache_key, ed.effective_at AS taken_at "
        "FROM story_items i "
        "JOIN media_files f ON f.id = i.media_id "
        "JOIN media_effective_dates ed ON ed.media_id = f.id "
        "LEFT JOIN media_derivatives md ON md.media_id = f.id "
        "WHERE i.manifest_id = ? ORDER BY i.position", (manifest_id,))]
    names: dict[int, list[str]] = {}
    for row in conn.execute(
            "SELECT s.position, p.name FROM story_item_people s JOIN people p "
            "ON p.id = s.person_id WHERE s.manifest_id = ? ORDER BY s.position, s.ordinal",
            (manifest_id,)):
        names.setdefault(row["position"], []).append(row["name"])
    for row in rows:
        first_people = names.get(row["position"])
        if first_people and row["reason"].startswith("первое появление"):
            row["reason"] = row["reason"].replace(
                "первое появление", "первое появление: " + ", ".join(first_people), 1)
    return rows


def replacements(conn, story: dict, position: int, *, offset: int = 0,
                 limit: int = 121) -> list[dict]:
    """Кандидаты на замену: серия, ближайшее время, остальная область."""
    focus = conn.execute(
        "SELECT i.media_id, ed.effective_at FROM story_items i "
        "JOIN media_effective_dates ed ON ed.media_id = i.media_id "
        "WHERE i.manifest_id = ? AND i.position = ?", (story["id"], position)).fetchone()
    if focus is None:
        raise ReviewError(f"в подборке нет позиции {position}")
    query = """
        WITH same_series AS (
            SELECT s.media_id FROM series_members seed JOIN series_members s
            ON s.series_id = seed.series_id WHERE seed.media_id = ?
        )
        SELECT f.id, f.rel_path, md.cache_key, ed.effective_at AS taken_at,
               CASE WHEN f.id IN (SELECT media_id FROM same_series) THEN 0
                    WHEN ABS(julianday(ed.effective_at) - julianday(?)) < 15.01 / 1440 THEN 1
                    ELSE 2 END AS priority
        FROM media_files f
        JOIN media_effective_dates ed ON ed.media_id = f.id
        LEFT JOIN media_derivatives md ON md.media_id = f.id
        WHERE f.state = 'indexed'
        AND (f.id IN (SELECT media_id FROM same_series) OR {condition})
        AND NOT EXISTS (SELECT 1 FROM story_items i WHERE i.manifest_id = ?
                        AND i.media_id = f.id)
        ORDER BY priority, ed.effective_at IS NULL, ed.effective_at, f.id LIMIT ? OFFSET ?
    """
    scope = story["scope_type"]
    params = _scope_params(scope, story["scope_value"])
    return [dict(row) for row in conn.execute(
        query.format(condition=_SCOPE_CONDITIONS[scope]),
        (focus["media_id"], focus["effective_at"], *params, story["id"], limit, offset))]


def replace(conn, manifest_id: int, position: int, media_id: int, *,
            author: str = "user", expected_media: int | None = None) -> None:
    """Замена кадра человеком. Помечается `manual` и переживает пересборку."""
    row = conn.execute("SELECT media_id FROM story_items WHERE manifest_id = ? "
                       "AND position = ?", (manifest_id, position)).fetchone()
    if row is None:
        raise ReviewError(f"в подборке нет позиции {position}")
    if expected_media is not None and row["media_id"] != expected_media:
        raise ReviewError("кадр на этой позиции изменился — откройте подборку заново")
    if conn.execute("SELECT 1 FROM media_files WHERE id = ? AND state = 'indexed'",
                    (media_id,)).fetchone() is None:
        raise ReviewError(f"кадра {media_id} нет в индексе")
    if conn.execute("SELECT 1 FROM story_items WHERE manifest_id = ? AND media_id = ? "
                    "AND position <> ?", (manifest_id, media_id, position)).fetchone():
        raise ReviewError(f"кадр {media_id} уже стоит в этой подборке")

    conn.execute("UPDATE story_items SET media_id = ?, source = 'manual', "
                 "reason = 'выбран человеком' WHERE manifest_id = ? AND position = ?",
                 (media_id, manifest_id, position))
    conn.execute("DELETE FROM story_item_people WHERE manifest_id = ? AND position = ?",
                 (manifest_id, position))
    conn.execute("UPDATE story_manifests SET updated_at = ? WHERE id = ?",
                 (utcnow(), manifest_id))
    audit(conn, action="story-replace", object_type="story", object_id=manifest_id,
          old_value=str(row["media_id"]), new_value=str(media_id), batch_id=None,
          author=author)


def unpin(conn, manifest_id: int, position: int, media_id: int, *,
          author: str = "user") -> None:
    """Снимает закрепление перед пересборкой и сохраняет текущий кадр."""
    changed = conn.execute(
        "UPDATE story_items SET source = 'auto', reason = 'закрепление снято' "
        "WHERE manifest_id = ? AND position = ? AND media_id = ? AND source = 'manual'",
        (manifest_id, position, media_id),
    )
    if not changed.rowcount:
        raise ReviewError("на этой позиции уже нет указанного закреплённого кадра")
    conn.execute("UPDATE story_manifests SET updated_at = ? WHERE id = ?",
                 (utcnow(), manifest_id))
    audit(conn, action="story-unpin", object_type="story", object_id=manifest_id,
          old_value=str(media_id), new_value=None, batch_id=None, author=author)


def drop(conn, manifest_id: int, *, author: str = "user") -> None:
    conn.execute("DELETE FROM story_manifests WHERE id = ?", (manifest_id,))
    audit(conn, action="story-drop", object_type="story", object_id=None,
          old_value=str(manifest_id), new_value=None, batch_id=None, author=author)
