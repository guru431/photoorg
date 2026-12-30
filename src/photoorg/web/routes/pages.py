r"""Страницы: всё, что отвечает на GET разметкой.

Обработчики объявлены `def`, а не `async def`, и это не небрежность. Внутри —
блокирующий `sqlite3` и чтение с сетевой шары; в корутине они встали бы в event
loop и остановили весь сервер на время операции. Starlette выполняет
`def`-обработчики в пуле потоков, поэтому одна медленная страница не мешает
остальным. Соединение с базой открывается и закрывается внутри запроса: одно
общее соединение пережило бы ровно до второй вкладки.
"""

from __future__ import annotations

import math
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import APIRouter, File, Form, Request, UploadFile
from starlette.responses import RedirectResponse

from ... import directory as directory_mod
from ... import curated, provenance, review, search, worklist
from ...faces import identity
from .. import queries, titles
from ..render import Denied, message, outward, page, prefix_of
from .common import (ENTITY_KEY, PAGE, _digits, application, archive_of, bbox_of,
                     cursor_of, cursor_page, gallery_query, gallery_selection_of,
                     media_ids_of, number_of, offset_of, reconcile_preview,
                     safe_dir, sort_of, write)
from .map import map_config

router = APIRouter()
archive = APIRouter(prefix="/a/{archive_id}")

_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")

# Кластеров на странице меньше, чем кадров в галерее: каждая строка — это
# картинка медоида и решение, которое человек принимает глазами, а не список.
CLUSTERS_PAGE = 60

# --- рабочее пространство ---------------------------------------------------

@router.get("/")
def root(request: Request):
    """Корень уводит в архив по умолчанию.

    Именно редирект, а не отдельная стартовая страница: адрес любой страницы
    обязан содержать архив, иначе закладка означала бы разное в разные дни.
    """
    return RedirectResponse(
        outward(request, f"/a/{application(request).default_id}/"), status_code=307)


@router.get("/people")
def people(request: Request):
    return _people(request, "")


@router.post("/people")
def people_search(request: Request, q: str = Form(""), csrf: str = Form("")):
    if not application(request).session.csrf_ok(csrf):
        raise Denied(403, "Отсутствует или неверен CSRF-токен")
    return _people(request, q.strip())


def _people(request: Request, query: str):
    """Справочник людей — общий на всё рабочее пространство.

    Считается по всем архивам сразу: человек, размеченный в одном, обязан быть
    виден и во втором, иначе «общий справочник» существовал бы только на бумаге.
    """
    app = application(request)
    # Только на чтение. По умолчанию `app.directory()` открывает справочник на
    # запись и досоздаёт схему (`ensure`), то есть обычный GET оказывался третьим
    # пишущим местом веба — вне `actions` и мимо рецепта ревизии «искать по
    # `item.writable()`» (FINDINGS, 2026-08-30). Схема заводится при старте
    # (`deps.prepare`), и досоздавать её на странице не нужно.
    handle = app.directory(read_only=True)
    try:
        rows = directory_mod.people(handle)
        prototypes = {row["person_id"]: row["n"] for row in handle.execute(
            "SELECT person_id, COUNT(*) AS n FROM directory_prototypes "
            "GROUP BY person_id")}
    finally:
        handle.close()

    if query:
        # Отбор в Python, а не в SQL: справочник — это десятки строк, и
        # запрос по нему был бы дороже своей же подготовки. Псевдоним ищется
        # наравне с именем: в отчётах фигурирует именно он.
        needle = query.casefold()
        rows = [row for row in rows
                if needle in (row["name"] or "").casefold()
                or needle in (row["alias"] or "").casefold()]

    counts: dict[int, dict[str, int]] = {row["id"]: {} for row in rows}
    unreadable: list[str] = []
    for item in app.ordered:
        if not item.exists:
            continue
        try:
            conn = item.read_only()
        except sqlite3.Error:
            # Архив на отключённой шаре не должен ронять справочник целиком:
            # остальные архивы читаются, а недоступный называется на странице.
            unreadable.append(item.title)
            continue
        try:
            for row in conn.execute(
                    "SELECT person_id, COUNT(*) AS n FROM face_assignments "
                    "WHERE status = 'confirmed' AND person_id IS NOT NULL "
                    "GROUP BY person_id"):
                if row["person_id"] in counts:
                    counts[row["person_id"]][item.id] = row["n"]
        except sqlite3.Error:
            unreadable.append(item.title)
        finally:
            conn.close()

    for row in rows:
        row["counts"] = counts.get(row["id"], {})
        row["prototypes"] = prototypes.get(row["id"], 0)
    return page(request, "people.html", title="Люди", people=rows,
                unreadable=unreadable, query=query)


#: Пара людей в адресе: `1-2`. Идентификаторы, а не имена — имя меняется, а
#: закладка обязана вести туда же.
_PAIR = re.compile(r"^(\d{1,9})-(\d{1,9})$")


@archive.get("/together")
def together(request: Request, archive_id: str):
    """Кто попадал в кадр вместе. Счётчик разметки, а не вывод о людях."""
    from ... import cooccurrence  # noqa: PLC0415

    item = archive_of(request, archive_id)
    minimum = max(1, number_of(request, "min") or 1)
    conn = item.read_only()
    try:
        rows = cooccurrence.pairs(conn, min_media=minimum)
        found = cooccurrence.coverage(conn)
        names = cooccurrence.names(
            conn, [value for row in rows
                   for value in (row["first_id"], row["second_id"])])
    finally:
        conn.close()
    return page(request, "together.html", title="Кто был вместе", pairs=rows,
                names=names, coverage=found, min_media=minimum)


@archive.get("/together/{pair}")
def together_pair(request: Request, archive_id: str, pair: str):
    """Одна пара по годам и событиям. Неизвестный человек — не отказ: вопрос
    «сколько у них общих кадров» имеет ответ «ноль» и для того, кого удалили."""
    from ... import cooccurrence  # noqa: PLC0415

    item = archive_of(request, archive_id)
    match = _PAIR.match(pair)
    if match is None:
        raise Denied(400, "Пара задаётся двумя идентификаторами: 1-2")
    conn = item.read_only()
    try:
        found = cooccurrence.summary(conn, int(match.group(1)),
                                     int(match.group(2)))
    finally:
        conn.close()
    title = " и ".join(found["names"][key] for key in
                       (found["first_id"], found["second_id"]))
    return page(request, "together-pair.html", title=title, **found)


@router.get("/privacy/person/{person_id}")
def privacy_person(request: Request, person_id: int):
    """Где лежат данные одного человека — по всему рабочему пространству.

    Вопрос «удалите обо мне всё» задаётся про человека, а карта по типам данных
    отвечает про каталоги: она говорит, где лежат вырезки лиц, но не говорит,
    сколько там его вырезок и в каких ещё местах он есть.
    """
    from ... import privacy  # noqa: PLC0415

    app = application(request)
    handle = app.directory(read_only=True)
    try:
        row = directory_mod.person(handle, person_id)
    finally:
        handle.close()
    found = privacy.person_map(app.workspace, person_id)
    title = row["name"] if row else f"#{person_id}"
    return page(request, "privacy-person.html", title=f"Хранение: {title}",
                person=row, map=found)


@router.get("/copies")
def copies(request: Request):
    """Одно содержимое в разных архивах. Экран только читает — раздел 12.4.

    Сравнение идёт по полной сумме и размеру, а не по перцептивному хешу:
    «похожие кадры» и «тот же файл» — разные вопросы, и соседний кадр съёмки
    похож на предыдущий сильнее, чем пересохранённая копия на оригинал.
    """
    app = application(request)
    from ... import crossref  # noqa: PLC0415

    rows = crossref.groups(app.workspace, limit=200)
    return page(request, "copies.html", title="Копии между архивами",
                groups=rows, archives=app.ordered,
                wasted=sum(group.wasted for group in rows))


# --- страницы архива --------------------------------------------------------

@archive.get("/")
def dashboard(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    conn = item.read_only()
    try:
        conn.execute("BEGIN")
        stats = item.summary(conn, queries.dashboard, "dates", "quality", "faces-model",
                             "people", "assignments", "tracks", "ui-summary")
        runs = queries.recent_runs(conn)
    finally:
        conn.close()
    return page(request, "dashboard.html", title="Сводка", stats=stats, runs=runs)


@archive.get("/next")
def next_hour(request: Request, archive_id: str):
    """Очередь «лучший следующий час» (раздел 12.1 плана дашборда).

    Страница не показывает всё, что можно сделать, — она отвечает на вопрос
    «с чего начать сегодня». Приоритет считается как кадры на секунду просмотра
    и рядом с каждым предложением объяснён: список, где сверху лежит непонятно
    что, человек закрывает после второго раза.
    """
    item = archive_of(request, archive_id)
    # Через `number_of`, а не голым `isdigit()`: тот истинен и для «²», и
    # `?minutes=²` давал 500 вместо бюджета по умолчанию.
    minutes = number_of(request, "minutes")
    if minutes not in worklist.MINUTES:
        minutes = worklist.DEFAULT_MINUTES
    focus = request.query_params.get("focus", worklist.FOCUS_ALL)
    if focus not in worklist.FOCUS_KINDS:
        focus = worklist.FOCUS_ALL

    conn = item.read_only()
    try:
        chosen = worklist.plan(conn, minutes=minutes, focus=focus)
        # Сутки, а не «сеанс»: у приложения нет понятия сеанса, и выдумывать
        # его ради красивой цифры значило бы считать не то, что произошло.
        since = (datetime.now(tz=timezone.utc) - timedelta(days=1)).isoformat(
            timespec="seconds")
        done = worklist.progress(conn, since=since)
    finally:
        conn.close()
    return page(request, "next-hour.html", title="Что дальше", plan=chosen,
                done=done, kind_titles=worklist.KIND_TITLES,
                kinds={"cluster": worklist.KIND_CLUSTER, "geo": worklist.KIND_GEO,
                       "copies": worklist.KIND_COPIES,
                       "series": worklist.KIND_SERIES},
                minutes_options=worklist.MINUTES,
                focus_options=[(key, worklist.FOCUS_TITLES[key])
                               for key in worklist.FOCUS_KINDS])


@archive.get("/dups")
def duplicates(request: Request, archive_id: str):
    """Группы точных копий: единственное место, где видна вся группа сразу."""
    item = archive_of(request, archive_id)
    offset = offset_of(request)
    conn = item.read_only()
    try:
        rows = queries.copy_groups(conn, limit=CLUSTERS_PAGE, offset=offset)
    finally:
        conn.close()
    return page(request, "dups.html", title="Копии", groups=rows,
                offset=offset, limit=CLUSTERS_PAGE)


@archive.get("/dups/{group_id}")
def duplicate_group(request: Request, archive_id: str, group_id: int):
    item = archive_of(request, archive_id)
    conn = item.read_only()
    try:
        row = queries.duplicate_group(conn, group_id)
        if row is None:
            return message(request, title="Группа копий", status=404,
                           heading="Группы нет",
                           text=f"Записи {group_id} нет: группы пересобираются "
                                "целиком при каждом dups scan",
                           back=f"{prefix_of(request)}/dups")
        members = queries.duplicate_group_members(conn, group_id)
    finally:
        conn.close()
    return page(request, "dups-group.html", title=f"Группа копий {group_id}",
                group=row, members=members)


@archive.get("/timeline")
def timeline(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    conn = item.read_only()
    try:
        conn.execute("BEGIN")
        rows = item.summary(conn, queries.years, "dates")
        undated = item.summary(conn, queries.undated, "dates")
        stats = queries.counters(conn)
    finally:
        conn.close()
    return page(request, "timeline.html", title="Лента", years=rows,
                undated=undated, stats=stats)


@archive.get("/gallery")
def gallery(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    sort = sort_of(request)
    by_score = sort == queries.SORT_BLUR
    cursor, reverse = cursor_of(request, float if by_score else str)
    offset = offset_of(request) if cursor is None else 0
    conn = item.read_only()
    try:
        conn.execute("BEGIN")
        filters, tag_key = gallery_selection_of(request, conn)
        filters.update(bbox=bbox_of(request), sort=sort)
        rows = queries.gallery(conn, limit=PAGE + 1, offset=offset, cursor=cursor,
                               reverse=reverse, **filters)
        count = queries.gallery_count(conn, **filters) if cursor is None else None
        people = queries.people(conn)
        cameras = item.summary(conn, queries.cameras, "dates", "phash")
        years = item.summary(conn, queries.years, "dates")
        selects = _gallery_selects(filters, queries.places(conn), years, cameras)
    finally:
        conn.close()
    navigation = {**filters, "tag": None, "tag_key": tag_key} if tag_key else filters
    items, previous, following = cursor_page(
        rows, limit=PAGE, offset=offset, cursor=cursor, reverse=reverse,
        value="score" if by_score else "taken_at")
    return page(request, "gallery.html", title="Галерея", items=items,
                filters=filters, selects=selects, count=count, offset=offset,
                people=people, selected_people=filters["person_ids"] or (filters["person_id"],),
                previous=previous, following=following, picker_tiles=map_config(request).tiles,
                query=gallery_query(navigation), tag_key=tag_key,
                without_bbox=_without_filter(navigation, "bbox"),
                without_tag=_without_filter(navigation, "tag_key" if tag_key else "tag"))


@archive.get("/tags")
def tags(request: Request, archive_id: str):
    """Список тегов со ссылкой в галерею. Обратный ход к поставленной метке."""
    item = archive_of(request, archive_id)
    conn = item.read_only()
    try:
        items = queries.tags(conn)
    finally:
        conn.close()
    return page(request, "tags.html", title="Теги", items=items)


def _gallery_selects(filters: dict, places: list[dict], years: list[dict],
                     cameras: list[str]) -> list[tuple]:
    """Выпадающие списки галереи: имя поля, выбранное значение, варианты.

    Собираются здесь, а не в шаблоне: список вариантов — это данные, и
    выкапывать их из трёх запросов посреди разметки значит переносить в шаблон
    ровно ту логику, ради ухода от которой он и заведён.
    """
    return [
        ("year", filters["year"],
         [("", "любой год"), ("undated", "без даты")]
         + [(row["year"], row["year"]) for row in years if row["year"]]),
        ("month", filters["month"],
         [("", "любой месяц")] + [(f"{month:02d}", f"{month:02d}") for month in range(1, 13)]),
        ("camera", filters["camera"], [("", "любая камера")] + [(name, name) for name in cameras]),
        ("place", filters["place_id"],
         [("", "любое место")] + [(row["id"], row["name"]) for row in places]),
        ("gps", filters["gps"], list(titles.GALLERY_GPS)),
        ("significance", filters["significance"],
         list(titles.GALLERY_SIGNIFICANCE)),
        ("sort", filters["sort"], list(titles.GALLERY_SORT)),
    ]


def _without_filter(filters: dict, removed: str) -> str:
    rest = gallery_query({key: value for key, value in filters.items() if key != removed})
    return f"?{rest}" if rest else ""


@archive.get("/blur")
def blur(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    cursor, reverse = cursor_of(request, float)
    offset = offset_of(request) if cursor is None else 0
    conn = item.read_only()
    try:
        rows = queries.blur_queue(conn, limit=PAGE + 1, offset=offset, cursor=cursor, reverse=reverse)
        total = queries.blur_count(conn) if cursor is None else None
        series = queries.series_list(conn, limit=40)
    finally:
        conn.close()
    items, previous, following = cursor_page(
        rows, limit=PAGE, offset=offset, cursor=cursor, reverse=reverse, value="score")
    return page(request, "blur.html", title="Резкость", items=items, series=series,
                previous=previous, following=following, total=total)


@archive.get("/places")
def places(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    conn = item.read_only()
    try:
        conn.execute("BEGIN")
        rows = queries.places(conn)
        years = item.summary(conn, queries.without_gps_by_year, "dates", "ui-geo")
    finally:
        conn.close()
    return page(request, "places.html", title="Места", places=rows, years=years,
                picker_tiles=map_config(request).tiles)


@archive.get("/place/{place_id}")
def place(request: Request, archive_id: str, place_id: int):
    item = archive_of(request, archive_id)
    conn = item.read_only()
    try:
        row = queries.place(conn, place_id)
        if row is None:
            return message(request, title="Место", status=404,
                           heading="Место не найдено",
                           text=f"Записи {place_id} нет",
                           back=f"{prefix_of(request)}/places")
        items = queries.media_of_place(conn, place_id)
    finally:
        conn.close()
    return page(request, "place.html", title=row["name"], place=row, items=items,
                picker_tiles=map_config(request).tiles)


@archive.get("/geo/candidates")
def geo_candidates(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    from ...geo.geometry import haversine  # noqa: PLC0415

    conn = item.read_only()
    try:
        groups = queries.candidate_groups(conn)
        sources = queries.track_sources(conn)
        # Поправок часов бывают сотни, а читают их как справку рядом с решением;
        # полный список превратил бы страницу решений в отчёт.
        shifts = queries.time_offsets(conn)[:60]
    finally:
        conn.close()

    for row in groups:
        row["folder"], row["day"], row["camera"] = titles.split_group(
            row["group_key"])
        row["spread_m"] = None if row["lat_min"] is None else haversine(
            row["lat_min"], row["lon_min"], row["lat_max"], row["lon_max"])
    for row in shifts:
        row["folder"], row["day"], row["camera"] = titles.split_group(
            row["scope_value"])
    return page(request, "candidates.html", title="Координаты", groups=groups,
                sources=sources, time_offsets=shifts,
                methods=titles.CANDIDATE_METHODS, offsets=titles.OFFSET_METHODS)


@archive.get("/geo/group")
def geo_group(request: Request, archive_id: str):
    """Съёмка целиком: числа, карта с кругами неопределённости и решение.

    Первая страница, переведённая с моста `views.py` на настоящий шаблон
    (этап 7 плана дашборда): карте нужны свои стили и свой скрипт, а мост умел
    отдавать только тело страницы. Остальные переехали следом, и моста больше нет.
    """
    item = archive_of(request, archive_id)
    key = request.query_params.get("key", "")
    from ...geo import candidates as candidates_mod  # noqa: PLC0415

    conn = item.read_only()
    try:
        conn.execute("BEGIN")
        counts = candidates_mod.group_counts(conn, key)
        requested = request.query_params.get("status", "")
        status = requested if requested in counts else next(
            (choice for choice in ("suggested", "confirmed", "rejected") if choice in counts),
            None)
        total = counts.get(status, 0)
        limit = queries.CANDIDATE_PAGE
        offset = min(offset_of(request) // limit, max(0, (total - 1) // limit)) * limit
        frames = candidates_mod.frames_of(conn, key, status=status, limit=limit, offset=offset)
        decision = candidates_mod.decision_snapshot(conn, key)
        sources = candidates_mod.group_sources(conn, [key]).get(key, [])
    finally:
        conn.close()

    folder, day, camera = titles.split_group(key)
    for row in frames:
        row["name"] = (row["rel_path"] or "").rsplit("\\", 1)[-1]
    return page(request, "candidate-group.html", title=folder or "Съёмка",
                group_key=key, folder=folder, day=day, camera=camera,
                frames=frames, counts=counts, decision=decision, sources=sources,
                current_status=status, total=total, offset=offset, limit=limit,
                methods=titles.CANDIDATE_METHODS, tiles=map_config(request).tiles)


@archive.get("/geo/manual")
def geo_manual(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    from ...geo import candidates as candidates_mod  # noqa: PLC0415

    batch = request.query_params.get("batch", "")
    if batch and not re.fullmatch(r"[0-9a-f]{32}", batch):
        raise Denied(400, "Неверный номер пакета привязки")
    conn = item.read_only()
    try:
        conn.execute("BEGIN")
        plan = candidates_mod.placement_plan(conn, batch) if batch else None
        batches = candidates_mod.placement_batches(conn) if not batch else []
    finally:
        conn.close()
    return page(request, "geo-manual.html", title="Ручные привязки",
                plan=plan, batches=batches)


@archive.get("/significance")
def significance(request: Request, archive_id: str):
    """Малозначимые кадры (этап 5): где человек высказался и никого своего нет.

    Страница показывает все четыре состояния, а не один список кандидатов.
    Причина в том, что кандидатов при неразмеченном архиве ноль, и пустой экран
    без остальных счётчиков читался бы как «ничего лишнего нет», тогда как верное
    прочтение — «ещё никто не смотрел».
    """
    item = archive_of(request, archive_id)
    from ... import significance as significance_mod  # noqa: PLC0415

    wanted = request.query_params.get("verdict", significance_mod.NO_CIRCLE)
    if wanted not in significance_mod.VERDICTS:
        wanted = significance_mod.NO_CIRCLE
    offset = offset_of(request)
    conn = item.read_only()
    try:
        counts = significance_mod.summary(conn)
        try:
            frames = significance_mod.media(conn, verdict=wanted, limit=PAGE,
                                            offset=offset)
        except review.ReviewError:
            # Кандидаты при пустом круге не выдаются. Страница от этого не
            # исчезает: остальные счётчики говорят о ходе разметки, а причина
            # пустоты названа отдельным блоком — отказ здесь не ошибка запроса.
            frames = []
        circle = significance_mod.circle(conn)
    finally:
        conn.close()
    return page(request, "significance.html", title="Значимость", counts=counts,
                frames=frames, verdict=wanted, circle=circle, offset=offset,
                limit=PAGE, freeable=counts["freeable"],
                titles=significance_mod.titles(counts["circle"]),
                verdicts=significance_mod.VERDICTS,
                reason=significance_mod.REASON,
                trash_enabled=item.config.trash.enabled)


@archive.get("/trash")
def trash(request: Request, archive_id: str):
    """Корзина: пакеты удаления, их состав и два решения по каждому.

    Страница существует не «для полноты»: перенос в архивную корзину — это
    единственное место, где приложение изменило файлы, и человек обязан видеть
    итог операции, а не узнавать о нём из журнала.
    """
    item = archive_of(request, archive_id)
    from ... import trash as trash_mod  # noqa: PLC0415

    wanted = request.query_params.get("batch", "")
    offset = offset_of(request)
    failures = request.query_params.get("failures") == "1"
    item_offset = number_of(request, "item_offset") or 0
    conn = item.read_only()
    recovery = None
    problem = None
    try:
        state = trash_mod.status(item.config, conn)
        rows = trash_mod.batches(conn, limit=CLUSTERS_PAGE, offset=offset)
        chosen = trash_mod.batch_of(conn, wanted) if wanted else None
        items = trash_mod.items_of(conn, wanted, limit=PAGE, offset=item_offset,
                                   failures=failures) if chosen else []
        total = trash_mod.count_items(conn, wanted, failures=failures) if chosen else 0
        if chosen and state["enabled"] and request.query_params.get("check") == "1":
            try:
                plan = trash_mod.restore_plan_for_batch(item.config, conn, chosen)
                recovery = {"total": len(plan), "ready": sum(row.ready for row in plan),
                            "items": plan[item_offset:item_offset + PAGE]}
            except (OSError, ValueError, review.ReviewError) as exc:
                problem = str(exc)
    finally:
        conn.close()
    # `offset` и `limit` — в шаблон: без них ссылок листания не было, и пакеты
    # дальше первых шестидесяти открывались только правкой адреса (ревью
    # 2026-10-26). То же у журнала записи в оригиналы ниже.
    return page(request, "trash.html", title="Корзина", state=state,
                batches=rows, batch=chosen, items=items, offset=offset,
                limit=CLUSTERS_PAGE, item_limit=PAGE, item_offset=item_offset,
                item_total=total, failures=failures, recovery=recovery, problem=problem)


@archive.get("/exif")
def exif(request: Request, archive_id: str):
    """Журнал записей в оригиналы: что записано, чем откатывается."""
    item = archive_of(request, archive_id)
    from ... import exifwrite  # noqa: PLC0415

    wanted = request.query_params.get("batch", "")
    offset = offset_of(request)
    failures = request.query_params.get("failures") == "1"
    item_offset = number_of(request, "item_offset") or 0
    conn = item.read_only()
    try:
        rows = exifwrite.batches(conn, limit=CLUSTERS_PAGE, offset=offset)
        chosen = exifwrite.batch_of(conn, wanted) if wanted else None
        items = exifwrite.items_of(conn, wanted, limit=PAGE, offset=item_offset,
                                   failures=failures) if chosen else []
        total = exifwrite.count_items(conn, wanted, failures=failures) if chosen else 0
    except review.ReviewError as exc:
        # База, созданная до миграции 019, — не ошибка сервера: страница
        # называет команду, которая её обновит.
        return message(request, title="Запись в оригиналы", status=409,
                       heading="Схема базы старше приложения", text=str(exc))
    finally:
        conn.close()
    return page(request, "exif.html", title="Запись в оригиналы", batches=rows,
                batch=chosen, items=items, titles=exifwrite.KIND_TITLES,
                offset=offset, limit=CLUSTERS_PAGE, item_limit=PAGE, item_offset=item_offset,
                item_total=total, failures=failures)


@archive.get("/deps")
def dependencies_page(request: Request, archive_id: str):
    """Что от чего зависит и что уже устарело (раздел 12.2).

    Кнопки «пересчитать» здесь нет: пересчёт кандидатов по живому архиву — это
    минуты, детекция лиц — часы, а очереди задач в проекте нет по решению.
    Страница печатает команду и говорит, что она сделает с решениями человека.
    """
    item = archive_of(request, archive_id)
    from ... import dependencies as deps  # noqa: PLC0415

    conn = item.read_only()
    try:
        # Один словарь на весь ответ: узлы и таблица отпечатков спрашивают одни
        # и те же входы, а `faces-model` — это проход по всем эмбеддингам.
        seen: dict[str, str] = {}
        nodes = deps.state(conn, seen)
        inputs = {name: deps.input_fingerprint(conn, name, seen)
                  for name in deps.INPUT_QUERIES}
    finally:
        conn.close()
    return page(request, "deps.html", title="Зависимости", nodes=nodes,
                inputs=inputs, titles=deps.INPUT_TITLES,
                always_fresh=deps.ALWAYS_FRESH,
                stale=[item for item in nodes if item.status == "stale"])


@archive.get("/compare")
def compare_page(request: Request, archive_id: str):
    """Сравнение 2–4 копий. Читает и объясняет; в корзину отсюда пути нет.

    Кадры называются либо перечнем `?media=`, либо группой дубликатов, либо
    серией. Последние два — не сокращение, а другой вопрос: у группы есть
    предпочтительная копия, у серии — порядок съёмки, и оба нужны для ответа.
    """
    item = archive_of(request, archive_id)
    from ... import compare as compare_mod  # noqa: PLC0415

    group_id = number_of(request, "group")
    series_id = number_of(request, "series")
    chosen = media_ids_of(request.query_params.getlist("media"),
                          limit=compare_mod.MAX_FRAMES)

    conn = item.read_only()
    try:
        preferred = None
        origin = f"{prefix_of(request)}/dups"
        if group_id:
            group = queries.duplicate_group(conn, group_id)
            if group is None:
                return message(request, title="Сравнение", status=404,
                               heading="Группы нет",
                               text=f"Группы копий {group_id} в индексе нет",
                               back=f"{prefix_of(request)}/dups")
            preferred = group["preferred_media_id"]
            origin = f"{prefix_of(request)}/dups/{group_id}"
            if not chosen:
                # Живые вперёд. Порядок `duplicate_group_members` — по `state`,
                # и `deleted` стоит раньше `indexed`: в группе с четырьмя
                # копиями в корзине все места экрана занимали удалённые, и
                # выбирать было не из чего (FINDINGS, 2026-10-25). Удалённые не
                # выбрасываются — в группе из одной живой копии они и есть
                # предмет сравнения.
                members = sorted(queries.duplicate_group_members(conn, group_id),
                                 key=lambda row: row["state"] != "indexed")
                chosen = [row["id"] for row in members][:compare_mod.MAX_FRAMES]
        elif series_id and not chosen:
            chosen = compare_mod.series_frames(conn, series_id)
            origin = f"{prefix_of(request)}/media/{chosen[0]}" if chosen else origin
        result = compare_mod.compare(conn, chosen, preferred_id=preferred)
    finally:
        conn.close()
    order = {frame["id"]: index + 1 for index, frame in enumerate(result.frames)}
    return page(request, "compare.html", title="Сравнение копий",
                comparison=result, order=order, origin=origin)


@archive.post("/compare")
def compare_submit(request: Request, archive_id: str, csrf: str = Form(""),
                   media: list[str] = Form(default=[]), group: str = Form("")):
    """Отметки со страницы группы копий → адрес сравнения. Ничего не меняет.

    Отдельный POST здесь нужен ради того, чего в адресе быть не должно. Кнопка
    «Сравнить отмеченные» отправляла ту же форму методом GET, и вместе с
    отметками в строку запроса уходили все скрытые поля, включая CSRF-токен
    сессии: он оседал в истории браузера и в журнале обращений Apache — там же,
    куда проект сознательно не пускает токены со страницы входа (FINDINGS,
    2026-09-20). Разделить формы нельзя: отметки принадлежат ровно одной, и
    вторая копия выбранного разошлась бы с первой.

    Ответ — редирект на обычный GET: страница сравнения остаётся адресуемой,
    её можно обновить и положить в закладки, а в адрес попадают только
    идентификаторы кадров.
    """
    archive_of(request, archive_id)
    if not application(request).session.csrf_ok(csrf):
        raise Denied(403, "Отсутствует или неверен CSRF-токен")
    from ... import compare as compare_mod  # noqa: PLC0415

    chosen = media_ids_of(media, limit=compare_mod.MAX_FRAMES)
    parameters = [f"media={value}" for value in chosen]
    if _digits(group) and len(group) <= 9:
        parameters.append(f"group={group}")
    query = "&".join(parameters)
    target = f"/a/{archive_id}/compare" + (f"?{query}" if query else "")
    return RedirectResponse(outward(request, target), status_code=303)


@archive.get("/calendar")
def calendar_page(request: Request, archive_id: str):
    """Полнота архива: что есть по месяцам и чего, похоже, не хватает.

    Правило пропуска намеренно грубое и целиком напечатано на странице: у
    личного архива десятки лет, и «аномалия по трём точкам» — это гадание,
    которое выглядит как измерение.
    """
    item = archive_of(request, archive_id)
    from ... import completeness, reconcile  # noqa: PLC0415

    camera = (request.query_params.get("camera") or "").strip() or None
    person_id = number_of(request, "person")
    place_id = number_of(request, "place")

    conn = item.read_only()
    try:
        found = completeness.matrix(conn, camera=camera, person_id=person_id,
                                    place_id=place_id)
        holes = completeness.gaps(conn, found)
        sessions = {}
        for row in reconcile.sessions(conn):
            sessions.setdefault(row["month"], []).append(row)
        data = {
            "cameras": completeness.cameras(conn),
            "people": queries.people(conn),
            "places": queries.places(conn),
            "notes": completeness.notes(conn),
            "sessions": sessions,
        }
    finally:
        conn.close()
    return page(request, "calendar.html", title="Календарь", matrix=found,
                gaps=holes, months=completeness.MONTHS, camera=camera,
                person_id=person_id, place_id=place_id,
                low_share=completeness.LOW_SHARE,
                min_neighbours=completeness.MIN_NEIGHBOURS,
                neighbourhood=completeness.NEIGHBOURHOOD, **data)


@archive.get("/reconcile")
def reconcile_page(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    if item.scratch:
        raise Denied(400, "Откройте сверку из основного архива")
    app = application(request)
    archives = [archive for archive in app.ordered if archive.scratch and archive.exists]
    source = request.query_params.get("source", "")
    month = request.query_params.get("month", "")
    queues = {"new": "Кандидаты на добавление", "undated": "Без даты",
              "unverifiable": "Без полной суммы", "exact": "Точные копии"}
    category = request.query_params.get("queue", "new")
    category = category if category in queues else "new"
    offset = offset_of(request)
    data = {}
    if source and month:
        found, coverage, _, snapshot = reconcile_preview(request, item, source, month)
        rows = getattr(found, category)
        data = {"found": found, "coverage": coverage, "items": rows[offset:offset + PAGE],
                "queue_total": len(rows), "counts": {key: len(getattr(found, key)) for key in queues},
                "signature": app.session.sign_preview(snapshot)}
    return page(request, "reconcile.html", title="Сверка внешней папки", archives=archives,
                source=source, month=month, queues=queues, queue=category,
                offset=offset, limit=PAGE, **data)


@archive.get("/health")
def health_page(request: Request, archive_id: str):
    """Готовность системы одним экраном: данные, приватность, хранилища, расчёты.

    Кнопок «починить» нет по той же причине, что и на странице зависимостей, и
    ещё по одной: половина проверок требует прав администратора, которых у
    веб-процесса нет и быть не должно. Карточка печатает команду.
    """
    item = archive_of(request, archive_id)
    from ... import health as health_mod  # noqa: PLC0415

    conn = item.read_only()
    try:
        cards = health_mod.cards(item.config, conn)
    finally:
        conn.close()
    return page(request, "health.html", title="Здоровье",
                groups=health_mod.grouped(cards), summary=health_mod.summary(cards),
                worst=health_mod.worst(cards), statuses=health_mod.STATUS_TITLES)


@archive.get("/stories")
def story_list(request: Request, archive_id: str):
    """Семейные истории (этап 8): подборка события, а не каталог целиком."""
    item = archive_of(request, archive_id)
    from ... import stories  # noqa: PLC0415

    conn = item.read_only()
    try:
        rows = stories.manifests(conn)
    finally:
        conn.close()
    return page(request, "stories.html", title="Истории", manifests=rows,
                titles=stories.SCOPE_TITLES, default_limit=stories.DEFAULT_LIMIT,
                scopes=[(key, stories.SCOPE_TITLES[key]) for key in stories.SCOPES])


@archive.get("/story/{story_id}")
def story_page(request: Request, archive_id: str, story_id: int):
    item = archive_of(request, archive_id)
    from ... import stories  # noqa: PLC0415

    conn = item.read_only()
    try:
        found = stories.manifest(conn, story_id)
        if found is None:
            return message(request, title="Подборка", status=404,
                           heading="Подборки нет",
                           text=f"Манифеста {story_id} в этом архиве нет",
                           back=f"{prefix_of(request)}/stories")
        rows = stories.items(conn, story_id)
    finally:
        conn.close()
    return page(request, "story.html", title=found["title"], story=found,
                items=rows, titles=stories.SCOPE_TITLES)


@archive.get("/story/{story_id}/pick/{position}")
def story_pick(request: Request, archive_id: str, story_id: int, position: int):
    from ... import stories  # noqa: PLC0415

    item = archive_of(request, archive_id)
    offset = offset_of(request)
    conn = item.read_only()
    try:
        conn.execute("BEGIN")
        found = stories.manifest(conn, story_id)
        if found is None:
            raise Denied(404, "Подборки нет")
        current = next((frame for frame in stories.items(conn, story_id)
                        if frame["position"] == position), None)
        if current is None:
            raise Denied(404, "Этой позиции нет в подборке")
        rows = stories.replacements(conn, found, position, offset=offset, limit=PAGE + 1)
    finally:
        conn.close()
    return page(request, "story-pick.html", title=f"Заменить кадр №{position}",
                story=found, current=current, items=rows[:PAGE],
                offset=offset, limit=PAGE, has_next=len(rows) > PAGE)


# Выпуск подборки живёт в `actions.py`: он создаёт файлы с личными кадрами в
# `[storage].exports`, то есть меняет состояние — а по GET состояние не меняется
# (FINDINGS, 2026-08-12). Прежняя ссылка выпускала копию при каждом переходе,
# prefetch'е браузера и запросе соседнего приложения того же origin.


@archive.get("/errors")
def errors(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    category = request.query_params.get("category")
    conn = item.read_only()
    try:
        summary = queries.error_summary(conn)
        rows = queries.error_list(conn, category=category)
    finally:
        conn.close()
    return page(request, "errors.html", title="Ошибки", summary=summary,
                items=rows, category=category, titles=titles.ERRORS)


@archive.get("/history")
def history(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    cursor, reverse = cursor_of(request)
    offset = offset_of(request) if cursor is None else 0
    conn = item.read_only()
    try:
        rows = queries.history(conn, limit=PAGE + 1, offset=offset, cursor=cursor, reverse=reverse)
    finally:
        conn.close()
    items, previous, following = cursor_page(
        rows, limit=PAGE, offset=offset, cursor=cursor, reverse=reverse)
    return page(request, "history.html", title="История", items=items,
                previous=previous, following=following, titles=titles.ACTIONS)


@archive.get("/year/{year}")
def year(request: Request, archive_id: str, year: str):
    item = archive_of(request, archive_id)
    if not (year.isascii() and year.isdigit() and len(year) == 4):
        return message(request, title="Год", status=404, heading="404",
                       text="Год указан неверно",
                       back=f"{prefix_of(request)}/timeline")
    conn = item.read_only()
    try:
        months = queries.months(conn, year)
        days = queries.days(conn, year)
    finally:
        conn.close()
    return page(request, "year.html", title=year, year=year, months=months,
                days=days, month_titles=titles.MONTHS)


@archive.get("/day/{day}")
def day(request: Request, archive_id: str, day: str):
    item = archive_of(request, archive_id)
    if not _DAY.fullmatch(day):
        return message(request, title="День", status=404, heading="404",
                       text="Дата указана неверно",
                       back=f"{prefix_of(request)}/timeline")
    sort = sort_of(request)
    conn = item.read_only()
    try:
        rows = queries.media_of_day(conn, day, sort=sort)
        total = queries.day_files(conn, day)
    finally:
        conn.close()
    items = queries.collapse_series(rows, sort=sort)
    return page(request, "day.html", title=day, day=day, items=items, sort=sort,
                total=total, shown=len(rows), sort_choices=titles.GALLERY_SORT)


@archive.get("/events")
def events(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    conn = item.read_only()
    try:
        rows = queries.events(conn)
        # Ключ строит `review.folder_key` — тот же, что пишет имя события. Шаблон
        # и маршрут воспроизводили его формат сами, и любая правка нормализации
        # молча разрывала подстановку: вместо имени, заданного человеком,
        # показывалась последняя папка пути (ревью 2026-10-26).
        for row in rows:
            row["key"] = review.folder_key(row["rel_dir"] or "")
        names = queries.event_names(conn, [row["key"] for row in rows if row["key"]])
    finally:
        conn.close()
    for row in rows:
        rel_dir = row["rel_dir"] or ""
        row["name"] = names.get(row["key"]) or (
            rel_dir.rsplit("\\", 1)[-1] if rel_dir else "корень")
    return page(request, "events.html", title="События", events=rows)


@archive.get("/event")
def event(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    sort = sort_of(request)
    event_key = request.query_params.get("event", "")
    conn = item.read_only()
    try:
        if event_key:
            rel_dir = search.resolve_event(conn, event_key) if ENTITY_KEY.fullmatch(event_key) else None
            if rel_dir is None:
                raise Denied(404, "Событие не найдено")
        else:
            rel_dir = safe_dir(request.query_params.get("dir", ""))
        key = review.folder_key(rel_dir)
        stats = queries.event_stats(conn, key)
        if not stats["files"]:
            return message(request, title="Событие", status=404,
                           heading="Событие не найдено",
                           text="В этой папке нет проиндексированных файлов",
                           back=f"{prefix_of(request)}/events")
        known = queries.event_of(conn, key)
        curated_owner = curated.event_of_folder(conn, rel_dir)
        name = known["name"] if known else (rel_dir.rsplit("\\", 1)[-1] or "корень")
        overrides = [dict(row) for row in conn.execute(
            "SELECT id, kind, seconds, value, created_at FROM date_overrides "
            "WHERE revoked_at IS NULL AND scope_type = 'folder' AND scope_value = ? "
            "ORDER BY id", (key,))]
        items = queries.collapse_series(queries.media_of_event(conn, key, sort=sort),
                                        sort=sort)
    finally:
        conn.close()
    return page(request, "event.html", title=name, rel_dir=rel_dir, name=name,
                stats=stats, items=items, overrides=overrides, sort=sort,
                curated_owner=curated_owner, photo_context="event:" + search.entity_key(key),
                picker_tiles=map_config(request).tiles,
                sort_choices=titles.GALLERY_SORT)


@archive.get("/curated")
def curated_list(request: Request, archive_id: str):
    """Курируемые события: граница поверх папок, проведённая человеком."""
    item = archive_of(request, archive_id)
    conn = item.read_only()
    try:
        rows = curated.events(conn)
    finally:
        conn.close()
    return page(request, "curated.html", title="Курируемые события", events=rows)


@archive.get("/curated/{event_id}")
def curated_event(request: Request, archive_id: str, event_id: int):
    item = archive_of(request, archive_id)
    conn = item.read_only()
    try:
        found = curated.event(conn, event_id)
        rows = curated.media_of(conn, event_id) if found else []
    finally:
        conn.close()
    if found is None:
        return message(request, title="Событие", status=404,
                       heading="Курируемого события нет",
                       text=f"Записи {event_id} в этом архиве нет",
                       back=f"{prefix_of(request)}/curated")
    return page(request, "curated-event.html", title=found["title"],
                event=found, items=rows)


@archive.get("/trip")
def trip(request: Request, archive_id: str):
    """Поездка за диапазон дат: маршрут, остановки и кадры. Только чтение.

    Поездка здесь — это диапазон, а не запись в базе: курируемый состав
    утверждает человек, и делать это молча страница не вправе.
    """
    from ... import trips  # noqa: PLC0415

    item = archive_of(request, archive_id)
    first = (request.query_params.get("from") or "").strip()
    last = (request.query_params.get("to") or "").strip()
    conn = item.read_only()
    try:
        if not first or not last:
            # Без диапазона берётся последний месяц, в котором вообще снимали:
            # пустая страница с двумя полями ввода не отвечает ни на что.
            row = conn.execute(
                "SELECT MAX(substr(ed.effective_at, 1, 10)) AS last_day "
                "FROM media_files f JOIN media_effective_dates ed "
                "ON ed.media_id = f.id WHERE f.state = 'indexed'").fetchone()
            last = last or (row["last_day"] if row and row["last_day"] else "")
            if not last:
                return message(request, title="Поездка",
                               heading="Кадров с датой нет",
                               text="Диапазон брать не из чего — выполните scan")
            first = first or f"{last[:8]}01"
        try:
            found = trips.build(conn, first, last)
        except trips.TripError as exc:
            raise Denied(400, str(exc)) from exc
        segments = trips.guarded_route(conn, found)
    finally:
        conn.close()
    points = trips.route_points(segments)
    return page(request, "trip.html", title=f"Поездка {found.first_day}",
                trip=found, segments=segments, points=points,
                hidden=len(found.points) - len(points),
                # Линия считается по тому, что осталось после геозон: `has_route`
                # по исходному набору обещал карту, а показывал пустое место.
                has_route=any(len(segment) >= 2 for segment in segments),
                tiles=map_config(request).tiles)


@archive.get("/media/{media_id}")
def media(request: Request, archive_id: str, media_id: int):
    item = archive_of(request, archive_id)
    conn = item.read_only()
    try:
        row = queries.card(conn, media_id)
        if row is None:
            return message(request, title="Файл", status=404,
                           heading="Файл не найден",
                           text=f"Записи {media_id} в индексе нет")
        faces = queries.faces_of_media(conn, media_id)
        people = queries.people(conn)
        for face in faces:
            face["candidates"] = queries.rank_candidates(
                [person for person in people if person["id"] not in face["rejected_ids"]],
                year=queries.year_of(row["effective_at"]), age=face["age"])
        photo_context, neighbour_scope = _photo_scope(request.query_params.get("from", ""), row)
        previous, following = queries.neighbours(conn, row, **neighbour_scope)
        data = {
            "item": row,
            "photo_context": photo_context,
            "photo_previous": previous,
            "photo_following": following,
            "curated_owner": curated.event_of_folder(conn, search.directory_of(row["rel_path"])),
            "tags": queries.tags_of(conn, media_id),
            "duplicates": queries.duplicates_of(conn, media_id),
            "overrides": queries.overrides_of(conn, media_id, row["rel_path_key"]),
            "series": queries.series_of(conn, media_id),
            "quality": queries.quality_of(conn, media_id),
            "faces": faces,
            "location": queries.location_of(conn, media_id),
        }
        # Зона правит выгрузки, а не карточку: собственный архив человек видит
        # целиком. Но узнать, что этот кадр уйдёт наружу без координаты, он
        # должен здесь — а не когда файл уже отправлен.
        data["gps_zone"] = queries.gps_zone_of(conn, data["location"])
        # Лента происхождения: почему у кадра именно эта дата, координата,
        # человек и оценка. Собирается из уже записанного, новых данных не
        # создаёт (`provenance.py`).
        trace = provenance.timeline(conn, media_id, row["rel_path_key"])
    finally:
        conn.close()
    return page(request, "media.html", title=row["rel_path"].rsplit("\\", 1)[-1],
                geo_sources=titles.GEO_SOURCES, trace=trace,
                picker_tiles=map_config(request).tiles,
                trace_kinds=provenance.KIND_TITLES,
                trace_counts=provenance.counts(trace),
                place_title=_place_title(data["location"]), **data)


def _photo_scope(raw: str, frame: dict) -> tuple[str, dict]:
    kind, _, key = raw.partition(":")
    if kind == "day" and _DAY.fullmatch(key):
        return raw, {"day": key}
    if kind in ("person", "place") and _digits(key) and 1 <= len(key) <= 9:
        return raw, {f"{kind}_id": int(key)}
    if kind == "event" and ENTITY_KEY.fullmatch(key):
        parent = review.folder_key(search.directory_of(frame["rel_path"]))
        parts = parent.rstrip("\\").split("\\") if parent else []
        for index in range(len(parts), 0, -1):
            folder = "\\".join(parts[:index]) + "\\"
            if search.entity_key(folder) == key:
                return raw, {"folder": folder}
    return "", {}


def _place_title(location: dict | None) -> str | None:
    """Место кадра одной строкой — вместе с тем, откуда взялась привязка.

    Статус стоит рядом с названием, а не отдельной колонкой: «Дача» без слова
    «предположение» читается как решённый факт, а привязка кластеризацией им не
    является.
    """
    if location is None:
        return None
    name = location.get("place_name")
    if not name:
        return "не привязано"
    source = titles.PLACE_SOURCES.get(location.get("place_source"), "—")
    status = ("подтверждено" if location.get("place_status") == "confirmed"
              else "предположение")
    text = f"{name} ({source}, {status}"
    if location.get("distance_m") is not None:
        text += f", {location['distance_m']:.0f} м от центра"
    return text + ")"


@archive.get("/people")
def archive_people(request: Request, archive_id: str):
    """Справочник у рабочего пространства один — здесь только указатель на него."""
    archive_of(request, archive_id)
    return RedirectResponse(outward(request, "/people"), status_code=307)


@archive.get("/person/{person_id}")
def person(request: Request, archive_id: str, person_id: int):
    item = archive_of(request, archive_id)
    from ...faces import people as people_mod  # noqa: PLC0415 — faces тянет NumPy

    conn = item.read_only()
    try:
        row = people_mod.person(conn, person_id)
        if row is None:
            return message(request, title="Человек", status=404,
                           heading="Человека нет в этом архиве",
                           text=f"Записи {person_id} в проекции справочника нет",
                           back=outward(request, "/people"))
        prototypes = queries.prototypes_of(conn, person_id)
        data = {
            "person": row,
            "prototypes": prototypes,
            "intervals": _by_interval(prototypes),
            "gaps": queries.coverage_gaps_of(conn, person_id),
            "batch": queries.person_zone(conn, person_id, identity.ZONE_BATCH),
            "suggested": queries.person_zone(conn, person_id,
                                             identity.ZONE_SUGGESTED),
            "confirmed": queries.person_confirmed(conn, person_id),
            "years": queries.person_years(conn, person_id),
        }
    finally:
        conn.close()
    return page(request, "person.html", title=row["name"], **data)


def _by_interval(prototypes: list[dict]) -> list[tuple]:
    """Эталоны по возрастным интервалам: начало, конец, состав, сколько ручных.

    Интервал показывается отдельной группой, потому что покрытие лет — это то,
    от чего зависит узнавание: двадцать эталонов одного года и ноль остальных
    выглядят как «эталонов много» ровно до первой попытки узнать человека на
    снимке другого десятилетия.
    """
    groups: dict[tuple[int, int], list[dict]] = {}
    for item in prototypes:
        groups.setdefault((item["interval_start"], item["interval_end"]),
                          []).append(item)
    return [(start, end, items,
             sum(1 for item in items if item["origin"] == "manual"))
            for (start, end), items in sorted(groups.items())]


@archive.get("/faces/clusters")
def face_clusters(request: Request, archive_id: str):
    """Готовые группы похожих лиц — вход в разметку.

    Крупнейшие сверху: отдача за минуту просмотра у них наибольшая, а весь смысл
    кластеризации в том, чтобы час ручной работы в неделю не уходил на поиск
    эталонов по одному кадру.
    """
    item = archive_of(request, archive_id)
    from ...faces import validation  # noqa: PLC0415 — faces тянет NumPy

    offset = offset_of(request)
    undecided = request.query_params.get("all") != "1"
    conn = item.read_only()
    try:
        rows = queries.clusters(conn, limit=CLUSTERS_PAGE + 1, offset=offset,
                                undecided=undecided)
        summary = queries.cluster_summary(conn)
        frozen = validation.manifest_hash(conn)
    finally:
        conn.close()
    return page(request, "clusters.html", title="Кластеры лиц", clusters=rows[:CLUSTERS_PAGE],
                summary=summary, offset=offset, limit=CLUSTERS_PAGE,
                undecided=undecided, manifest=frozen, has_next=len(rows) > CLUSTERS_PAGE)


@archive.get("/faces/cluster/{cluster_id}")
def face_cluster(request: Request, archive_id: str, cluster_id: int):
    item = archive_of(request, archive_id)
    from ...faces import cluster as cluster_mod, validation  # noqa: PLC0415

    offset = offset_of(request)
    conn = item.read_only()
    try:
        row = queries.cluster(conn, cluster_id)
        if row is None:
            return message(request, title="Кластер", status=404,
                           heading="Кластера нет",
                           text=f"Записи {cluster_id} нет: кластеры пересобираются "
                                "целиком, и прежние номера после пересчёта не живут",
                           back=f"{prefix_of(request)}/faces/clusters")
        faces = queries.cluster_faces(conn, cluster_id, limit=PAGE, offset=offset)
        people_rows = queries.people(conn)
        frozen = validation.manifest_hash(conn)
        bridges = cluster_mod.bridge_preview(conn, cluster_id) if offset == 0 else None
    finally:
        conn.close()
    return page(request, "cluster.html", title=f"Кластер {row['label']}",
                cluster=row, faces=faces, people=people_rows, offset=offset,
                limit=PAGE, manifest=frozen, bridges=bridges)


@archive.get("/faces/lab")
def faces_lab(request: Request, archive_id: str):
    """Лаборатория качества распознавания (раздел 12.5).

    Страница отвечает не на вопрос «каково качество», а на вопрос «что будет,
    если порог сдвинуть», и показывает лица, на которых система ошибается:
    среднее число не называет, кого именно она путает.
    """
    item = archive_of(request, archive_id)
    from ...faces import lab  # noqa: PLC0415 — faces тянет NumPy

    params = request.query_params
    high = _real(params.get("high"))
    margin = _real(params.get("margin"))
    person_id = number_of(request, "person")
    decade = params.get("decade") or None
    quality_bin = params.get("bin") if params.get("bin") in (
        identity.BIN_LOW, identity.BIN_MID, identity.BIN_HIGH) else None

    conn = item.read_only()
    try:
        samples = lab.score_samples(conn, decade=decade, quality_bin=quality_bin)
        found = lab.measure(conn, similarity_high=high, margin_min=margin,
                            person_id=person_id, decade=decade,
                            quality_bin=quality_bin, samples=samples)
        rows = [] if found.get("refused") else lab.sweep(
            conn, margin_min=margin, person_id=person_id, decade=decade,
            quality_bin=quality_bin, samples=samples)
        people_rows = queries.people(conn)
        decade_options = lab.decades(conn)
        past = lab.history(conn)
    finally:
        conn.close()
    return page(request, "faces-lab.html", title="Качество распознавания",
                result=found, sweep=rows, people=people_rows,
                decades=decade_options, history=past,
                person_id=person_id, decade=decade, quality_bin=quality_bin,
                bins=(identity.BIN_HIGH, identity.BIN_MID, identity.BIN_LOW))


def _real(value: str | None) -> float | None:
    """Число из строки запроса. Мусор — это «не задано», а не 500.

    `nan` и `inf` — тоже мусор, хотя `float()` их разбирает: порог NaN доезжал
    до `lab.measure` целым, все сравнения с ним давали ложь, и страница
    показывала пустой результат вместо «не задано» (FINDINGS, 2026-09-19).
    """
    try:
        number = float(value) if value not in (None, "") else None
    except ValueError:
        return None
    return number if number is None or math.isfinite(number) else None


@archive.get("/faces/similar/{face_id}")
def face_similar(request: Request, archive_id: str, face_id: int):
    """«Найти похожие на это лицо». Тот же перебор, что у поиска по образцу."""
    item = archive_of(request, archive_id)
    from ...faces import probe as probe_mod  # noqa: PLC0415 — faces тянет NumPy

    slot = application(request).face_search_slot
    if not slot.acquire(blocking=False):
        raise Denied(503, "Поиск лиц занят. Повторите запрос позже.")
    try:
        conn = item.read_only()
        try:
            matches = probe_mod.similar_to(item.config, conn, face_id)
        except review.ReviewError as exc:
            return message(request, title="Похожие лица", status=404,
                           heading="Сравнивать нечем", text=str(exc),
                           back=f"{prefix_of(request)}/faces/clusters")
        finally:
            conn.close()
    finally:
        slot.release()
    return page(request, "probe.html", title="Похожие лица", matches=matches,
                origin=face_id, result=None)


@archive.get("/faces/probe")
def face_probe_form(request: Request, archive_id: str):
    archive_of(request, archive_id)
    return page(request, "probe.html", title="Поиск по образцу", matches=[],
                origin=None, result=None)


@archive.post("/faces/probe")
def face_probe(request: Request, archive_id: str, csrf: str = Form(""),
               photo: UploadFile = File(None)):
    """Поиск по загруженной фотографии. Она не сохраняется нигде.

    Ответ на POST — страница, а не редирект: результат поиска некуда положить
    между запросами, и класть его туда специально означало бы завести хранилище
    загруженных фотографий, которого здесь нет по решению.
    """
    item = archive_of(request, archive_id)
    app = application(request)
    if not app.session.csrf_ok(csrf):
        raise Denied(403, "Отсутствует или неверен CSRF-токен")
    if photo is None or not photo.filename:
        raise Denied(400, "Файл не выбран")

    from ...faces import models as models_mod  # noqa: PLC0415
    from ...faces import probe as probe_mod  # noqa: PLC0415

    data = photo.file.read(probe_mod.MAX_UPLOAD + 1)
    if not app.face_search_slot.acquire(blocking=False):
        raise Denied(503, "Поиск лиц занят. Повторите запрос позже.")
    try:
        conn = item.read_only()
        try:
            result = probe_mod.from_image(item.config, conn, data,
                                          pipeline=app.pipeline(item))
        except models_mod.ModelError as exc:
            return page(request, "probe.html", title="Поиск по образцу",
                        matches=[], origin=None, result=None, status=503,
                        problem=f"Модели лиц недоступны: {exc}")
        except review.ReviewError as exc:
            return page(request, "probe.html", title="Поиск по образцу",
                        matches=[], origin=None, result=None, status=400,
                        problem=str(exc))
        finally:
            conn.close()
    finally:
        app.face_search_slot.release()
    # В журнал идёт только факт поиска: ни имени файла, ни сходств.
    write(item, lambda handle: probe_mod.note_search(
        handle, kind="upload", found=len(result.matches)))
    return page(request, "probe.html", title="Поиск по образцу",
                matches=result.matches, origin=None, result=result)


@archive.get("/session")
def session_page(request: Request, archive_id: str):
    """Быстрая сессия разметки: один поток заданий и горячие клавиши.

    Собственных очередей у сессии нет — те же задания, что и на обычных
    страницах. Отличается только форма подачи: одна карточка в фокусе, `Enter`
    отправляет главный ответ, `n` — второстепенный, `s` переводит к следующей.
    """
    item = archive_of(request, archive_id)
    from .. import session as session_mod  # noqa: PLC0415

    kind = request.query_params.get("kind", "faces")
    if kind not in session_mod.KINDS:
        kind = "faces"
    done = number_of(request, "done") or 0

    conn = item.read_only()
    try:
        # Карточки и их ревизии должны описывать одну версию очереди.
        conn.execute("BEGIN")
        rows = session_mod.items(conn, kind)
        left = session_mod.remaining(conn, kind)
        journal = queries.history(conn, limit=8)
        batch = session_mod.last_batch(conn) if kind == "faces" else None
    finally:
        conn.close()
    return page(request, "session.html", title="Сессия разметки", kind=kind,
                kinds=session_mod.KINDS, items=rows, remaining=left, done=done,
                journal=journal, titles=titles.ACTIONS, undo_batch=batch)


@archive.get("/faces/active")
def faces_active(request: Request, archive_id: str):
    """Очередь по ожидаемой пользе: какая метка сильнее улучшит распознавание."""
    item = archive_of(request, archive_id)
    from ...faces import active  # noqa: PLC0415 — faces тянет NumPy

    conn = item.read_only()
    try:
        result = active.tasks(conn)
        state = queries.recognition_state(conn)
        faces = active.portraits(conn, [
            person["id"] for task in result["tasks"]
            for person in (task.first, task.second) if person])
    finally:
        conn.close()
    return page(request, "faces-active.html", title="Очередь по пользе",
                result=result, state=state, portraits=faces,
                margin_wide=active.MARGIN_WIDE,
                coverage_bonus=active.COVERAGE_BONUS)


@archive.get("/faces/queue")
def faces_queue(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    value = request.query_params.get("bin")
    quality_bin = value if value in (
        identity.BIN_LOW, identity.BIN_MID, identity.BIN_HIGH) else None
    cursor, reverse = cursor_of(request, float)
    offset = offset_of(request) if cursor is None else 0
    queue_limit = 120
    conn = item.read_only()
    try:
        rows = queries.unresolved_faces(conn, quality_bin=quality_bin, limit=queue_limit + 1,
                                        offset=offset, cursor=cursor, reverse=reverse)
        people_rows = queries.people(conn)
        state = queries.recognition_state(conn)
        deferred = conn.execute("SELECT COUNT(*) FROM face_deferrals").fetchone()[0]
    finally:
        conn.close()
    items, previous, following = cursor_page(rows, limit=queue_limit, offset=offset,
                                             cursor=cursor, reverse=reverse,
                                             value="quality", row_id="face_id")
    # Список кандидатов свой у каждого лица: отсев — по году рождения, порядок —
    # по оценке возраста. В шаблоне это было бы циклом с сортировкой внутри
    # цикла, то есть местом, где правило легко разойдётся с описанием.
    for face in items:
        face["candidates"] = queries.rank_candidates(
            [person for person in people_rows if person["id"] not in face["rejected_ids"]],
            year=queries.year_of(face.get("taken_at")),
            age=face.get("age"))
    return page(request, "faces-queue.html", title="Очередь лиц", items=items,
                previous=previous, following=following,
                people=people_rows, quality_bin=quality_bin, state=state, deferred=deferred)


@archive.get("/faces/deferred")
def faces_deferred(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    from ...faces import tasks  # noqa: PLC0415
    conn = item.read_only()
    try:
        rows = tasks.listing(conn)
    finally:
        conn.close()
    return page(request, "faces-deferred.html", title="Отложенные лица",
                items=rows, now=tasks.utcnow())


@archive.get("/faces/orphans")
def faces_orphans(request: Request, archive_id: str):
    item = archive_of(request, archive_id)
    after = number_of(request, "after") or 0
    from ...faces.people import orphan_snapshot  # noqa: PLC0415

    conn = item.read_only()
    try:
        label, detections = queries.orphaned_face(conn, after=after)
    finally:
        conn.close()
    return page(request, "faces-orphans.html", title="Привязка сохранённых решений",
                label=label, detections=detections, after=after,
                snapshot=orphan_snapshot(label) if label else None,
                original_box=identity.box_of_key(label["geom_key"]) if label else None)


@archive.get("/recovery")
def recovery_choices(request: Request, archive_id: str):
    from ... import recovery  # noqa: PLC0415

    item = archive_of(request, archive_id)
    target = item.config.storage.exports / recovery.BUNDLE_NAME
    if not target.is_file():
        return page(request, "recovery.html", title="Восстановление разметки", target=target)
    conn = item.read_only()
    try:
        conn.execute("BEGIN")
        digest = recovery.bundle_digest(target)
        plan = recovery.plan(conn, target)
        groups = [{**row, "copies": recovery.candidate_copies(conn, row["copies"])}
                  for row in plan.items if row["state"] == recovery.AMBIGUOUS]
        if recovery.bundle_digest(target) != digest:
            raise recovery.BundleError("Пакет изменился. Обновите страницу.")
    except (OSError, recovery.BundleError) as exc:
        raise Denied(409, str(exc)) from exc
    finally:
        conn.close()
    signature = application(request).session.sign_preview(f"recovery:{archive_id}:{digest}".encode())
    return page(request, "recovery.html", title="Восстановление разметки", target=target,
                digest=digest, signature=signature, groups=groups, plan=plan,
                conflicts=sum(row["state"] == recovery.CONFLICT and row["kind"] in recovery.APPLIABLE
                              for row in plan.items))


@archive.get("/search")
def find(request: Request, archive_id: str):
    return _find(request, archive_id, "")


@archive.post("/search")
def search_submit(request: Request, archive_id: str, q: str = Form(""),
                  csrf: str = Form(""), refresh: str = Form("")):
    if not application(request).session.csrf_ok(csrf):
        raise Denied(403, "Отсутствует или неверен CSRF-токен")
    return _find(request, archive_id, q, refresh=refresh == "1")


def _find(request: Request, archive_id: str, query: str, *, refresh: bool = False):
    item = archive_of(request, archive_id)
    if refresh:
        writer = item.writable()
        try:
            search.ensure(writer)
        finally:
            writer.close()
    conn = item.read_only()
    try:
        conn.execute("BEGIN")
        ids = search.find(conn, query, limit=search.RESULT_LIMIT + 1)
        items = queries.media_by_ids(conn, ids[:search.RESULT_LIMIT])
        guesses = [_suggestion(row) for row in search.entities(conn, query)]
        stale = not search.in_sync(conn)
    finally:
        conn.close()
    return page(request, "search.html", title="Поиск", query=query, items=items,
                guesses=guesses, stale=stale, search_value=query,
                truncated=len(ids) > search.RESULT_LIMIT, limit=search.RESULT_LIMIT)


def _suggestion(row: dict) -> dict:
    """Подсказка «похоже, вы искали» с готовым хвостом адреса.

    Хвост, а не полный адрес: префикс архива и внешний префикс прокси знает
    только шаблон. `search` не знает и этого — там нет ни того, ни другого, а
    заодно ни того, что фильтр по человеку живёт в галерее, а событие на своей
    странице. В ссылках с поиска значения тега и папки представлены ключами,
    чтобы их текст не попадал в адресную строку.
    """
    where = "gallery" if row["target"] == "gallery" else "event"
    params = dict(row["params"])
    for label, key in (("tag", "tag_key"), ("dir", "event")):
        if label in params:
            params[key] = search.entity_key(params.pop(label))
    query = "&".join(f"{key}={quote(str(value))}" for key, value in params.items())
    return {**row, "href": f"/{where}?{query}"}


router.include_router(archive)
