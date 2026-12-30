r"""Общее для всех маршрутов: разбор параметров и доступ к архиву.

Правило разбора одно на весь интерфейс — значение, пришедшее от клиента, либо
проходит проверку формы, либо считается отсутствующим. Не «исправляется», не
подставляется нулём и не доходит до SQL «как есть»: `?offset=abc` должен дать
первую страницу, а не пятисотую ошибку.
"""

from __future__ import annotations

import math
import json
import re
import sqlite3
from calendar import monthrange
from contextlib import closing
from urllib.parse import quote, urlencode

from fastapi import Request

from ... import db, search
from ...web import queries
from ..deps import Application, Archive
from ..render import Denied

# Размер страницы галереи, очереди резкости и журнала. Ограничение не
# декоративное: без него страница на 47 тысячах записей строит мегабайты
# разметки и держит соединение чтения дольше одного ответа.
PAGE = 200

# `dir` приходит от клиента и в файловую систему не попадает: он сравнивается с
# `media_files.rel_path_key` в SQL. Но пропускать в него абсолютные пути и `..`
# незачем — это заведомо не относительный каталог архива.
_BAD_DIR = re.compile(r"(^[\\/])|(\.\.)|(^[A-Za-z]:)")
ENTITY_KEY = re.compile(r"[0-9a-f]{64}")

# Потолок в адресе, а не при хранении: длинный тег всё равно сравнивается целиком.
TAG_MAX = 200

WRITE_ATTEMPTS = 3


def write(item, operation) -> None:
    """Общая короткая транзакция маршрутов: повторяется только занятость SQLite."""
    conn = item.writable()
    try:
        for attempt in range(WRITE_ATTEMPTS):
            try:
                conn.execute("BEGIN IMMEDIATE")
                operation(conn)
                conn.commit()
                return
            except sqlite3.OperationalError as exc:
                conn.rollback()
                if not db.is_busy(exc):
                    raise
                if attempt == WRITE_ATTEMPTS - 1:
                    raise Denied(503, "База занята другой командой — "
                                      "повторите позже") from exc
            except BaseException:
                conn.rollback()
                raise
    finally:
        conn.close()


def application(request: Request) -> Application:
    return request.app.state.application


def archive_of(request: Request, archive_id: str) -> Archive:
    """Архив по префиксу адреса. Неизвестный идентификатор — 404, а не подстановка."""
    app = application(request)
    archive = app.archive(archive_id)
    if archive is None:
        known = ", ".join(app.workspace.ids)
        raise Denied(404, f"Архива «{archive_id}» нет. Известны: {known}")
    if not archive.exists:
        raise Denied(503, f"База архива «{archive_id}» не создана — "
                          f"выполните photoorg --archive {archive_id} init")
    request.state.archive = archive
    return archive


def reconcile_preview(request: Request, item: Archive, source: str, month: str):
    from ... import reconcile  # noqa: PLC0415

    app = application(request)
    external = app.archive(source)
    if item.scratch or external is None or not external.scratch or not external.exists:
        raise Denied(400, "Выберите проиндексированный временный архив")
    try:
        period = reconcile.check_month(month)
    except reconcile.RangeError as exc:
        raise Denied(400, str(exc)) from exc
    year, number = map(int, period.split("-"))
    known, coverage = set(), []
    for own in app.ordered:
        if own.scratch or not own.exists:
            continue
        with closing(own.read_only()) as conn:
            conn.execute("BEGIN")
            known.update(reconcile.own_hashes(conn))
            coverage.append({"archive": own.title, **reconcile.own_coverage(conn)})
    with closing(external.read_only()) as conn:
        conn.execute("BEGIN")
        found = reconcile.compare(
            conn, known, source=str(external.config.archive.path), first_day=period + "-01",
            last_day=f"{period}-{monthrange(year, number)[1]:02d}", thumbnails=True)
        stamp, _ = reconcile.fingerprint(conn)
    result = {key: [(row["id"], row["sha256"]) for row in getattr(found, key)]
              for key in ("exact", "new", "unverifiable", "undated")}
    payload = json.dumps(("reconcile", item.id, external.id, period, stamp, coverage, result),
                         ensure_ascii=False, separators=(",", ":")).encode()
    return found, coverage, stamp, payload


def sort_of(request: Request) -> str:
    value = request.query_params.get("sort", queries.SORT_TIME)
    return queries.SORT_BLUR if value == queries.SORT_BLUR else queries.SORT_TIME


def _digits(raw: str) -> bool:
    """Только ASCII-цифры.

    Голый `str.isdigit()` истинен и для «²», «³», «①»: `int()` их не берёт, и
    `?offset=²` давал пятисотую ошибку вместо первой страницы, которую обещает
    шапка модуля. Десятичные цифры других письменностей (`"٣"`) `int()` берёт,
    но в год или идентификатор им попадать незачем.
    """
    return raw.isascii() and raw.isdigit()


def offset_of(request: Request) -> int:
    raw = request.query_params.get("offset", "0")
    return int(raw) if _digits(raw) and len(raw) <= 9 else 0


def cursor_of(request: Request, value_type: type | None = None):
    """Безопасное продолжение сортировки и направление отбора."""
    previous = request.query_params.get("before")
    raw = previous or request.query_params.get("after", "")
    value, _, key = raw.rpartition(",") if value_type else ("", "", raw)
    if not (_digits(key) and len(key) <= 18):
        return None, False
    identity = int(key)
    if value_type is None:
        return identity, bool(previous)
    if not value:
        return (None, identity), bool(previous)
    if len(value) > 40 or not re.fullmatch(r"[0-9TtZzEe. :+\-]+", value):
        return None, False
    if value_type is float:
        try:
            value = float(value)
        except ValueError:
            return None, False
        if not math.isfinite(value):
            return None, False
    return (value, identity), bool(previous)


def cursor_page(rows: list[dict], *, limit: int, offset: int, cursor, reverse: bool,
                value: str | None = None, row_id: str = "id") -> tuple[list[dict], str, str]:
    """Страница и запросы навигации. Ошибочные и старые адреса принимают offset."""
    items = rows[:limit]
    if reverse:
        items.reverse()

    def token(item):
        identity = str(item[row_id])
        if value is None:
            return identity
        key = item[value]
        return f"{key if key is not None else ''},{identity}"

    previous, following = "", ""
    if items and ((reverse and len(rows) > limit) or (cursor is not None and not reverse)):
        previous = urlencode({"before": token(items[0])})
    elif offset:
        previous = urlencode({"offset": max(0, offset - limit)})
    if items and (reverse or len(rows) > limit):
        following = urlencode({"after": token(items[-1])})
    return items, previous, following


def number_of(request: Request, name: str) -> int | None:
    raw = request.query_params.get(name, "")
    return int(raw) if _digits(raw) and len(raw) <= 9 else None


def digits_of(request: Request, name: str, length: int) -> str | None:
    raw = request.query_params.get(name, "")
    return raw if _digits(raw) and len(raw) == length else None


def gallery_selection_of(request: Request, conn) -> tuple[dict, str]:
    """Фильтры кадров общие у галереи и карты."""
    gps = request.query_params.get("gps")
    significance = request.query_params.get("significance")
    tag = (request.query_params.get("tag") or "").strip()[:TAG_MAX] or None
    tag_key = request.query_params.get("tag_key", "")
    if tag_key:
        tag = search.resolve_tag(conn, tag_key) if ENTITY_KEY.fullmatch(tag_key) else None
        if tag is None:
            raise Denied(404, "Тег не найден")
    year = ("undated" if request.query_params.get("year") == "undated"
            else digits_of(request, "year", 4))
    month = digits_of(request, "month", 2)
    people = tuple(dict.fromkeys(
        int(value) for value in request.query_params.getlist("person")
        if len(value) <= 9 and _digits(value) and int(value)))[:5]
    return {
        "year": year,
        "month": month if year not in (None, "undated") and month and 1 <= int(month) <= 12 else None,
        "camera": (request.query_params.get("camera") or "").strip()[:TAG_MAX] or None,
        "person_id": people[0] if len(people) == 1 else None,
        "person_ids": people if len(people) > 1 else (),
        "place_id": number_of(request, "place"),
        "gps": gps if gps in queries.FILTER_GPS else None,
        "significance": significance if significance in queries.FILTER_SIGNIFICANCE else None,
        "tag": tag,
    }, tag_key


def gallery_query(filters: dict) -> str:
    """Действующие фильтры для навигации между галереей и картой."""
    parts = []
    for key, name in (("year", "year"), ("month", "month"), ("camera", "camera"),
                      ("person_id", "person"),
                      ("place_id", "place"), ("gps", "gps"), ("tag", "tag"),
                      ("tag_key", "tag_key"),
                      ("significance", "significance"), ("sort", "sort")):
        value = filters.get(key)
        if value:
            parts.append(f"{name}={quote(str(value))}")
    parts.extend(f"person={person_id}" for person_id in filters.get("person_ids", ()))
    bbox = filters.get("bbox")
    if bbox:
        # Прямоугольник переживает листание, чтобы вторая страница осталась в той же области.
        parts.append("bbox=" + quote(",".join(f"{value:.6f}" for value in bbox)))
    return "&".join(parts)


def required_number(raw: str, what: str) -> int:
    # Длина — та же, что у соседей: без неё строка в пять тысяч цифр упиралась в
    # предел `int()` на 4300 знаков, а в сотню — в предел INTEGER SQLite, и
    # вместо отказа приходил пятисотый ответ (ревью 2026-10-26).
    if not _digits(raw) or len(raw) > 9:
        raise Denied(400, f"Идентификатор {what} — число")
    return int(raw)


def _number(raw: str) -> float | None:
    value = (raw or "").strip().replace(",", ".")
    if not value:
        return None
    try:
        number = float(value)
    except ValueError as exc:
        raise Denied(400, f"Не число: {raw!r}") from exc
    if not math.isfinite(number):
        # `float("nan")` и `float("inf")` — законные литералы Python, и до
        # проверки диапазона они доходили нетронутыми: любое сравнение с NaN
        # ложно, поэтому «радиус меньше минимального» его пропускало, а в базу
        # уходило значение, которое потом не форматируется и не сравнивается.
        raise Denied(400, f"Не число: {raw!r}")
    return number


def coordinate(raw: str, *, required: bool = False) -> float | None:
    """Широта или долгота из формы.

    Пустое значение не превращается в ноль: (0, 0) — точка в Гвинейском заливе,
    и «поле забыли заполнить» не должно выглядеть как осознанно указанная
    координата. Поэтому пустое поле здесь — `None`, а не `0.0`.
    """
    number = _number(raw)
    if number is None and required:
        raise Denied(400, "Координата не задана")
    return number


def coordinates(latitude: str, longitude: str, combined: str) -> tuple[float, float]:
    if not combined.strip():
        return coordinate(latitude, required=True), coordinate(longitude, required=True)
    from ...geo.gazetteer import parse_point  # noqa: PLC0415

    point = parse_point(combined)
    if point is None:
        raise Denied(400, "Введите широту и долготу одной строкой, например 55.75, 37.61")
    return point


def distance(raw: str, *, default: float | None = None) -> float:
    """Радиус или точность в метрах.

    Отдельно от `coordinate`, потому что это другая величина с другими
    допустимыми значениями: координата бывает отрицательной и нулевой, а
    расстояние — нет. Пока они разбирались одной функцией, `coordinate(radius)
    or 500` сливал пустое поле и явный ноль в одно умолчание, а «−1» доезжал до
    `geo_points` без единой проверки.

    `default is None` означает «поле обязательно»: у формы радиуса места
    умолчания нет, там пустое поле — отказ.
    """
    number = _number(raw)
    if number is None:
        if default is None:
            raise Denied(400, "Расстояние не задано")
        return default
    if number <= 0:
        raise Denied(400, "Расстояние в метрах — положительное число")
    return number


def bbox_of(request: Request) -> tuple[float, float, float, float] | None:
    """Прямоугольник `запад,юг,восток,север` из адреса.

    Разбирается по тому же правилу, что и остальные параметры: непонятное
    значение означает отсутствие фильтра, а не ошибку страницы. Прямоугольник
    приходит из выделения на карте, то есть из адресной строки, которую человек
    мог поправить руками.
    """
    raw = request.query_params.get("bbox", "")
    parts = raw.split(",")
    if len(parts) != 4:
        return None
    try:
        west, south, east, north = (float(part) for part in parts)
    except ValueError:
        return None
    if not all(math.isfinite(value) for value in (west, south, east, north)):
        return None
    if not -90 <= south <= north <= 90:
        return None
    # Leaflet отдаёт долготы соседней копии карты. Переход через антимеридиан
    # учитывает _longitude_window при фильтрации галереи.
    if abs(west) > 540 or abs(east) > 540:
        return None
    return west, south, east, north


def media_ids_of(values: list[str], *, limit: int) -> list[int]:
    """Список идентификаторов кадров из формы. Мусор отбрасывается молча.

    Молча — потому что источник значений один: галочки собственной страницы.
    Непустой список с одним испорченным значением означает испорченную разметку,
    и превращать его в отказ значило бы терять выбор человека целиком.
    """
    chosen: list[int] = []
    for value in values or []:
        # Проверка стоит до добавления: после него список успевал вырасти до
        # `limit + 1`, и функция возвращала на один идентификатор больше, чем
        # обещает её же ограничение (FINDINGS, 2026-08-15).
        if len(chosen) >= limit:
            break
        text = value.strip()
        if _digits(text) and len(text) <= 9:
            chosen.append(int(text))
    return chosen


def safe_dir(value: str) -> str:
    text = (value or "").replace("/", "\\").strip()
    if _BAD_DIR.search(text):
        raise Denied(400, "Недопустимое имя папки")
    return text
