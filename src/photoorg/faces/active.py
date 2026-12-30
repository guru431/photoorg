r"""Очередь лиц, упорядоченная по ожидаемой пользе подтверждения.

Обычная очередь показывает лица по качеству рамки: сперва крупные и резкие. Это
разумный порядок для «разметить побольше», но он ничего не отвечает на вопрос,
ради которого человек тратит час в неделю, — **какая следующая метка сильнее
всего улучшит распознавание**. Крупное чистое лицо человека, у которого и так
двести подтверждений, стоит почти ничего; спорное лицо на границе двух людей в
кластере из шестисот кадров решает судьбу шестисот кадров.

Задание здесь — это лицо, у которого есть **два** правдоподобных ответа. Два
источника таких лиц, и они дополняют друг друга:

* **предложение с конкурентом** — `face_suggestions` хранит не только ближайшего
  человека, но и второго (`runner_up_id`). Малый отрыв между ними и есть
  неопределённость в чистом виде;
* **смешанный кластер** — кластер, внутри которого уже подтверждены разные люди
  (`people_inside > 1`). Предложений может не быть вовсе (их не считали), а
  склейка уже видна.

Польза считается произведением трёх множителей, и каждый из них показан на
карточке отдельным числом:

    польза = неопределённость × охват × нехватка эталонов

* **неопределённость** ∈ [0, 1] — насколько близки два кандидата. Отрыв больше
  `MARGIN_WIDE` означает, что вопроса нет;
* **охват** — сколько ещё не решённых лиц в том же кластере. Это и есть
  «размер затронутого»: подтверждение спорного лица меняет судьбу всей группы;
* **нехватка эталонов** — 2, если у ведущего кандидата нет прототипа для
  возрастного интервала этого кадра. Разнообразия эталонов здесь не хватает
  вовсе, и метка в нём стоит вдвое.

Произведение, а не сумма: любой нулевой множитель обязан обнулять пользу.
Спорное лицо в кластере, где решать больше нечего, ничего не улучшит, и складывать
его «охват 0» с «неопределённостью 0.9» значило бы поставить его в начало очереди.

Автоматических подтверждений тут нет и порогов эта очередь не двигает. Она
меняет **порядок вопросов**, а отвечает по-прежнему человек.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import identity

#: Отрыв, при котором второй кандидат перестаёт быть кандидатом. Значение того
#: же порядка, что и рабочий margin порогов (раздел 12.5): выше него решение
#: принимается без человека, и спрашивать не о чем.
MARGIN_WIDE = 0.15

#: Сколько лиц читается из базы до ранжирования. Полный проход по 113 тысячам
#: лиц с четырьмя соединениями на каждой странице очереди не нужен: задания
#: сверху приходят из больших кластеров и малых отрывов, и они попадают в этот
#: срез. Сколько осталось за срезом — печатается, а не умалчивается.
SCAN_LIMIT = 3000

#: Множитель за интервал возраста без прототипов.
COVERAGE_BONUS = 2.0

CANDIDATES = """
WITH candidates AS MATERIALIZED (
    SELECT face_id FROM face_suggestions INDEXED BY idx_face_suggestions_contested
    WHERE person_id IS NOT NULL AND runner_up_id IS NOT NULL
      AND (margin IS NULL OR margin < ?)
    UNION
    SELECT m.face_id FROM face_clusters c
    JOIN face_cluster_members m ON m.cluster_id = c.id
    WHERE c.people_inside > 1
)
SELECT d.id AS face_id, d.media_id, d.crop_key, d.quality_bin, d.det_score,
       d.analysis_run_id, d.bbox_x, d.bbox_y, d.bbox_w, d.bbox_h,
       f.rel_path, md.cache_key AS thumb_key, ed.effective_at AS taken_at,
       s.person_id AS first_id, s.similarity AS first_similarity,
       s.runner_up_id AS second_id, s.runner_up_similarity AS second_similarity,
       s.margin, s.zone,
       m.cluster_id, c.size AS cluster_size, c.people_inside,
       c.likely_person_id, c.likely_votes,
       fa.age
FROM candidates selected
CROSS JOIN face_detections d ON d.id = selected.face_id
CROSS JOIN media_files f ON f.id = d.media_id
CROSS JOIN media_effective_dates ed ON ed.media_id = d.media_id
LEFT JOIN media_derivatives md ON md.media_id = d.media_id
LEFT JOIN face_suggestions s ON s.face_id = d.id
LEFT JOIN face_cluster_members m ON m.face_id = d.id
LEFT JOIN face_clusters c ON c.id = m.cluster_id
LEFT JOIN face_attributes fa ON fa.face_id = d.id
WHERE f.state = 'indexed'
  AND NOT EXISTS (SELECT 1 FROM face_assignments a WHERE a.face_id = d.id
                  AND a.status IN ('confirmed','not-in-directory'))
  AND NOT EXISTS (SELECT 1 FROM face_deferrals fd WHERE fd.face_id=d.id
                 AND (fd.until_at IS NULL OR fd.until_at > photoorg_now()))
ORDER BY COALESCE(c.size, 0) DESC, COALESCE(s.margin, 1.0) ASC, d.id
LIMIT ?
"""


@dataclass(frozen=True)
class Part:
    """Один множитель пользы вместе с тем, откуда он взялся."""
    name: str
    value: float
    detail: str


@dataclass
class Task:
    """Одно задание очереди: лицо и два правдоподобных ответа на него."""
    face_id: int
    media_id: int
    crop_key: str | None
    thumb_key: str | None
    rel_path: str
    taken_at: str | None
    quality_bin: str | None
    det_score: float
    #: Откуда взялись два кандидата: `suggestion` или `cluster`.
    origin: str
    snapshot: str = ""
    first: dict | None = None
    second: dict | None = None
    cluster_id: int | None = None
    cluster_size: int = 0
    cluster_open: int = 0
    mixed: bool = False
    age: float | None = None
    interval: tuple[int, int] | None = None
    score: float = 0.0
    parts: list[Part] = field(default_factory=list)

    @property
    def year(self) -> int | None:
        head = (self.taken_at or "")[:4]
        return int(head) if head.isdigit() else None


def _uncertainty(first: dict | None, second: dict | None,
                 margin: float | None) -> tuple[float, str]:
    """Насколько близки два кандидата. Ноль означает «вопроса нет»."""
    if first is None or second is None:
        return 0.0, "второго кандидата нет"
    if margin is None:
        # Кластер со смешанным составом: чисел сходства для него не считали, но
        # факт склейки уже есть. Половина — не измерение, а признание того, что
        # мерить нечем; писать сюда единицу значило бы выдать догадку за замер.
        return 0.5, "смешанный кластер: отрыв не считался"
    if margin >= MARGIN_WIDE:
        return 0.0, f"отрыв {margin:.3f} больше {MARGIN_WIDE} — вопроса нет"
    value = 1.0 - margin / MARGIN_WIDE
    return round(value, 3), f"отрыв {margin:.3f} при пороге {MARGIN_WIDE}"


def _open_faces(conn, cluster_ids: list[int]) -> dict[int, int]:
    """Сколько лиц кластера ещё без решения человека. Один запрос на страницу."""
    if not cluster_ids:
        return {}
    marks = ",".join("?" * len(cluster_ids))
    return {int(row["cluster_id"]): int(row["n"]) for row in conn.execute(
        f"SELECT m.cluster_id, COUNT(*) AS n FROM face_cluster_members m "
        f"WHERE m.cluster_id IN ({marks}) AND NOT EXISTS "
        f"(SELECT 1 FROM face_assignments a WHERE a.face_id = m.face_id "
        f"AND a.status IN ('confirmed','not-in-directory')) "
        f"GROUP BY m.cluster_id", cluster_ids)}


def _cluster_people(conn, cluster_ids: list[int]) -> dict[int, list[dict]]:
    """Кто уже подтверждён внутри кластера и сколько раз — по убыванию."""
    if not cluster_ids:
        return {}
    marks = ",".join("?" * len(cluster_ids))
    found: dict[int, list[dict]] = {}
    for row in conn.execute(
            f"SELECT m.cluster_id, a.person_id, p.name, COUNT(*) AS n "
            f"FROM face_cluster_members m "
            f"JOIN face_assignments a ON a.face_id = m.face_id "
            f"JOIN people p ON p.id = a.person_id "
            f"WHERE m.cluster_id IN ({marks}) AND a.status = 'confirmed' "
            f"GROUP BY m.cluster_id, a.person_id ORDER BY n DESC", cluster_ids):
        found.setdefault(int(row["cluster_id"]), []).append(
            {"id": int(row["person_id"]), "name": row["name"],
             "confirmed": int(row["n"])})
    return found


def _prototype_intervals(conn) -> set[tuple[int, int, int]]:
    return {(int(row["person_id"]), int(row["interval_start"]),
             int(row["interval_end"])) for row in conn.execute(
        "SELECT person_id, interval_start, interval_end FROM person_prototypes")}


def tasks(conn, *, limit: int = 60, scan: int = SCAN_LIMIT) -> dict:
    """Задания по убыванию ожидаемой пользы вместе с разбором каждой оценки."""
    rows = [dict(row) for row in conn.execute(CANDIDATES, (MARGIN_WIDE, scan))]
    people = {int(row["id"]): dict(row) for row in conn.execute(
        "SELECT id, name, birth_year FROM people")}

    cluster_ids = sorted({int(row["cluster_id"]) for row in rows
                          if row["cluster_id"]})
    open_faces = _open_faces(conn, cluster_ids)
    inside = _cluster_people(conn, cluster_ids)
    prototypes = _prototype_intervals(conn)
    from .suggest import rejections  # noqa: PLC0415
    excluded = rejections(conn)

    from .cluster import bridge_preview  # noqa: PLC0415
    mixed = list(dict.fromkeys(row["cluster_id"] for row in rows
                               if row["cluster_id"] and row["people_inside"] > 1))
    bridges = {face["id"] for cluster_id in mixed[:3]
               for face in (bridge_preview(conn, cluster_id) or {}).get("faces", ())}

    found: list[Task] = []
    for row in rows:
        cluster_id = int(row["cluster_id"]) if row["cluster_id"] else None
        first = second = None
        origin = "suggestion"
        if row["face_id"] in bridges and len(inside.get(cluster_id, [])) > 1:
            origin = "bridge"
            first, second = (dict(entry) for entry in inside[cluster_id][:2])
        elif (row["first_id"] and row["second_id"]
                and (row["margin"] is None or row["margin"] < MARGIN_WIDE)):
            first = _person(people, row["first_id"], row["first_similarity"])
            second = _person(people, row["second_id"], row["second_similarity"])
        elif cluster_id and len(inside.get(cluster_id, [])) > 1:
            origin = "cluster"
            first, second = (dict(entry) for entry in inside[cluster_id][:2])
        if first is None or second is None:
            continue
        if any(person["id"] in excluded.get(row["face_id"], set())
               for person in (first, second)):
            # Старое предложение не вправе отменить более новое отрицание.
            # Лицо остаётся доступным в общей очереди для другого имени.
            continue

        from .tasks import snapshot  # noqa: PLC0415
        task = Task(
            face_id=int(row["face_id"]), media_id=int(row["media_id"]),
            crop_key=row["crop_key"], thumb_key=row["thumb_key"],
            rel_path=row["rel_path"], taken_at=row["taken_at"],
            quality_bin=row["quality_bin"], det_score=float(row["det_score"] or 0),
            origin=origin, snapshot=snapshot(row), first=first, second=second, cluster_id=cluster_id,
            cluster_size=int(row["cluster_size"] or 0),
            cluster_open=open_faces.get(cluster_id or -1, 0),
            mixed=bool(row["people_inside"] and row["people_inside"] > 1),
            age=row["age"])
        _score(task, row["margin"] if origin == "suggestion" else None, people, prototypes)
        if task.score > 0:
            found.append(task)

    found.sort(key=lambda task: (task.origin != "bridge", -task.score, task.face_id))
    return {"tasks": found[:limit], "considered": len(rows),
            "matched": len(found), "scan_limit": scan,
            "truncated": len(rows) >= scan}


def portraits(conn, person_ids: list[int]) -> dict[int, dict]:
    """По одному образцу лица на человека — чтобы конкурента было видно, а не прочитано.

    Берётся прототип, а если их нет — любое подтверждённое лицо. Прототип
    предпочтительнее: именно с ним система и сравнивает, и человек должен
    смотреть на то же самое, а не на случайный кадр той же съёмки.
    """
    ids = sorted({int(value) for value in person_ids if value})
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    found: dict[int, dict] = {}
    for row in conn.execute(
            f"SELECT t.person_id, d.id AS face_id, d.crop_key, d.media_id "
            f"FROM person_prototypes t JOIN face_detections d ON d.id = t.face_id "
            f"WHERE t.person_id IN ({marks}) ORDER BY t.interval_start", ids):
        found.setdefault(int(row["person_id"]), dict(row))
    missing = [value for value in ids if value not in found]
    if missing:
        marks = ",".join("?" * len(missing))
        for row in conn.execute(
                f"SELECT a.person_id, d.id AS face_id, d.crop_key, d.media_id "
                f"FROM face_assignments a JOIN face_detections d ON d.id = a.face_id "
                f"WHERE a.person_id IN ({marks}) AND a.status = 'confirmed' "
                f"ORDER BY a.id", missing):
            found.setdefault(int(row["person_id"]), dict(row))
    return found


def _person(people: dict, person_id, similarity) -> dict | None:
    row = people.get(int(person_id)) if person_id else None
    if row is None:
        return None
    return {"id": int(row["id"]), "name": row["name"],
            "similarity": float(similarity) if similarity is not None else None}


def _score(task: Task, margin, people: dict, prototypes: set) -> None:
    uncertainty, why = _uncertainty(task.first, task.second,
                                    float(margin) if margin is not None else None)
    reach = max(task.cluster_open, 1)
    reach_detail = (f"нерешённых лиц в кластере #{task.cluster_id}: "
                    f"{task.cluster_open} из {task.cluster_size}"
                    if task.cluster_id else "лицо вне кластера — затрагивает себя")

    coverage, coverage_detail = 1.0, "интервал возраста уже покрыт эталонами"
    year = task.year
    if year is not None and task.first:
        birth = (people.get(task.first["id"]) or {}).get("birth_year")
        interval = identity.interval_of(year, birth)
        task.interval = interval
        if (task.first["id"], interval[0], interval[1]) not in prototypes:
            coverage = COVERAGE_BONUS
            coverage_detail = (f"у {task.first['name']} нет эталона на "
                               f"{interval[0]}–{interval[1]} — этот период сейчас "
                               "не хватает разнообразия эталонов; надёжность может снизиться")
    elif year is None:
        coverage_detail = "год съёмки неизвестен: интервал не считается"

    task.parts = [
        Part("неопределённость", uncertainty, why),
        Part("охват", float(reach), reach_detail),
        Part("нехватка эталонов", coverage, coverage_detail),
    ]
    task.score = round(uncertainty * reach * coverage, 2)
