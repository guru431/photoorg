r"""Поиск: текст пути (этап 3б) и сопоставление запроса с сущностями архива.

Индекс перестраивается целиком, а не поддерживается триггерами на
`media_files`. Причина в цене: скан пишет десятки тысяч строк, и триггер брал бы
плату с каждой ради операции, которая выполняется несколько раз за сессию.
Полная перестройка на 47 814 путях занимает доли секунды.

Индекс — производное: его отсутствие означает пустой результат поиска, а не
потерю данных, поэтому при занятой базе перестройка молча пропускается.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3

from . import db
from .db import utcnow

STATE_KEY = "search.rebuilt_at"
EVENTS_STATE_KEY = "search.event_names"
RESULT_LIMIT = 200

_TERM_RE = re.compile(r"[^\w\-]+", re.UNICODE)


def directory_of(rel_path: str) -> str:
    head, _, tail = rel_path.replace("/", "\\").rpartition("\\")
    return head if tail else rel_path


def indexed_count(conn) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM media_files "
                        "WHERE state = 'indexed'").fetchone()["n"]


def tokens_count(conn) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM path_tokens").fetchone()["n"]


# Пара «файл — путь» из индекса, которой нет среди проиндексированных файлов.
# Одних счётчиков мало: сканер ключует строку по пути, и переименованная папка
# даёт столько же новых строк `indexed`, сколько старых ушло в `missing`. Числа
# сходились, а индекс хранил прежние пути — по новому имени папки поиск не
# находил ничего (FINDINGS, 2026-09-26). При равных счётчиках и индексе без
# повторов (`rebuild` пишет строку на файл) пустая разность означает равенство.
_STALE_QUERY = """
SELECT EXISTS (
    SELECT media_id, path FROM path_tokens
    EXCEPT SELECT id, rel_path FROM media_files WHERE state = 'indexed'
) AS stale
"""


def in_sync(conn) -> bool:
    """Индекс описывает текущие пути и названия событий."""
    if tokens_count(conn) != indexed_count(conn):
        return False
    state = conn.execute("SELECT value FROM app_state WHERE key = ?",
                         (EVENTS_STATE_KEY,)).fetchone()
    if state is None or state["value"] != _event_digest(_event_names(conn)):
        return False
    return not conn.execute(_STALE_QUERY).fetchone()["stale"]


def _event_names(conn) -> dict[str, str]:
    return {row["rel_dir_key"]: row["name"] for row in
            conn.execute("SELECT rel_dir_key, name FROM events")}


def _event_digest(events: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(events, sort_keys=True).encode()).hexdigest()


def rebuild(conn) -> int:
    """Полная перестройка индекса. Требует права записи."""
    events = _event_names(conn)

    conn.execute("DELETE FROM path_tokens")
    rows = conn.execute("SELECT id, rel_path FROM media_files WHERE state = 'indexed'")
    payload = []
    for row in rows:
        rel_dir = directory_of(row["rel_path"])
        key = rel_dir.strip("\\").lower()
        name = events.get(f"{key}\\", "") if key else ""
        payload.append((row["rel_path"], name, row["id"]))

    conn.executemany("INSERT INTO path_tokens (path, event, media_id) VALUES (?,?,?)",
                     payload)
    now = utcnow()
    conn.executemany("INSERT INTO app_state (key, value, updated_at) VALUES (?,?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                     "updated_at = excluded.updated_at",
                     [(STATE_KEY, str(len(payload)), now),
                      (EVENTS_STATE_KEY, _event_digest(events), now)])
    return len(payload)


def ensure(conn, *, force: bool = False) -> int:
    """Перестраивает индекс, если он разошёлся с индексом файлов.

    Занятая база — не отказ: интерфейс обязан открываться и во время скана,
    просто поиск в этот момент отстаёт.
    """
    if not force and in_sync(conn):
        return 0
    try:
        conn.execute("BEGIN IMMEDIATE")
        count = rebuild(conn)
        conn.commit()
        return count
    except sqlite3.OperationalError as exc:
        conn.rollback()
        if not db.is_busy(exc):
            raise
        return 0


def match_expression(query: str) -> str | None:
    """Строка человека → выражение FTS5 с префиксным совпадением каждого слова.

    Кавычки вокруг слова обязательны: без них ввод вида `NOT` или `2020-05`
    разобрался бы как оператор языка запросов, а не как искомый текст.
    """
    terms = [term for term in _TERM_RE.split(query or "") if term]
    if not terms:
        return None
    return " ".join('"{}" *'.format(term.replace('"', '""')) for term in terms)


# --- сущности ---------------------------------------------------------------
#
# FTS-индекс знает только путь, название события и `media_id`, поэтому запрос
# «Крым 2019» или имя человека давал пустую страницу — при том, что места,
# действующие даты, подтверждённые люди и теги в базе есть и уже питают фильтры
# галереи. Здесь запрос сопоставляется с этими сущностями, а ссылки строятся на
# готовые фильтры **по идентификаторам**: имя человека в адресной строке оседает
# в истории браузера и в `Referer` (IDEAS, 2026-08-09).
#
# Совпадение по подстроке, а не полнотекстовое: сущностей единицы и десятки,
# отдельный индекс ради них был бы дороже самого прохода.

ENTITY_LIMIT = 8

_YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")

# Совпадение подстроки считается на стороне Python, а не запросом с `LIKE`.
# Причина не в удобстве: `LIKE` и `lower()` в SQLite без ICU знают только ASCII,
# то есть на архиве, где всё названо по-русски, «Анна» не нашла бы «анна» —
# ровно там, где поиск и нужен. Таблицы здесь маленькие (люди — единицы, места и
# теги — десятки, события — только переименованные папки), и полный проход по
# ним дешевле любой попытки научить SQLite регистру кириллицы.
PERSON_QUERY = """
SELECT p.id, p.name,
       (SELECT COUNT(DISTINCT a.media_id) FROM face_assignments a
        JOIN media_files f ON f.id = a.media_id AND f.state = 'indexed'
        WHERE a.person_id = p.id AND a.status = 'confirmed') AS files
FROM people p WHERE p.active = 1 ORDER BY p.name
"""

PLACE_QUERY = """
SELECT id, name, COALESCE(city, '') AS city, member_count AS files FROM places
WHERE active = 1 ORDER BY member_count DESC, name
"""

TAG_QUERY = """
SELECT t.tag, COUNT(*) AS files FROM media_tags t
JOIN media_files f ON f.id = t.media_id AND f.state = 'indexed'
GROUP BY t.tag ORDER BY files DESC, t.tag
"""

EVENT_QUERY = "SELECT rel_dir, name FROM events ORDER BY name"


def entity_key(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def resolve_tag(conn, key: str) -> str | None:
    return next((row["tag"] for row in conn.execute("SELECT DISTINCT tag FROM media_tags")
                 if entity_key(row["tag"]) == key), None)


def resolve_event(conn, key: str) -> str | None:
    return next((row["rel_dir"] for row in conn.execute(EVENT_QUERY)
                 if entity_key(row["rel_dir"]) == key), None)

YEAR_QUERY = """
SELECT COUNT(*) AS files FROM media_effective_dates ed
JOIN media_files f ON f.id = ed.media_id AND f.state = 'indexed'
WHERE substr(ed.effective_at, 1, 4) = ?
"""


def terms_of(query: str) -> list[str]:
    return [term for term in _TERM_RE.split(query or "") if term]


def entities(conn, query: str, *, limit: int = ENTITY_LIMIT) -> list[dict]:
    """Что из запроса похоже на человека, место, тег, событие или год.

    Возвращает подсказки в порядке «сначала точнее»: составная (несколько
    сущностей сразу), затем одиночные. У каждой — `target` (куда ведёт) и
    `params` (готовый набор параметров фильтра), а не собранный адрес: строить
    адреса — дело маршрутов, они знают про префикс архива и обратный прокси.

    Пустой ответ здесь ничего не ломает: выдача по путям остаётся прежней.
    """
    terms = terms_of(query)
    if not terms:
        return []

    found: list[dict] = []
    years: list[str] = []
    for term in terms:
        if not _YEAR_RE.match(term) or term in years:
            continue
        files = conn.execute(YEAR_QUERY, (term,)).fetchone()["files"]
        if files:
            years.append(term)
            found.append({"kind": "year", "label": term, "files": files,
                          "target": "gallery", "params": {"year": term}})

    # Слова-годы во второй раз не ищутся: «2019» совпало бы с папкой каждого
    # снимка того года и вытеснило бы настоящие сущности из короткого списка.
    words = [term.casefold() for term in terms if term not in years]
    if not words:
        return found[:limit]

    def hit(*values: str) -> bool:
        return any(word in (value or "").casefold()
                   for value in values for word in words)

    for row in conn.execute(PERSON_QUERY):
        if hit(row["name"]):
            found.append({"kind": "person", "label": row["name"],
                          "files": row["files"], "target": "gallery",
                          "params": {"person": row["id"]}})
    for row in conn.execute(PLACE_QUERY):
        if hit(row["name"], row["city"]):
            found.append({"kind": "place", "label": row["name"],
                          "files": row["files"], "target": "gallery",
                          "params": {"place": row["id"]}})
    for row in conn.execute(TAG_QUERY):
        if hit(row["tag"]):
            found.append({"kind": "tag", "label": row["tag"],
                          "files": row["files"], "target": "gallery",
                          "params": {"tag": row["tag"]}})
    for row in conn.execute(EVENT_QUERY):
        if hit(row["name"]):
            found.append({"kind": "event", "label": row["name"], "files": None,
                          "target": "event", "params": {"dir": row["rel_dir"]}})

    unique: list[dict] = []
    seen: set[tuple] = set()
    for item in found:
        key = (item["kind"], tuple(sorted(item["params"].items())))
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return _with_combination(unique)[:limit]


def _with_combination(items: list[dict]) -> list[dict]:
    """Добавляет составную подсказку, когда сущности разных родов совпали по одной.

    Ровно ради запроса вида «Крым 2019»: фильтры галереи складываются по «и», и
    человек, назвавший место и год, просил именно их пересечение. Составная
    подсказка появляется только при однозначности — два места и один год дали бы
    не пересечение, а догадку о том, какое из мест имелось в виду.
    """
    groups: dict[str, list[dict]] = {}
    for item in items:
        if item["target"] == "gallery":
            groups.setdefault(item["kind"], []).append(item)
    single = {kind: rows[0] for kind, rows in groups.items() if len(rows) == 1}
    if len(single) < 2:
        return items
    params: dict = {}
    labels: list[str] = []
    for kind in ("person", "place", "tag", "year"):
        if kind in single:
            params.update(single[kind]["params"])
            labels.append(str(single[kind]["label"]))
    return [{"kind": "combined", "label": " + ".join(labels), "files": None,
             "target": "gallery", "params": params}, *items]


def find(conn, query: str, *, limit: int = RESULT_LIMIT) -> list[int]:
    expression = match_expression(query)
    if expression is None:
        return []
    try:
        rows = conn.execute(
            "SELECT p.media_id FROM path_tokens p JOIN media_files f ON f.id = p.media_id "
            "WHERE path_tokens MATCH ? AND f.state = 'indexed' "
            "ORDER BY p.rank, p.media_id LIMIT ?", (expression, limit))
        return [row["media_id"] for row in rows]
    except sqlite3.OperationalError as exc:
        # Синтаксис FTS5 шире, чем разрешает `match_expression`, но ввод
        # приходит от человека: непонятный запрос — это пустой результат.
        # Только он: занятая база, отсутствующий индекс и ошибка чтения — не
        # «ничего не найдено», и страница при живом индексе отвечала бы ложью
        # (FINDINGS, 2026-10-17). Синтаксический отказ FTS5 начинается с
        # `fts5:`; прочих отказов языка (`unterminated string`, `no such
        # column`) `match_expression` не порождает — каждое слово в кавычках.
        if not str(exc).startswith("fts5:"):
            raise
        return []
