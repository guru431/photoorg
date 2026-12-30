"""Подключение к SQLite и применение миграций.

Все соединения открываются с параметрами раздела 6.1 плана: WAL,
`synchronous=NORMAL`, `busy_timeout=30000`, `foreign_keys=ON`. Инвариант «один
писатель» обеспечивается lock-файлом (модуль `photoorg.locking`), а не
соглашением.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from .migrations import MIGRATIONS, Migration

BUSY_TIMEOUT_MS = 30_000


def utcnow() -> str:
    return datetime.now(tz=timezone.utc).isoformat(timespec="seconds")


def file_uri(database: Path | str, query: str) -> str:
    """URI базы для `sqlite3.connect(uri=True)` — с закодированным путём.

    Путь подставлялся в строку как есть, а в URI три знака означают не себя:
    `?` начинает параметры, `#` — фрагмент, а `%XX` SQLite раскодирует. Каталог
    с любым из них в имени — а на POSIX все три законны, и рабочий контур
    именно POSIX — открывался бы не тот или не открывался вовсе (FINDINGS,
    2026-09-20). Той же функцией пользуются и вспомогательные базы проекта:
    справочник людей, справочник GeoNames и пакет тайлов.

    Двоеточие оставлено незакодированным ради буквы диска на Windows, а прямой
    слэш — ради самого пути.
    """
    return f"file:{quote(Path(database).as_posix(), safe='/:')}?{query}"


def connect(database: Path, *, read_only: bool = False,
            immutable: bool = False) -> sqlite3.Connection:
    """Открывает соединение. read_only использует URI-режим `mode=ro`.

    `immutable=1` — третий режим, и он не «ещё более read_only». Он объявляет
    файл неизменным: SQLite не берёт блокировок вовсе и не смотрит в `-wal`.
    Годится ровно для файла, в который заведомо никто не пишет и чей WAL пуст,
    — то есть для опубликованной резервной копии (`backup._open_copy`). Для
    действующей базы это молчаливое чтение устаревших страниц, поэтому режим и
    не включается ничем, кроме явного требования вызывающего.
    """
    database = Path(database)
    if immutable:
        uri = file_uri(database, "immutable=1")
        conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    elif read_only:
        uri = file_uri(database, "mode=ro")
        conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    else:
        database.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(database, timeout=BUSY_TIMEOUT_MS / 1000)

    conn.row_factory = sqlite3.Row
    # Одна подменяемая шкала времени для сроков очереди и Python-операций.
    conn.create_function("photoorg_now", 0, lambda: utcnow())
    # SQLite открывает файл лениво: `connect` проходит и на том, что базой не
    # является, а отказ приходит здесь, на `journal_mode`. Без закрытия
    # дескриптор жил, пока жив объект исключения, — на Windows файл нельзя было
    # ни переименовать, ни удалить (воспроизведение 2026-10-12).
    try:
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys = ON")
        if not (read_only or immutable):
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA secure_delete = ON")
    except BaseException:
        conn.close()
        raise
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone()
    if row is None:
        return 0
    value = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()["v"]
    return int(value or 0)


def pending(conn: sqlite3.Connection) -> tuple[Migration, ...]:
    current = schema_version(conn)
    return tuple(m for m in MIGRATIONS if m.version > current)


def _literal(value: str) -> str:
    """Строковый литерал SQL. Нужен ровно там, где параметры невозможны."""
    return "'" + value.replace("'", "''") + "'"


def apply_migrations(conn: sqlite3.Connection) -> list[Migration]:
    """Применяет недостающие миграции. Идемпотентно: повторный вызов ничего не делает."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version    INTEGER PRIMARY KEY,
            name       TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    conn.commit()

    applied: list[Migration] = []
    for migration in pending(conn):
        # Миграция и запись её номера — один скрипт с собственными BEGIN/COMMIT.
        # `executescript()` перед выполнением завершает ожидающую транзакцию, то
        # есть внешний `BEGIN IMMEDIATE` до него был бы уже закоммичен: сбой
        # посреди скрипта оставлял бы созданные таблицы без строки в
        # `schema_migrations`, и повторный запуск падал бы на существующем
        # объекте. Управление транзакцией обязано быть внутри самого скрипта.
        # Версия и имя подставляются литералами, а не параметрами, потому что
        # `executescript()` их не принимает: версия приводится к int, строки
        # экранируются, обе величины взяты из кода, а не от пользователя.
        body = migration.sql.rstrip()
        if not body.endswith(";"):
            # Последняя строка миграции может быть комментарием, поэтому
            # разделитель ставится на своей строке, а не встык.
            body += "\n;"
        script = (
            "BEGIN IMMEDIATE;\n"
            f"{body}\n"
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES "
            f"({int(migration.version)}, {_literal(migration.name)}, {_literal(utcnow())});\n"
            "COMMIT;"
        )
        try:
            conn.executescript(script)
        except Exception:
            # Скрипт прерван до COMMIT — транзакция осталась открытой, и откат
            # снимает вместе с ней уже выполненный DDL.
            conn.rollback()
            raise
        applied.append(migration)
    return applied


def is_busy(exc: sqlite3.OperationalError) -> bool:
    """Занятость базы, а не дефект запроса.

    Различие существенно: занятость повторяют, а ошибку SQL повторять
    бессмысленно — её надо показать, иначе «повторите позже» будет вечно
    прятать опечатку в запросе.
    """
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def checkpoint(conn: sqlite3.Connection) -> None:
    """Полный checkpoint с усечением `-wal`: вызывается по завершении этапа."""
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def integrity(conn: sqlite3.Connection) -> tuple[bool, list[str]]:
    problems: list[str] = []
    try:
        for row in conn.execute("PRAGMA integrity_check"):
            value = row[0]
            if value != "ok":
                problems.append(value)
        for row in conn.execute("PRAGMA foreign_key_check"):
            problems.append(f"foreign_key_check: {tuple(row)}")
    except sqlite3.DatabaseError as exc:
        # Повреждение бывает таким, что не выполняется и сама проверка. Это
        # результат проверки, а не отказ инструмента: `backup verify` обязан
        # сказать «копия непригодна», а не упасть с трассировкой.
        problems.append(f"проверка прервана: {exc}")
    return (not problems, problems)


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Число строк по таблицам — используется `backup verify` и `jobs status`."""
    tables = [
        row["name"] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    # Имена приходят из sqlite_master, но подставляются в текст запроса, поэтому
    # квотируются как идентификаторы — правило одно для всех интерполяций в SQL.
    return {name: conn.execute(
        'SELECT COUNT(*) AS c FROM "%s"' % name.replace('"', '""')).fetchone()["c"]
        for name in tables}


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO app_state (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
        "updated_at = excluded.updated_at",
        (key, value, utcnow()),
    )


def get_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None
