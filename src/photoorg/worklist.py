r"""Очередь «лучший следующий час» (раздел 12.1 плана дашборда).

Бюджет ручной работы — час в неделю, а очередей в архиве четыре, и каждая
содержит тысячи записей: 5 366 кандидатов координат, 2 341 кластер лиц, 3 204
серии, списки копий. Человек, открывший интерфейс, видит четыре ссылки и не
видит ответа на единственный вопрос, который у него есть: **с чего начать
сегодня, чтобы час не пропал зря.**

Три правила, определяющие модуль:

* **общая единица — кадр.** «12 лиц», «40 МБ» и «съёмка» несравнимы между собой,
  поэтому у каждого предложения считается одно и то же: сколько кадров архива
  получит человеческое решение. Освобождаемое место показывается рядом, но в
  приоритет не входит — иначе очередь предлагала бы удалять раньше, чем
  размечать;

* **время — оценка, а не измерение.** Ручной разметки по архиву ещё не было, и
  замерять нечего. Все коэффициенты ниже названы оценками и собраны в одном
  месте: когда появятся первые часы работы, их будет чем заменить. Приоритет
  `кадры / секунды` наследует эту неточность, и поэтому очередь не притворяется
  расписанием — она упорядочивает;

* **приоритет обязан быть объясним.** У каждого предложения рядом стоят строки,
  из которых он получен. Список, где сверху лежит непонятно что, человек
  закрывает после второго раза, и никакая точность формулы этого не исправляет.

Модуль ничего не меняет: только `SELECT`. Ни удаления, ни подтверждения
автоматически не происходит — очередь доводит человека до экрана решения и
останавливается (раздел 9 плана: любое действие только по явному выбору).
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

# --- виды работы ------------------------------------------------------------

KIND_CLUSTER = "face-cluster"
KIND_GEO = "geo-group"
KIND_COPIES = "duplicates"
KIND_SERIES = "series"

KIND_TITLES = {
    KIND_CLUSTER: "кластер лиц",
    KIND_GEO: "съёмка без координат",
    KIND_COPIES: "группа точных копий",
    KIND_SERIES: "серия без выбранного кадра",
}

FOCUS_ALL = "all"
FOCUS_FACES = "faces"
FOCUS_PLACES = "places"
FOCUS_CLEANUP = "cleanup"

FOCUS_KINDS = {
    FOCUS_ALL: (KIND_CLUSTER, KIND_GEO, KIND_COPIES, KIND_SERIES),
    FOCUS_FACES: (KIND_CLUSTER,),
    FOCUS_PLACES: (KIND_GEO,),
    FOCUS_CLEANUP: (KIND_COPIES, KIND_SERIES),
}

FOCUS_TITLES = {
    FOCUS_ALL: "всё подряд",
    FOCUS_FACES: "лица",
    FOCUS_PLACES: "места",
    FOCUS_CLEANUP: "очистка",
}

#: Режимы бюджета. Пятнадцать минут — это «пока варится кофе», час — заявленный
#: недельный бюджет ручной работы целиком.
MINUTES = (15, 60)
DEFAULT_MINUTES = 60

# --- оценки времени ---------------------------------------------------------
#
# Ни одно из этих чисел не измерено: разметки по архиву ещё не было. Они
# описывают форму работы, а не её длительность — «открыть и понять, кто это»
# против «просмотреть сетку глазами», — и потому у разных видов работы разная
# постоянная часть и разный шаг за кадр.

#: Открыть кластер и понять, кто на нём: одно решение на весь просмотр.
CLUSTER_OPEN_SECONDS = 20.0
#: Взгляд на одно лицо в сетке. Сетка просматривается целиком, а не по одному.
CLUSTER_FACE_SECONDS = 0.35
#: Столько лиц кластера показывается на одной странице разметки.
CLUSTER_PAGE = 200
#: Смешанный кластер (в нём подтверждены разные люди) требует разделения, а не
#: одной кнопки. Удвоение — грубая, но честная поправка: это другая работа.
CLUSTER_MIXED_FACTOR = 2.0

#: Открыть съёмку, посмотреть карту с кругами неопределённости, решить.
GEO_OPEN_SECONDS = 30.0
#: Чем шире круг, тем дольше человек сверяет предложение с картой.
#: 200 м добавляют 4 секунды, предельные 2 км — сорок.
GEO_UNCERTAINTY_SECONDS_PER_M = 1.0 / 50.0

#: Открыть группу копий и убедиться, что это действительно одно и то же.
COPIES_OPEN_SECONDS = 20.0
COPIES_FILE_SECONDS = 4.0

#: Серия: выбрать лучший кадр. Постоянная часть меньше — сравниваются соседние
#: кадры одной съёмки, а не незнакомые лица.
SERIES_OPEN_SECONDS = 10.0
SERIES_FRAME_SECONDS = 2.5
#: Длинные серии в очередь не попадают: «выбрать лучший из сорока» — это не
#: работа на минуту, а отдельное занятие. Они остаются на своих страницах.
SERIES_MAX_MEMBERS = 12

#: Сколько предложений каждого вида рассматривается при составлении плана.
#: Больше бессмысленно: в час не помещается и десятой доли.
POOL = 60


@dataclass(frozen=True)
class Task:
    """Одно предложение очереди.

    `frames` — кадры, которые получат решение; `seconds` — оценка просмотра;
    `reasons` — то, из чего получился приоритет, слово в слово так, как это
    увидит человек.
    """

    kind: str
    url: str                      # адрес внутри архива, без префикса /a/<id>
    title: str
    frames: int
    seconds: float
    reasons: tuple[str, ...]
    thumb: str | None = None      # адрес картинки, тоже без префикса
    bytes_freed: int = 0

    @property
    def priority(self) -> float:
        """Кадров на секунду просмотра. Единственное число, по которому сортируют."""
        return self.frames / self.seconds if self.seconds > 0 else 0.0


def human_bytes(value: int) -> str:
    step = 1024.0
    amount = float(value)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if amount < step or unit == "ТБ":
            return f"{amount:.0f} {unit}" if unit == "Б" else f"{amount:.1f} {unit}"
        amount /= step
    return f"{amount:.1f} ТБ"


def human_seconds(value: float) -> str:
    total = int(round(value))
    if total < 60:
        return f"{total} с"
    minutes, seconds = divmod(total, 60)
    return f"{minutes} мин" if not seconds else f"{minutes} мин {seconds} с"


# --- сбор предложений -------------------------------------------------------

def clusters(conn, *, limit: int = POOL) -> list[Task]:
    """Кластеры лиц, в которых решено не всё.

    Считается не размер кластера, а число кадров, где ещё нет человеческого
    решения: кластер из шестисот лиц, разобранный наполовину, стоит ровно
    половины своей прежней отдачи.
    """
    rows = conn.execute(
        "SELECT c.id, c.size, c.core_size, c.people_inside, c.medoid_face_id, "
        "       p.name AS likely_name, dm.crop_key AS medoid_crop, "
        "       fm.id AS medoid_media, md.cache_key AS medoid_thumb, "
        "       SUM(CASE WHEN a.id IS NULL THEN 1 ELSE 0 END) AS undecided, "
        "       COUNT(DISTINCT CASE WHEN a.id IS NULL THEN d.media_id END) AS frames "
        "FROM face_clusters c "
        "JOIN face_cluster_members m ON m.cluster_id = c.id "
        "JOIN face_detections d ON d.id = m.face_id "
        "JOIN media_files f ON f.id = d.media_id AND f.state = 'indexed' "
        "LEFT JOIN face_assignments a ON a.face_id = d.id "
        "     AND a.status IN ('confirmed', 'not-in-directory') "
        "LEFT JOIN people p ON p.id = c.likely_person_id "
        "LEFT JOIN face_detections dm ON dm.id = c.medoid_face_id "
        "LEFT JOIN media_files fm ON fm.id = dm.media_id AND fm.state = 'indexed' "
        "LEFT JOIN media_derivatives md ON md.media_id = fm.id "
        "GROUP BY c.id HAVING undecided > 0 "
        "ORDER BY undecided DESC, c.id LIMIT ?", (limit,)).fetchall()

    tasks: list[Task] = []
    for row in rows:
        mixed = (row["people_inside"] or 0) > 1
        seconds = (CLUSTER_OPEN_SECONDS
                   + CLUSTER_FACE_SECONDS * min(row["size"], CLUSTER_PAGE))
        if mixed:
            seconds *= CLUSTER_MIXED_FACTOR
        core_share = (row["core_size"] / row["size"]) if row["size"] else 0.0
        reasons = [f'{row["frames"]} кадров получат решение за один просмотр',
                   f'{row["undecided"]} лиц без решения из {row["size"]}',
                   f"ядро {core_share:.0%} — столько лиц кластер держит плотно"]
        if mixed:
            reasons.append(f'смешанный: подтверждены {row["people_inside"]} разных '
                           "человека — сначала разделение, оценка времени удвоена")
        elif row["likely_name"]:
            reasons.append(f'похоже на {row["likely_name"]} — подсказка голосованием, '
                           "не решение")
        else:
            reasons.append("человек не назван: кластер станет именем только после "
                           "подтверждения")
        thumb = None
        if row["medoid_media"] and row["medoid_crop"]:
            thumb = f'/facecrop/{row["medoid_face_id"]}'
        elif row["medoid_thumb"]:
            thumb = f'/thumb/{row["medoid_media"]}'
        tasks.append(Task(
            kind=KIND_CLUSTER, url=f'/faces/cluster/{row["id"]}',
            title=f'Кластер из {row["size"]} лиц',
            frames=row["frames"], seconds=seconds, reasons=tuple(reasons),
            thumb=thumb))
    return tasks


def geo_groups(conn, *, limit: int = POOL) -> list[Task]:
    """Съёмки, которым трек предлагает координату.

    Кандидаты, помеченные устаревшими после коррекции даты, пропускаются: они
    вычислены из даты, которой больше нет, и подтверждать их нечестно, пока
    подбор не пересчитан.
    """
    rows = conn.execute(
        # Образец берётся среди кадров, у которых миниатюра есть. Прежде
        # идентификатор и признак наличия были двумя независимыми MIN по разным
        # строкам соединения и могли относиться к разным кадрам: на карточке
        # оказывалась битая картинка (FINDINGS, 2026-09-20).
        "SELECT c.group_key, COUNT(*) AS frames, MAX(c.uncertainty_m) AS worst_m, "
        "       AVG(c.uncertainty_m) AS mean_m, "
        "       MIN(CASE WHEN md.media_id IS NOT NULL THEN c.media_id END) AS sample_id "
        "FROM geo_candidates c JOIN media_files f ON f.id=c.media_id "
        "LEFT JOIN media_derivatives md ON md.media_id = c.media_id "
        "WHERE c.status='suggested' AND f.state='indexed' "
        "GROUP BY c.group_key HAVING MAX(c.date_stale)=0 "
        "ORDER BY frames DESC, c.group_key LIMIT ?",
        (limit,)).fetchall()

    tasks: list[Task] = []
    for row in rows:
        worst = row["worst_m"] or 0.0
        seconds = GEO_OPEN_SECONDS + worst * GEO_UNCERTAINTY_SECONDS_PER_M
        folder = (row["group_key"] or "").split("|", 1)[0]
        tasks.append(Task(
            # Ключ съёмки — это путь папки с разделителями и пробелами, а не
            # идентификатор. В адрес он попадает закодированным целиком: иначе
            # `Поездка (лето) & дача` обрывала бы параметр на амперсанде.
            kind=KIND_GEO,
            url=f'/geo/group?key={quote(row["group_key"] or "", safe="")}',
            title=folder or "Съёмка",
            frames=row["frames"], seconds=seconds,
            reasons=(f'{row["frames"]} кадров получат координату одним подтверждением',
                     f"неопределённость до {worst:.0f} м, в среднем "
                     f'{row["mean_m"] or 0:.0f} м',
                     "чем шире круг, тем дольше сверка с картой — это и есть "
                     "оценка времени"),
            thumb=f'/thumb/{row["sample_id"]}' if row["sample_id"] else None))
    return tasks


def copies(conn, *, limit: int = POOL) -> list[Task]:
    """Группы точных копий: одно содержимое, лежащее в архиве несколько раз.

    Только `kind = 'exact'`. Близкие группы попадают сюда бы вместе с соседними
    кадрами съёмки, а предлагать удалить соседний кадр как копию — это ровно тот
    случай, ради которого в проекте есть класс группы.
    """
    rows = conn.execute(
        # Образец — только среди кадров с миниатюрой, см. `geo_groups`.
        "SELECT g.id, COUNT(f.id) AS alive, SUM(f.size) AS bytes, "
        "       MAX(f.size) AS keep_bytes, "
        "       MIN(CASE WHEN md.media_id IS NOT NULL THEN f.id END) AS sample_id "
        "FROM duplicate_groups g "
        "JOIN duplicate_members m ON m.group_id = g.id "
        "JOIN media_files f ON f.id = m.media_id AND f.state = 'indexed' "
        "LEFT JOIN media_derivatives md ON md.media_id = f.id "
        "WHERE g.kind = 'exact' AND g.group_class = 'copy' "
        "GROUP BY g.id HAVING alive > 1 "
        "ORDER BY (SUM(f.size) - MAX(f.size)) DESC, g.id LIMIT ?",
        (limit,)).fetchall()

    tasks: list[Task] = []
    for row in rows:
        extra = row["alive"] - 1
        freed = int((row["bytes"] or 0) - (row["keep_bytes"] or 0))
        seconds = COPIES_OPEN_SECONDS + COPIES_FILE_SECONDS * row["alive"]
        tasks.append(Task(
            kind=KIND_COPIES, url=f'/dups/{row["id"]}',
            title=f'{row["alive"]} одинаковых файлов',
            frames=extra, seconds=seconds, bytes_freed=freed,
            reasons=(f"{extra} лишних копий, содержимое совпадает побайтно",
                     f"освободит {human_bytes(freed)}, если оставить одну",
                     "место в приоритет не входит: очередь не торопит удалять"),
            thumb=f'/thumb/{row["sample_id"]}' if row["sample_id"] else None))
    return tasks


def series(conn, *, limit: int = POOL) -> list[Task]:
    """Короткие серии, лучший кадр которых выбран оценкой, а не человеком."""
    rows = conn.execute(
        # Ссылка ведёт на лучший кадр, а картинка берётся у кадра с миниатюрой:
        # у лучшего, если она есть, иначе у соседа по серии — см. `geo_groups`.
        # Членство в серии миниатюры не требует, и после пересканирования
        # изменившегося файла её нет (FINDINGS, 2026-10-10).
        # И сама ссылка — на лучший кадр, только пока он в индексе: в корзину
        # он уходит со снятым предупреждением, а `best_media_id` серии живёт до
        # следующего `quality analyze`. Тогда карточка ведёт на живого соседа.
        "SELECT s.id, s.member_count, s.started_at, "
        "       COALESCE(MIN(CASE WHEN f.id = s.best_media_id THEN f.id END), "
        "                MIN(f.id)) AS sample_id, "
        "       COALESCE(MIN(CASE WHEN md.media_id = s.best_media_id "
        "                         THEN md.media_id END), "
        "                MIN(md.media_id)) AS thumb_id, "
        "       COUNT(f.id) AS alive "
        "FROM series s "
        "JOIN series_members m ON m.series_id = s.id "
        "JOIN media_files f ON f.id = m.media_id AND f.state = 'indexed' "
        "LEFT JOIN media_derivatives md ON md.media_id = f.id "
        "WHERE s.best_source <> 'manual' AND s.member_count <= ? "
        "GROUP BY s.id HAVING alive > 1 "
        "ORDER BY s.member_count DESC, s.id LIMIT ?",
        (SERIES_MAX_MEMBERS, limit)).fetchall()

    tasks: list[Task] = []
    for row in rows:
        seconds = SERIES_OPEN_SECONDS + SERIES_FRAME_SECONDS * row["alive"]
        day = (row["started_at"] or "")[:10]
        tasks.append(Task(
            kind=KIND_SERIES, url=f'/media/{row["sample_id"]}',
            title=f'Серия из {row["alive"]} кадров{f" — {day}" if day else ""}',
            frames=row["alive"], seconds=seconds,
            reasons=(f'{row["alive"]} кадров сворачиваются в один выбранный',
                     "лучший кадр выбран оценкой резкости — это предположение",
                     f"серии длиннее {SERIES_MAX_MEMBERS} кадров сюда не попадают: "
                     "это не работа на минуту"),
            thumb=f'/thumb/{row["thumb_id"]}' if row["thumb_id"] else None))
    return tasks


COLLECTORS = {
    KIND_CLUSTER: clusters,
    KIND_GEO: geo_groups,
    KIND_COPIES: copies,
    KIND_SERIES: series,
}


# --- план на сеанс ----------------------------------------------------------

def totals(conn) -> dict:
    """Сколько работы каждого вида осталось всего — чтобы очередь не выглядела
    полным списком дел, когда она показывает десяток предложений из тысяч."""
    # Лица кадров вне индекса (корзина, удалённые) не считаются — так же, как в
    # `clusters`: иначе итог «осталось» обещал работу, которую очередь никогда
    # не предложит. Единица — кадр, а не лицо, как и в `clusters`: столбец
    # итога называется «кадров», и три лица на одном снимке — одно решение.
    faces = conn.execute(
        "SELECT COUNT(DISTINCT m.cluster_id) AS items, "
        "       COUNT(DISTINCT d.media_id) AS frames "
        "FROM face_cluster_members m "
        "JOIN face_detections d ON d.id = m.face_id "
        "JOIN media_files f ON f.id = d.media_id AND f.state = 'indexed' "
        "LEFT JOIN face_assignments a ON a.face_id = d.id "
        "     AND a.status IN ('confirmed', 'not-in-directory') "
        "WHERE a.id IS NULL").fetchone()
    geo = conn.execute(
        "SELECT COUNT(*) AS items, COALESCE(SUM(n), 0) AS frames FROM ("
        "SELECT COUNT(*) AS n FROM geo_candidates c JOIN media_files f ON f.id=c.media_id "
        "WHERE c.status='suggested' AND f.state='indexed' "
        "GROUP BY c.group_key HAVING MAX(c.date_stale)=0)"
    ).fetchone()
    dups = conn.execute(
        "SELECT COUNT(*) AS items, COALESCE(SUM(extra), 0) AS frames, "
        "       COALESCE(SUM(freed), 0) AS bytes_freed FROM ("
        "  SELECT COUNT(f.id) - 1 AS extra, SUM(f.size) - MAX(f.size) AS freed "
        "  FROM duplicate_groups g "
        "  JOIN duplicate_members m ON m.group_id = g.id "
        "  JOIN media_files f ON f.id = m.media_id AND f.state = 'indexed' "
        "  WHERE g.kind = 'exact' AND g.group_class = 'copy' "
        "  GROUP BY g.id HAVING COUNT(f.id) > 1)").fetchone()
    # Серии — по живым членам, как в `series`: серия, от которой в индексе
    # остался один кадр, выбирать не из чего. Потолок `SERIES_MAX_MEMBERS` сюда
    # намеренно не переносится: длинная серия остаётся работой, просто не
    # работой на минуту.
    rows = conn.execute(
        "SELECT COUNT(*) AS items, COALESCE(SUM(alive), 0) AS frames FROM ("
        "  SELECT COUNT(f.id) AS alive FROM series s "
        "  JOIN series_members m ON m.series_id = s.id "
        "  JOIN media_files f ON f.id = m.media_id AND f.state = 'indexed' "
        "  WHERE s.best_source <> 'manual' "
        "  GROUP BY s.id HAVING COUNT(f.id) > 1)").fetchone()
    return {
        KIND_CLUSTER: {"items": faces["items"], "frames": faces["frames"]},
        KIND_GEO: {"items": geo["items"], "frames": geo["frames"]},
        KIND_COPIES: {"items": dups["items"], "frames": dups["frames"],
                      "bytes_freed": int(dups["bytes_freed"] or 0)},
        KIND_SERIES: {"items": rows["items"], "frames": rows["frames"]},
    }


def _manifest_frozen(conn) -> bool:
    row = conn.execute(
        "SELECT 1 FROM validation_manifest LIMIT 1").fetchone()
    return row is not None


def plan(conn, *, minutes: int = DEFAULT_MINUTES, focus: str = FOCUS_ALL,
         pool: int = POOL) -> dict:
    """Что делать в ближайшие `minutes` минут.

    Отбор жадный по приоритету, но не останавливается на первом предложении,
    которое не помещается в остаток бюджета: короткая работа после длинной
    ещё влезает, и выбрасывать её значило бы оставить бюджет недоиспользованным
    ради порядка перебора.
    """
    kinds = FOCUS_KINDS.get(focus, FOCUS_KINDS[FOCUS_ALL])
    blocked: list[str] = []

    frozen = _manifest_frozen(conn)
    found: list[Task] = []
    for kind in kinds:
        if kind == KIND_CLUSTER and not frozen:
            # Разметка кластеров отклоняется без замороженного манифеста, и
            # предлагать работу, которая закончится отказом на 409, нельзя.
            blocked.append(
                "Кластеры лиц не предлагаются: проверочная выборка не "
                "зафиксирована. Первая же массовая разметка втянула бы её в "
                "эталоны, и качество распознавания стало бы нечем измерить "
                "(photoorg faces validation freeze).")
            continue
        found += COLLECTORS[kind](conn, limit=pool)

    found.sort(key=lambda task: (-task.priority, -task.frames, task.url))

    budget = minutes * 60
    chosen: list[Task] = []
    spent = 0.0
    for task in found:
        if spent + task.seconds > budget:
            continue
        chosen.append(task)
        spent += task.seconds

    return {
        "tasks": chosen,
        "minutes": minutes,
        "focus": focus,
        "budget_seconds": budget,
        "seconds": spent,
        "frames": sum(task.frames for task in chosen),
        "bytes_freed": sum(task.bytes_freed for task in chosen),
        "considered": len(found),
        "blocked": blocked,
        "totals": totals(conn),
    }


# --- итог сеанса ------------------------------------------------------------
#
# Итог считается по журналу решений, а не по нажатиям: «сделано 14 кликов» не
# говорит ничего, а «размечено 240 лиц» — говорит. Журнал же и ограничивает
# правду: то, что в него не пишется, здесь не появится.

PROGRESS_ACTIONS = {
    "faces": ("face-confirm", "face-not-in-directory", "face-reject"),
    "people": ("person-add",),
    "geo": ("geo-candidates-confirm", "geo-place-event", "geo-place-media"),
    "series": ("series-best",),
    "trash": ("trash-send",),
}


def progress(conn, *, since: str) -> dict:
    """Что человек сделал начиная с момента `since` (ISO-время в UTC).

    Для подтверждения съёмки в журнале лежит число кадров — оно и берётся;
    остальные действия считаются строками, потому что строка там и есть одно
    решение.
    """
    counts = {key: 0 for key in PROGRESS_ACTIONS}
    frames = 0
    for row in conn.execute(
            "SELECT a.action, a.new_value, g.placed FROM audit_log a "
            "LEFT JOIN geo_place_batches g ON a.batch_id = g.id AND g.undone_at IS NULL "
            "AND a.action IN ('geo-place-event', 'geo-place-media') "
            "WHERE a.created_at >= ?",
            (since,)):
        for key, actions in PROGRESS_ACTIONS.items():
            if row["action"] in actions:
                counts[key] += 1
        if row["action"] == "geo-candidates-confirm":
            value = (row["new_value"] or "").strip()
            frames += int(value) if value.isdigit() else 0
        elif row["placed"] is not None:
            frames += row["placed"]
    counts["geo_frames"] = frames
    return counts
