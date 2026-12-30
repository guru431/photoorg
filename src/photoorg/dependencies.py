r"""Реестр рёбер между артефактами и ответ «что станет stale» (раздел 12.2).

Дата съёмки, снимок треков, модель лиц, пороги распознавания и состав близкого
круга влияют на несколько последующих результатов сразу. До сих пор эта связь
существовала только в голове у того, кто читал код: единственное записанное
ребро — «коррекция даты обесценивает кандидата координат» — жило прямо в
`review.mark_stale`, а остальные приходилось помнить.

Модуль превращает связь в данные и отвечает на два вопроса:

* **до изменения** — сколько серий, кандидатов, предложений, кластеров и
  экспортов затронет действие. Ответ «затронет 5 366 подтверждённых кандидатов»
  меняет решение человека, а «вы уверены?» — нет;

* **после изменения** — что именно устарело и какой командой это чинится.
  Свежесть определяется отпечатком входов: у каждого производного результата
  записан хеш того состояния входов, при котором он посчитан. Сравнение хешей
  отвечает на вопрос точнее, чем сравнение времён: перезапуск, ничего не
  изменивший, не делает соседей устаревшими.

Кнопки «пересчитать» здесь нет намеренно. Пересчёт кандидатов координат по
живому архиву — это минуты, детекция лиц — часы, а брокера очередей в проекте
нет по решению (раздел 9 плана: длинные операции остаются CLI-командами, а
интерфейс показывает состояние). Страница печатает команду, которую нужно
выполнить, и говорит, что она сделает с решениями человека.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

from .db import utcnow

# --- входы ------------------------------------------------------------------
#
# Хешируются значимые значения в определённом порядке, без времени прогона и
# служебных ID пересоздаваемых строк. COUNT/MAX пропускают правку старой строки,
# а imported_at/created_at, наоборот, меняются от безрезультатного пересчёта.

INPUT_QUERIES: dict[str, str] = {
    # Действующая дата: ручные коррекции и то, что прочитано из файлов.
    "dates": "SELECT f.id, f.rel_path, f.state, mm.datetime_original, "
             "ed.effective_at, ed.confidence, mm.camera_model, mm.timezone_offset "
             "FROM media_files f LEFT JOIN media_metadata mm ON mm.media_id=f.id "
             "JOIN media_effective_dates ed ON ed.media_id=f.id ORDER BY f.id",
    # Снимок внешних треков: набор источников и их состояние.
    "tracks": "SELECT s.code, s.active, s.priority, s.offset_seconds, s.offset_until, "
              "s.digest, p.ts_utc, p.latitude, p.longitude, p.accuracy_m, p.duplicate "
              "FROM track_sources s LEFT JOIN track_points p ON p.track_source_id=s.id "
              "ORDER BY s.code, p.ts_utc, p.latitude, p.longitude",
    "geo-offsets": "SELECT scope_type, scope_value, seconds, method "
                   "FROM geo_time_offsets WHERE revoked_at IS NULL "
                   "ORDER BY scope_type, scope_value, method",
    # Модель лиц: смена весов делает несравнимыми все векторы разом.
    "faces-model": "SELECT d.id, d.media_id, d.ordinal, d.bbox_x, d.bbox_y, "
                   "d.bbox_w, d.bbox_h, d.landmarks, d.det_score, d.face_px, "
                   "d.sharpness, d.frontality, d.quality, d.quality_bin, d.truncated, "
                   "e.vector, e.dim, e.model_sha256, e.preprocessing_id "
                   "FROM face_detections d LEFT JOIN face_embeddings e ON e.face_id=d.id "
                   "ORDER BY d.id",
    # Эталоны человека — вход предложений.
    "prototypes": "SELECT person_id, face_id, interval_start, interval_end, origin "
                  "FROM person_prototypes ORDER BY person_id, face_id",
    "directory-prototypes": "SELECT person_id, prototype_id, vector, dim, model_sha256, "
                            "preprocessing_id, interval_start, interval_end, origin_archive "
                            "FROM directory_prototype_cache ORDER BY prototype_id",
    "face-ages": "SELECT face_id, age FROM face_attributes WHERE age IS NOT NULL ORDER BY face_id",
    "series-membership": "SELECT series_id, media_id FROM series_members ORDER BY series_id, media_id",
    # Решения человека о лицах — вход эталонов.
    "assignments": "SELECT media_id, geom_key, person_key, status, source, "
                   "validation_hold, face_id FROM face_assignments "
                   "ORDER BY media_id, geom_key, person_key",
    # Пороги распознавания (раздел 12.5): действующее решение.
    "thresholds": "SELECT similarity_high, margin_min FROM threshold_decisions "
                  "WHERE active=1 ORDER BY id DESC",
    # Близкий круг: от него зависит значимость кадра (этап 5).
    "circle": "SELECT id, inner_circle FROM people ORDER BY id",
    "people": "SELECT id, birth_year, active, threshold_delta, prototypes_from_confirmed "
              "FROM people ORDER BY id",
    # Перцептивные хеши: вход групп дубликатов и серий.
    "phash": "SELECT f.id, f.phash, f.phash_algo, f.content_hash, f.size, "
             "mm.width, mm.height FROM media_files f "
             "LEFT JOIN media_metadata mm ON mm.media_id=f.id ORDER BY f.id",
    "quality": "SELECT f.id, q.score, qf.score FROM media_files f "
               "LEFT JOIN quality_results q ON q.media_id=f.id "
               "LEFT JOIN quality_face_results qf ON qf.media_id=f.id ORDER BY f.id",
}

INPUT_TITLES = {
    "dates": "действующая дата съёмки",
    "tracks": "снимок внешних треков",
    "geo-offsets": "поправки часов камер",
    "faces-model": "модель лиц",
    "prototypes": "эталоны людей",
    "assignments": "ручные решения о лицах",
    "thresholds": "пороги распознавания",
    "circle": "состав близкого круга",
    "phash": "перцептивные хеши",
    "quality": "оценки резкости кадров",
    "people": "настройки людей",
    "directory-prototypes": "межархивные эталоны людей",
    "face-ages": "оценки возраста по лицам",
    "series-membership": "состав серий кадров",
}


# --- производные ------------------------------------------------------------

@dataclass(frozen=True)
class Node:
    """Производный результат: чем считается, из чего и что теряется при пересчёте."""
    key: str
    title: str
    inputs: tuple[str, ...]
    command: str
    count_query: str
    #: Пересчёт безопасен, если он не отменяет ни одного решения человека.
    #: `geo candidates` небезопасен: подтверждённые съёмки снимаются отдельной
    #: командой `geo revoke-stale`, и это решение человека, а не следствие.
    safe: bool = True
    note: str = ""


NODES: tuple[Node, ...] = (
    Node("series", "серии кадров", ("dates", "phash", "quality"),
         "photoorg quality series", "SELECT COUNT(*) FROM series",
         note="ручной выбор лучшего кадра переживает пересчёт"),
    Node("duplicates", "группы дубликатов", ("dates", "phash"),
         "photoorg dups scan --near", "SELECT COUNT(*) FROM duplicate_groups",
         note="класс группы зависит от даты съёмки: копия отличается от "
              "соседнего кадра именно ей"),
    Node("geo-candidates", "кандидаты координат", ("dates", "tracks", "geo-offsets"),
         "photoorg geo candidates",
         "SELECT COUNT(*) FROM geo_candidates WHERE date_stale = 0",
         safe=False,
         note="подтверждённые съёмки не снимаются пересчётом: для этого есть "
              "photoorg geo revoke-stale, и это отдельное решение человека"),
    Node("face-clusters", "кластеры лиц", ("faces-model", "assignments", "series-membership"),
         "photoorg faces cluster --eps <из развёртки>",
         "SELECT COUNT(*) FROM face_clusters",
         note="кластеры производны целиком: пересчёт не отменяет подтверждений"),
    Node("prototypes", "эталоны людей", ("faces-model", "assignments", "dates", "people"),
         "photoorg faces suggest", "SELECT COUNT(*) FROM person_prototypes",
         note="эталоны строятся из подтверждений, кроме отложенных для проверки"),
    Node("face-suggestions", "предложения имён",
         ("faces-model", "prototypes", "thresholds", "people", "directory-prototypes", "assignments",
          "dates", "face-ages"),
         "photoorg faces suggest", "SELECT COUNT(*) FROM face_suggestions",
         note="предложения — производные и пересобираются целиком"),
    Node("quality-faces", "резкость с уточнением по лицам", ("faces-model",),
         "photoorg quality faces", "SELECT COUNT(*) FROM quality_face_results"),
)

NODE_INDEX = {node.key: node for node in NODES}

#: Значимость кадра (этап 5) в реестре не числится намеренно: она считается
#: представлением, то есть заново при каждом обращении, и устареть не может.
#: Строка об этом нужна, чтобы её отсутствие не читалось как забывчивость.
ALWAYS_FRESH = {
    "significance": "значимость кадра — представление, считается заново при "
                    "каждом обращении и устареть не может",
    "effective-dates": "действующая дата — представление над исходной датой и "
                       "списком активных коррекций",
}


# --- отпечатки --------------------------------------------------------------

# В процессе хранится только SHA, а не координаты или векторы. Верхняя граница
# ограничивает память при переключении архивов; lock защищает LRU веб-потоков.
_CONTENT_CACHE: OrderedDict[tuple, str] = OrderedDict()
_CONTENT_CACHE_LOCK = threading.Lock()
_CONTENT_CACHE_LIMIT = 128
_FINGERPRINT_LOCKS = tuple(threading.Lock() for _ in range(32))


def _revision_key(conn, name: str, *, validate: bool = False) -> tuple | None:
    # Ревизия откатывается вместе с записью. Если кэшировать незакоммиченную
    # ревизию, другая транзакция после rollback сможет получить тот же номер
    # с другим содержимым и ошибочно взять чужой SHA.
    if conn.in_transaction and not validate:
        return None
    try:
        row = conn.execute("SELECT revision FROM dependency_input_revisions "
                           "WHERE input=?", (name,)).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return None
    if row is None:
        return None
    database = next((item[2] for item in conn.execute("PRAGMA database_list")
                     if item[1] == "main"), "")
    if not database:
        return None
    path = Path(database).resolve()
    try:
        identity = path.stat()
    except OSError:
        return None
    return (str(path), identity.st_dev, identity.st_ino, name, int(row[0]))


def _table_exists(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (name,)).fetchone() is not None


def input_fingerprint(conn, name: str, cache: dict[str, str] | None = None) -> str:
    """Отпечаток одного входа; отсутствующая часть старой схемы имеет свой маркер.

    `cache` — словарь на один ответ страницы или на один вызов `state()`. Он
    нужен потому, что от одного входа зависит несколько узлов, а запрос входа
    не бесплатный: `faces-model` — это полный проход по 113 117 строкам
    `face_embeddings`. Здесь читается содержимое, а не только название весов:
    индекс по model_sha256 не обнаружил бы замену одного вектора.
    """
    if cache is not None and name in cache:
        return cache[name]
    revision = _revision_key(conn, name)
    if revision is None:
        value = _hash_input(conn, name)
    else:
        with _FINGERPRINT_LOCKS[hash(revision) % len(_FINGERPRINT_LOCKS)]:
            value = _cached_input(conn, name, revision)
    if cache is not None:
        cache[name] = value
    return value


def _cached_input(conn, name: str, revision: tuple) -> str:
    with _CONTENT_CACHE_LOCK:
        cached = _CONTENT_CACHE.get(revision)
        if cached is not None and _revision_key(conn, name) == revision:
            _CONTENT_CACHE.move_to_end(revision)
            return cached
    value = _hash_input(conn, name)
    # Между запросом ревизии и чтением писатель мог закоммитить новую.
    if _revision_key(conn, name) == revision:
        with _CONTENT_CACHE_LOCK:
            _CONTENT_CACHE[revision] = value
            _CONTENT_CACHE.move_to_end(revision)
            while len(_CONTENT_CACHE) > _CONTENT_CACHE_LIMIT:
                _CONTENT_CACHE.popitem(last=False)
    return value


def _hash_input(conn, name: str) -> str:
    digest = hashlib.sha256()
    try:
        for row in conn.execute(INPUT_QUERIES[name]):
            for item in row:
                # Тип и длина разделяют NULL, пустую строку и похожие соседние
                # значения; BLOB хешируется без раздува в hex/JSON.
                payload = item if isinstance(item, bytes) else str(item).encode("utf-8")
                digest.update(type(item).__name__.encode("ascii") + b":" +
                              str(len(payload)).encode("ascii") + b":" + payload)
            digest.update(b"\n")
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc) and "no such column" not in str(exc):
            raise
        return "нет"
    return digest.hexdigest()


def fingerprint(conn, node: Node, cache: dict[str, str] | None = None) -> str:
    """Хеш входов производного результата — то, с чем сравнивается сохранённый."""
    digest = hashlib.sha256()
    for name in node.inputs:
        digest.update(f"{name}={input_fingerprint(conn, name, cache)}\n".encode())
    return digest.hexdigest()


def prepare(conn, *keys: str, omit: tuple[str, ...] = ()) -> dict[str, tuple[tuple, str]]:
    """Запоминает отпечатки входов до захвата блокировки записи каталога."""
    prepared = {}
    for key in keys:
        for name in NODE_INDEX[key].inputs:
            if name in omit or name in prepared:
                continue
            revision = _revision_key(conn, name)
            if revision is not None:
                value = input_fingerprint(conn, name)
                prepared[name] = (revision, value)
    return prepared


def inputs_match(conn, prepared: dict[str, tuple[tuple, str]]) -> bool:
    return all(_revision_key(conn, name, validate=True) == revision
               for name, (revision, _) in prepared.items())


def stamp(conn, key: str, *, run_id: int | None = None,
          prepared: dict[str, tuple[tuple, str]] | None = None,
          cache: dict[str, str] | None = None) -> str | None:
    """Отмечает, при каком состоянии входов посчитан результат.

    Вызывается там, где производное только что пересобрано. Без отметки узел
    показывается как «не отмечен» — это честнее, чем считать его свежим: до
    введения реестра ни один пересчёт себя не записывал.
    """
    node = NODE_INDEX.get(key)
    if node is None or not _table_exists(conn, "artifact_state"):
        return None
    if cache is None:
        cache = {}
    for name in node.inputs:
        if prepared is not None and name in prepared:
            revision, value = prepared[name]
            if _revision_key(conn, name, validate=True) != revision:
                conn.execute("DELETE FROM artifact_state WHERE artifact=?", (key,))
                return None
            cache[name] = value
    value = fingerprint(conn, node, cache)
    conn.execute(
        "INSERT INTO artifact_state (artifact, dependency_hash, run_id, updated_at) "
        "VALUES (?,?,?,?) ON CONFLICT(artifact) DO UPDATE SET "
        "dependency_hash = excluded.dependency_hash, run_id = excluded.run_id, "
        "updated_at = excluded.updated_at", (key, value, run_id, utcnow()))
    return value


def recorded(conn) -> dict[str, dict]:
    if not _table_exists(conn, "artifact_state"):
        return {}
    return {row["artifact"]: dict(row) for row in conn.execute(
        "SELECT * FROM artifact_state")}


# --- состояние графа --------------------------------------------------------

@dataclass
class NodeState:
    node: Node
    rows: int
    stored: str | None
    current: str
    updated_at: str | None = None
    inputs: dict = field(default_factory=dict)

    @property
    def status(self) -> str:
        if self.stored is None:
            return "unknown"
        return "fresh" if self.stored == self.current else "stale"


def state(conn, cache: dict[str, str] | None = None) -> list[NodeState]:
    """Каждый производный результат: сколько строк, свеж ли, из чего считался.

    Отпечатки входов считаются один раз на вызов: от `faces-model` зависят
    четыре узла, и без общего словаря самый дорогой запрос повторялся четырежды.
    Вызывающий может передать свой словарь, если в том же ответе печатает ещё и
    сами отпечатки (страница `/deps`, команда `photoorg deps`).
    """
    saved = recorded(conn)
    if cache is None:
        cache = {}
    found: list[NodeState] = []
    for node in NODES:
        try:
            rows = conn.execute(node.count_query).fetchone()[0]
        except Exception:  # noqa: BLE001 — таблицы может не быть в старой базе
            rows = 0
        entry = saved.get(node.key)
        found.append(NodeState(
            node=node, rows=int(rows or 0),
            stored=entry["dependency_hash"] if entry else None,
            current=fingerprint(conn, node, cache),
            updated_at=entry["updated_at"] if entry else None,
            inputs={name: INPUT_TITLES[name] for name in node.inputs}))
    return found


def stale(conn) -> list[NodeState]:
    return [item for item in state(conn) if item.status == "stale"]


# --- предпросмотр -----------------------------------------------------------

@dataclass
class Impact:
    """Что затронет изменение: узел, сколько строк и чем это чинится."""
    node: Node
    #: `None` — посчитать не удалось; причина в `detail`.
    affected: int | None
    detail: str = ""


PREVIEW_QUERIES = {
    # Кандидаты координат считаются поимённо: у них есть решения человека, и
    # число «из них подтверждённых» — это ровно то, что он потеряет.
    "geo-candidates": (
        "SELECT media_id AS affected, status = 'confirmed' AS confirmed FROM geo_candidates "
        "WHERE date_stale = 0 AND media_id IN ({placeholders})"),
    "series": (
        "SELECT DISTINCT s.id AS affected, "
        "s.best_source = 'manual' AS confirmed FROM series s "
        "JOIN series_members m ON m.series_id = s.id "
        "WHERE m.media_id IN ({placeholders})"),
    "duplicates": (
        "SELECT DISTINCT g.id AS affected, 0 AS confirmed "
        "FROM duplicate_groups g JOIN duplicate_members m ON m.group_id = g.id "
        "WHERE m.media_id IN ({placeholders})"),
    "prototypes": (
        "SELECT p.id AS affected, 0 AS confirmed FROM person_prototypes p "
        "JOIN face_detections d ON d.id = p.face_id "
        "WHERE d.media_id IN ({placeholders})"),
}

CHUNK = 400


def preview_dates(conn, media_ids: list[int]) -> list[Impact]:
    """Что станет stale, если у этих кадров изменится дата съёмки.

    Считается до изменения, а не после: смысл предпросмотра в том, чтобы человек
    увидел цену действия раньше, чем совершит его. Числа поимённые — «затронет
    340 кандидатов, из них 12 подтверждённых» — потому что «затронет
    зависимости» не помогает решить ничего.
    """
    ids = list(dict.fromkeys(int(value) for value in media_ids))
    if not ids:
        return []
    found: list[Impact] = []
    for key, template in PREVIEW_QUERIES.items():
        node = NODE_INDEX[key]
        affected: set[int] = set()
        confirmed: set[int] = set()
        failure = None
        for start in range(0, len(ids), CHUNK):
            chunk = ids[start:start + CHUNK]
            placeholders = ",".join("?" * len(chunk))
            try:
                for row in conn.execute(template.format(placeholders=placeholders), chunk):
                    identity = int(row["affected"])
                    affected.add(identity)
                    if row["confirmed"]:
                        confirmed.add(identity)
            except Exception as exc:  # noqa: BLE001 — старая схема, занятая база
                failure = exc
                break
        if failure is not None:
            # Отказ запроса давал строку с нулём, то есть утверждение «этого
            # не затронет» — ровно то ложное число, против которого заведён
            # предпросмотр (FINDINGS, 2026-10-17).
            found.append(Impact(node=node, affected=None,
                                detail=f"не посчитано: {failure}"))
            continue
        detail = (f"из них решений человека: {len(confirmed)}" if confirmed
                  else "решений человека среди них нет")
        found.append(Impact(node=node, affected=len(affected), detail=detail))
    return found


def preview_input(conn, name: str) -> list[Impact]:
    """Что затронет изменение входа целиком — смена модели, треков, порогов."""
    counts = {item.node.key: item.rows for item in state(conn)}
    return [Impact(node=node, affected=counts.get(node.key, 0), detail=node.note)
            for node in NODES if name in node.inputs]
