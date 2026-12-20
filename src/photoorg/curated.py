r"""Курируемое событие: граница, проведённая человеком поверх папок.

Событие до сих пор наследовало границу от папки или дня, и это верно ровно до
первой поездки, снятой на два аппарата: тогда одна поездка лежит в двух папках,
а длинная папка «2019» содержит десяток независимых эпизодов.

Переименование каталогов этой задачи не решает. Архив синхронизируется на девять
устройств, и переименование выглядит для синхронизаторов удалением с
последующим созданием — то есть самой опасной операцией ради самой безобидной
цели.

Три решения, каждое против очевидной альтернативы.

**Состав хранится ключами папок, а не списком кадров.** Список кадров точнее, но
кадр, добавленный в ту же папку завтрашним сканом, в него бы не попал, и
курируемое событие начало бы отставать от архива с первого импорта.

**Границ система не предлагает.** Автоматическое «похоже, это одна поездка»
здесь заманчиво и неверно: сливать чужие эпизоды дешевле, чем потом их
разделять, а объяснение границы человек пишет сам — оно и есть то новое, чего
нет в папках.

**Вычисленные группы остаются происхождением.** Курируемое событие ничего не
переносит и не переименовывает; страницы, у которых оно есть, показывают его, а
у которых нет — прежнюю папку.

**Папка принадлежит не более чем одному событию.** Схема этого не запрещает
(первичный ключ у состава — пара «событие, папка»), и пока запрета не было в
коде, `event_of_folder` возвращал первое попавшееся из нескольких: страница
кадра показывала одно событие, страница события — другой состав, и объяснить
это человеку было нечем. Запрет стоит здесь, а не в схеме, потому что уникальный
индекс поверх уже существующих данных превратил бы старое двойное членство в
отказ миграции — то есть в неработающее приложение вместо объяснимой ошибки.

Запрет распространяется и на вложенность. Состав события считается по префиксу
пути, поэтому `trip` и `trip\day1` — не две разные папки, а одна и её часть:
проверка на точное равенство пропускала такой набор, и один кадр оказывался в
двух событиях сразу (воспроизведение 2026-08-09).
"""

from __future__ import annotations

from .db import utcnow
from .review import AUTHOR, ReviewError, audit, folder_key

#: Меньше двух папок — это папка, а не курируемое событие. Слой заводится ради
#: границы, которой в дереве каталогов нет; событие из одной папки такой границы
#: не задаёт и только удваивает список.
MIN_MEMBERS = 2


def create(conn, title: str, folders, *, reason: str | None = None,
           author: str = AUTHOR) -> int:
    """Заводит курируемое событие. Вызывающий держит транзакцию."""
    text = (title or "").strip()
    if not text:
        raise ReviewError("у курируемого события обязано быть название: без "
                          "него список через год не читается")
    keys: list[tuple[str, str]] = []
    seen: set[str] = set()
    for folder in folders:
        rel_dir = (folder or "").replace("/", "\\").strip("\\")
        key = folder_key(rel_dir)
        if not key or key in seen:
            continue
        seen.add(key)
        keys.append((key, rel_dir))
    if len(keys) < MIN_MEMBERS:
        raise ReviewError(
            f"курируемое событие собирается минимум из {MIN_MEMBERS} папок: "
            "событие из одной — это и есть папка, и слой ей ничего не добавляет")

    nested = _nested_pair([key for key, _ in keys])
    if nested is not None:
        outer, inner = nested
        raise ReviewError(
            f"папки {outer} и {inner} вложены одна в другую. Состав события "
            "считается по префиксу пути, поэтому такой набор дважды включил бы "
            "одни и те же кадры, и владелец папки перестал бы определяться "
            "однозначно. Оставьте одну из них.")

    taken = _taken_folders(conn, [key for key, _ in keys])
    if taken:
        first = taken[0]
        raise ReviewError(
            f"папка {first['rel_dir']} пересекается с событием "
            f"«{first['title']}» (всего пересечений: {len(taken)}). Папка "
            "принадлежит одному событию: иначе страница кадра и страница "
            "события показывали бы разные границы. Уберите её из прежнего "
            "события или выберите другую.")

    now = utcnow()
    cursor = conn.execute(
        "INSERT INTO curated_events (title, reason, author, created_at, "
        "updated_at) VALUES (?,?,?,?,?)", (text, reason, author, now, now))
    event_id = int(cursor.lastrowid)
    conn.executemany(
        "INSERT INTO curated_event_members (event_id, rel_dir_key, rel_dir, "
        "position) VALUES (?,?,?,?)",
        [(event_id, key, rel_dir, position)
         for position, (key, rel_dir) in enumerate(keys)])
    audit(conn, action="curated-create", object_type="curated_event",
          object_id=event_id, old_value=None,
          new_value=f"{text}: {len(keys)} папок", batch_id=None,
          author=author)
    return event_id


def _nested_pair(keys: list[str]) -> tuple[str, str] | None:
    """Первая пара «предок — потомок» внутри одного набора. `None` — таких нет."""
    ordered = sorted(keys)
    for position, outer in enumerate(ordered):
        for inner in ordered[position + 1:]:
            if not inner.startswith(outer):
                break
            return outer, inner
    return None


def _taken_folders(conn, keys: list[str]) -> list[dict]:
    """Папки существующих событий, пересекающиеся с этими.

    Пересечение — это отношение предок/потомок, а не равенство. Пока сравнивалось
    равенство, `trip\\` и `trip\\day1\\` расходились по разным событиям, хотя
    состав считается по префиксу и обе включали одни и те же кадры: страница
    кадра показывала одно событие, страница события — другой состав
    (воспроизведение 2026-08-09).

    Сравнение через `substr`, а не `LIKE`: в имени папки законны и `%`, и `_`, а
    для `LIKE` это подстановочные знаки — проверка молча ловила бы чужие папки.
    """
    parts = " OR ".join(
        "substr(?, 1, LENGTH(m.rel_dir_key)) = m.rel_dir_key "
        "OR substr(m.rel_dir_key, 1, ?) = ?" for _ in keys)
    params: list = []
    for key in keys:
        params += [key, len(key), key]
    return [dict(row) for row in conn.execute(
        f"SELECT m.rel_dir, e.title FROM curated_event_members m "
        f"JOIN curated_events e ON e.id = m.event_id "
        f"WHERE {parts} ORDER BY e.id", params)]


def drop(conn, event_id: int, *, author: str = AUTHOR) -> bool:
    """Убирает курируемое событие. Кадры и папки не трогаются вовсе."""
    row = conn.execute("SELECT title FROM curated_events WHERE id = ?",
                       (event_id,)).fetchone()
    if row is None:
        return False
    conn.execute("DELETE FROM curated_events WHERE id = ?", (event_id,))
    audit(conn, action="curated-drop", object_type="curated_event",
          object_id=event_id, old_value=row["title"], new_value=None, batch_id=None,
          author=author)
    return True


LIST = """
SELECT e.id, e.title, e.reason, e.author, e.created_at,
       (SELECT COUNT(*) FROM curated_event_members m
         WHERE m.event_id = e.id) AS folders
FROM curated_events e
ORDER BY e.created_at DESC, e.id DESC
"""


def events(conn) -> list[dict]:
    return [dict(row) for row in conn.execute(LIST)]


def event(conn, event_id: int) -> dict | None:
    row = conn.execute(
        "SELECT id, title, reason, author, created_at FROM curated_events "
        "WHERE id = ?", (event_id,)).fetchone()
    if row is None:
        return None
    found = dict(row)
    found["members"] = [dict(item) for item in conn.execute(
        "SELECT rel_dir, rel_dir_key, position FROM curated_event_members "
        "WHERE event_id = ? ORDER BY position", (event_id,))]
    return found


MEDIA = """
SELECT f.id, f.rel_path, md.cache_key, ed.effective_at AS taken_at
FROM media_files f
LEFT JOIN media_effective_dates ed ON ed.media_id = f.id
LEFT JOIN media_derivatives md ON md.media_id = f.id
WHERE f.state = 'indexed' AND ({condition})
ORDER BY ed.effective_at IS NULL, ed.effective_at, f.id
LIMIT ?
"""


def media_of(conn, event_id: int, *, limit: int = 500) -> list[dict]:
    """Кадры события: всё, что лежит в его папках **сейчас**.

    Состав считается по префиксу пути, а не по сохранённому списку кадров —
    новый кадр в той же папке попадает в событие сам. Ключ папки заканчивается
    разделителем, поэтому событие для `trip` не захватывает `trip2`.

    Дата для членства не требуется: событие — это граница поверх папок, а не
    интервал времени. Недатированные кадры (сканы, кадры без EXIF) в нём остаются
    — именно они чаще всего и есть то, ради чего человек границу проводит, — и
    идут в конце списка, а не растворяются в его начале. Держит их не LEFT JOIN:
    в представлении `media_effective_dates` строка есть у каждого кадра, а
    неизвестная дата — это `effective_at IS NULL`, так что и INNER JOIN не
    отсекал бы ничего (проверено на настоящей схеме, FINDINGS-archive 2026-09-20).
    """
    found = event(conn, event_id)
    if not found or not found["members"]:
        return []
    parts, params = [], []
    for member in found["members"]:
        parts.append("substr(f.rel_path_key, 1, ?) = ?")
        params += [len(member["rel_dir_key"]), member["rel_dir_key"]]
    params.append(limit)
    return [dict(row) for row in conn.execute(
        MEDIA.format(condition=" OR ".join(parts)), params)]


def event_of_folder(conn, rel_dir: str) -> dict | None:
    """Курируемое событие, в которое входит эта папка. `None` — не входит.

    Нужно страницам события и кадра: там, где курируемый слой есть, показывается
    он, где нет — прежняя папка. Молчаливое переключение без этого запроса
    означало бы, что человек не видит, какой слой перед ним.

    Входит — это то же отношение, по которому `media_of` собирает кадры: ключ
    члена — префикс ключа папки. Пока сравнивалось равенство, для `trip\\day1`
    ответ был «не входит», хотя её кадры событие включало (FINDINGS,
    2026-10-25). Сравнение через `substr`, а не `LIKE` — по той же причине, что
    в `_taken_folders`.

    Событие здесь одно, потому что двойного членства не создаёт `create`. Для
    записей, заведённых до этого запрета, берётся самое раннее — детерминированно
    и объяснимо, а не «какое вернула база».
    """
    row = conn.execute(
        "SELECT e.id, e.title FROM curated_event_members m "
        "JOIN curated_events e ON e.id = m.event_id "
        "WHERE substr(?, 1, LENGTH(m.rel_dir_key)) = m.rel_dir_key "
        "ORDER BY e.id LIMIT 1",
        (folder_key(rel_dir),)).fetchone()
    return dict(row) if row else None
