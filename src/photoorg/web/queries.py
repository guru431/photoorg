r"""Выборки интерфейса. Только чтение, только по индексу.

Лента обязана открываться на полном metadata-индексе **без чтения оригиналов**
(проверка этапа 3б): ни один запрос здесь не обращается к архиву — ни к путям,
ни к файлам. Изображение на экране приходит из кэша производных, а его нет —
значит, на месте снимка будет пустая рамка, а не подвисший интерфейс.

Действующая дата берётся из `media_dates`, а при её отсутствии — из
`media_metadata`: ручная коррекция может быть не поставлена ни разу, и это
нормальное состояние, а не отсутствие данных.
"""

from __future__ import annotations

from ..review import ACTIVE_OVERRIDES_FOR_MEDIA

SOURCE = ("FROM media_files f "
          "LEFT JOIN media_metadata mm ON mm.media_id = f.id "
          "LEFT JOIN media_derivatives md ON md.media_id = f.id "
          "WHERE f.state = 'indexed'")

# Триггеры индекса поддерживают те же значения, что и исходные таблицы.
EFFECTIVE = "f.effective_at"

# Действующая оценка резкости: уточнение по лицам (этап 4в), а где его нет —
# оценка кадра целиком (4a). Кадр без лиц уточнять нечем, и это не пробел.
SHARPNESS = "f.effective_score"

QUALITY_JOIN = ("LEFT JOIN quality_results q ON q.media_id = f.id "
                "LEFT JOIN quality_face_results qf ON qf.media_id = f.id ")

BRIEF = ("SELECT f.id, f.rel_path, md.cache_key, " + EFFECTIVE + " AS taken_at, "
         "mm.width, mm.height, " + SHARPNESS + " AS score, "
         "sr.id AS series_id, sr.member_count AS series_size, "
         "sr.best_media_id AS series_best "
         + SOURCE.replace("WHERE f.state",
                          "LEFT JOIN series sr ON sr.id = (SELECT sm.series_id "
                          "FROM series_members sm WHERE sm.media_id = f.id "
                          "ORDER BY sm.series_id LIMIT 1) WHERE f.state"))


def _indexed_brief(index: str) -> str:
    # Без статистики SQLite иногда предпочитает индекс по состоянию и
    # сортирует весь индексированный архив перед применением LIMIT.
    return BRIEF.replace("FROM media_files f ", f"FROM media_files f INDEXED BY {index} ", 1)

SORT_TIME = "time"
SORT_BLUR = "blur"


def order_by(sort: str, *, reverse: bool = False) -> str:
    """Порядок выдачи. «Самые размытые сверху» — это возрастание score."""
    direction = " DESC" if reverse else ""
    if sort == SORT_BLUR:
        # NULL — это «не анализировали», и такие кадры не должны возглавлять
        # список размытых: они уходят в конец.
        return (f"ORDER BY {SHARPNESS} IS NULL{direction}, {SHARPNESS}{direction}, "
                f"f.id{direction}")
    return f"ORDER BY {EFFECTIVE}{direction}, f.id{direction}"


def _cursor_condition(column, row_id, cursor, *, reverse=False, descending=False,
                      nulls_last=False) -> tuple[str, list]:
    if cursor is None:
        return "", []
    value, key = cursor
    order_id = "<" if reverse else ">"
    order_value = "<" if reverse != descending else ">"
    if value is None:
        window = f"({column} IS NULL AND {row_id} {order_id} ?)"
        if reverse == nulls_last:
            window += f" OR {column} IS NOT NULL"
        return f" AND ({window}) ", [key]
    if order_id == order_value:
        window = f"({column}, {row_id}) {order_id} (?, ?)"
        args = [value, key]
    else:
        window = (f"{column} {order_value} ? OR "
                  f"({column} = ? AND {row_id} {order_id} ?)")
        args = [value, value, key]
    if reverse != nulls_last:
        window += f" OR {column} IS NULL"
    return f" AND ({window}) ", args


def collapse_series(items: list[dict], *, sort: str = SORT_TIME) -> list[dict]:
    """Серия показывается свёрнутой: на месте всех её кадров — лучший.

    Позиция серии в списке — позиция её первого кадра, а показывается лучший:
    иначе порядок ленты прыгал бы вслед за ручной сменой лучшего кадра.

    **В режиме «самые размытые сверху» свёртка не применяется.** Смысл этого
    порядка — увидеть плохие кадры, а свёртка прячет ровно их: у серии виден
    только лучший кадр, то есть самый резкий.
    """
    if sort == SORT_BLUR:
        return items
    best_of: dict[int, dict] = {}
    for item in items:
        series_id = item.get("series_id")
        if series_id and item["id"] == item.get("series_best"):
            best_of[series_id] = item

    result, seen = [], set()
    for item in items:
        series_id = item.get("series_id")
        if not series_id:
            result.append(item)
            continue
        if series_id in seen:
            continue
        seen.add(series_id)
        result.append(best_of.get(series_id, item))
    return result


def years(conn) -> list[dict]:
    return [dict(row) for row in conn.execute(
        f"SELECT substr({EFFECTIVE}, 1, 4) AS year, COUNT(*) AS files {SOURCE} "
        f"AND {EFFECTIVE} IS NOT NULL GROUP BY year ORDER BY year")]


def cameras(conn) -> list[str]:
    return [row[0] for row in conn.execute(
        "SELECT DISTINCT mm.camera_model FROM media_metadata mm "
        "JOIN media_files f ON f.id = mm.media_id AND f.state = 'indexed' "
        "WHERE mm.camera_model IS NOT NULL AND mm.camera_model <> '' ORDER BY mm.camera_model")]


def _date_range(prefix: str) -> tuple[str, str]:
    # Тильда сортируется после всех символов продолжения ISO-даты.
    return prefix, prefix + "~"


def months(conn, year: str) -> list[dict]:
    return [dict(row) for row in conn.execute(
        f"SELECT substr({EFFECTIVE}, 6, 2) AS month, COUNT(*) AS files {SOURCE} "
        f"AND {EFFECTIVE} >= ? AND {EFFECTIVE} < ? GROUP BY month ORDER BY month",
        _date_range(year))]


def days(conn, year: str, month: str | None = None) -> list[dict]:
    params = _date_range(f"{year}-{month}" if month else year)
    return [dict(row) for row in conn.execute(
        f"SELECT substr({EFFECTIVE}, 1, 10) AS day, COUNT(*) AS files {SOURCE} "
        f"AND {EFFECTIVE} >= ? AND {EFFECTIVE} < ? GROUP BY day ORDER BY day", params)]


def undated(conn) -> int:
    return conn.execute(f"SELECT COUNT(*) AS n {SOURCE} AND {EFFECTIVE} IS NULL"
                        ).fetchone()["n"]


def media_of_day(conn, day: str, *, limit: int = 500,
                 sort: str = SORT_TIME) -> list[dict]:
    query = _indexed_brief("idx_media_indexed_date")
    return [dict(row) for row in conn.execute(
        f"{query} AND {EFFECTIVE} >= ? AND {EFFECTIVE} < ? {order_by(sort)} LIMIT ?",
        (*_date_range(day), limit))]


def day_files(conn, day: str) -> int:
    """Сколько живых кадров у дня — сколько бы их ни уместилось на странице.

    `media_of_day` режет выдачу до 500, и страница дня печатала в заголовке
    число плиток: у дня свадьбы или поездки хвост сверх предела пропадал без
    следа, а серии, свёрнутые в одну плитку, уменьшали «число снимков» ещё
    (FINDINGS, 2026-10-25).
    """
    return conn.execute(f"SELECT COUNT(*) AS n {SOURCE} "
                        f"AND {EFFECTIVE} >= ? AND {EFFECTIVE} < ?",
                        _date_range(day)).fetchone()["n"]


def media_by_ids(conn, ids: list[int]) -> list[dict]:
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    found = {row["id"]: dict(row) for row in conn.execute(
        f"{BRIEF} AND f.id IN ({placeholders})", ids)}
    return [found[key] for key in ids if key in found]


# --- события ----------------------------------------------------------------

def _rel_dir_expression() -> str:
    """Каталог файла средствами SQLite.

    `rtrim(X, Y)` снимает справа любые символы из набора `Y`. Набор здесь — все
    символы пути, кроме разделителя, поэтому обрезание останавливается ровно на
    последнем разделителе и остаётся каталог с завершающим `\\`.
    """
    return "rtrim(f.rel_path, replace(f.rel_path, '\\', ''))"


#: Образец группы — кадр, у которого миниатюра есть. Идентификатор и признак
#: наличия брались двумя независимыми `MIN` по разным строкам соединения и
#: относились к разным кадрам: на странице копий оказывалась битая картинка
#: (FINDINGS, 2026-09-26; так же исправлена очередь — `worklist.geo_groups`).
SAMPLE_WITH_THUMBNAIL = "MIN(CASE WHEN md.media_id IS NOT NULL THEN f.id END)"


def events(conn, *, limit: int = 500, offset: int = 0) -> list[dict]:
    rel_dir = _rel_dir_expression()
    return [dict(row) for row in conn.execute(
        f"SELECT MIN(rtrim({rel_dir}, '\\')) AS rel_dir, COUNT(*) AS files, "
        f"MIN({EFFECTIVE}) AS first_at, MAX({EFFECTIVE}) AS last_at, "
        f"{SAMPLE_WITH_THUMBNAIL} AS sample_id "
        f"{SOURCE} GROUP BY f.rel_dir_key "
        "ORDER BY first_at, rel_dir LIMIT ? OFFSET ?",
        (limit, offset))]


def event_of(conn, key: str) -> dict | None:
    row = conn.execute("SELECT rel_dir, name FROM events WHERE rel_dir_key = ?",
                       (key,)).fetchone()
    return dict(row) if row else None


def event_names(conn, keys: list[str]) -> dict[str, str]:
    if not keys:
        return {}
    placeholders = ",".join("?" * len(keys))
    return {row["rel_dir_key"]: row["name"] for row in conn.execute(
        f"SELECT rel_dir_key, name FROM events WHERE rel_dir_key IN ({placeholders})",
        keys)}


def media_of_event(conn, key: str, *, limit: int = 500,
                   sort: str = SORT_TIME) -> list[dict]:
    condition, params = _folder_window(key)
    query = _indexed_brief("idx_media_indexed_dir") if key else BRIEF
    return [dict(row) for row in conn.execute(
        f"{query} AND {condition} {order_by(sort)} LIMIT ?", (*params, limit))]


def _folder_window(key: str) -> tuple[str, list[str]]:
    if not key:
        return "1", []
    # Ключ заканчивается обратным слэшем, а ']' — его следующий символ.
    return "f.rel_dir_key >= ? AND f.rel_dir_key < ?", [key, key[:-1] + "]"]


def event_stats(conn, key: str) -> dict:
    """Сводка страницы события: поддерево и отдельно — файлы самой папки.

    Страница показывает поддерево, потому что так же действует поправка даты
    папки (по префиксу). А список событий считает только файлы прямо в папке, и
    у папки с подпапками одно число расходилось с другим без объяснения
    (решение владельца 2026-10-04: показывать оба). `own_files` — файлы, у
    которых после префикса папки разделителей больше нет.
    """
    condition, params = _folder_window(key)
    row = conn.execute(
        f"SELECT COUNT(*) AS files, "
        f"SUM(CASE WHEN f.rel_dir_key = ? "
        f"    THEN 1 ELSE 0 END) AS own_files, "
        f"MIN({EFFECTIVE}) AS first_at, "
        f"MAX({EFFECTIVE}) AS last_at {SOURCE} AND {condition}",
        (key, *params)).fetchone()
    return dict(row)


# --- карточка файла ---------------------------------------------------------

def card(conn, media_id: int) -> dict | None:
    row = conn.execute(
        "SELECT f.id, f.rel_path, f.rel_path_key, f.size, f.format, f.content_hash, "
        "f.phash, mm.width, mm.height, mm.orientation, mm.camera_make, "
        "mm.camera_model, mm.lens, mm.iso, mm.exposure_time, mm.f_number, "
        "mm.focal_length, mm.datetime_original, mm.datetime_source, "
        "mm.datetime_confidence, mm.timezone_offset, mm.gps_latitude, "
        "mm.gps_longitude, md.cache_key, md.preview_state, md.source_width, "
        # Дата — из того же представления, что у всех выборок; `media_dates`
        # нужна только ради происхождения поправки. Свою подстановку делал
        # шаблон и тем держал вторую формулу действующей даты (FINDINGS,
        # 2026-10-17).
        f"md.source_height, md.color_mode, {EFFECTIVE} AS effective_at, "
        "dt.source AS date_source "
        "FROM media_files f "
        "LEFT JOIN media_metadata mm ON mm.media_id = f.id "
        "LEFT JOIN media_dates dt ON dt.media_id = f.id "
        "LEFT JOIN media_derivatives md ON md.media_id = f.id "
        "WHERE f.id = ?", (media_id,)).fetchone()
    return dict(row) if row else None


def neighbours(conn, frame: dict, *, day: str | None = None,
               place_id: int | None = None, person_id: int | None = None,
               folder: str | None = None) -> tuple[dict | None, dict | None]:
    filters, params = _gallery_filters(person_id=person_id)
    if day:
        filters.append(f"{EFFECTIVE} >= ? AND {EFFECTIVE} < ?")
        params.extend(_date_range(day))
    if place_id:
        filters.append("EXISTS (SELECT 1 FROM place_memberships m "
                       "WHERE m.media_id = f.id AND m.place_id = ? AND m.status='confirmed')")
        params.append(place_id)
    if folder:
        condition, values = _folder_window(folder)
        filters.append(condition)
        params.extend(values)
    where = "".join(f" AND {condition}" for condition in filters)
    cursor = (frame["effective_at"], frame["id"])
    result = []
    for reverse in (True, False):
        window, values = _cursor_condition(EFFECTIVE, "f.id", cursor, reverse=reverse)
        row = conn.execute(
            "SELECT f.id, md.cache_key, md.preview_state FROM media_files f "
            "LEFT JOIN media_derivatives md ON md.media_id=f.id WHERE f.state='indexed'"
            f"{where}{window} {order_by(SORT_TIME, reverse=reverse)} LIMIT 1",
            (*params, *values)).fetchone()
        result.append(dict(row) if row else None)
    return tuple(result)


def location_of(conn, media_id: int) -> dict | None:
    """Координата кадра и место, к которому он привязан (этап 7).

    Возвращает и происхождение координаты, и статус привязки: интерфейс обязан
    различать показания приёмника, координату, дописанную по треку в 2018 году,
    и предположение кластеризации.
    """
    row = conn.execute(
        "SELECT g.latitude, g.longitude, g.altitude, g.accuracy_m, g.source, "
        "g.status, g.legacy_signals, g.gps_datetime, g.altitude_suspect, "
        "m.place_id, m.distance_m, m.source AS place_source, "
        "m.status AS place_status, p.name AS place_name, p.kind AS place_kind, "
        "p.city, p.region, p.country "
        "FROM geo_points g "
        "LEFT JOIN place_memberships m ON m.media_id = g.media_id "
        "LEFT JOIN places p ON p.id = m.place_id "
        "WHERE g.media_id = ?", (media_id,)).fetchone()
    return dict(row) if row else None


def tags_of(conn, media_id: int) -> list[str]:
    return [row["tag"] for row in conn.execute(
        "SELECT tag FROM media_tags WHERE media_id = ? ORDER BY tag", (media_id,))]


def tags(conn) -> list[dict]:
    """Все теги архива с числом живых кадров под каждым.

    Считаются только `indexed`: тег на унесённом в корзину кадре превращал бы
    список в счётчик того, чего в галерее уже нет. Порядок — по числу кадров,
    потому что список читают, чтобы вернуться к разметке, а не чтобы искать
    слово в алфавите.
    """
    return [dict(row) for row in conn.execute(
        "SELECT t.tag, COUNT(*) AS files FROM media_tags t "
        "JOIN media_files f ON f.id = t.media_id AND f.state = 'indexed' "
        "GROUP BY t.tag ORDER BY files DESC, t.tag")]


def duplicates_of(conn, media_id: int) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT g.id AS group_id, g.kind, g.group_class, g.preferred_media_id, "
        "d2.media_id, d2.distance, f.rel_path "
        "FROM duplicate_members d1 "
        "JOIN duplicate_groups g ON g.id = d1.group_id "
        "JOIN duplicate_members d2 ON d2.group_id = g.id "
        "JOIN media_files f ON f.id = d2.media_id "
        "WHERE d1.media_id = ? AND d2.media_id <> ? ORDER BY g.id, d2.media_id",
        (media_id, media_id))]


def copy_groups(conn, *, limit: int = 60, offset: int = 0) -> list[dict]:
    """Группы точных копий, начиная с самых расточительных.

    Считаются только живые файлы: группа, из которой всё уже унесено в корзину,
    выглядела бы работой, которой нет. Порядок — по объёму, который освободится,
    если оставить одну копию; это же число человек и увидит.
    """
    return [dict(row) for row in conn.execute(
        "SELECT g.id, g.kind, g.group_class, g.signature, g.preferred_media_id, "
        "       COUNT(f.id) AS alive, SUM(f.size) AS bytes, "
        "       SUM(f.size) - MAX(f.size) AS wasted, "
        f"       {SAMPLE_WITH_THUMBNAIL} AS sample_id "
        "FROM duplicate_groups g "
        "JOIN duplicate_members m ON m.group_id = g.id "
        "JOIN media_files f ON f.id = m.media_id AND f.state = 'indexed' "
        "LEFT JOIN media_derivatives md ON md.media_id = f.id "
        "WHERE g.kind = 'exact' AND g.group_class = 'copy' "
        "GROUP BY g.id HAVING alive > 1 "
        "ORDER BY wasted DESC, g.id LIMIT ? OFFSET ?", (limit, offset))]


def duplicate_group(conn, group_id: int) -> dict | None:
    row = conn.execute(
        "SELECT id, kind, group_class, signature, member_count, preferred_media_id, "
        "preferred_reason, hardlinks_collapsed, created_at FROM duplicate_groups "
        "WHERE id = ?", (group_id,)).fetchone()
    return dict(row) if row else None


def duplicate_group_members(conn, group_id: int) -> list[dict]:
    """Файлы группы вместе с их состоянием.

    Унесённые в корзину показываются наравне с живыми: группа из трёх копий, две
    из которых удалены, и группа из одной копии — разные вещи, и различие видно
    только тогда, когда удалённые названы.
    """
    return [dict(row) for row in conn.execute(
        "SELECT f.id, f.rel_path, f.size, f.state, f.content_hash, m.distance, "
        "md.cache_key, " + EFFECTIVE + " AS taken_at, " + SHARPNESS + " AS score "
        "FROM duplicate_members m "
        "JOIN media_files f ON f.id = m.media_id "
        "LEFT JOIN media_derivatives md ON md.media_id = f.id "
        + QUALITY_JOIN +
        "WHERE m.group_id = ? ORDER BY f.state, f.id", (group_id,))]


def overrides_of(conn, media_id: int, rel_path_key: str) -> list[dict]:
    """Активные коррекции, влияющие на файл: его собственные и папочные."""
    return [dict(row) for row in conn.execute(
            "SELECT id, scope_type, scope_value, kind, seconds, value, created_at "
            + ACTIVE_OVERRIDES_FOR_MEDIA, (str(media_id), rel_path_key))]


def series_of(conn, media_id: int) -> dict | None:
    """Серия, в которую входит кадр, вместе со всеми её членами."""
    row = conn.execute(
        "SELECT s.id, s.member_count, s.best_media_id, s.best_source, s.camera_model, "
        "s.started_at FROM series s JOIN series_members m ON m.series_id = s.id "
        "WHERE m.media_id = ?", (media_id,)).fetchone()
    if row is None:
        return None
    members = [dict(item) for item in conn.execute(
        "SELECT m.media_id, m.rank, f.rel_path, COALESCE(qf.score, q.score) AS score, "
        "md.cache_key FROM series_members m JOIN media_files f ON f.id = m.media_id "
        "LEFT JOIN quality_results q ON q.media_id = m.media_id "
        "LEFT JOIN quality_face_results qf ON qf.media_id = m.media_id "
        "LEFT JOIN media_derivatives md ON md.media_id = m.media_id "
        "WHERE m.series_id = ? ORDER BY m.rank", (row["id"],))]
    return {**dict(row), "members": members}


def quality_of(conn, media_id: int) -> dict | None:
    """Признаки резкости кадра и, если лица найдены, их уточнение (этап 4в)."""
    row = conn.execute("SELECT * FROM quality_results WHERE media_id = ?",
                       (media_id,)).fetchone()
    if row is None:
        return None
    values = dict(row)
    refined = conn.execute(
        "SELECT score, faces, measured_faces, main_face_px, "
        "face_bg_ratio FROM quality_face_results WHERE media_id = ?",
        (media_id,)).fetchone()
    if refined is not None:
        values["face_aware"] = dict(refined)
        if refined["score"] is not None:
            values["frame_score"] = values["score"]
            values["score"] = refined["score"]
    return values


# --- лица и люди ------------------------------------------------------------

FACE_SOURCE = (
    "FROM face_detections d "
    "JOIN media_files f ON f.id = d.media_id AND f.state = 'indexed' "
    "LEFT JOIN face_suggestions s ON s.face_id = d.id "
    # Ключ миниатюры кадра — запасная картинка для лица, у которого вырезки уже
    # нет: после подтверждения она удаляется намеренно, и сетка подтверждённых
    # лиц человека иначе состоит из пустых прямоугольников.
    "LEFT JOIN media_derivatives md ON md.media_id = d.media_id ")

FACE_BRIEF = (
    "SELECT d.id AS face_id, d.media_id, d.crop_key, d.quality_bin, d.quality, "
    "d.analysis_run_id, d.bbox_x, d.bbox_y, d.bbox_w, d.bbox_h, "
    "d.det_score, s.similarity, s.margin, s.votes, s.zone, "
    "s.person_id AS suggested_id, s.runner_up_id, f.rel_path, "
    "md.cache_key AS thumb_key, "
    + EFFECTIVE + " AS taken_at " + FACE_SOURCE)


def people(conn) -> list[dict]:
    from ..faces import people as people_mod  # noqa: PLC0415 — только для UI

    return people_mod.list_people(conn)


def prototypes_of(conn, person_id: int) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT t.interval_start, t.interval_end, t.origin, t.face_id, d.crop_key, "
        "d.media_id, d.analysis_run_id, d.bbox_x, d.bbox_y, d.bbox_w, d.bbox_h "
        "FROM person_prototypes t "
        "JOIN face_detections d ON d.id = t.face_id "
        "WHERE t.person_id = ? ORDER BY t.interval_start, t.face_id", (person_id,))]


def coverage_gaps_of(conn, person_id: int) -> list[tuple[int, int]]:
    from ..faces import suggest  # noqa: PLC0415

    return [item["interval"] for item in suggest.coverage_gaps(conn, person_id=person_id)]


def person_confirmed(conn, person_id: int, *, limit: int = 120) -> list[dict]:
    return [dict(row) for row in conn.execute(
        FACE_BRIEF + "JOIN face_assignments a ON a.face_id = d.id "
        "WHERE a.person_id = ? AND a.status = 'confirmed' "
        "ORDER BY taken_at, d.id LIMIT ?", (person_id, limit))]


def orphaned_face(conn, *, after: int) -> tuple[dict | None, list[dict]]:
    label = conn.execute(
        "SELECT a.*, f.rel_path, p.name AS person_name, md.cache_key AS thumb_key "
        "FROM face_assignments a JOIN media_files f ON f.id = a.media_id "
        "LEFT JOIN people p ON p.id = a.person_id "
        "LEFT JOIN media_derivatives md ON md.media_id = a.media_id "
        "WHERE a.face_id IS NULL AND a.id > ? ORDER BY a.id LIMIT 1", (after,)).fetchone()
    if label is None:
        return None, []
    detections = [dict(row) for row in conn.execute(
        "SELECT id AS face_id, media_id, analysis_run_id, crop_key, "
        "bbox_x, bbox_y, bbox_w, bbox_h FROM face_detections "
        "WHERE media_id = ? ORDER BY ordinal, id", (label["media_id"],))]
    return dict(label), detections


def person_years(conn, person_id: int) -> list[dict]:
    """Кадры с подтверждённым лицом этого человека по годам.

    Считаются **кадры**, а не лица: два лица одного человека на одном снимке —
    это один снимок, и число, отличающееся от того, что покажет галерея по той
    же ссылке, читалось бы как ошибка одного из двух. Год берётся из
    `media_effective_dates`, как все временны́е выборки проекта.
    """
    return [dict(row) for row in conn.execute(
        f"SELECT substr({EFFECTIVE}, 1, 4) AS year, "
        "COUNT(DISTINCT f.id) AS files "
        "FROM media_files f "
        "JOIN face_assignments a ON a.media_id = f.id "
        "WHERE f.state = 'indexed' AND a.person_id = ? "
        "AND a.status = 'confirmed' "
        f"AND {EFFECTIVE} IS NOT NULL "
        "GROUP BY year ORDER BY year", (person_id,))]


def person_zone(conn, person_id: int, zone: str, *, limit: int = 60) -> list[dict]:
    """Предложения по человеку в одной зоне решения, начиная с самых уверенных."""
    from ..faces import tasks  # noqa: PLC0415
    return [dict(row) for row in conn.execute(
        FACE_BRIEF + "WHERE s.person_id = ? AND s.zone = ? "
        "AND NOT EXISTS (SELECT 1 FROM face_assignments a WHERE a.face_id=d.id "
        "AND (a.status IN ('confirmed','not-in-directory') "
        "OR (a.status='rejected' AND a.person_id=s.person_id))) AND " + tasks.AVAILABLE_SQL +
        "ORDER BY s.similarity DESC, d.id LIMIT ?", (person_id, zone, limit))]


# Что означает «лицо ещё в очереди»: предложения нет либо оно ниже порога, и
# решения человека по нему тоже нет. Условие вынесено сюда, потому что по нему
# считают двое — сама очередь и счётчик оставшегося в сессии разметки, — и
# разойдясь, они показали бы разные числа об одном и том же.
UNRESOLVED = ("(s.zone IS NULL OR s.zone = 'unknown' OR EXISTS "
              "(SELECT 1 FROM face_assignments r WHERE r.face_id=d.id "
              "AND r.person_id=s.person_id AND r.status='rejected')) "
              "AND NOT EXISTS (SELECT 1 FROM face_assignments a "
              "WHERE a.face_id = d.id AND a.status IN ('confirmed','not-in-directory')) "
              "AND NOT EXISTS (SELECT 1 FROM face_deferrals fd WHERE fd.face_id=d.id "
              "AND (fd.until_at IS NULL OR fd.until_at > photoorg_now())) ")


def unresolved_faces(conn, *, quality_bin: str | None = None, limit: int = 120,
                     offset: int = 0, cursor=None, reverse: bool = False) -> list[dict]:
    """Очередь лиц, о которых уверенно сказать нечего.

    Сюда попадают и лица нижнего бина качества: их нельзя подтверждать пакетно
    ни при каком сходстве, но и терять их нельзя — они остаются видимыми.
    """
    condition = "WHERE " + UNRESOLVED
    params: list = []
    if quality_bin:
        condition += "AND d.quality_bin = ? "
        params.append(quality_bin)
    window, values = _cursor_condition("d.quality", "d.id", cursor, reverse=reverse,
                                       descending=True, nulls_last=True)
    order = "d.quality ASC, d.id DESC" if reverse else "d.quality DESC, d.id"
    rows = [dict(row) for row in conn.execute(
        FACE_BRIEF + condition + window + f"ORDER BY {order} LIMIT ? OFFSET ?",
        (*params, *values, limit, offset))]
    return _with_hints(conn, rows)


def recognition_state(conn) -> dict:
    """Готова ли система вообще кого-нибудь узнавать.

    Очередь, в которой ни у одного лица нет предположения, выглядит как «система
    не пытается». Обычно это правда, и причина всегда одна из двух: прототипов
    нет вовсе, либо они есть, но `faces suggest` после них не запускался.
    Оба состояния измеримы, и называть их прямо честнее, чем показывать сто
    карточек с пустым списком.
    """
    def count(sql: str) -> int:
        return int(conn.execute(sql).fetchone()["n"])

    return {
        "prototypes": count("SELECT COUNT(*) AS n FROM person_prototypes"),
        "suggestions": count("SELECT COUNT(*) AS n FROM face_suggestions"),
        "confirmed": count("SELECT COUNT(*) AS n FROM face_assignments "
                           "WHERE status = 'confirmed'"),
        # Пакетное подтверждение прототипом не становится: интервал без ручных
        # эталонов остаётся пробелом покрытия, иначе человек, размеченный одной
        # съёмкой, узнавался бы только на ней.
        "manual": count("SELECT COUNT(*) AS n FROM face_assignments "
                        "WHERE status = 'confirmed' AND source = 'manual'"),
    }


#: Ниже этого возраста оценка пола не показывается. Замер 2026-08-07 на
#: подтверждённых лицах архива: у взрослой женщины пол угадан в 98% случаев, у
#: мальчика 5–10 лет — в 18%, то есть хуже монетки. Показывать такое число
#: значит подсказывать неправду.
GENDER_MIN_AGE = 18.0


def rank_candidates(people: list[dict], *, year: int | None,
                    age: float | None) -> list[dict]:
    """Кандидаты для одного лица: сперва подходящие по возрасту.

    Два разных действия, и путать их нельзя. **Отсев** — по факту: человек,
    родившийся позже года съёмки, на кадре быть не мог, и его в списке нет.
    **Порядок** — по оценке: |возраст на кадре − оценка модели|. Оценка ошибается
    на 7.5 года в среднем, поэтому она только сортирует; удалять по ней кого-то
    из списка нельзя — исчезнувший из списка человек стоит потерянного лица.
    """
    possible = [row for row in people
                if not (row.get("birth_year") and year
                        and row["birth_year"] > year)]
    if age is None or year is None:
        return possible

    def distance(row: dict) -> tuple[int, float, str]:
        birth_year = row.get("birth_year")
        if not birth_year:
            # Без года рождения сравнивать не с чем: такие люди идут после тех,
            # для кого сравнение возможно, но из списка не исчезают.
            return (1, 0.0, row["name"])
        return (0, abs(age - (year - birth_year)), row["name"])

    return sorted(possible, key=distance)


def _with_hints(conn, rows: list[dict]) -> list[dict]:
    """Дописывает к лицам очереди то, что о них всё-таки известно.

    Очередь состоит из лиц, по которым порог не пройден, — но «ниже порога» не
    значит «ничего не посчитано». У лица есть ближайший человек со сходством, а
    у его кластера бывает предположение по уже принятым решениям соседей.
    Показать их — не то же самое, что подтвердить: догадка остаётся догадкой,
    зато список людей перестаёт открываться на первом попавшемся имени.
    """
    if not rows:
        return rows
    ids = [int(row["face_id"]) for row in rows]
    marks = ",".join("?" * len(ids))

    names = {int(row["id"]): row["name"]
             for row in conn.execute("SELECT id, name FROM people")}
    cluster = {int(row["face_id"]): row for row in conn.execute(
        f"SELECT m.face_id, c.id AS cluster_id, c.likely_person_id, c.likely_votes "
        f"FROM face_cluster_members m JOIN face_clusters c ON c.id = m.cluster_id "
        f"WHERE m.face_id IN ({marks})", ids)}
    estimate = {int(row["face_id"]): row for row in conn.execute(
        f"SELECT face_id, age, gender, gender_score FROM face_attributes "
        f"WHERE face_id IN ({marks})", ids)}
    rejected: dict[int, set[int]] = {}
    for answer in conn.execute(
            f"SELECT face_id,person_id FROM face_assignments WHERE status='rejected' "
            f"AND face_id IN ({marks})", ids):
        rejected.setdefault(answer["face_id"], set()).add(answer["person_id"])

    for row in rows:
        row["rejected_ids"] = rejected.get(row["face_id"], set())
        if row["suggested_id"] in row["rejected_ids"]:
            row["suggested_id"] = None
        guess = estimate.get(int(row["face_id"]))
        row["age"] = guess["age"] if guess else None
        # Пол ниже школьного возраста модель угадывает хуже монетки, поэтому
        # там его просто нет — не «неизвестно», а не показывается вовсе.
        row["gender"] = (guess["gender"] if guess and guess["age"] is not None
                         and guess["age"] >= GENDER_MIN_AGE else None)
        row["gender_score"] = guess["gender_score"] if row["gender"] else None

        row["suggested_name"] = names.get(row["suggested_id"])
        group = cluster.get(int(row["face_id"]))
        row["cluster_id"] = group["cluster_id"] if group else None
        row["cluster_person_id"] = group["likely_person_id"] if group else None
        if row["cluster_person_id"] in row["rejected_ids"]:
            row["cluster_person_id"] = None
        row["cluster_votes"] = group["likely_votes"] if group else None
        row["cluster_name"] = names.get(row["cluster_person_id"])
    return rows


def year_of(taken_at: str | None) -> int | None:
    head = (taken_at or "")[:4]
    return int(head) if head.isdigit() else None


def faces_of_media(conn, media_id: int) -> list[dict]:
    """Лица кадра вместе с тем, что о них известно и что предполагается."""
    rows = [dict(row) for row in conn.execute(
        "SELECT d.id AS face_id, d.media_id, d.analysis_run_id, "
        "d.bbox_x, d.bbox_y, d.bbox_w, d.bbox_h, "
        "d.crop_key, d.quality_bin, d.quality, d.det_score, "
        "s.person_id AS suggested_id, s.similarity, s.margin, s.zone, s.interval_match, "
        "a.person_id AS confirmed_id, a.status, a.source, "
        "pc.name AS confirmed_name "
        "FROM face_detections d "
        "LEFT JOIN face_suggestions s ON s.face_id = d.id "
        "LEFT JOIN face_assignments a ON a.face_id = d.id "
        "     AND a.status IN ('confirmed', 'not-in-directory') "
        "LEFT JOIN people pc ON pc.id = a.person_id "
        "WHERE d.media_id = ? ORDER BY d.ordinal", (media_id,))]
    return _with_hints(conn, rows)


# --- кластеры лиц (этап 1b) -------------------------------------------------

CLUSTER_BRIEF = """
SELECT c.id, c.label, c.size, c.core_size, c.medoid_face_id, c.eps,
       c.min_samples, c.likely_person_id, c.likely_votes, c.split_from,
       c.people_inside,
       p.name AS likely_name, d.media_id AS medoid_media_id,
       -- Обложка кластера переживает разметку: вырезка медоида удаляется при
       -- подтверждении (раздел 2.5), и без запасного ключа разобранный кластер
       -- превращался в серый прямоугольник — ровно там, где работа сделана.
       d.crop_key AS medoid_crop_key, md.cache_key AS medoid_thumb_key,
       (SELECT COUNT(*) FROM face_cluster_members m
        JOIN face_assignments a ON a.face_id = m.face_id
        WHERE m.cluster_id = c.id AND a.status IN ('confirmed', 'not-in-directory'))
        AS decided
FROM face_clusters c
LEFT JOIN people p ON p.id = c.likely_person_id
LEFT JOIN face_detections d ON d.id = c.medoid_face_id
LEFT JOIN media_derivatives md ON md.media_id = d.media_id
"""


def clusters(conn, *, limit: int = 60, offset: int = 0,
             undecided: bool = False) -> list[dict]:
    """Кластеры, начиная с крупнейших: там отдача за минуту разметки наибольшая.

    `undecided` оставляет только те, где решено не всё: полностью разобранный
    кластер занимает место в очереди, ничего не добавляя.
    """
    condition = ("WHERE (SELECT COUNT(*) FROM face_cluster_members m "
                 "JOIN face_assignments a ON a.face_id = m.face_id "
                 "WHERE m.cluster_id = c.id "
                 "AND a.status IN ('confirmed', 'not-in-directory')) < c.size "
                 if undecided else "")
    return [dict(row) for row in conn.execute(
        CLUSTER_BRIEF + condition + "ORDER BY c.size DESC, c.id LIMIT ? OFFSET ?",
        (limit, offset))]


def cluster(conn, cluster_id: int) -> dict | None:
    row = conn.execute(CLUSTER_BRIEF + "WHERE c.id = ?", (cluster_id,)).fetchone()
    return dict(row) if row else None


def cluster_faces(conn, cluster_id: int, *, limit: int = 200,
                  offset: int = 0) -> list[dict]:
    """Лица кластера от центра к краю: сначала самые похожие на медоид.

    Уже принятое решение по лицу показывается рядом — иначе пакетное
    подтверждение молча переписало бы то, что человек решил в прошлый раз.
    """
    return [dict(row) for row in conn.execute(
        "SELECT d.id AS face_id, d.media_id, d.crop_key, d.quality_bin, "
        "d.analysis_run_id, d.bbox_x, d.bbox_y, d.bbox_w, d.bbox_h, "
        "m.similarity, m.is_core, f.rel_path, " + EFFECTIVE + " AS taken_at, "
        "md.cache_key AS thumb_key, "
        "a.status AS decision, a.person_id AS decided_id, p.name AS decided_name "
        "FROM face_cluster_members m "
        "JOIN face_detections d ON d.id = m.face_id "
        "JOIN media_files f ON f.id = d.media_id AND f.state = 'indexed' "
        "LEFT JOIN media_derivatives md ON md.media_id = d.media_id "
        "LEFT JOIN face_assignments a ON a.face_id = d.id "
        "     AND a.status IN ('confirmed', 'not-in-directory') "
        "LEFT JOIN people p ON p.id = a.person_id "
        "WHERE m.cluster_id = ? ORDER BY m.similarity DESC, d.id LIMIT ? OFFSET ?",
        (cluster_id, limit, offset))]


def cluster_summary(conn) -> dict:
    """Итог последнего прогона кластеризации и то, сколько работы осталось."""
    row = conn.execute(
        "SELECT COUNT(*) AS clusters, COALESCE(SUM(size), 0) AS clustered, "
        "MIN(eps) AS eps, MIN(min_samples) AS min_samples, "
        "MAX(created_at) AS created_at FROM face_clusters").fetchone()
    data = dict(row)
    data["faces"] = conn.execute(
        "SELECT COUNT(*) AS n FROM face_detections").fetchone()["n"]
    data["decided"] = conn.execute(
        "SELECT COUNT(DISTINCT m.face_id) AS n FROM face_cluster_members m "
        "JOIN face_assignments a ON a.face_id = m.face_id "
        "WHERE a.status IN ('confirmed', 'not-in-directory')").fetchone()["n"]
    return data


def face_crop_key(conn, face_id: int) -> str | None:
    row = conn.execute("SELECT crop_key FROM face_detections WHERE id = ?",
                       (face_id,)).fetchone()
    return row["crop_key"] if row else None


def face_counters(conn) -> dict:
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM face_detections) AS faces, "
        "(SELECT COUNT(*) FROM people) AS people, "
        "(SELECT COUNT(*) FROM person_prototypes) AS prototypes, "
        "(SELECT COUNT(*) FROM face_assignments WHERE status = 'confirmed') "
        "  AS confirmed, "
        "(SELECT COUNT(*) FROM face_assignments WHERE status = 'not-in-directory') "
        "  AS distractors, "
        "(SELECT COUNT(*) FROM face_suggestions WHERE zone = 'batch') AS batch, "
        "(SELECT COUNT(*) FROM face_suggestions WHERE zone = 'suggested') "
        "  AS suggested").fetchone()
    return dict(row)


def counters(conn) -> dict:
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM media_files WHERE state = 'indexed') AS indexed, "
        "(SELECT COUNT(*) FROM media_derivatives) AS derivatives, "
        "(SELECT COUNT(*) FROM duplicate_groups) AS duplicate_groups, "
        "(SELECT COUNT(*) FROM media_tags) AS tags, "
        "(SELECT COUNT(*) FROM date_overrides WHERE revoked_at IS NULL) AS overrides"
    ).fetchone()
    return dict(row)


# --- сводка (этап 8) --------------------------------------------------------

def dashboard(conn) -> dict:
    """Одно число на вопрос «что уже сделано и что осталось».

    Все величины считаются от одного знаменателя — числа проиндексированных
    файлов, иначе «обработано 40 тысяч» из разных этапов означает разное и
    сравнивать их нельзя.
    """
    row = conn.execute(
        "SELECT "
        "(SELECT COUNT(*) FROM media_files WHERE state = 'indexed') AS indexed, "
        "(SELECT COUNT(*) FROM media_files) AS known, "
        "(SELECT COUNT(*) FROM media_files WHERE state = 'error') AS failed, "
        "(SELECT COUNT(*) FROM media_files WHERE state = 'missing') AS missing, "
        "(SELECT COUNT(*) FROM media_files WHERE state = 'deleted') AS deleted, "
        "(SELECT COUNT(*) FROM media_derivatives) AS thumbnails, "
        "(SELECT COUNT(*) FROM media_derivatives WHERE preview_state = 'deferred') "
        "  AS previews_deferred, "
        "(SELECT COUNT(*) FROM quality_results) AS quality, "
        "(SELECT COUNT(*) FROM quality_face_results) AS quality_faces, "
        "(SELECT COUNT(*) FROM series) AS series, "
        "(SELECT COUNT(*) FROM duplicate_groups) AS duplicate_groups, "
        "(SELECT COUNT(*) FROM duplicate_groups WHERE group_class = 'copy') "
        "  AS duplicate_copies, "
        "(SELECT COUNT(*) FROM face_detections) AS faces, "
        "(SELECT COUNT(DISTINCT media_id) FROM face_detections) AS faces_media, "
        "(SELECT COUNT(*) FROM people) AS people, "
        "(SELECT COUNT(*) FROM face_assignments WHERE status = 'confirmed') "
        "  AS faces_confirmed, "
        "(SELECT COUNT(*) FROM face_suggestions WHERE zone = 'batch') AS faces_batch, "
        "(SELECT COUNT(*) FROM face_suggestions WHERE zone = 'suggested') "
        "  AS faces_suggested, "
        "(SELECT COUNT(*) FROM geo_points) AS gps, "
        "(SELECT COUNT(*) FROM geo_points WHERE source = 'exif') AS gps_native, "
        "(SELECT COUNT(*) FROM geo_points WHERE source = 'legacy-manual') "
        "  AS gps_legacy, "
        "(SELECT COUNT(*) FROM geo_points WHERE source = 'inferred-track') "
        "  AS gps_track, "
        "(SELECT COUNT(*) FROM geo_points WHERE source = 'manual') AS gps_manual, "
        "(SELECT COUNT(*) FROM places WHERE active = 1) AS places, "
        "(SELECT COUNT(*) FROM place_memberships) AS placed, "
        "(SELECT COUNT(*) FROM track_points WHERE duplicate = 0) AS track_points, "
        "(SELECT COUNT(*) FROM track_sources) AS track_sources, "
        "(SELECT COUNT(*) FROM geo_candidates c JOIN media_files f ON f.id=c.media_id "
        "  WHERE c.status='suggested' AND f.state='indexed') "
        "  AS candidates, "
        "(SELECT COUNT(DISTINCT c.group_key) FROM geo_candidates c "
        "  JOIN media_files f ON f.id=c.media_id "
        "  WHERE c.status='suggested' AND f.state='indexed') AS candidate_groups, "
        "(SELECT COUNT(*) FROM file_errors WHERE resolved_at IS NULL) AS errors, "
        "(SELECT COUNT(*) FROM file_errors WHERE resolved_at IS NULL AND transient = 1)"
        "  AS errors_transient, "
        "(SELECT COUNT(*) FROM audit_log) AS decisions").fetchone()
    return dict(row)


def recent_runs(conn, *, limit: int = 8) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT id, stage, model_name AS version, status, started_at, finished_at "
        "FROM analysis_runs ORDER BY id DESC LIMIT ?", (limit,))]


# --- галерея с фильтрами ----------------------------------------------------

GALLERY_JOINS = (
    "LEFT JOIN place_memberships pm ON pm.media_id = f.id "
    "LEFT JOIN geo_points gp ON gp.media_id = f.id ")

FILTER_GPS = {
    "with": "gp.media_id IS NOT NULL",
    "without": "gp.media_id IS NULL",
    "track": "gp.source = 'inferred-track'",
    "legacy": "gp.source = 'legacy-manual'",
}


#: Потолок точного счёта. Выше него страница говорит «более N»: точное число
#: там не меняет ни одного решения человека, а стоит полного прохода по набору.
GALLERY_COUNT_MAX = 10_000


#: Состояния значимости кадра (этап 5). Список повторён строками, а не взят
#: импортом из `significance`: `queries` не знает ни про один модуль обработки,
#: и заводить первую зависимость ради четырёх слов не стоит.
_HAS_CIRCLE = """(
    EXISTS (SELECT 1 FROM face_detections d
            JOIN face_assignments a ON a.face_id = d.id AND a.status = 'confirmed'
            JOIN people p ON p.id = a.person_id AND p.inner_circle = 1
            WHERE d.media_id = f.id)
    OR EXISTS (SELECT 1 FROM face_assignments a
               JOIN people p ON p.id = a.person_id AND p.inner_circle = 1
               WHERE a.media_id = f.id AND a.face_id IS NULL AND a.status = 'confirmed')
)"""
_HAS_FACES = "EXISTS (SELECT 1 FROM face_detections d WHERE d.media_id = f.id)"
_UNDECIDED = """
EXISTS (SELECT 1 FROM face_detections d WHERE d.media_id = f.id
        AND NOT EXISTS (SELECT 1 FROM face_assignments a WHERE a.face_id = d.id
                   AND a.status IN ('confirmed', 'not-in-directory')))
"""
FILTER_SIGNIFICANCE = {
    "has-circle": _HAS_CIRCLE,
    "no-circle": f"NOT {_HAS_CIRCLE} AND {_HAS_FACES} AND NOT {_UNDECIDED}",
    "undecided": f"NOT {_HAS_CIRCLE} AND {_UNDECIDED}",
    "no-faces": f"NOT {_HAS_CIRCLE} AND NOT {_HAS_FACES}",
}


def _gallery_filters(*, year: str | None = None, month: str | None = None,
                     camera: str | None = None, person_id: int | None = None,
                     person_ids: tuple[int, ...] = (),
                     place_id: int | None = None, gps: str | None = None,
                     significance: str | None = None, tag: str | None = None,
                     bbox: tuple[float, float, float, float] | None = None
                     ) -> tuple[list[str], list]:
    """Условия галереи. Общие у выдачи и у счётчика — иначе они разойдутся."""
    conditions: list[str] = []
    params: list = []
    if tag:
        # `EXISTS`, а не соединение с `media_tags`: кадр с двумя тегами иначе
        # пришёл бы в выдачу дважды, а счётчик посчитал бы его два раза.
        conditions.append(
            "EXISTS (SELECT 1 FROM media_tags t WHERE t.media_id = f.id "
            "AND t.tag = ?)")
        params.append(tag)
    if year == "undated":
        conditions.append(f"{EFFECTIVE} IS NULL")
    elif year:
        conditions.append(f"{EFFECTIVE} >= ? AND {EFFECTIVE} < ?")
        params.extend(_date_range(f"{year}-{month}" if month else year))
    if camera:
        conditions.append("mm.camera_model = ?")
        params.append(camera)
    if place_id:
        conditions.append("pm.place_id = ?")
        params.append(place_id)
    if gps in FILTER_GPS:
        conditions.append(FILTER_GPS[gps])
    if bbox:
        # Прямоугольник, выделенный на карте. Смысл ровно тот же, что у карты, и
        # разбор долготы общий: иначе выделение через 180-й меридиан показывало
        # бы на карте точки, а в галерее — пустую страницу.
        condition, window = _bbox_window(*bbox)
        conditions.append(condition)
        params += window
    people = dict.fromkeys((*person_ids, person_id) if person_id else person_ids)
    for selected in people:
        conditions.append(
            "EXISTS (SELECT 1 FROM face_assignments a WHERE a.media_id = f.id "
            "AND a.person_id = ? AND a.status = 'confirmed')")
        params.append(selected)
    if significance in FILTER_SIGNIFICANCE:
        conditions.append(FILTER_SIGNIFICANCE[significance])
    return conditions, params


def gallery(conn, *, sort: str = SORT_TIME, limit: int = 200, offset: int = 0,
            cursor=None, reverse: bool = False, **filters) -> list[dict]:
    """Галерея по фильтрам. Человек и место передаются идентификаторами.

    Именами они не передаются намеренно: имя человека в адресной строке
    оседает в истории браузера и в заголовке `Referer` (раздел «Этап 8» плана).
    """
    conditions, params = _gallery_filters(**filters)
    if filters.get("bbox"):
        # У карты есть собственное сужение по пространственному индексу.
        query = BRIEF
    else:
        index = "idx_media_indexed_score" if sort == SORT_BLUR else "idx_media_indexed_date"
        query = _indexed_brief(index)
    query = query.replace("WHERE f.state", GALLERY_JOINS + "WHERE f.state")
    if conditions:
        query += " AND " + " AND ".join(conditions)
    window, values = _cursor_condition(
        SHARPNESS if sort == SORT_BLUR else EFFECTIVE, "f.id", cursor,
        reverse=reverse, nulls_last=sort == SORT_BLUR)
    return [dict(row) for row in conn.execute(
        f"{query}{window} {order_by(sort, reverse=reverse)} LIMIT ? OFFSET ?",
        (*params, *values, limit, offset))]


def gallery_count(conn, *, limit: int = GALLERY_COUNT_MAX, **filters) -> dict:
    """Сколько снимков под фильтром. Возвращает число и признак усечения.

    Считается **отдельным запросом без выдачи**: прежняя реализация строила до
    десяти тысяч полных строк галереи вместе с тремя коррелированными
    подзапросами о серии на каждую и отбрасывала их, оставив себе `len()`.
    На реальном архиве это стоило 0.52–0.56 с при 0.27–0.33 с у самой страницы,
    то есть счётчик был дороже того, что человек видит.

    Потолок сохранён: он существует не ради скорости, а ради смысла — разница
    между «12 400» и «более 10 000» ни на одно решение не влияет.
    """
    conditions, params = _gallery_filters(**{
        key: value for key, value in filters.items()
        if key in ("year", "month", "camera", "person_id", "person_ids",
                   "place_id", "gps", "significance", "tag", "bbox")})
    where = (" AND " + " AND ".join(conditions)) if conditions else ""
    # Подсчёт идёт по подзапросу с LIMIT: без него потолок пришлось бы
    # проверять уже после полного прохода, то есть заплатив ровно за то, от
    # чего он защищает.
    query = ("SELECT COUNT(*) AS n FROM (SELECT 1 FROM media_files f "
             "LEFT JOIN media_metadata mm ON mm.media_id = f.id "
             + GALLERY_JOINS + "WHERE f.state = 'indexed'" + where
             + " LIMIT ?)")
    total = conn.execute(query, [*params, limit + 1]).fetchone()["n"]
    return {"total": min(total, limit), "truncated": total > limit}


# --- очередь резкости -------------------------------------------------------

def blur_queue(conn, *, limit: int = 120, offset: int = 0,
               cursor=None, reverse: bool = False) -> list[dict]:
    """Кадры, начиная с наименее резких.

    Свёртка серий здесь не применяется: смысл очереди — увидеть плохие кадры, а
    свёртка показывает у серии только лучший, то есть самый резкий.
    """
    window, values = _cursor_condition(SHARPNESS, "f.id", cursor, reverse=reverse)
    direction = " DESC" if reverse else ""
    query = _indexed_brief("idx_media_indexed_blur")
    return [dict(row) for row in conn.execute(
        f"{query} AND {SHARPNESS} IS NOT NULL{window} "
        f"ORDER BY {SHARPNESS}{direction}, f.id{direction} LIMIT ? OFFSET ?",
        (*values, limit, offset))]


def blur_count(conn) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM media_files f "
        f"WHERE f.state = 'indexed' AND {SHARPNESS} IS NOT NULL").fetchone()[0]


def series_list(conn, *, limit: int = 100) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT s.id, s.member_count, s.camera_model, s.started_at, s.best_media_id, "
        "s.best_source, md.cache_key FROM series s "
        "LEFT JOIN media_derivatives md ON md.media_id = s.best_media_id "
        "ORDER BY s.member_count DESC, s.id LIMIT ?", (limit,))]


# --- места ------------------------------------------------------------------

def gps_zone_of(conn, location: dict | None):
    """Чувствительная геозона, накрывающая точку кадра, либо `None`.

    Возвращается сама зона, а не признак: на карточке нужно и название, и
    политика — «координата скрыта» без «какой зоной» человек не сопоставит с
    тем, что сам же завёл.
    """
    from ..geo import zones as zones_mod  # noqa: PLC0415 — geo тянет геометрию

    if not location:
        return None
    return zones_mod.zone_for(zones_mod.load(conn), location.get("latitude"),
                              location.get("longitude"))


def places(conn, *, include_merged: bool = False) -> list[dict]:
    from ..geo import places as places_mod  # noqa: PLC0415

    return places_mod.list_places(conn, include_merged=include_merged)


def place(conn, place_id: int) -> dict | None:
    row = conn.execute(
        "SELECT id, name, name_source, kind, center_lat, center_lon, radius_m, "
        "exclude_from_clustering, country, region, city, geocode_distance_m, "
        "geocode_dataset, member_count, active, merged_into, created_at, updated_at "
        "FROM places WHERE id = ?", (place_id,)).fetchone()
    return dict(row) if row else None


def media_of_place(conn, place_id: int, *, limit: int = 200) -> list[dict]:
    query = BRIEF.replace(
        "WHERE f.state",
        "JOIN place_memberships pm ON pm.media_id = f.id WHERE f.state")
    return [dict(row) for row in conn.execute(
        f"{query} AND pm.place_id = ? {order_by(SORT_TIME)} LIMIT ?",
        (place_id, limit))]


def without_gps(conn, *, limit: int = 200, offset: int = 0) -> list[dict]:
    query = BRIEF.replace(
        "WHERE f.state", "LEFT JOIN geo_points gp ON gp.media_id = f.id WHERE f.state")
    return [dict(row) for row in conn.execute(
        f"{query} AND gp.media_id IS NULL {order_by(SORT_TIME)} LIMIT ? OFFSET ?",
        (limit, offset))]


def without_gps_by_year(conn) -> list[dict]:
    return [dict(row) for row in conn.execute(
        f"SELECT substr({EFFECTIVE}, 1, 4) AS year, COUNT(*) AS files, "
        "SUM(CASE WHEN c.media_id IS NOT NULL THEN 1 ELSE 0 END) AS candidates "
        + SOURCE.replace("WHERE f.state",
                         "LEFT JOIN geo_points gp ON gp.media_id = f.id "
                         "LEFT JOIN geo_candidates c ON c.media_id = f.id "
                         "  AND c.status = 'suggested' WHERE f.state")
        + " AND gp.media_id IS NULL GROUP BY year ORDER BY year")]


# --- карта ------------------------------------------------------------------

# Потолок числа фигур в ответе. 20 120 точек, отданные браузеру целиком, — это
# полтора мегабайта JSON на каждое движение карты и заметная пауза отрисовки на
# каждом; при двух архивах и полном мире это перестаёт быть терпимым совсем.
MAP_MAX_FEATURES = 2000

# Ячеек сетки на тайл по каждой стороне. Восемь означает клетку в 32 экранных
# пикселя: кружки соседних клеток различимы глазом и не сливаются в кашу.
MAP_CELLS_PER_TILE = 8

MAP_MAX_ZOOM = 19


def map_cell_degrees(zoom: int) -> float:
    """Сторона ячейки группировки в градусах.

    Сетка привязана к зуму, а не к плотности точек: при постоянном шаге масштаб
    менял бы только вид, но не число фигур в ответе, и на весь мир по-прежнему
    приезжали бы все двадцать тысяч.
    """
    level = max(0, min(MAP_MAX_ZOOM, int(zoom)))
    return 360.0 / ((1 << level) * MAP_CELLS_PER_TILE)


def _longitude_window(west: float, east: float) -> tuple[str, list]:
    """Условие по долготе с учётом перехода через 180-й меридиан.

    Карта, прокрученная за антимеридиан, отдаёт границы, у которых запад больше
    востока. Наивное `BETWEEN` вернуло бы там пустой ответ — то есть «в этой
    области фотографий нет» вместо «область пересекает шов».
    """
    if east - west >= 360.0:
        return "1", []
    west = ((west + 180.0) % 360.0) - 180.0
    east = ((east + 180.0) % 360.0) - 180.0
    if west <= east:
        return "gp.longitude BETWEEN ? AND ?", [west, east]
    return "(gp.longitude >= ? OR gp.longitude <= ?)", [west, east]


def _bbox_window(west: float, south: float, east: float, north: float) -> tuple[str, list]:
    condition, longitude = _longitude_window(west, east)
    lower = max(-90.0, min(south, north))
    upper = min(90.0, max(south, north))
    scan = "SELECT media_id FROM geo_points_rtree WHERE max_lat >= ? AND min_lat <= ?"
    if not longitude:
        candidates, index_params = scan, [lower, upper]
    elif "BETWEEN" in condition:
        candidates = scan + " AND max_lon >= ? AND min_lon <= ?"
        index_params = [lower, upper, *longitude]
    else:
        candidates = (scan + " AND max_lon >= ? UNION ALL "
                      + scan + " AND min_lon <= ?")
        index_params = [lower, upper, longitude[0], lower, upper, longitude[1]]
    # R*Tree rounds endpoints outward. Apply the exact predicate to the
    # original coordinates after the index has preselected the candidates.
    return (f"(f.id IN ({candidates}) AND gp.latitude BETWEEN ? AND ? AND {condition})",
            [*index_params, lower, upper, *longitude])


def map_points(conn, *, west: float, south: float, east: float, north: float,
               zoom: int, year: str | None = None, person_id: int | None = None,
               person_ids: tuple[int, ...] = (), month: str | None = None,
               camera: str | None = None,
               place_id: int | None = None, gps: str | None = None,
               significance: str | None = None, tag: str | None = None,
               limit: int = MAP_MAX_FEATURES) -> dict:
    """Точки съёмки в окне карты, сгруппированные сеткой от зума.

    Группировка серверная и в SQL. `Leaflet.markercluster` считает то же самое в
    браузере, но для этого ему нужно прислать все точки — то есть ровно то, чего
    группировка и должна избежать, — и он не знает про фильтры, которые здесь
    уже написаны.
    """
    step = map_cell_degrees(zoom)
    condition, params = _bbox_window(west, south, east, north)
    conditions = [condition]

    joins = ""
    if place_id:
        joins += "JOIN place_memberships pm ON pm.media_id = f.id "
    if camera:
        joins += "JOIN media_metadata mm ON mm.media_id = f.id "
    selection, selection_params = _gallery_filters(
        year=year, month=month, camera=camera, person_id=person_id, person_ids=person_ids,
        place_id=place_id, gps=gps,
        significance=significance, tag=tag)
    conditions += selection
    params += selection_params

    rows = list(conn.execute(
        "SELECT COUNT(*) AS n, AVG(gp.latitude) AS lat, AVG(gp.longitude) AS lon, "
        "MIN(f.id) AS media_id "
        "FROM geo_points gp JOIN media_files f ON f.id = gp.media_id "
        + joins + "WHERE f.state = 'indexed' AND " + " AND ".join(conditions) +
        " GROUP BY CAST((gp.latitude + 90.0) / ? AS INTEGER), "
        "CAST((gp.longitude + 180.0) / ? AS INTEGER) "
        "ORDER BY n DESC, media_id LIMIT ?",
        [*params, step, step, limit + 1]))

    truncated = len(rows) > limit
    cells = [dict(row) for row in rows[:limit]]
    return {
        "cells": cells,
        "photos": sum(cell["n"] for cell in cells),
        # Усечение называется вслух: молчаливое «показано 2000 из скольких-то»
        # читалось бы как «это всё, что здесь есть».
        "truncated": truncated,
        "cell_degrees": step,
    }


def map_bounds(conn) -> dict | None:
    """Охват всех точек архива: куда открывать карту в первый раз."""
    row = conn.execute(
        "SELECT COUNT(*) AS n, MIN(gp.latitude) AS south, MAX(gp.latitude) AS north, "
        "MIN(gp.longitude) AS west, MAX(gp.longitude) AS east "
        "FROM geo_points gp JOIN media_files f ON f.id = gp.media_id "
        "WHERE f.state = 'indexed'").fetchone()
    return dict(row) if row and row["n"] else None


# --- ошибки и история -------------------------------------------------------

def error_summary(conn) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT stage, category, transient, COUNT(*) AS files FROM file_errors "
        "WHERE resolved_at IS NULL GROUP BY stage, category, transient "
        "ORDER BY files DESC")]


def error_list(conn, *, category: str | None = None, limit: int = 100) -> list[dict]:
    query = ("SELECT id, media_id, rel_path, stage, category, transient, attempts, "
             "message, first_seen_at, last_seen_at FROM file_errors "
             "WHERE resolved_at IS NULL")
    params: list = []
    if category:
        query += " AND category = ?"
        params.append(category)
    params.append(limit)
    return [dict(row) for row in conn.execute(
        query + " ORDER BY last_seen_at DESC LIMIT ?", params)]


def history(conn, *, limit: int = 200, offset: int = 0,
            cursor: int | None = None, reverse: bool = False) -> list[dict]:
    """История ручных решений. Имена подставляются здесь, а не хранятся в журнале."""
    where = ("WHERE a.id > ? " if reverse else "WHERE a.id < ? ") if cursor is not None else ""
    order = "ASC" if reverse else "DESC"
    params = [] if cursor is None else [cursor]
    return [dict(row) for row in conn.execute(
        "SELECT a.id, a.action, a.object_type, a.object_id, a.old_value, a.new_value, "
        "a.author, a.created_at, a.batch_id, pe.name AS person_name, "
        "pl.name AS place_name, f.rel_path "
        "FROM audit_log a "
        "LEFT JOIN people pe ON a.object_type = 'person' AND pe.id = a.object_id "
        "LEFT JOIN places pl ON a.object_type = 'place' AND pl.id = a.object_id "
        "LEFT JOIN media_files f ON a.object_type = 'media' AND f.id = a.object_id "
        f"{where}ORDER BY a.id {order} LIMIT ? OFFSET ?", (*params, limit, offset))]


# --- кандидаты координат (этап 7б) ------------------------------------------

def candidate_groups(conn, *, limit: int = 200) -> list[dict]:
    from ..geo import candidates as candidates_mod  # noqa: PLC0415

    return candidates_mod.groups(conn, limit=limit)


CANDIDATE_PAGE = 300


def candidate_map(conn, group_key: str, *, status: str | None = None,
                  limit: int = CANDIDATE_PAGE, offset: int = 0) -> dict:
    """Съёмка на карте: предложенные точки с кругом и опорные точки трека.

    Круг радиусом `uncertainty_m` — не украшение. Кандидат сейчас показан пятью
    знаками после запятой, и это выглядит как измерение; круг в двести метров
    рядом с той же цифрой возвращает ей её настоящий смысл. Опорные точки трека
    показываются отдельным знаком: между ними координата **вычислена**, а не
    наблюдена, и видеть, насколько далеко они друг от друга, важнее любого числа.
    """
    status_filter = "" if status is None else " AND c.status = ?"
    parameters = [group_key] if status is None else [group_key, status]
    frames = [dict(row) for row in conn.execute(
        "SELECT c.media_id, c.latitude, c.longitude, c.uncertainty_m, c.gap_seconds, "
        "c.method, c.before_point_id, c.after_point_id, f.rel_path, "
        "f.effective_at AS taken_at "
        "FROM geo_candidates c JOIN media_files f ON f.id = c.media_id "
        "WHERE c.group_key = ? AND f.state='indexed'" + status_filter
        + " ORDER BY taken_at, c.media_id LIMIT ? OFFSET ?",
        (*parameters, limit, offset))]

    anchor_ids: dict[int, str] = {}
    for frame in frames:
        for column, role in (("before_point_id", "before"), ("after_point_id", "after")):
            if frame[column] is not None:
                anchor_ids.setdefault(frame[column], role)

    anchors: list[dict] = []
    if anchor_ids:
        placeholders = ",".join("?" * len(anchor_ids))
        anchors = [dict(row) for row in conn.execute(
            f"SELECT id, ts_utc, latitude, longitude, accuracy_m, speed_kph "
            f"FROM track_points WHERE id IN ({placeholders}) ORDER BY ts_utc",
            list(anchor_ids))]
        for anchor in anchors:
            anchor["role"] = anchor_ids[anchor["id"]]
    return {"frames": frames, "anchors": anchors}


def track_sources(conn) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT code, kind, device, owner, priority, points, duplicates, first_ts, "
        "last_ts, offset_seconds, imported_at FROM track_sources "
        "ORDER BY priority, code")]


def time_offsets(conn, *, limit: int = 200) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT id, scope_type, scope_value, camera_model, shoot_day, seconds, "
        "method, fit_quality, samples, spread_seconds, created_at "
        "FROM geo_time_offsets WHERE revoked_at IS NULL "
        "ORDER BY shoot_day, scope_value LIMIT ?", (limit,))]
