r"""Ручная разметка: коррекция дат, теги и имена событий (этап 3б).

Три правила, общие для всех операций этого модуля:

* **ручное решение не теряется.** Коррекция даты не изменяет `media_metadata`:
  исходная дата остаётся фактом, а поверх неё лежит действующая (раздел 2.3
  плана). Отмена — это `revoked_at`, а не удаление строки;
* **обратимость проверяется, а не декларируется.** Сдвиг даты для папки и его
  отмена возвращают ровно исходное значение, потому что действующая дата всегда
  пересчитывается из базовой и списка активных коррекций, а не правится на месте;
* **каждое изменение попадает в `audit_log`** с идентификатором пакета: массовая
  операция отменяется одной обратной по этому идентификатору;

* **коррекция даты не оставляет производные результаты без присмотра.** Дата —
  вход для подбора координат, серий, дубликатов и возрастных интервалов лиц.
  Кандидаты координат вычислены из неё вместе с `offset_seconds` для
  `GPSDateStamp`, поэтому после изменения даты они помечаются устаревшими, и
  запись в оригиналы блокируется до пересчёта и повторного подтверждения.
  Остальные этапы состояние между прогонами не хранят: они читают действующую
  дату из `media_effective_dates` и согласуются при следующем запуске.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from .db import utcnow
from .metadata.normalize import FILE_SOURCES

# Приложение однопользовательское, но колонка автора в схеме есть с этапа 1:
# журнал ручных решений без автора бесполезен, как только пользователей станет два.
AUTHOR = "local"

SCOPE_MEDIA = "media"
SCOPE_FOLDER = "folder"

KIND_SHIFT = "shift"
KIND_REPLACE = "replace"

SOURCE_METADATA = "metadata"

CHUNK = 400


@dataclass(frozen=True)
class Override:
    id: int
    scope_type: str
    scope_value: str
    kind: str
    seconds: int | None
    value: str | None


class ReviewError(Exception):
    """Операция отклонена: значение не разбирается или область пуста."""


# --- разбор и арифметика дат ------------------------------------------------

# Фотографии нет и двухсот лет, поэтому сдвиг больше трёх веков не переводит ни
# одну дату съёмки в возможную — это опечатка. Век был бы тесен: папку сканов
# 1905 года, оцифрованных в 2015-м, законно сдвигают на 110 лет. Предел держит и
# результат внутри `datetime`: сдвиг в тысячелетия давал `OverflowError` в
# `shift_iso`, а строка из тысяч цифр — `ValueError` в `int()`, и обе доходили
# до человека ответом 500 вместо отказа (FINDINGS, 2026-09-26).
MAX_OFFSET_SECONDS = 300 * 366 * 24 * 3600


def parse_offset(text: str) -> int:
    """`+1:30`, `-02:15:30`, `+3600` → секунды."""
    raw = (text or "").strip().replace(" ", "")
    if not raw:
        raise ReviewError("сдвиг не задан")
    sign = -1 if raw[0] == "-" else 1
    if raw[0] in "+-":
        raw = raw[1:]
    parts = raw.split(":")
    # `isascii` рядом с `isdigit`: «²» для `isdigit` цифра, а `int` её не берёт.
    if (len(parts) > 3 or len(raw) > 20
            or not all(part.isascii() and part.isdigit() for part in parts)):
        raise ReviewError(f"сдвиг не разбирается: {text!r}. Формат ±ЧЧ:ММ:СС")
    if len(parts) == 1:
        seconds = int(parts[0])
    else:
        values = [int(part) for part in parts] + [0] * (3 - len(parts))
        seconds = values[0] * 3600 + values[1] * 60 + values[2]
    if seconds > MAX_OFFSET_SECONDS:
        raise ReviewError(f"сдвиг {text!r} больше трёх веков — это опечатка: "
                          "ни одну дату съёмки на столько не сдвинуть")
    return sign * seconds


def format_offset(seconds: int) -> str:
    sign = "-" if seconds < 0 else "+"
    seconds = abs(int(seconds))
    return f"{sign}{seconds // 3600:d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def parse_datetime(text: str) -> str:
    """Ввод человека → канонический ISO-8601 без изменения смысла."""
    raw = (text or "").strip().replace("/", "-")
    if not raw:
        raise ReviewError("дата не задана")
    if " " in raw and "T" not in raw:
        raw = raw.replace(" ", "T", 1)
    if len(raw) == 10:
        raw += "T00:00:00"
    if len(raw) == 16:
        raw += ":00"
    try:
        return datetime.fromisoformat(raw).isoformat(timespec="seconds")
    except ValueError as exc:
        raise ReviewError(
            f"дата не разбирается: {text!r}. Формат ГГГГ-ММ-ДД ЧЧ:ММ:СС") from exc


def shift_iso(value: str, seconds: int) -> str:
    """Сдвиг с сохранением формы: наивная дата остаётся наивной."""
    moment = datetime.fromisoformat(value) + timedelta(seconds=seconds)
    return moment.isoformat(timespec="seconds")


def apply_overrides(base: str | None, overrides) -> tuple[str | None, str, int | None]:
    """Базовая дата и активные коррекции по порядку → действующая дата."""
    value, source, origin = base, SOURCE_METADATA, None
    for item in overrides:
        if item.kind == KIND_REPLACE:
            value, source, origin = item.value, KIND_REPLACE, item.id
        elif item.kind == KIND_SHIFT and value:
            # Сдвинуть отсутствующую дату нельзя: сдвиг относителен, и без
            # базового значения он означал бы выдуманную дату.
            value, source, origin = shift_iso(value, item.seconds or 0), KIND_SHIFT, item.id
    return value, source, origin


# --- активные коррекции -----------------------------------------------------

# Буквальный префикс нормализованного пути, включая завершающий разделитель.
ACTIVE_OVERRIDES_FOR_MEDIA = (
    "FROM date_overrides WHERE revoked_at IS NULL AND "
    "((scope_type = 'media' AND scope_value = ?) OR "
    "(scope_type = 'folder' AND substr(?, 1, length(scope_value)) = scope_value)) "
    "ORDER BY id")


def active_overrides(conn) -> tuple[dict[int, list[Override]], list[Override]]:
    """Активные коррекции: по файлам и по папкам отдельно.

    Папочные не отбираются запросом с LIKE: имя папки может содержать `%` и `_`,
    и LIKE молча совпал бы не с той папкой. Их мало — фильтрация идёт в Python.
    """
    by_media: dict[int, list[Override]] = {}
    folders: list[Override] = []
    for row in conn.execute(
            "SELECT id, scope_type, scope_value, kind, seconds, value FROM date_overrides "
            "WHERE revoked_at IS NULL ORDER BY id"):
        item = Override(row["id"], row["scope_type"], row["scope_value"], row["kind"],
                        row["seconds"], row["value"])
        if item.scope_type == SCOPE_MEDIA:
            by_media.setdefault(int(item.scope_value), []).append(item)
        else:
            folders.append(item)
    return by_media, folders


def folder_key(rel_dir: str) -> str:
    """Ключ папки: регистронезависимый, с завершающим разделителем.

    Разделитель обязателен, иначе `2020\\Май` захватило бы и `2020\\Майка`.
    """
    key = (rel_dir or "").replace("/", "\\").strip("\\").lower()
    return f"{key}\\" if key else ""


def recompute(conn, media_ids) -> int:
    """Пересчитывает действующую дату указанных файлов из базовой и коррекций.

    Кадры, у которых дата действительно изменилась, помечают зависящие от неё
    результаты устаревшими (`invalidate_by_date`).
    """
    ids = list(media_ids)
    if not ids:
        return 0

    by_media, folders = active_overrides(conn)
    now = utcnow()
    updated = 0
    changed: list[int] = []

    for start in range(0, len(ids), CHUNK):
        chunk = ids[start:start + CHUNK]
        placeholders = ",".join("?" * len(chunk))
        rows = list(conn.execute(
            f"SELECT f.id, f.rel_path_key, m.datetime_original, d.effective_at "
            f"FROM media_files f "
            f"LEFT JOIN media_metadata m ON m.media_id = f.id "
            f"LEFT JOIN media_dates d ON d.media_id = f.id "
            f"WHERE f.id IN ({placeholders})", chunk))

        for row in rows:
            applicable = [item for item in folders
                          if row["rel_path_key"].startswith(item.scope_value)]
            applicable += by_media.get(row["id"], [])
            applicable.sort(key=lambda item: item.id)

            value, source, origin = apply_overrides(row["datetime_original"], applicable)
            previous = row["effective_at"] or row["datetime_original"]
            if value != previous:
                changed.append(row["id"])
            conn.execute(
                "INSERT INTO media_dates (media_id, effective_at, source, override_id, "
                "updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(media_id) DO UPDATE SET effective_at = excluded.effective_at, "
                "source = excluded.source, override_id = excluded.override_id, "
                "updated_at = excluded.updated_at",
                (row["id"], value, source, origin, now))
            updated += 1

    invalidate_by_date(conn, changed)
    return updated


@dataclass(frozen=True)
class StaleSummary:
    """Что перестало соответствовать дате после её коррекции."""
    media: int = 0
    geo_candidates: int = 0
    geo_confirmed: int = 0

    @property
    def empty(self) -> bool:
        return not (self.geo_candidates or self.geo_confirmed)


def invalidate_by_date(conn, media_ids) -> StaleSummary:
    """Помечает устаревшими результаты, вычисленные из прежней даты кадра.

    Помечается, а не удаляется: подтверждённая человеком география — это его
    решение, и тихо стирать его нельзя. Но и записывать её в оригинал больше
    нельзя: координата взята из трека на момент прежней даты, а `offset_seconds`
    даёт `GPSDateStamp` для неё же. Пара «новая дата + старая координата»
    несогласована, и `export-write-job` такие кадры не выпускает.

    Остальные зависящие от даты этапы — серии, классы дубликатов, прототипы лиц
    и предложения — состояние не хранят между прогонами: они читают действующую
    дату и приходят в согласие при следующем запуске. Их список печатается
    человеку как то, что нужно пересчитать.
    """
    ids = list(media_ids)
    if not ids:
        return StaleSummary()

    stale = confirmed = 0
    for start in range(0, len(ids), CHUNK):
        chunk = ids[start:start + CHUNK]
        placeholders = ",".join("?" * len(chunk))
        confirmed += conn.execute(
            f"SELECT COUNT(*) AS n FROM geo_candidates WHERE date_stale = 0 "
            f"AND status = 'confirmed' AND media_id IN ({placeholders})",
            chunk).fetchone()["n"]
        stale += conn.execute(
            f"UPDATE geo_candidates SET date_stale = 1 "
            f"WHERE date_stale = 0 AND media_id IN ({placeholders})", chunk).rowcount
    return StaleSummary(media=len(ids), geo_candidates=stale, geo_confirmed=confirmed)


def media_in_scope(conn, scope_type: str, scope_value: str) -> list[int]:
    if scope_type == SCOPE_MEDIA:
        try:
            return [int(scope_value)]
        except ValueError as exc:
            raise ReviewError(f"неверный идентификатор кадра: {scope_value!r}") from exc
    # substr вместо LIKE по той же причине: спецсимволы в именах папок.
    return [row["id"] for row in conn.execute(
        "SELECT id FROM media_files WHERE substr(rel_path_key, 1, ?) = ? "
        "AND state = 'indexed' ORDER BY id",
        (len(scope_value), scope_value))]


# --- операции ---------------------------------------------------------------

def audit(conn, *, action: str, object_type: str, object_id, old_value, new_value,
          batch_id: str, author: str = AUTHOR) -> None:
    conn.execute(
        "INSERT INTO audit_log (action, object_type, object_id, old_value, new_value, "
        "author, created_at, batch_id) VALUES (?,?,?,?,?,?,?,?)",
        (action, object_type, object_id, old_value, new_value, author, utcnow(), batch_id))


def add_override(conn, *, scope_type: str, scope_value: str, kind: str,
                 seconds: int | None = None, value: str | None = None,
                 reason: str | None = None, author: str = AUTHOR) -> tuple[int, int]:
    """Ставит коррекцию и пересчитывает затронутые файлы. Возвращает (id, файлов)."""
    if scope_type == SCOPE_FOLDER:
        scope_value = folder_key(scope_value)
    targets = media_in_scope(conn, scope_type, scope_value)
    if not targets:
        raise ReviewError("в области действия нет проиндексированных файлов")

    batch_id = uuid.uuid4().hex
    cursor = conn.execute(
        "INSERT INTO date_overrides (scope_type, scope_value, kind, seconds, value, "
        "reason, author, batch_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (scope_type, scope_value, kind, seconds, value, reason, author, batch_id,
         utcnow()))
    override_id = int(cursor.lastrowid)

    recompute(conn, targets)
    audit(conn, action=f"date-{kind}", object_type="date_override",
          object_id=override_id, old_value=None,
          new_value=format_offset(seconds) if kind == KIND_SHIFT else value,
          batch_id=batch_id, author=author)
    return override_id, len(targets)


#: Кандидаты на дату из времени файла: там, где даты нет вовсе, и там, где она
#: выведена приложением (из имени папки или mtime). Кадры с датой, которую
#: сообщил сам файл (`FILE_SOURCES`), сюда не попадают — у них есть показание.
#: Список был записан литералом без `media-created`, и дату контейнера, которую
#: лента происхождения называет фактом, заменяло время синхронизации (ревью
#: 2026-10-26).
MTIME_QUERY = f"""
SELECT f.id, f.rel_path, f.mtime_ns, f.size, f.content_hash,
       mm.datetime_original, mm.datetime_source, ed.effective_at
FROM media_files f
LEFT JOIN media_metadata mm ON mm.media_id = f.id
LEFT JOIN media_effective_dates ed ON ed.media_id = f.id
WHERE f.state = 'indexed' AND f.mtime_ns IS NOT NULL
  AND (mm.datetime_source IS NULL
       OR mm.datetime_source NOT IN ({", ".join(f"'{s}'" for s in FILE_SOURCES)}))
  AND ed.override_id IS NULL
"""


def mtime_candidates(conn, *, folder: str | None = None,
                     limit: int = 500, media_ids=None) -> list[dict]:
    """Кадры, которым время файла может дать дату съёмки.

    Предпросмотр обязателен, и вот почему: у файлов, прошедших через Syncthing и
    Resilio, время изменения часто равно времени синхронизации. Такая «дата
    съёмки» — это дата переноса файла на этот компьютер, и увидеть её человек
    обязан до того, как она станет действующей, а не после.
    """
    query = MTIME_QUERY
    params: list = []
    if folder:
        key = folder_key(folder)
        query += " AND substr(f.rel_path_key, 1, ?) = ?"
        params += [len(key), key]
    rows = []
    if media_ids is None:
        batches = [("", [])]
    else:
        ordered = sorted(set(int(value) for value in media_ids))
        batches = []
        for start in range(0, len(ordered), CHUNK):
            chunk = ordered[start:start + CHUNK]
            batches.append((f" AND f.id IN ({','.join('?' for _ in chunk)})", chunk))

    for condition, selection in batches:
        remaining = limit - len(rows)
        if remaining <= 0:
            break
        for row in conn.execute(query + condition + " ORDER BY f.id LIMIT ?",
                                [*params, *selection, remaining]):
            item = dict(row)
            item["proposed"] = datetime.fromtimestamp(
                row["mtime_ns"] / 1e9).replace(microsecond=0).isoformat()
            rows.append(item)
    return rows


def mtime_snapshot(rows: list[dict], *, scope: str = "", media_ids=()) -> str:
    value = json.dumps([scope, sorted(set(media_ids)), rows], sort_keys=True)
    return hashlib.sha256(value.encode()).hexdigest()


def dates_from_mtime(conn, media_ids, *, author: str = AUTHOR,
                     snapshot: str | None = None, scope: str = "") -> int:
    """Ставит дату файла действующей датой съёмки — коррекцией в базе.

    Первый из двух шагов: здесь ничего не пишется в оригиналы. Коррекция
    обратима (`revoke_override`), пересчёт идёт по общему правилу, и только
    отдельная команда записи переносит получившуюся дату в файл. Прямая дорога
    mtime → EXIF дала бы необратимое изменение без следа.
    """
    ordered = sorted(set(int(value) for value in media_ids))
    if not ordered:
        raise ReviewError("не выбрано ни одного кадра")

    # Порциями, как `recompute` ниже по этому же списку: `dates from-mtime
    # --limit` выше предела переменных SQLite (32 766 у 3.50.4 из `.venv`,
    # проверено 2026-10-12) ронял команду `OperationalError` до первой записи
    # (FINDINGS, 2026-10-10).
    rows = mtime_candidates(conn, media_ids=ordered, limit=len(ordered))
    if snapshot is not None and mtime_snapshot(rows, scope=scope, media_ids=ordered) != snapshot:
        raise ReviewError("Выборка изменилась. Проверьте даты в новом предпросмотре.")
    batch_id = uuid.uuid4().hex
    applied = 0
    for row in rows:
        media_id = row["id"]
        value = row["proposed"]
        cursor = conn.execute(
            "INSERT INTO date_overrides (scope_type, scope_value, kind, seconds, "
            "value, reason, author, batch_id, created_at) "
            "VALUES (?,?,?,NULL,?,?,?,?,?)",
            (SCOPE_MEDIA, str(media_id), KIND_REPLACE, value,
             "дата файла", author, batch_id, utcnow()))
        audit(conn, action="date-from-mtime", object_type="date_override",
              object_id=int(cursor.lastrowid), old_value=None, new_value=value,
              batch_id=batch_id, author=author)
        applied += 1
    if applied:
        recompute(conn, [row["id"] for row in rows])
    return applied


def revoke_override(conn, override_id: int, *, author: str = AUTHOR) -> int:
    """Отменяет коррекцию. Файлы возвращаются к значению без неё."""
    row = conn.execute(
        "SELECT scope_type, scope_value, batch_id, revoked_at FROM date_overrides "
        "WHERE id = ?", (override_id,)).fetchone()
    if row is None:
        raise ReviewError(f"коррекция {override_id} не найдена")
    if row["revoked_at"]:
        return 0

    conn.execute("UPDATE date_overrides SET revoked_at = ? WHERE id = ?",
                 (utcnow(), override_id))
    targets = media_in_scope(conn, row["scope_type"], row["scope_value"])
    recompute(conn, targets)
    audit(conn, action="date-revoke", object_type="date_override",
          object_id=override_id, old_value=None, new_value=None,
          batch_id=row["batch_id"] or uuid.uuid4().hex, author=author)
    return len(targets)


def set_event_name(conn, rel_dir: str, name: str, *, author: str = AUTHOR) -> str:
    name = (name or "").strip()
    if not name:
        raise ReviewError("имя события пустое")
    key = folder_key(rel_dir)
    if not key:
        raise ReviewError("корень архива событием не является")

    previous = conn.execute("SELECT name FROM events WHERE rel_dir_key = ?",
                            (key,)).fetchone()
    conn.execute(
        "INSERT INTO events (rel_dir_key, rel_dir, name, author, updated_at) "
        "VALUES (?,?,?,?,?) ON CONFLICT(rel_dir_key) DO UPDATE SET "
        "name = excluded.name, rel_dir = excluded.rel_dir, author = excluded.author, "
        "updated_at = excluded.updated_at",
        (key, rel_dir, name, author, utcnow()))
    audit(conn, action="event-rename", object_type="event", object_id=None,
          old_value=previous["name"] if previous else None, new_value=name,
          batch_id=uuid.uuid4().hex, author=author)
    return name


def add_tag(conn, media_id: int, tag: str, *, author: str = AUTHOR) -> str:
    tag = (tag or "").strip()
    if not tag:
        raise ReviewError("тег пустой")
    conn.execute(
        "INSERT INTO media_tags (media_id, tag, author, created_at) VALUES (?,?,?,?) "
        "ON CONFLICT(media_id, tag) DO NOTHING",
        (media_id, tag, author, utcnow()))
    audit(conn, action="tag-add", object_type="media", object_id=media_id,
          old_value=None, new_value=tag, batch_id=uuid.uuid4().hex, author=author)
    return tag


def remove_tag(conn, media_id: int, tag: str, *, author: str = AUTHOR) -> None:
    conn.execute("DELETE FROM media_tags WHERE media_id = ? AND tag = ?",
                 (media_id, tag))
    audit(conn, action="tag-remove", object_type="media", object_id=media_id,
          old_value=tag, new_value=None, batch_id=uuid.uuid4().hex, author=author)
