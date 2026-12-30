r"""Общий справочник людей: единственный владелец имени и биометрии человека.

Задача модуля — не «поделиться таблицей между базами», а назначить владельца
записи. Репликация людей в несколько SQLite без владельца означала бы две копии
одного факта и вопрос «какая из них верна» при первом же расхождении. Поэтому:

* **имя, псевдоним, год рождения, поправка порога и прототипы живут здесь** и
  больше нигде;
* в архивной базе таблица `people` — **проекция**: строка с тем же
  идентификатором, что и в справочнике. Так три существующих внешних ключа
  (`face_assignments`, `person_prototypes`, `face_suggestions`) продолжают
  указывать на локальную `people(id)` при `PRAGMA foreign_keys = ON`, а
  `person_id` при этом остаётся идентификатором справочника. Присоединение
  базы через ATTACH не годится: внешние ключи между присоединёнными базами
  SQLite не поддерживает;
* векторы чужих архивов лежат в архивной базе как **кэш**
  (`directory_prototype_cache`), помеченный версией справочника. Кэш —
  производная: его можно удалить и построить заново. Но это биометрия, и в
  списке уничтожаемого при `person forget` он стоит наравне с эмбеддингами.

Проекция никогда не удаляет строки `people`. Удаление каскадом унесло бы
подтверждения человека, а расхождение справочника с архивом — это повод
досоздать, а не молча стереть чужую работу. Удаление идёт единственной дорогой
— `forget`, и оно отчитывается по каждому месту хранения.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import locking
from .db import BUSY_TIMEOUT_MS, file_uri, get_state, set_state, utcnow
from .review import ReviewError

DIRECTORY_FILE = "people.sqlite3"
VERSION_KEY = "directory_version"
IDENTITY_KEY = "directory_identity"

SCHEMA = """
-- Человек. Псевдоним обязателен и уникален: отчёты уходят в reports/ и не
-- должны содержать настоящих имён (раздел 7 PLAN.md).
CREATE TABLE directory_people (
    id              INTEGER PRIMARY KEY,
    name            TEXT    NOT NULL UNIQUE,
    alias           TEXT    NOT NULL UNIQUE,
    birth_year      INTEGER,
    notes           TEXT,
    threshold_delta REAL    NOT NULL DEFAULT 0.0,
    active          INTEGER NOT NULL DEFAULT 1,
    -- Близкий круг (этап 5). Признак живёт здесь, а не в архивной базе: «свои»
    -- у человека одни и те же во всех архивах, и разъехавшийся между базами
    -- список означал бы, что кадр малозначим в одном архиве и ценен в другом.
    inner_circle    INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);

-- Прототип хранится ВЕКТОРОМ, а не ссылкой на face_id: строка детекции живёт в
-- своей архивной базе и пересоздаётся при смене модели, а справочник обязан
-- работать и тогда, когда архив-источник вообще не подключён.
--
-- preprocessing_id и model_sha256 хранятся рядом с вектором, потому что порог
-- сходства привязан к ним. Вектор, посчитанный другим препроцессингом,
-- несравним с прежними, и «узнавание» по такому косинусу — это чужое имя,
-- показанное как пакетно подтверждённое.
CREATE TABLE directory_prototypes (
    id               INTEGER PRIMARY KEY,
    person_id        INTEGER NOT NULL REFERENCES directory_people(id) ON DELETE CASCADE,
    vector           BLOB    NOT NULL,
    dim              INTEGER NOT NULL,
    model_name       TEXT    NOT NULL,
    model_sha256     TEXT    NOT NULL,
    preprocessing_id TEXT    NOT NULL,
    interval_start   INTEGER NOT NULL,
    interval_end     INTEGER NOT NULL,
    origin           TEXT    NOT NULL,   -- manual|batch
    origin_archive   TEXT    NOT NULL,
    -- Кадр-источник и геометрия рамки в нём (`media_id:geom_key`, см. `publish`).
    -- Ключ идемпотентности публикации: тот же прототип из того же архива не
    -- размножается при каждом пересчёте.
    source_key       TEXT    NOT NULL,
    created_at       TEXT    NOT NULL,
    UNIQUE (person_id, origin_archive, source_key)
);
CREATE INDEX idx_directory_prototypes_person ON directory_prototypes(person_id);
CREATE INDEX idx_directory_prototypes_model
    ON directory_prototypes(preprocessing_id, model_sha256);

CREATE TABLE directory_state (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Журнал удаления человека. Транзакция одной базы не может гарантировать
-- удаление из остальных, поэтому команда идёт списком целей с состоянием
-- доставки и завершается успехом только когда закрыты все.
CREATE TABLE forget_outbox (
    id         INTEGER PRIMARY KEY,
    person_id  INTEGER NOT NULL,
    alias      TEXT    NOT NULL,
    target     TEXT    NOT NULL,   -- directory | archive:<id> | cache:<id> | replica:<n>
    kind       TEXT    NOT NULL,   -- technical | human
    state      TEXT    NOT NULL,   -- pending | done | failed
    detail     TEXT,
    created_at TEXT    NOT NULL,
    updated_at TEXT    NOT NULL,
    UNIQUE (person_id, target)
);
CREATE INDEX idx_forget_outbox_state ON forget_outbox(state);
"""


class DirectoryError(ReviewError):
    """Справочник отказал: имя занято, человека нет, удаление не завершено."""


# --- подключение ------------------------------------------------------------

def connect(path: str | Path, *, read_only: bool = False) -> sqlite3.Connection:
    path = Path(path)
    if read_only:
        conn = sqlite3.connect(file_uri(path, "mode=ro"), uri=True,
                               timeout=BUSY_TIMEOUT_MS / 1000)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys = ON")
        if not read_only:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA secure_delete = ON")
            ensure(conn)
            if identity(conn) is None:
                conn.execute("INSERT OR IGNORE INTO directory_state VALUES (?,?,?)",
                             (IDENTITY_KEY, uuid.uuid4().hex, utcnow()))
                conn.commit()
    except BaseException:
        # SQLite может обнаружить повреждение после открытия файла, на PRAGMA.
        conn.close()
        raise
    return conn


def ensure(conn: sqlite3.Connection) -> bool:
    """Создаёт схему, если её нет, и досоздаёт недостающие колонки. Идемпотентно.

    Своей истории версий у справочника нет и не заводится: таблиц три, и
    единственное, что с ними до сих пор происходило, — добавление колонки.
    Проверка наличия колонки отвечает на тот же вопрос, что номер версии, но не
    может разойтись с действительным состоянием файла.
    """
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='directory_people'"
    ).fetchone()
    if exists:
        columns = {row["name"] for row in conn.execute(
            "PRAGMA table_info(directory_people)")}
        if "inner_circle" not in columns:
            conn.execute("ALTER TABLE directory_people ADD COLUMN inner_circle "
                         "INTEGER NOT NULL DEFAULT 0")
            conn.commit()
        return False
    conn.executescript(SCHEMA)
    conn.execute("INSERT INTO directory_state (key, value, updated_at) VALUES (?,?,?)",
                 (VERSION_KEY, "1", utcnow()))
    conn.commit()
    return True


def path_beside(database: str | Path) -> Path:
    """Путь справочника рядом с архивной базой — умолчание рабочего пространства."""
    return Path(database).with_name(DIRECTORY_FILE)


def open_beside(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Справочник, соответствующий уже открытой архивной базе.

    Путь берётся у самого соединения (`PRAGMA database_list`), а не угадывается:
    так «база и её справочник» остаются парой даже там, куда конфигурация не
    доехала — в тестах и в командах, получивших готовое соединение.
    """
    row = conn.execute("PRAGMA database_list").fetchone()
    database = row[2] if row else None
    if not database:
        raise DirectoryError(
            "Соединение открыто без файла на диске: справочник людей неоткуда взять.")
    return connect(path_beside(database))


def resolve(conn: sqlite3.Connection,
            directory: sqlite3.Connection | str | Path | None) -> tuple[sqlite3.Connection, bool]:
    """Соединение со справочником и признак «его нужно закрыть вызывающему»."""
    if isinstance(directory, sqlite3.Connection):
        return directory, False
    if directory is None:
        return open_beside(conn), True
    return connect(directory), True


@contextmanager
def write_transaction(conn: sqlite3.Connection):
    """Захватывает транзакцию справочника до проверок уникальности."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def lock_path(directory_path: Path) -> Path:
    return Path(directory_path).with_name("directory.lock")


def write_lock(directory_path: Path, *, purpose: str) -> locking.WriterLock:
    """Координирует длительные операции рабочего пространства между процессами."""
    return locking.WriterLock(lock_path(directory_path), purpose=purpose)


# --- версия -----------------------------------------------------------------

def identity(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT value FROM directory_state WHERE key = ?",
                       (IDENTITY_KEY,)).fetchone()
    return row["value"] if row else None


def version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM directory_state WHERE key = ?",
                       (VERSION_KEY,)).fetchone()
    return int(row["value"]) if row else 0


def bump(conn: sqlite3.Connection) -> int:
    """Версия справочника растёт на любое изменение — по ней устаревает кэш."""
    value = version(conn) + 1
    conn.execute(
        "INSERT INTO directory_state (key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
        "updated_at = excluded.updated_at", (VERSION_KEY, str(value), utcnow()))
    return value


# --- люди -------------------------------------------------------------------

def _check_alias(conn: sqlite3.Connection, alias: str, *, person_id: int = 0) -> None:
    if conn.execute(
        "SELECT 1 FROM directory_people WHERE alias = ?1 AND id <> ?2 "
        "UNION ALL SELECT 1 FROM forget_outbox WHERE alias = ?1 LIMIT 1",
        (alias, person_id),
    ).fetchone():
        raise DirectoryError(f"псевдоним {alias} занят")


def birth_year_of(value: int | str | None) -> int | None:
    if value is None or value == "":
        return None
    text = str(value)
    if (len(text) != 4 or not text.isascii() or not text.isdecimal()
            or not 1800 <= int(text) <= datetime.now(timezone.utc).year + 1):
        raise DirectoryError("Год рождения должен быть указан четырьмя цифрами в разумном диапазоне")
    return int(text)


def next_alias(conn: sqlite3.Connection) -> str:
    used = {row[0] for row in conn.execute(
        "SELECT alias FROM directory_people UNION SELECT alias FROM forget_outbox")}
    index = 1
    while f"P{index:02d}" in used:
        index += 1
    return f"P{index:02d}"


def add_person(conn: sqlite3.Connection, name: str, *, alias: str | None = None,
               birth_year: int | str | None = None, notes: str | None = None,
               inner_circle: bool = False) -> int:
    """Заводит человека. `inner_circle` — признак, а не украшение: по нему
    отбираются кадры близкого круга, и создание без него превращало восстановленную
    запись в чужую (recovery apply, воспроизведение 2026-08-09)."""
    name = (name or "").strip()
    if not name:
        raise DirectoryError("имя человека пустое")
    birth_year = birth_year_of(birth_year)
    if conn.execute("SELECT 1 FROM directory_people WHERE name = ?", (name,)).fetchone():
        raise DirectoryError(f"человек «{name}» уже есть в справочнике")
    alias = (alias or "").strip() or next_alias(conn)
    _check_alias(conn, alias)

    now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    # Журнал удаления адресуется по person_id и переживает саму запись.
    # Повторная выдача её id смешала бы незавершённое удаление с новым
    # человеком, а закрытые цели старого журнала скрыли бы новую биометрию.
    cursor = conn.execute(
        "INSERT INTO directory_people (id, name, alias, birth_year, notes, "
        "inner_circle, created_at, updated_at) "
        "SELECT COALESCE(MAX(person_id), 0) + 1, ?,?,?,?,?,?,? FROM "
        "(SELECT id AS person_id FROM directory_people UNION ALL "
        "SELECT person_id FROM forget_outbox)",
        (name, alias, birth_year, notes, 1 if inner_circle else 0, now, now))
    bump(conn)
    return int(cursor.lastrowid)


def people(conn: sqlite3.Connection) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT p.* FROM directory_people p WHERE NOT EXISTS (SELECT 1 FROM forget_outbox f "
        "WHERE f.person_id = p.id) ORDER BY p.name")]


def person(conn: sqlite3.Connection, person_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM directory_people WHERE id = ?",
                       (person_id,)).fetchone()
    return dict(row) if row else None


def update_person(conn: sqlite3.Connection, person_id: int, **fields) -> None:
    allowed = {"name", "alias", "birth_year", "notes", "threshold_delta", "active",
               "inner_circle"}
    unknown = set(fields) - allowed
    if unknown:
        raise DirectoryError(f"неизвестные поля справочника: {sorted(unknown)}")
    if not fields:
        return
    if person(conn, person_id) is None:
        raise DirectoryError(f"человека {person_id} нет в справочнике")
    if conn.execute("SELECT 1 FROM forget_outbox WHERE person_id = ?", (person_id,)).fetchone():
        raise DirectoryError(f"удаление человека {person_id} уже начато")
    if "alias" in fields:
        _check_alias(conn, fields["alias"], person_id=person_id)
    if "birth_year" in fields:
        fields["birth_year"] = birth_year_of(fields["birth_year"])
    assignments = ", ".join(f"{name} = ?" for name in fields)
    conn.execute(f"UPDATE directory_people SET {assignments}, updated_at = ? "
                 "WHERE id = ?", (*fields.values(), utcnow(), person_id))
    bump(conn)


# --- проекция в архивную базу -----------------------------------------------

def check_pair(conn: sqlite3.Connection | None, archive_conn: sqlite3.Connection) -> None:
    """Проверяет владельца идентификаторов перед записью в восстановленный архив."""
    expected = get_state(archive_conn, IDENTITY_KEY)
    actual = identity(conn) if conn is not None else None
    if expected and actual != expected:
        raise DirectoryError("Каталог относится к другому справочнику людей. "
                             "Восстановите справочник из того же комплекта.")

    people_by_id = {row["id"]: row for row in people(conn)} if conn is not None else {}
    forgotten = {row[0] for row in conn.execute(
        "SELECT DISTINCT person_id FROM forget_outbox")} if conn is not None else set()
    for row in archive_conn.execute("SELECT id, name, alias, created_at FROM people"):
        person_id = row["id"]
        author = people_by_id.get(person_id)
        if author is None and person_id in forgotten:
            continue
        if (author is None or author["created_at"] != row["created_at"]
                or (not expected and author["name"] != row["name"]
                    and author["alias"] != row["alias"])):
            raise DirectoryError(
                f"Не совпадает идентификатор человека #{person_id}. "
                "Восстановите совместимый справочник и согласуйте идентификаторы.")


def project(conn: sqlite3.Connection, archive_conn: sqlite3.Connection) -> int:
    """Переносит справочник в локальную `people`, сохраняя идентификаторы.

    Строки не удаляются никогда: каскад унёс бы подтверждения. Человек,
    оставшийся в архиве после исчезновения из справочника, — это работа для
    `forget`, а не повод стереть чужие решения молча.
    """
    # Проекция занимает архив до чтения справочника. Если чтение началось до
    # барьера удаления, очистка дождётся этой архивной транзакции.
    if not archive_conn.in_transaction:
        archive_conn.execute("BEGIN IMMEDIATE")
    owns_read = not conn.in_transaction
    if owns_read:
        conn.execute("BEGIN")
    try:
        check_pair(conn, archive_conn)
        instance = identity(conn)
        rows = people(conn)
        current = version(conn)
    finally:
        if owns_read:
            conn.rollback()
    if instance is not None:
        set_state(archive_conn, IDENTITY_KEY, instance)
    for row in rows:
        archive_conn.execute(
            "INSERT INTO people (id, name, alias, birth_year, notes, "
            "threshold_delta, active, inner_circle, created_at, updated_at, "
            "directory_version) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET name = excluded.name, "
            "alias = excluded.alias, birth_year = excluded.birth_year, "
            "notes = excluded.notes, threshold_delta = excluded.threshold_delta, "
            "active = excluded.active, inner_circle = excluded.inner_circle, "
            "updated_at = excluded.updated_at, "
            "directory_version = excluded.directory_version",
            (row["id"], row["name"], row["alias"], row["birth_year"], row["notes"],
             row["threshold_delta"], row["active"], row["inner_circle"],
             row["created_at"], row["updated_at"], current))
    return len(rows)


def projection_drift(conn: sqlite3.Connection, archive_conn: sqlite3.Connection) -> int:
    """Сколько записей справочника ещё не отражены в каталоге."""
    check_pair(conn, archive_conn)
    fields = ("name", "alias", "birth_year", "notes", "threshold_delta", "active", "inner_circle")
    local = {row["id"]: tuple(row[name] for name in fields) for row in archive_conn.execute(
        "SELECT id, " + ", ".join(fields) + " FROM people")}
    return sum(local.get(row["id"]) != tuple(row[name] for name in fields) for row in people(conn))


# --- прототипы --------------------------------------------------------------

PUBLISH_QUERY = """
SELECT t.person_id, t.interval_start, t.interval_end, t.origin,
       e.vector, e.dim, e.model_name, e.model_sha256, e.preprocessing_id,
       d.media_id, d.bbox_x, d.bbox_y, d.bbox_w, d.bbox_h
FROM person_prototypes t
JOIN face_detections d ON d.id = t.face_id
JOIN face_embeddings e ON e.face_id = t.face_id
ORDER BY t.person_id, t.id
"""


def publish(conn: sqlite3.Connection, archive_conn: sqlite3.Connection,
            archive_id: str) -> int:
    """Выкладывает прототипы архива в справочник — так человек из A виден в B.

    Публикуются векторы, а не ссылки: архив-источник может быть отключён, а
    распознавание в другом архиве обязано работать.

    Ключ — кадр и рамка в нём (`media_id:geom_key`), оба переживают пересчёт
    детекции. Одной рамки мало: у копии файла или кадра со штатива она та же до
    десятитысячной, и `ON CONFLICT` молча заменял один эталон другим (FINDINGS,
    2026-10-25). Ключи прежнего формата, без кадра, отдельной миграции не
    требуют: в новый список они не входят, и зачистка ниже снимает их в той же
    транзакции, в которой ложатся новые строки.
    """
    from .faces.identity import geom_key  # noqa: PLC0415 — faces тянет NumPy

    now = utcnow()
    available = {row[0] for row in conn.execute(
        "SELECT id FROM directory_people EXCEPT SELECT person_id FROM forget_outbox")}
    published_keys: set[tuple[int, str]] = set()
    for row in archive_conn.execute(PUBLISH_QUERY):
        if row["person_id"] not in available:
            continue
        key = f"{row['media_id']}:" + geom_key(row["bbox_x"], row["bbox_y"],
                                                row["bbox_w"], row["bbox_h"])
        published_keys.add((row["person_id"], key))
        conn.execute(
            "INSERT INTO directory_prototypes (person_id, vector, dim, model_name, "
            "model_sha256, preprocessing_id, interval_start, interval_end, origin, "
            "origin_archive, source_key, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(person_id, origin_archive, source_key) DO UPDATE SET "
            "vector = excluded.vector, dim = excluded.dim, "
            "model_name = excluded.model_name, model_sha256 = excluded.model_sha256, "
            "preprocessing_id = excluded.preprocessing_id, "
            "interval_start = excluded.interval_start, "
            "interval_end = excluded.interval_end, origin = excluded.origin",
            (row["person_id"], row["vector"], row["dim"], row["model_name"],
             row["model_sha256"], row["preprocessing_id"], row["interval_start"],
             row["interval_end"], row["origin"], archive_id, key, now))

    # Прототипы этого архива, которых больше нет локально, снимаются: иначе
    # справочник накапливал бы эталоны, отменённые пересчётом.
    # Список эталонов не ограничен лимитом переменных SQLite: у удаления
    # всегда один параметр, даже если людей и возрастных интервалов много.
    stale = [(row["id"],) for row in conn.execute(
        "SELECT id, person_id, source_key FROM directory_prototypes WHERE origin_archive = ?",
        (archive_id,)) if (row["person_id"], row["source_key"]) not in published_keys]
    conn.executemany("DELETE FROM directory_prototypes WHERE id = ?", stale)
    bump(conn)
    return len(published_keys)


def refresh_cache(conn: sqlite3.Connection, archive_conn: sqlite3.Connection,
                  archive_id: str) -> int:
    """Пересобирает кэш чужих прототипов в архивной базе.

    Свои прототипы в кэш не попадают: они уже лежат в `person_prototypes` со
    своими эмбеддингами, и вторая копия того же вектора — лишняя биометрия.
    """
    current = version(conn)
    archive_conn.execute("DELETE FROM directory_prototype_cache")
    total = 0
    for row in conn.execute(
            "SELECT * FROM directory_prototypes WHERE origin_archive <> ? "
            "AND NOT EXISTS (SELECT 1 FROM forget_outbox f "
            "WHERE f.person_id = directory_prototypes.person_id) "
            "ORDER BY person_id, id", (archive_id,)):
        archive_conn.execute(
            "INSERT INTO directory_prototype_cache (prototype_id, person_id, vector, "
            "dim, model_name, model_sha256, preprocessing_id, interval_start, "
            "interval_end, origin_archive, directory_version, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (row["id"], row["person_id"], row["vector"], row["dim"],
             row["model_name"], row["model_sha256"], row["preprocessing_id"],
             row["interval_start"], row["interval_end"], row["origin_archive"],
             current, utcnow()))
        total += 1
    return total


def cache_version(archive_conn: sqlite3.Connection) -> int | None:
    """Версия справочника, из которой построен кэш. None — кэша нет."""
    row = archive_conn.execute(
        "SELECT MAX(directory_version) AS v FROM directory_prototype_cache").fetchone()
    return None if row is None or row["v"] is None else int(row["v"])


# --- удаление ---------------------------------------------------------------

@dataclass
class ForgetTarget:
    target: str
    kind: str
    state: str
    detail: str | None = None


@dataclass
class ForgetReport:
    person_id: int
    alias: str
    targets: list[ForgetTarget] = field(default_factory=list)

    @property
    def pending(self) -> list[ForgetTarget]:
        return [item for item in self.targets if item.state != "done"]

    @property
    def complete(self) -> bool:
        return not self.pending


def plan_forget(conn: sqlite3.Connection, person_id: int, *,
                archive_ids: list[str], replicas: list[str]) -> ForgetReport:
    """Заводит журнал удаления: все места сразу, состояние — `pending`.

    Список составляется до первого удаления. Иначе прерванная команда оставила
    бы часть мест неизвестными, а «удалено» без перечня мест — это утверждение,
    которое нечем проверить.
    """
    row = person(conn, person_id)
    previous = forget_state(conn, person_id)
    if row is None and not previous.targets:
        raise DirectoryError(f"человека {person_id} нет в справочнике")
    alias = previous.alias if previous.targets else row["alias"]

    owner = identity(conn)
    saved = next((item.detail for item in previous.targets if item.target == "directory"), None)
    if saved:
        try:
            binding = json.loads(saved)
            matches = (binding["directory"] == owner and bool(binding["created_at"])
                       and (row is None or row["created_at"] == binding["created_at"]))
        except (TypeError, ValueError, KeyError) as exc:
            raise DirectoryError("Повреждена привязка удаления к справочнику") from exc
        if not matches:
            raise DirectoryError("Запись человека или владелец справочника изменились")
    elif row is not None and owner:
        saved = json.dumps({"directory": owner, "created_at": row["created_at"]})
        conn.execute("UPDATE forget_outbox SET detail = ? WHERE person_id = ? "
                     "AND target = 'directory'", (saved, person_id))

    targets = [ForgetTarget("directory", "technical", "pending", saved)]
    for archive_id in archive_ids:
        targets.append(ForgetTarget(f"archive:{archive_id}", "technical", "pending"))
        targets.append(ForgetTarget(f"cache:{archive_id}", "technical", "pending"))
    existing_replicas = [item for item in previous.targets if item.kind == "human"]
    known_replicas = {item.detail for item in existing_replicas}
    position = max((int(item.target.split(":", 1)[1]) for item in existing_replicas), default=0)
    for replica in dict.fromkeys(replicas):
        if replica in known_replicas:
            continue
        # Внешнюю реплику приложение не видит: закрыть её может только человек,
        # и в отчёте это помечается «подтверждено человеком», а не «проверено».
        position += 1
        targets.append(ForgetTarget(f"replica:{position}", "human", "pending", replica))

    now = utcnow()
    for item in targets:
        conn.execute(
            "INSERT INTO forget_outbox (person_id, alias, target, kind, state, "
            "detail, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(person_id, target) DO NOTHING",
            (person_id, alias, item.target, item.kind, item.state,
             item.detail, now, now))
    return forget_state(conn, person_id)


def check_forget_target(archive_conn: sqlite3.Connection, person_id: int,
                        binding: dict | None) -> None:
    """Проверяет владельца каталога и исходную запись внутри транзакции удаления."""
    row = archive_conn.execute("SELECT created_at FROM people WHERE id = ?",
                               (person_id,)).fetchone()
    owner = get_state(archive_conn, IDENTITY_KEY)
    if binding is None:
        if row is not None:
            raise DirectoryError("Старый журнал удаления не удостоверяет исходную запись человека")
        return
    if ((owner is not None and owner != binding["directory"])
            or (row is not None and row["created_at"] != binding["created_at"])):
        raise DirectoryError("Архив относится к другой записи человека или справочнику")


def mark_forgotten(conn: sqlite3.Connection, person_id: int, target: str, *,
                   state: str = "done", detail: str | None = None) -> None:
    conn.execute(
        "UPDATE forget_outbox SET state = ?, detail = COALESCE(?, detail), "
        "updated_at = ? WHERE person_id = ? AND target = ?",
        (state, detail, utcnow(), person_id, target))


def forget_state(conn: sqlite3.Connection, person_id: int) -> ForgetReport:
    rows = [dict(row) for row in conn.execute(
        "SELECT * FROM forget_outbox WHERE person_id = ? ORDER BY id", (person_id,))]
    alias = rows[0]["alias"] if rows else ""
    return ForgetReport(
        person_id=person_id, alias=alias,
        targets=[ForgetTarget(row["target"], row["kind"], row["state"], row["detail"])
                 for row in rows])


def drop_person(conn: sqlite3.Connection, person_id: int) -> None:
    """Снимает человека из самого справочника. Каскад уносит его прототипы."""
    conn.execute("DELETE FROM directory_people WHERE id = ?", (person_id,))
    conn.execute("DELETE FROM directory_state WHERE key GLOB 'cluster-create:*' AND value = ?",
                 (str(person_id),))
    bump(conn)
