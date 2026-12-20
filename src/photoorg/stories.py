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

from .db import utcnow
from .dedup.phash import hamming
from .review import ReviewError, audit, folder_key

#: Версия правила отбора. Пишется в манифест: подборка, собранная другим
#: правилом, — это другая подборка, и молча считать её той же нельзя.
ALGORITHM = "story-greedy-v1"

SCOPE_EVENT = "event"
SCOPE_DAY = "day"
SCOPE_PLACE = "place"
SCOPES = (SCOPE_EVENT, SCOPE_DAY, SCOPE_PLACE)

SCOPE_TITLES = {
    SCOPE_EVENT: "папка события",
    SCOPE_DAY: "день",
    SCOPE_PLACE: "место",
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


@dataclass
class Pick:
    media_id: int
    reason: str
    source: str = "auto"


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
SELECT f.id, f.rel_path, f.phash, md.cache_key,
       ed.effective_at AS taken_at,
       COALESCE(qf.score, q.score) AS score,
       sm.series_id,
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
                  circle=tuple(dict.fromkeys(circle.get(row["id"], ()))))
            for row in rows
            # Из серии в отбор идёт только её лучший кадр: остальные — те же
            # секунды той же сцены, и подборка из них была бы подборкой одного
            # мгновения. Какой кадр лучший, решено этапом 4a и человеком.
            if not best_only or row["series_id"] is None
            or row["id"] == row["series_best"]]


# --- отбор -------------------------------------------------------------------

def _seconds(value: str | None) -> float | None:
    """Время кадра в секундах. Разбор строгий по формату индекса, без dateutil."""
    if not value or len(value) < 19:
        return None
    try:
        year, month, day = int(value[0:4]), int(value[5:7]), int(value[8:10])
        hour, minute, second = int(value[11:13]), int(value[14:16]), int(value[17:19])
    except ValueError:
        return None
    # Календарь здесь не нужен: величина используется только как разность внутри
    # одной области, а не как дата. Приближение «месяц = 31 день» этого не портит.
    return (((year * 372 + month * 31 + day) * 24 + hour) * 60 + minute) * 60 + second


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


def _novelty(frame: Frame, chosen: list[Frame]) -> tuple[float, int]:
    """Что нового даёт кадр: непохожесть на ближайший выбранный и теснота.

    Одного ближайшего соседа мало. Когда каждая сцена события уже представлена,
    непохожесть у всех оставшихся кадров одинаково нулевая, и места добирает
    резкость — то есть вторые и третьи снимки той сцены, где кадры вышли резче.
    Поэтому считается ещё и **сколько** уже выбранных похожи на этот кадр:
    добавить второй почти-дубль одной сцены хуже, чем первый почти-дубль другой.
    """
    if not chosen or frame.phash is None:
        return 1.0, 0
    distances = [hamming(frame.phash, other.phash) for other in chosen
                 if other.phash is not None]
    if not distances:
        return 1.0, 0
    crowd = sum(1 for value in distances if value <= DISTINCT_SATURATION // 2)
    return min(1.0, min(distances) / DISTINCT_SATURATION), crowd


def _time_gap(frame: Frame, chosen: list[Frame], span: float) -> float:
    """Насколько кадр стоит в стороне по времени от уже выбранного."""
    moment = _seconds(frame.taken_at)
    if moment is None or span <= 0:
        return 0.5
    others = [_seconds(other.taken_at) for other in chosen]
    others = [value for value in others if value is not None]
    if not others:
        return 1.0
    return min(1.0, min(abs(moment - value) for value in others) / (span / 4))


def _reason(frame: Frame, distinct: float, gap: float, fresh: list[int],
            names: dict[int, str]) -> str:
    """Почему кадр выбран. Без этого подборка — «система решила», и заменить в
    ней что-то осмысленно нельзя: непонятно, что именно ты отменяешь."""
    parts = []
    if fresh:
        who = ", ".join(names.get(person, f"#{person}") for person in fresh)
        parts.append(f"первое появление: {who}")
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
            names: dict[int, str] | None = None,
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
    names = names or {}
    ranks = _quality_ranks(frames)
    moments = [value for value in (_seconds(frame.taken_at) for frame in frames)
               if value is not None]
    span = (max(moments) - min(moments)) if len(moments) > 1 else 0.0

    chosen: list[Frame] = []
    picks: list[Pick] = []
    seen_people: set[int] = set()
    for frame in (pinned or []):
        chosen.append(frame)
        seen_people.update(frame.people)
        picks.append(Pick(frame.media_id, "выбран человеком", source="manual"))

    remaining = [frame for frame in frames if frame.media_id not in
                 {item.media_id for item in picks}]
    while remaining and len(picks) < limit:
        best = None
        for frame in remaining:
            distinct, crowd = _novelty(frame, chosen)
            gap = _time_gap(frame, chosen, span)
            fresh = [person for person in frame.people if person not in seen_people]
            # Близкий круг весит больше прочих: подборка делается для семьи, и
            # «кто на снимке» для неё важнее, чем «сколько там людей».
            weight = sum(1.5 if person in frame.circle else 1.0 for person in fresh)
            value = (W_QUALITY * ranks[frame.media_id] + W_DISTINCT * distinct
                     + W_PEOPLE * min(weight, 3.0) / 3.0 + W_TIME * gap
                     - W_CROWD * crowd)
            # Ничья разрешается меньшим идентификатором: отбор обязан быть
            # воспроизводимым, иначе «пересобрать» означало бы «получить другое».
            key = (-value, frame.media_id)
            if best is None or key < best[0]:
                best = (key, frame, distinct, gap, fresh)

        _, frame, distinct, gap, fresh = best
        picks.append(Pick(frame.media_id, _reason(frame, distinct, gap, fresh, names)))
        chosen.append(frame)
        seen_people.update(frame.people)
        remaining = [item for item in remaining if item.media_id != frame.media_id]
    return picks


# --- манифест ----------------------------------------------------------------

def build(conn, scope_type: str, scope_value: str, *, title: str | None = None,
          limit: int = DEFAULT_LIMIT, author: str = "user") -> Story:
    """Собирает подборку и сохраняет её манифестом. Ручные кадры сохраняются.

    Сохранение обязательно: подборка, которую нельзя открыть завтра той же, не
    подборка, а разовый вывод команды. Именно манифест позволяет заменить в ней
    кадр и рассчитывать, что замена переживёт пересчёт.
    """
    if not 1 <= limit <= MAX_LIMIT:
        raise ReviewError(f"размер подборки вне диапазона 1…{MAX_LIMIT}: {limit}")
    if scope_type == SCOPE_PLACE:
        # Кадры места ищутся по числу, а манифест — по строке области. Пока
        # строка сохранялась как введена, «12» и «012» были одним местом и
        # двумя подборками: пересборка второй не видела ручных замен первой.
        scope_value = str(_scope_params(scope_type, scope_value)[0])
    frames = candidates(conn, scope_type, scope_value)
    if not frames:
        raise ReviewError(
            f"в области {scope_type} {scope_value!r} нет проиндексированных кадров")

    names = {row["id"]: row["name"] for row in conn.execute(
        "SELECT id, name FROM people")}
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

    picks = compose(frames, limit=limit, names=names, pinned=pinned)
    story = Story(scope_type=scope_type, scope_value=scope_value,
                  title=title or (manifest["title"] if manifest else scope_value),
                  limit=limit, picks=picks,
                  total=_scope_total(conn, scope_type, scope_value),
                  considered=len(frames))
    story.manifest_id = _save(conn, story, author=author)
    return story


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


def _save(conn, story: Story, *, author: str) -> int:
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
    return [dict(row) for row in conn.execute(
        "SELECT i.position, i.media_id, i.source, i.reason, f.rel_path, "
        "       md.cache_key, ed.effective_at AS taken_at "
        "FROM story_items i "
        "JOIN media_files f ON f.id = i.media_id "
        "JOIN media_effective_dates ed ON ed.media_id = f.id "
        "LEFT JOIN media_derivatives md ON md.media_id = f.id "
        "WHERE i.manifest_id = ? ORDER BY i.position", (manifest_id,))]


def replace(conn, manifest_id: int, position: int, media_id: int, *,
            author: str = "user") -> None:
    """Замена кадра человеком. Помечается `manual` и переживает пересборку."""
    row = conn.execute("SELECT media_id FROM story_items WHERE manifest_id = ? "
                       "AND position = ?", (manifest_id, position)).fetchone()
    if row is None:
        raise ReviewError(f"в подборке нет позиции {position}")
    if conn.execute("SELECT 1 FROM media_files WHERE id = ? AND state = 'indexed'",
                    (media_id,)).fetchone() is None:
        raise ReviewError(f"кадра {media_id} нет в индексе")
    if conn.execute("SELECT 1 FROM story_items WHERE manifest_id = ? AND media_id = ? "
                    "AND position <> ?", (manifest_id, media_id, position)).fetchone():
        raise ReviewError(f"кадр {media_id} уже стоит в этой подборке")

    conn.execute("UPDATE story_items SET media_id = ?, source = 'manual', "
                 "reason = 'выбран человеком' WHERE manifest_id = ? AND position = ?",
                 (media_id, manifest_id, position))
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
