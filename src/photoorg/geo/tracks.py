r"""Импорт внешних треков в единую таблицу точек (этап 7б.1).

Источников четыре, и они устроены по-разному, поэтому у каждого свой адаптер, а
общего у них ровно одно: последовательность `(ts_utc, широта, долгота, высота?,
точность?)`. Дальше конвейеру всё равно, откуда точка.

Три вещи, ради которых модуль написан именно так:

* **поправка времени применяется на импорте, а не на сопоставлении.** Величина
  и граница поправки задаются конфигурацией источника и пишутся в
  `track_sources` и в отчёт; точка, попавшая в таблицу, уже в настоящем UTC.
  Если бы поправка жила в сопоставлении, каждый следующий алгоритм должен был бы
  помнить о ней сам.

  Кому поправка нужна — свойство конкретной выгрузки, а не кода. Измерение
  2026-08-04 установило: сдвинута на −4 часа **выгрузка GPX**
  (`location_history_json_converter_my.py` записал в `<time>` местное московское
  время вместо UTC), а время OpenGTS верно на всём протяжении. Прежнее
  объяснение — «дефект `run.php:68` сдвинул точки OpenGTS» — опровергнуто
  сверкой со снимками, у которых есть родной GPS (`GPSDateStamp` всегда UTC):
  для OpenGTS медиана расхождения без поправки 7–50 м, с поправкой — километры;
  для GPX наоборот. Подробности и таблица — в `PLAN.md`, раздел «Этап 7б»;

* **высота OpenGTS не импортируется вовсе.** Измерено: поле `altitude` нулевое
  во всех 1.39 млн записей. Нуль, записанный как высота, неотличим от уровня
  моря. У PhoneTrack высота настоящая, и она импортируется;

* **драйвер СУБД не входит в зависимости.** Проект ставится с
  `--require-hashes`, а MySQL нужен ровно двум командам и только на этой машине.
  Соединение открывается лениво (`pymysql` либо `mysql-connector`), а сам адаптер
  работает с любым DB-API-соединением — благодаря этому его тесты идут на SQLite
  без сети, и офлайн-проверка не превращается в фикцию.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree

from .geometry import haversine

KIND_GPX = "gpx"
KIND_OPENGTS = "opengts"
KIND_PHONETRACK = "phonetrack"
KIND_PHOTO_EXIF = "photo-exif"

KINDS = (KIND_PHOTO_EXIF, KIND_PHONETRACK, KIND_OPENGTS, KIND_GPX)

# Причины отбрасывания. Каждая считается отдельно: «отброшено 700 точек» без
# разбивки не позволяет отличить мусор в источнике от ошибки разбора.
REJECT_TIME = "time-invalid"
REJECT_RANGE = "coordinates-out-of-range"
REJECT_ZERO = "coordinates-zero"
REJECT_LOCAL_TIME = "local-time-only"
REJECT_UNPARSED = "unparsed"
REJECT_BEFORE_SOURCE = "before-device-existed"

# Точки ближе этого порога друг к другу считаются одной и той же: у OpenGTS
# `xiaomi` и PhoneTrack `POCOF1` — один аппарат с перекрывающимися периодами.
DEDUP_SECONDS = 5
DEDUP_METRES = 50.0

BATCH = 2000


class TrackError(Exception):
    """Источник недоступен или непригоден: импорт этого источника прекращается."""


@dataclass(frozen=True)
class TrackPoint:
    ts_utc: int
    latitude: float
    longitude: float
    altitude: float | None = None
    accuracy_m: float | None = None
    speed_kph: float | None = None


@dataclass
class SourceSpec:
    """Паспорт источника: то, что попадёт в `track_sources` и в отчёт."""
    code: str
    kind: str
    device: str | None = None
    owner: str | None = None
    priority: int = 100
    offset_seconds: int = 0
    offset_until: int | None = None
    # Эпоха появления устройства. Точка раньше неё физически невозможна: в
    # PhoneTrack шесть записей помечены 2011 годом при телефоне 2019 года.
    valid_from: int | None = None
    origin: str | None = None


@dataclass
class SourceResult:
    spec: SourceSpec
    source_id: int
    read: int = 0
    accepted: int = 0        # прошло проверку в этом прогоне
    total: int = 0           # строк в базе после импорта: повтор их не удваивает
    rejected: dict = field(default_factory=dict)
    first_ts: int | None = None
    last_ts: int | None = None
    shifted: int = 0
    digest: str | None = None

    def as_dict(self) -> dict:
        return {"code": self.spec.code, "kind": self.spec.kind,
                "read": self.read, "accepted": self.accepted, "total": self.total,
                "rejected": dict(self.rejected), "shifted": self.shifted}


# --- разбор времени ---------------------------------------------------------

_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})")
_EXIF_DATE_RE = re.compile(r"^(\d{4})[:-](\d{2})[:-](\d{2})$")
_EXIF_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2}):(\d{2})")


def iso_to_epoch(text: str) -> int | None:
    """ISO-8601 в UTC → эпоха. Смещение пояса учитывается, если оно указано."""
    match = _ISO_RE.match((text or "").strip())
    if not match:
        return None
    # Регулярное выражение проверяет форму, а не календарь. Одна метка вида
    # `2012-13-01` в GPX роняла `datetime` и вместе с ним импорт всего файла,
    # а не отбраковывала точку в `time-invalid` (FINDINGS, 2026-10-25).
    try:
        moment = datetime(*(int(part) for part in match.groups()), tzinfo=timezone.utc)
    except ValueError:
        return None
    tail = text.strip()[match.end():]
    zone = re.match(r"^(?:\.\d+)?([+-])(\d{2}):?(\d{2})$", tail)
    if zone:
        sign = 1 if zone.group(1) == "-" else -1
        moment = moment.replace(tzinfo=timezone.utc)
        return int(moment.timestamp()) + sign * (int(zone.group(2)) * 3600
                                                 + int(zone.group(3)) * 60)
    return int(moment.timestamp())


def epoch_to_iso(value: int | None) -> str | None:
    if value is None:
        return None
    try:
        moment = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=int(value))
    except OverflowError:
        return None
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def gps_stamp_to_epoch(stamp, clock) -> int | None:
    """`GPSDateStamp` + `GPSTimeStamp` → эпоха. Время GPS всегда UTC."""
    date_match = _EXIF_DATE_RE.match(str(stamp or "").strip())
    time_match = _EXIF_TIME_RE.match(str(clock or "").strip())
    if not date_match or not time_match:
        return None
    try:
        moment = datetime(int(date_match[1]), int(date_match[2]), int(date_match[3]),
                          int(time_match[1]), int(time_match[2]), int(time_match[3]),
                          tzinfo=timezone.utc)
    except ValueError:
        return None
    return int(moment.timestamp())


# --- подключение к внешней базе ---------------------------------------------

class Database:
    """DB-API-соединение с единым стилем плейсхолдеров.

    Запросы модуля написаны с `?`; для MySQL они переписываются в `%s`. Разные
    стили — единственное, что отличает драйверы в объёме этих четырёх запросов.
    """

    def __init__(self, connection, placeholder: str = "?", label: str = "") -> None:
        self.connection = connection
        self.placeholder = placeholder
        self.label = label

    def rows(self, sql: str, params: tuple = ()):
        statement = sql if self.placeholder == "?" else sql.replace("?", "%s")
        cursor = self.connection.cursor()
        try:
            cursor.execute(statement, params)
            while True:
                chunk = cursor.fetchmany(BATCH)
                if not chunk:
                    return
                yield from chunk
        finally:
            cursor.close()

    def close(self) -> None:
        try:
            self.connection.close()
        except Exception:            # noqa: BLE001 — закрытие не должно ронять импорт
            pass


def open_database(dsn: str) -> Database:
    """Соединение по DSN. Драйвер импортируется лениво и только здесь.

    Поддерживаются `mysql://пользователь:пароль@хост:порт/база` и
    `sqlite:///путь` — второе нужно тестам и разбору выгрузок: адаптеру всё
    равно, какой драйвер отдаёт строки.
    """
    parsed = urlparse(dsn)
    if parsed.scheme in ("sqlite", "sqlite3"):
        import sqlite3  # noqa: PLC0415

        path = unquote(parsed.path or "")
        if parsed.netloc or not path:
            # `sqlite://имя` кладёт имя в netloc, путь остаётся пустым, а
            # `sqlite3.connect("")` молча открывает временную пустую базу
            # (FINDINGS, 2026-10-17).
            raise TrackError(f"в DSN {safe_origin(dsn)!r} нет пути к файлу: "
                             "ожидается sqlite:///путь, путь абсолютный")
        if path.startswith("/") and re.match(r"^/[A-Za-z]:", path):
            path = path[1:]
        if not os.path.isfile(path):
            # Источник только читается, а `connect` на месте опечатки в пути
            # создал бы пустой файл и ответил «нет таблицы».
            raise TrackError(f"файла базы трека нет: {path}")
        return Database(sqlite3.connect(path), "?", label=f"sqlite:{path}")

    if parsed.scheme not in ("mysql", "mariadb"):
        raise TrackError(f"неизвестная схема подключения: {parsed.scheme!r}. "
                         "Ожидается mysql:// или sqlite:///")

    settings = {
        "host": parsed.hostname or "127.0.0.1",
        "port": parsed.port or 3306,
        "user": unquote(parsed.username or ""),
        "password": unquote(parsed.password or ""),
        "database": (parsed.path or "/").lstrip("/"),
    }
    label = f"mysql://{settings['host']}:{settings['port']}/{settings['database']}"

    try:
        import pymysql  # noqa: PLC0415

        return Database(pymysql.connect(charset="utf8mb4", **settings), "%s", label)
    except ImportError:
        pass
    try:
        import mysql.connector  # noqa: PLC0415

        return Database(mysql.connector.connect(**settings), "%s", label)
    except ImportError as exc:
        raise TrackError(
            "Для чтения MySQL нужен драйвер, а он намеренно не входит в "
            "зависимости проекта: установите pymysql в то же окружение "
            "(pip install pymysql) либо выключите источник в конфигурации."
        ) from exc


def safe_origin(dsn: str) -> str:
    """DSN без учётных данных: строка попадает в базу и в отчёт."""
    parsed = urlparse(dsn)
    if parsed.scheme in ("sqlite", "sqlite3"):
        return f"{parsed.scheme}:{parsed.path}"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{parsed.hostname or ''}{port}/" \
           f"{(parsed.path or '/').lstrip('/')}"


# --- адаптеры ---------------------------------------------------------------

def iter_gpx(path: str | os.PathLike[str]):
    """Точки GPX. Разбор потоковый: файл выгрузки — сотни мегабайт.

    `iterparse` с очисткой обработанных элементов держит в памяти одну точку, а
    не дерево целиком. Пространство имён игнорируется: у выгрузок разных лет оно
    разное, а имена тегов — нет.

    Одного `clear()` для этого мало: очищенный элемент остаётся в списке детей
    родителя, и на выгрузке в 1.39 млн точек в памяти копились миллионы пустых
    `Element` — сотни мегабайт на время импорта (FINDINGS, 2026-09-20). Поэтому
    разобранная точка ещё и отвязывается от родителя, а родителя даёт стек
    открытых элементов: у `xml.etree` ссылки вверх нет.
    """
    stack: list = []
    for event, element in ElementTree.iterparse(os.fspath(path),
                                                events=("start", "end")):
        if event == "start":
            stack.append(element)
            continue
        stack.pop()
        tag = element.tag.rsplit("}", 1)[-1]
        if tag not in ("trkpt", "wpt"):
            continue
        time_text = None
        elevation = None
        for child in element:
            name = child.tag.rsplit("}", 1)[-1]
            if name == "time":
                time_text = child.text
            elif name == "ele":
                elevation = child.text
        yield {"lat": element.get("lat"), "lon": element.get("lon"),
               "time": time_text, "ele": elevation}
        element.clear()
        if stack:
            stack[-1].remove(element)


def iter_opengts(database: Database, device: str):
    """`EventData` OpenGTS. `altitude` не читается: измерено — нулевая у всех."""
    return database.rows(
        "SELECT timestamp, latitude, longitude, speedKPH FROM EventData "
        "WHERE deviceID = ? ORDER BY timestamp", (device,))


def iter_phonetrack(database: Database, session: str, device: str):
    """`oc_phonetrack_points`. Высота и точность здесь достоверны и импортируются."""
    return database.rows(
        "SELECT p.timestamp, p.lat, p.lon, p.altitude, p.accuracy, p.speed "
        "FROM oc_phonetrack_points p "
        "JOIN oc_phonetrack_devices d ON d.id = p.deviceid "
        "JOIN oc_phonetrack_sessions s ON s.id = d.session_id "
        "WHERE s.name = ? AND d.name = ? ORDER BY p.timestamp", (session, device))


def walk_photos(roots, extensions: tuple[str, ...], *,
                exclude_dirs=(), exclude_globs=()) -> list[str]:
    """Файлы каталогов-доноров. Каталоги читаются, но архивом не становятся.

    Правила исключения — те же, что у обхода архива. Донорские каталоги живут
    рядом с бэкапами и версионированными копиями синхронизаторов: без обрезки
    `.stversions`, `.sync` и файлов-конфликтов в трек попадали бы исторические
    JPEG, то есть координаты, которые владелец уже удалил.
    """
    from ..scanner.walk import STATE_FILE, Walker  # noqa: PLC0415

    wanted = {item.lower() for item in extensions}
    found: list[str] = []
    for root in roots:
        walker = Walker(root, exclude_dirs=exclude_dirs, exclude_globs=exclude_globs)
        if not os.path.isdir(walker.root_extended):
            raise TrackError(f"каталог-донор недоступен: {root}")
        for entry in walker:
            if entry.kind == STATE_FILE and os.path.splitext(entry.rel_path)[1].lower() in wanted:
                found.append(walker.plain(entry.rel_path))
        if walker.stats.access_errors:
            item, error = walker.stats.access_errors[0]
            raise TrackError(f"не удалось прочитать каталог-донор {root}, {item}: {error}")
    found.sort()
    return found


def iter_photo_exif(exiftool_path, files: list[str], *, io_workers: int = 4,
                    assume_offset_seconds: int | None = None):
    """Координаты снимков-доноров. Снимок телефона — это точка трека.

    Источник разрежен, зато точен и не подвержен дефектам импорта: время берётся
    из `GPSDateStamp`/`GPSTimeStamp`, которые всегда UTC. Если их нет, в дело
    идёт `DateTimeOriginal` вместе с записанным телефоном смещением пояса
    (`OffsetTimeOriginal`) — это измерение, а не догадка. И только когда нет ни
    того, ни другого, кадр годится лишь при явно заданном смещении, иначе
    отбрасывается в категорию `local-time-only`, а не записывается наугад.
    """
    from ..metadata.exiftool import chunks  # noqa: PLC0415
    from ..scanner.runner import ExifToolPool  # noqa: PLC0415

    tags = ("GPSLatitude", "GPSLongitude", "GPSLatitudeRef", "GPSLongitudeRef",
            "GPSAltitude", "GPSAltitudeRef", "GPSDateStamp", "GPSTimeStamp",
            "GPSDateTime", "GPSHPositioningError", "DateTimeOriginal",
            "OffsetTimeOriginal", "OffsetTime")

    with ExifToolPool(exiftool_path, size=max(1, min(4, io_workers))) as pool:
        for block in chunks(files, 600):
            records, _ = pool.read(block, tags=tags, duplicates=False)
            for record in records.values():
                yield {"record": record, "assume": assume_offset_seconds}


# --- нормализация -----------------------------------------------------------

def _as_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_gpx(raw: dict) -> tuple[TrackPoint | None, str | None]:
    latitude, longitude = _as_float(raw.get("lat")), _as_float(raw.get("lon"))
    moment = iso_to_epoch(raw.get("time") or "")
    if latitude is None or longitude is None:
        return None, REJECT_UNPARSED
    if moment is None:
        return None, REJECT_TIME
    return TrackPoint(moment, latitude, longitude,
                      altitude=_as_float(raw.get("ele"))), None


def normalize_opengts(raw) -> tuple[TrackPoint | None, str | None]:
    moment, latitude, longitude, speed = raw[0], _as_float(raw[1]), _as_float(raw[2]), \
        _as_float(raw[3])
    if latitude is None or longitude is None or moment is None:
        return None, REJECT_UNPARSED
    return TrackPoint(int(moment), latitude, longitude, speed_kph=speed), None


def normalize_phonetrack(raw) -> tuple[TrackPoint | None, str | None]:
    moment = raw[0]
    latitude, longitude = _as_float(raw[1]), _as_float(raw[2])
    if latitude is None or longitude is None or moment is None:
        return None, REJECT_UNPARSED
    accuracy = _as_float(raw[4])
    speed = _as_float(raw[5])
    return TrackPoint(int(moment), latitude, longitude,
                      altitude=_as_float(raw[3]),
                      accuracy_m=accuracy if accuracy and accuracy > 0 else None,
                      speed_kph=speed * 3.6 if speed is not None else None), None


def _zone_offset(value) -> str | None:
    """`+03:00` либо `+0300` → `+03:00`. Всё остальное — не смещение."""
    text = str(value or "").strip()
    if not re.match(r"^[+-]\d{2}:?\d{2}$", text):
        return None
    return text if ":" in text else f"{text[:3]}:{text[3:]}"


def _tag(record: dict, *names):
    """Значение тега с учётом группы: ExifTool вызывается с `-G`."""
    for name in names:
        for key in (name, f"Composite:{name}", f"EXIF:{name}", f"XMP:{name}"):
            value = record.get(key)
            if value not in (None, ""):
                return value
    return None


def normalize_photo(raw: dict) -> tuple[TrackPoint | None, str | None]:
    from ..metadata.normalize import parse_coordinate, parse_exif_datetime  # noqa: PLC0415

    record = raw["record"]
    latitude = parse_coordinate(_tag(record, "GPSLatitude"),
                                _tag(record, "GPSLatitudeRef"))
    longitude = parse_coordinate(_tag(record, "GPSLongitude"),
                                 _tag(record, "GPSLongitudeRef"))
    if latitude is None or longitude is None:
        return None, REJECT_UNPARSED

    moment = None
    combined = _tag(record, "GPSDateTime")
    if isinstance(combined, str):
        parsed = parse_exif_datetime(combined.strip().rstrip("Z"))
        moment = iso_to_epoch(parsed) if parsed else None
    if moment is None:
        moment = gps_stamp_to_epoch(_tag(record, "GPSDateStamp"),
                                    _tag(record, "GPSTimeStamp"))
    if moment is None:
        local = parse_exif_datetime(_tag(record, "DateTimeOriginal"))
        # Телефон записал смещение пояса рядом со снимком: это измерение, а не
        # догадка, и оно превращает местное время в UTC точно. У снимков-доноров
        # 2020–2023 годов другого времени нет вовсе — приёмник координату отдал,
        # а часы GPS в файл не попали.
        zone = _zone_offset(_tag(record, "OffsetTimeOriginal", "OffsetTime"))
        if local and zone:
            moment = iso_to_epoch(f"{local}{zone}")
    if moment is None:
        assume = raw.get("assume")
        if assume is None:
            return None, REJECT_LOCAL_TIME
        if not local:
            return None, REJECT_TIME
        moment = (iso_to_epoch(local) or 0) - int(assume)

    accuracy = _as_float(_tag(record, "GPSHPositioningError"))
    return TrackPoint(int(moment), float(latitude), float(longitude),
                      accuracy_m=accuracy if accuracy and 0 < accuracy < 100_000
                      else None), None


def validate(point: TrackPoint) -> str | None:
    """Причина отбрасывания либо None. Порядок проверок задаёт причину в отчёте."""
    if point.ts_utc <= 0:
        return REJECT_TIME
    if not (-90.0 <= point.latitude <= 90.0) or not (-180.0 <= point.longitude <= 180.0):
        return REJECT_RANGE
    if point.latitude == 0.0 and point.longitude == 0.0:
        return REJECT_ZERO
    return None


# --- запись в базу ----------------------------------------------------------

def upsert_source(conn, spec: SourceSpec) -> int:
    from ..db import utcnow  # noqa: PLC0415

    row = conn.execute("SELECT id, offset_seconds, offset_until FROM track_sources "
                       "WHERE code = ?", (spec.code,)).fetchone()
    if row is not None:
        # Поправка изменилась — значит прежние точки посчитаны по другой шкале
        # времени. Оставить их нельзя: уникальность включает `ts_utc`, поэтому
        # импорт не заменил бы строки, а добавил вторую версию того же трека, и
        # подбор выбирал бы между двумя вариантами по близости.
        if (row["offset_seconds"], row["offset_until"]) != (spec.offset_seconds,
                                                            spec.offset_until):
            _drop_points(conn, int(row["id"]))
        conn.execute(
            "UPDATE track_sources SET kind = ?, device = ?, owner = ?, priority = ?, "
            "offset_seconds = ?, offset_until = ?, origin = ?, imported_at = ? "
            "WHERE id = ?",
            (spec.kind, spec.device, spec.owner, spec.priority, spec.offset_seconds,
             spec.offset_until, spec.origin, utcnow(), row["id"]))
        return int(row["id"])
    cursor = conn.execute(
        "INSERT INTO track_sources (code, kind, device, owner, priority, "
        "offset_seconds, offset_until, origin, imported_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (spec.code, spec.kind, spec.device, spec.owner, spec.priority,
         spec.offset_seconds, spec.offset_until, spec.origin, utcnow()))
    return int(cursor.lastrowid)


def _drop_points(conn, source_id: int) -> None:
    """Удаляет точки источника, сначала сняв с них ссылки кандидатов.

    `geo_candidates.before_point_id` / `after_point_id` ссылаются на точки без
    `ON DELETE`, поэтому после первого же `geo candidates` повторный импорт того
    же источника кончался `FOREIGN KEY constraint failed`: источник записывался
    отказавшим, прогон — `partial`, и обновить трек было нельзя уже никогда
    (сквозное воспроизведение 2026-10-12).

    Обнуляется ссылка, а не строка кандидата. Решение человека (`confirmed`,
    `rejected`) импорт не пересматривает; предложение пересчитает следующий
    `geo candidates`, и о том, что он нужен, уже говорит реестр зависимостей
    (вход `tracks`) — второй признак устаревания рядом с ним не заводится.
    Оставить ссылку нельзя и без внешнего ключа: номера точкам выдаются заново,
    и освободившийся номер достаётся новой точке — кандидат показывал бы на
    карте опору, из которой не выводился.

    `EXISTS` по первичному ключу, а не `IN (SELECT …)`: кандидатов десятки
    тысяч, а точек у одного источника — до 1.39 млн.
    """
    for column in ("before_point_id", "after_point_id"):
        conn.execute(
            f"UPDATE geo_candidates SET {column} = NULL WHERE EXISTS ("
            f"SELECT 1 FROM track_points p WHERE p.id = geo_candidates.{column} "
            "AND p.track_source_id = ?)", (source_id,))
    conn.execute("DELETE FROM track_points WHERE track_source_id = ?", (source_id,))


def store(conn, spec: SourceSpec, stream, normalizer) -> SourceResult:
    """Читает поток источника целиком и **заменяет** его точки прочитанным.

    Замена, а не добавление с пропуском конфликтов. Прежняя схема
    (`ON CONFLICT DO NOTHING` по ключу «источник, секунда, широта, долгота»)
    делала идемпотентным только повтор того же набора и молча накапливала
    расхождения с поставщиком: исчезнувшая у него точка оставалась навсегда, а
    исправленная координата в ту же секунду ложилась рядом со старой — две
    разные позиции на один момент времени.

    Вызывающая сторона выполняет источник в одной транзакции, поэтому обрыв
    чтения откатывает и удаление: наполовину заменённого трека не остаётся.

    Поправка времени применяется здесь и только здесь: точка, попавшая в
    `track_points`, уже в настоящем UTC, и ни один следующий этап о дефекте
    импорта знать не обязан.
    """
    try:
        result = stage_points(conn, spec, stream, normalizer)
        return replace_staged(conn, result)
    finally:
        discard_staged(conn)


def stage_points(conn, spec: SourceSpec, stream, normalizer) -> SourceResult:
    """Готовит временную таблицу на отдельном SQLite-хранилище temp."""
    conn.execute(
        "CREATE TEMP TABLE incoming_track_points (ts_utc INTEGER, latitude REAL, "
        "longitude REAL, altitude REAL, accuracy_m REAL, speed_kph REAL)")
    result = SourceResult(spec=spec, source_id=0)
    digest = hashlib.sha256()
    buffer: list[tuple] = []

    def flush() -> None:
        if not buffer:
            return
        conn.executemany(
            "INSERT INTO temp.incoming_track_points VALUES (?,?,?,?,?,?)", buffer)
        buffer.clear()

    for raw in stream:
        result.read += 1
        point, reason = normalizer(raw)
        if reason is None and point is not None:
            reason = validate(point)
        if reason is not None or point is None:
            result.rejected[reason] = result.rejected.get(reason, 0) + 1
            continue

        moment = point.ts_utc
        if spec.valid_from is not None and moment < spec.valid_from:
            result.rejected[REJECT_BEFORE_SOURCE] = \
                result.rejected.get(REJECT_BEFORE_SOURCE, 0) + 1
            continue
        if spec.offset_seconds and (spec.offset_until is None
                                    or moment < spec.offset_until):
            moment += spec.offset_seconds
            result.shifted += 1
            if moment <= 0:
                result.rejected[REJECT_TIME] = result.rejected.get(REJECT_TIME, 0) + 1
                continue

        digest.update(f"{moment}|{point.latitude:.6f}|{point.longitude:.6f}\n".encode())
        result.first_ts = moment if result.first_ts is None else min(result.first_ts,
                                                                    moment)
        result.last_ts = moment if result.last_ts is None else max(result.last_ts,
                                                                   moment)
        result.accepted += 1
        buffer.append((moment, round(point.latitude, 7),
                       round(point.longitude, 7), point.altitude, point.accuracy_m,
                       point.speed_kph))
        if len(buffer) >= BATCH:
            flush()
    flush()

    # Отдельная зачистка по `valid_from` больше не нужна: точки источника
    # заменяются целиком, а граница применяется к каждой прочитанной точке выше.
    result.digest = digest.hexdigest()
    return result


def replace_staged(conn, result: SourceResult) -> SourceResult:
    """Заменяет все точки источника уже проверенным набором."""
    from ..db import utcnow  # noqa: PLC0415

    source_id = upsert_source(conn, result.spec)
    result.source_id = source_id
    _drop_points(conn, source_id)
    conn.execute(
        "INSERT INTO track_points (track_source_id, ts_utc, latitude, longitude, "
        "altitude, accuracy_m, speed_kph) SELECT ?, ts_utc, latitude, longitude, "
        "altitude, accuracy_m, speed_kph FROM temp.incoming_track_points WHERE true "
        "ON CONFLICT(track_source_id, ts_utc, latitude, longitude) DO NOTHING",
        (source_id,))
    stored = conn.execute("SELECT COUNT(*) AS n, MIN(ts_utc) AS first, "
                          "MAX(ts_utc) AS last FROM track_points "
                          "WHERE track_source_id = ?", (source_id,)).fetchone()
    result.total = int(stored["n"])
    now = utcnow()
    conn.execute(
        "UPDATE track_sources SET points = ?, first_ts = ?, last_ts = ?, "
        "rejected_json = ?, digest = ?, imported_at = ?, active = 1, "
        "last_success_at = ?, last_error = NULL WHERE id = ?",
        (stored["n"], stored["first"], stored["last"],
         json.dumps(result.rejected, ensure_ascii=False), result.digest, now, now,
         source_id))
    return result


def discard_staged(conn) -> None:
    conn.execute("DROP TABLE IF EXISTS temp.incoming_track_points")


def mark_failed(conn, code: str, reason: str) -> None:
    """Фиксирует отказ источника. Его прежние точки остаются, но помечены."""
    conn.execute("UPDATE track_sources SET last_error = ? WHERE code = ?",
                 (str(reason)[:500], code))


def deactivate_missing(conn, active_codes) -> int:
    """Выключает источники, которых больше нет в конфигурации.

    «Источник выключен» обязано означать «его точки не используются». Строки не
    удаляются: они хранят историю импорта, отбраковку и digest — но подбор,
    дедупликация и индекс их больше не видят.
    """
    codes = list(active_codes)
    placeholders = ",".join("?" * len(codes)) if codes else "''"
    return conn.execute(
        f"UPDATE track_sources SET active = 0 WHERE active = 1 "
        f"AND code NOT IN ({placeholders})", codes).rowcount


def stale_sources(conn) -> list[dict]:
    """Активные источники, чей последний импорт закончился отказом."""
    return [dict(row) for row in conn.execute(
        "SELECT code, points, last_success_at, last_error FROM track_sources "
        "WHERE active = 1 AND last_error IS NOT NULL ORDER BY code")]


def mark_outliers(conn) -> int:
    """Помечает быстрый уход и возврат внутри короткого участка одного трека."""
    window = deque(maxlen=3)
    edits = []
    count = 0
    for row in conn.execute(
            "SELECT p.id, p.track_source_id, p.ts_utc, p.latitude, p.longitude, p.outlier "
            "FROM track_points p JOIN track_sources s ON s.id=p.track_source_id "
            "WHERE s.active=1 ORDER BY p.track_source_id, p.ts_utc, p.id"):
        window.append(row)
        if len(window) < 3:
            continue
        before, middle, after = window
        if before["track_source_id"] != after["track_source_id"]:
            continue
        inbound = middle["ts_utc"] - before["ts_utc"]
        outbound = after["ts_utc"] - middle["ts_utc"]
        flagged = False
        if 0 < inbound <= 300 and 0 < outbound <= 300:
            a = (before["latitude"], before["longitude"])
            b = (middle["latitude"], middle["longitude"])
            c = (after["latitude"], after["longitude"])
            chord = haversine(*a, *c)
            flagged = (chord < min(2_000, (inbound + outbound) * 150 / 3.6)
                       and haversine(*a, *b) > inbound * 300 / 3.6
                       and haversine(*b, *c) > outbound * 300 / 3.6)
        count += flagged
        if middle["outlier"] != flagged:
            edits.append((int(flagged), middle["id"]))
    conn.executemany("UPDATE track_points SET outlier=? WHERE id=?", edits)
    return count


def deduplicate(conn) -> int:
    """Помечает точки, перекрытые более приоритетным источником.

    Проход один, по возрастанию времени, с окном шириной `DEDUP_SECONDS`: точки
    отсортированы, поэтому кандидаты на совпадение всегда рядом, и полный перебор
    пар не нужен. Метка ставится заново при каждом вызове — иначе выключение
    источника оставило бы чужие точки помеченными навсегда.
    """
    conn.execute("UPDATE track_points SET duplicate = 0 WHERE duplicate <> 0")
    # Только активные источники: точки выключенного не должны ни перекрывать
    # чужие, ни оказываться перекрытыми — они вообще не участвуют.
    priorities = {row["id"]: row["priority"] for row in
                  conn.execute("SELECT id, priority FROM track_sources "
                               "WHERE active = 1")}
    if len(priorities) < 2:
        conn.execute("UPDATE track_sources SET duplicates = 0 WHERE duplicates <> 0")
        return 0

    window: deque = deque()
    marked: set[int] = set()
    pending: list[tuple[int]] = []

    def mark(point_id: int) -> None:
        if point_id in marked:
            return
        marked.add(point_id)
        pending.append((point_id,))
        if len(pending) >= BATCH:
            conn.executemany("UPDATE track_points SET duplicate = 1 WHERE id = ?",
                             pending)
            pending.clear()

    for row in conn.execute(
            "SELECT p.id, p.track_source_id, p.ts_utc, p.latitude, p.longitude "
            "FROM track_points p JOIN track_sources s ON s.id = p.track_source_id "
            "WHERE s.active = 1 AND p.outlier=0 ORDER BY p.ts_utc, p.id"):
        while window and row["ts_utc"] - window[0][1] > DEDUP_SECONDS:
            window.popleft()
        rank = priorities.get(row["track_source_id"], 100)
        # Сравнение идёт со всеми кандидатами окна, а не до первого подошедшего.
        # Выход по первому совпадению зависел от порядка: если менее
        # приоритетный сосед встречался раньше более приоритетного, помечался
        # он, а сама точка оставалась непомеченной рядом с источником, который
        # её перекрывает (FINDINGS, 2026-09-19). Правило попарное: из каждой
        # пары уходит худшая точка, при равенстве приоритетов — более поздняя,
        # то есть текущая. Уже помеченная точка из сравнения не выпадает, и
        # проход не обрывается, когда помечена текущая: оба исключения снова
        # делали ответ зависящим от порядка — слабый сосед, пришедший после
        # сильного, оставался непомеченным (ревью 2026-10-03, тест на все шесть
        # порядков тройки точек).
        for other_id, _, other_source, other_lat, other_lon, other_rank in window:
            if other_source == row["track_source_id"]:
                continue
            if haversine(other_lat, other_lon, row["latitude"],
                         row["longitude"]) > DEDUP_METRES:
                continue
            mark(row["id"] if rank >= other_rank else other_id)
        window.append((row["id"], row["ts_utc"], row["track_source_id"],
                       row["latitude"], row["longitude"], rank))

    if pending:
        conn.executemany("UPDATE track_points SET duplicate = 1 WHERE id = ?", pending)
    total = len(marked)
    conn.execute(
        "UPDATE track_sources SET duplicates = COALESCE((SELECT COUNT(*) "
        "FROM track_points p WHERE p.track_source_id = track_sources.id "
        "AND p.duplicate = 1), 0)")
    return total


# --- доступ к загруженным точкам --------------------------------------------

class TrackIndex:
    """Точки трека за интервал времени, отсортированные по времени.

    В памяти держится окно, а не весь трек: 1.88 млн точек нужны целиком только
    отчёту, а подбору сдвига и подбору координат — те сутки, в которые велась
    съёмка, плюс запас на неизвестный сдвиг часов.

    Точки, помеченные дубликатами, не загружаются вовсе: перекрытый источник не
    должен влиять ни на выбор опорной точки, ни на оценку неопределённости. Так
    же не загружаются точки выключенных источников — выключение источника обязано
    означать, что его данные больше не используются.
    """

    def __init__(self, rows: list) -> None:
        self.ids = [row["id"] for row in rows]
        self.times = [row["ts_utc"] for row in rows]
        self.latitudes = [row["latitude"] for row in rows]
        self.longitudes = [row["longitude"] for row in rows]
        self.accuracies = [row["accuracy_m"] for row in rows]
        self.sources = [row["track_source_id"] for row in rows]

    def __len__(self) -> int:
        return len(self.times)

    @classmethod
    def load(cls, conn, start: int, end: int) -> "TrackIndex":
        rows = list(conn.execute(
            "SELECT p.id, p.ts_utc, p.latitude, p.longitude, p.accuracy_m, "
            "p.track_source_id FROM track_points p "
            "JOIN track_sources s ON s.id = p.track_source_id "
            "WHERE p.duplicate = 0 AND p.outlier = 0 AND s.active = 1 "
            "AND p.ts_utc BETWEEN ? AND ? "
            "ORDER BY p.ts_utc, p.id", (int(start), int(end))))
        return cls(rows)

    def bracket(self, moment: int) -> tuple[int | None, int | None]:
        """Индексы ближайших точек до и после момента."""
        import bisect  # noqa: PLC0415

        if not self.times:
            return None, None
        position = bisect.bisect_left(self.times, moment)
        before = position - 1 if position > 0 else None
        after = position if position < len(self.times) else None
        if after is not None and self.times[after] == moment:
            before = after
        return before, after

    def nearest_gap(self, moment: int) -> float | None:
        """Секунды до ближайшей точки трека. None — точек нет вовсе."""
        before, after = self.bracket(moment)
        gaps = [abs(moment - self.times[index])
                for index in (before, after) if index is not None]
        return min(gaps) if gaps else None

    def nearest_distance(self, moment: int, latitude: float,
                         longitude: float) -> float | None:
        index = self.nearest_index(moment)
        if index is None:
            return None
        return haversine(self.latitudes[index], self.longitudes[index],
                         latitude, longitude)

    def nearest_index(self, moment: int) -> int | None:
        before, after = self.bracket(moment)
        candidates = [index for index in (before, after) if index is not None]
        if not candidates:
            return None
        return min(candidates, key=lambda index: abs(moment - self.times[index]))


# --- конфигурация -----------------------------------------------------------

def enabled_sources(config) -> list[dict]:
    """Разбирает `[geo.sources]` в список описаний в порядке приоритета.

    Порядок из `order` — это и приоритет при конфликте, и он же попадает в
    `track_sources.priority`: правило разрешения конфликта не должно зависеть от
    того, в каком порядке источники импортировали.
    """
    raw = (config.geo or {}).get("sources", {})
    order = [str(name) for name in raw.get("order", list(KINDS))]
    for name in raw:
        if name != "order" and name not in order:
            order.append(name)

    found: list[dict] = []
    for priority, name in enumerate(order):
        settings = raw.get(name)
        if not isinstance(settings, dict) or not settings.get("enabled", False):
            continue
        found.append({"kind": name, "priority": priority, "settings": settings})
    return found
