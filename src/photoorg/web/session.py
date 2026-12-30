r"""Сборка заданий для быстрой сессии разметки.

Сессия не заводит собственных очередей и собственных правил отбора. Она берёт
ровно те же задания, что и обычные страницы, — нерешённые лица, съёмки без
подтверждённых координат, серии без выбранного человеком лучшего кадра, — и
раскладывает их в один поток, где у каждой карточки есть один главный ответ и
один второстепенный.

Разделение «главный / второстепенный» существует ради клавиатуры: `Enter`
отправляет главный ответ, `n` — второстепенный. Больше двух ответов на клавише
не бывает; всё остальное остаётся кнопками, потому что запоминать пять сочетаний
ради часа работы в неделю никто не будет.

Ничего не решается автоматически. У карточки лица главный ответ недоступен, пока
человек не выбрал имя: список кандидатов открыт на пустом значении, и `Enter` на
нём не делает ничего.
"""

from __future__ import annotations

from . import queries

#: Виды сессии. Ключ — значение параметра `kind`, значение — заголовок.
KINDS = {
    "faces": "Лица",
    "geo": "Координаты съёмок",
    "series": "Лучший кадр серии",
}

#: Сколько карточек в одном потоке. Час ручной работы — это десятки решений, а
#: не сотни; страница на двести карточек с превью грузится дольше, чем человек
#: успевает по ней пройти.
BATCH = 40


def items(conn, kind: str, *, limit: int = BATCH) -> list[dict]:
    if kind == "faces":
        return _faces(conn, limit=limit)
    if kind == "geo":
        return _geo(conn, limit=limit)
    if kind == "series":
        return _series(conn, limit=limit)
    return []


def _faces(conn, *, limit: int) -> list[dict]:
    rows = queries.unresolved_faces(conn, limit=limit)
    people = queries.people(conn)
    for row in rows:
        # Тот же отбор кандидатов, что и в обычной очереди: отсев по году
        # рождения — факт, порядок по оценке возраста — предположение. Своё
        # правило здесь разошлось бы с тем на второй неделе.
        row["candidates"] = queries.rank_candidates(
            [person for person in people if person["id"] not in row["rejected_ids"]],
            year=queries.year_of(row.get("taken_at")), age=row.get("age"))
    return rows


def _geo(conn, *, limit: int) -> list[dict]:
    from ..geo import candidates as candidates_mod  # noqa: PLC0415

    rows = queries.candidate_groups(conn, limit=limit)
    for row in rows:
        row["revision"] = candidates_mod.decision_snapshot(conn, row["group_key"])["revision"]
    return rows


_LIVE_SERIES = """
FROM series s JOIN series_members m ON m.series_id = s.id
JOIN media_files f ON f.id = m.media_id AND f.state = 'indexed'
WHERE s.best_source <> 'manual' GROUP BY s.id HAVING COUNT(*) > 1
"""


def _series(conn, *, limit: int) -> list[dict]:
    """Серии, где лучший кадр выбран расчётом, а не человеком.

    Серия с ручным выбором из потока убрана: переспрашивать о том, что человек
    уже решил, — самый быстрый способ сделать сессию бессмысленной.
    """
    rows = [dict(row) for row in conn.execute(
        "SELECT s.id, COUNT(*) AS member_count, s.camera_model, s.started_at, "
        "s.best_media_id, s.best_source " + _LIVE_SERIES
        + "ORDER BY member_count DESC, s.id LIMIT ?", (limit,))]
    if not rows:
        return rows
    marks = ",".join("?" * len(rows))
    ids = [row["id"] for row in rows]
    members: dict[int, list[dict]] = {}
    for row in conn.execute(
            f"SELECT m.series_id, m.media_id, m.rank, md.cache_key, "
            f"COALESCE(qf.score, q.score) AS score "
            f"FROM series_members m "
            f"JOIN media_files f ON f.id = m.media_id AND f.state = 'indexed' "
            f"LEFT JOIN media_derivatives md ON md.media_id = m.media_id "
            f"LEFT JOIN quality_results q ON q.media_id = m.media_id "
            f"LEFT JOIN quality_face_results qf ON qf.media_id = m.media_id "
            f"WHERE m.series_id IN ({marks}) ORDER BY m.rank", ids):
        members.setdefault(int(row["series_id"]), []).append(dict(row))
    ready = []
    for row in rows:
        row["members"] = members.get(row["id"], [])
        if len(row["members"]) < 2:
            continue
        row["member_count"] = len(row["members"])
        if not any(member["media_id"] == row["best_media_id"] for member in row["members"]):
            row["best_media_id"] = row["members"][0]["media_id"]
        ready.append(row)
    return ready


def remaining(conn, kind: str) -> int:
    """Сколько заданий этого вида осталось всего — знаменатель прогресса.

    Условия берутся оттуда же, откуда берутся сами задания. Своя формулировка
    здесь означала бы, что счётчик и список говорят разное об одном и том же, а
    заметить это можно только вручную пересчитав очередь.
    """
    if kind == "faces":
        return int(conn.execute(
            "SELECT COUNT(*) AS n FROM face_detections d "
            "JOIN media_files f ON f.id = d.media_id AND f.state = 'indexed' "
            "LEFT JOIN face_suggestions s ON s.face_id = d.id "
            "WHERE " + queries.UNRESOLVED).fetchone()["n"])
    if kind == "geo":
        from ..geo import candidates as candidates_mod  # noqa: PLC0415

        return int(conn.execute(
            "SELECT COUNT(DISTINCT c.group_key) AS n FROM geo_candidates c "
            "JOIN media_files f ON f.id=c.media_id "
            "WHERE c.status=? AND f.state='indexed'", (candidates_mod.STATUS_SUGGESTED,)
        ).fetchone()["n"])
    if kind == "series":
        return int(conn.execute(
            "SELECT COUNT(*) AS n FROM (SELECT s.id " + _LIVE_SERIES + ")"
        ).fetchone()["n"])
    return 0


def last_batch(conn) -> str | None:
    """Пакет решений о лицах, который ещё можно отменить целиком.

    Именно последний: `undo_batch` отказывается отменять пакет, после которого
    те же лица трогали снова, и предлагать «отменить» на любом другом было бы
    предложением получить отказ.
    """
    row = conn.execute(
        "SELECT batch_id FROM face_assignment_undo ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row["batch_id"] if row else None
