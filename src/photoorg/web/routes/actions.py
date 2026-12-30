r"""Действия: всё, что меняет состояние.

Ни одно изменение не выполняется по GET. Иначе `<img src>` на постороннем сайте
молча правил бы даты в чужой базе — и никакая проверка `Origin` не помогла бы,
потому что у картинки его нет.

Запись идёт короткой транзакцией `BEGIN IMMEDIATE` с повтором при занятой базе:
длительные команды держат `catalog.lock` часами, а интерфейс обязан открываться
и изменять решения в это же время. Повторяется **только** занятость — любая
другая ошибка SQL есть дефект запроса, и «повторите позже» её бы спрятало.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import re
import sqlite3
import uuid
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Form, Request
from starlette.responses import RedirectResponse

from ... import db, directory as directory_mod, exifwrite, locking, quality, review
from ... import trash as trash_mod
from ...media import cache
from .. import queries
from ..render import Denied, message, outward, page, root_of
from .common import (application, archive_of, coordinates, distance, media_ids_of,
                     reconcile_preview, required_number, safe_dir, write)

router = APIRouter()
archive = APIRouter(prefix="/a/{archive_id}")

# Потолок разбора формы, а не потолок удаления: последний задаётся
# `[trash].batch_max` и снимается отметкой человека. Этот нужен только чтобы
# испорченная разметка не превратилась в запрос на миллион идентификаторов.
MAX_SELECTION = 5000


def checked(value: str) -> bool:
    """Отметка формы: согласием считается только `1`, как в самой разметке.

    Голый `bool()` объявлял согласием любое непустое значение, включая `"0"` и
    мусор: предохранители «пакет больше предела» и «удаляются предпочтительные
    копии» снимались чем угодно в поле (FINDINGS, 2026-09-19). Все галочки
    интерфейса отправляют `value="1"`, поэтому проверка точная.
    """
    return value == "1"


def guard(request: Request, csrf: str) -> None:
    """CSRF-токен формы. Проверка `Origin` уже сделана посредником запроса."""
    if not application(request).session.csrf_ok(csrf):
        raise Denied(403, "Отсутствует или неверен CSRF-токен")


def write_confirming(item, build) -> None:
    """Транзакция подтверждения лица: вырезки уничтожаются после коммита.

    `confirm` удалял вырезку с диска до конца транзакции. Любой отказ дальше
    откатывал базу — `crop_key` возвращался непустым, подтверждения не
    возникало, — но байтов уже не было, и `faces crops` их не достраивает:
    очередь достройки берёт только `crop_key IS NULL`. Достижимо через
    `/faces/confirm-batch`, где список лиц не сверяется ни с чем: несуществующее
    лицо во втором элементе пакета откатывало первый (FINDINGS, 2026-08-09).

    Вариант «пусть полежит до scrub» не годится — он противоречит разделу 2.5
    плана: подтверждённая вырезка это лишняя копия биометрии.

    Прежний список ключей в памяти запроса сам по себе не гарантировал ничего:
    отказ доступа или гибель процесса между коммитом и удалением оставляли
    вырезку на диске навсегда — прежний ключ после коммита не знает уже никто
    (FINDINGS, 2026-08-12). Теперь удаление записано в очередь `cache_deletions`
    внутри той же транзакции, а здесь она только доводится до конца: неудача
    остаётся строкой очереди и будет повторена следующим подтверждением или
    ближайшим этапом.
    """
    write(item, build)
    sweep_confirmed_crops(item)


def sweep_confirmed_crops(item) -> None:
    # Подтверждения и очередь уже сохранены. При отказе уборка повторится.
    with (contextlib.suppress(OSError, sqlite3.OperationalError),
          contextlib.closing(item.writable()) as conn):
        cache.sweep_deletions(conn, item.config.storage.cache,
                              previews_root=item.config.storage.previews)


def face_choices(values: list[str]) -> dict[int, str]:
    if len(values) > MAX_SELECTION:
        raise Denied(400, "Слишком много лиц в одном решении")
    chosen = {}
    for value in values:
        raw_id, _, snapshot = value.partition("|")
        chosen[required_number(raw_id.strip(), "лица")] = snapshot
    return chosen


def guard_faces(conn, chosen: dict[int, str]) -> None:
    from ...faces import tasks  # noqa: PLC0415
    try:
        for face_id, expected in chosen.items():
            tasks.guard(conn, face_id, expected)
    except review.ReviewError as exc:
        raise Denied(409, str(exc)) from exc


def write_face(item, face: str, build, *, confirming: bool = False):
    chosen = face_choices([face])
    def operation(conn):
        guard_faces(conn, chosen)
        return build(conn, next(iter(chosen)))
    (write_confirming if confirming else write)(item, operation)


def commit_and_project(app, handle, *, already_projected=None, created_id: int | None = None) -> None:
    """Фиксирует справочник и только потом проецирует его в архивы.

    Порядок здесь — не стиль, а условие целостности, и раньше он был обратным.
    Каждая проекция коммитит свою архивную транзакцию сразу, а справочник
    коммитился последним: отказ проекции во второй архив (база создана, но
    отстала по схеме — `no such table: people`, и занятостью это не считается)
    откатывал справочник, оставив человека в первом архиве. `directory_people.id`
    — `INTEGER PRIMARY KEY` без AUTOINCREMENT, поэтому следующий человек получал
    тот же rowid, а `project()` через `ON CONFLICT(id) DO UPDATE` молча
    переименовывал осиротевшую строку вместе со всеми подтверждениями
    (FINDINGS, 2026-08-09).

    Обратная асимметрия безопасна: архив, до которого проекция не доехала,
    получит её при первом же обращении.
    """
    handle.commit()

    def project(conn):
        directory_mod.project(handle, conn)
        if created_id is not None:
            faces_people().note_added(conn, created_id)

    for item in app.ordered:
        if item.exists and item is not already_projected:
            write(item, project)


def back(request: Request, fallback: str) -> RedirectResponse:
    # Адрес наружу, а не внутрь: за прокси приложение живёт под префиксом,
    # которого само не видит, и `Location: /people` увёл бы браузер в корень
    # чужого сайта.
    return RedirectResponse(outward(request, fallback), status_code=303)


def faces_people():
    """Модуль решений о лицах. Импорт отложенный: `photoorg.faces` тянет NumPy,
    а лента и события должны открываться и без него."""
    from ...faces import people as module  # noqa: PLC0415

    return module


# --- справочник людей (общий на рабочее пространство) -----------------------

@router.post("/people/add")
def add_person(request: Request, csrf: str = Form(""), name: str = Form(""),
               birth_year: str = Form("")):
    guard(request, csrf)

    app = application(request)
    handle = app.directory()
    try:
        try:
            with directory_mod.write_transaction(handle):
                person_id = directory_mod.add_person(handle, name, birth_year=birth_year.strip())
        except directory_mod.DirectoryError as exc:
            raise Denied(400, str(exc)) from exc
        except sqlite3.OperationalError as exc:
            if not db.is_busy(exc):
                raise
            raise Denied(503, "Справочник занят другой командой. Повторите позже.") from exc
        # Проекция во все архивы сразу: человек заводится один раз и виден
        # везде. Архив, база которого ещё не создана, пропускается — он получит
        # проекцию при первом же обращении.
        commit_and_project(app, handle, created_id=person_id)
    finally:
        handle.close()
    return back(request, "/people")


@router.post("/people/circle")
def person_circle(request: Request, csrf: str = Form(""), person: str = Form(""),
                  value: str = Form("")):
    """Близкий круг: кто именно делает кадр ценным (этап 5).

    Признак живёт в общем справочнике и проецируется во все архивы сразу.
    Хранить его отдельно в каждой базе означало бы, что один и тот же кадр
    малозначим в одном архиве и ценен в другом, — а «свои» у человека одни.
    """
    guard(request, csrf)
    person_id = required_number(person.strip(), "человека")
    app = application(request)
    handle = app.directory()
    try:
        try:
            with directory_mod.write_transaction(handle):
                directory_mod.update_person(handle, person_id, inner_circle=1 if value == "1" else 0)
        except directory_mod.DirectoryError as exc:
            raise Denied(400, str(exc)) from exc
        except sqlite3.OperationalError as exc:
            if not db.is_busy(exc):
                raise
            raise Denied(503, "Справочник занят другой командой. Повторите позже.") from exc
        commit_and_project(app, handle)
    finally:
        handle.close()
    return back(request, "/people")


# --- решения внутри архива --------------------------------------------------

@archive.post("/media/{media_id}/tag")
def media_tag(request: Request, archive_id: str, media_id: int,
              csrf: str = Form(""), tag: str = Form(""), action: str = Form("add")):
    item = archive_of(request, archive_id)
    guard(request, csrf)
    value = tag.strip()
    if action not in ("add", "remove"):
        raise Denied(400, "Неизвестное действие с тегом")
    write(item, lambda conn: (review.add_tag(conn, media_id, value)
                              if action == "add"
                              else review.remove_tag(conn, media_id, value)))
    return back(request, f"/a/{archive_id}/media/{media_id}")


@archive.post("/media/{media_id}/date")
def media_date(request: Request, archive_id: str, media_id: int,
               csrf: str = Form(""), value: str = Form(""),
               offset: str = Form(""), reason: str = Form("")):
    item = archive_of(request, archive_id)
    guard(request, csrf)
    write(item, lambda conn: _media_date(conn, media_id, value.strip(),
                                         offset.strip(), reason.strip()))
    return back(request, f"/a/{archive_id}/media/{media_id}")


def _media_date(conn, media_id: int, value: str, offset: str, reason: str) -> None:
    # На странице это две разные формы, но запрос с обоими полями применял
    # сдвиг и молча выбрасывал введённую дату: какое из двух человек имел в
    # виду, угадывать не нам.
    if offset and value:
        raise review.ReviewError("заданы и новая дата, и сдвиг — оставьте одно")
    if offset:
        review.add_override(conn, scope_type=review.SCOPE_MEDIA,
                            scope_value=str(media_id), kind=review.KIND_SHIFT,
                            seconds=review.parse_offset(offset), reason=reason or None)
        return
    if not value:
        raise review.ReviewError("не задана ни новая дата, ни сдвиг")
    review.add_override(conn, scope_type=review.SCOPE_MEDIA, scope_value=str(media_id),
                        kind=review.KIND_REPLACE, value=review.parse_datetime(value),
                        reason=reason or None)


@archive.post("/event/rename")
def event_rename(request: Request, archive_id: str, csrf: str = Form(""),
                 dir: str = Form(""), name: str = Form(""),  # noqa: A002
                 origin: str = Form("")):
    item = archive_of(request, archive_id)
    guard(request, csrf)
    rel_dir = safe_dir(dir)
    write(item, lambda conn: review.set_event_name(conn, rel_dir, name.strip()))
    return _completed(request, archive_id, origin, "/events", "event-name")


@archive.post("/event/date-shift")
def event_date_shift(request: Request, archive_id: str, csrf: str = Form(""),
                     dir: str = Form(""), offset: str = Form(""),  # noqa: A002
                     reason: str = Form(""), confirm: str = Form(""),
                     origin: str = Form("")):
    """Сдвиг даты всей папки — в два шага (раздел 12.2).

    Первый шаг ничего не меняет и отвечает на вопрос «что станет stale»: сколько
    кандидатов координат обесценится и сколько из них подтверждено человеком.
    Сдвиг папки затрагивает сотни кадров, и цену этого действия человек обязан
    видеть до него, а не узнавать из счётчика на другой странице.
    """
    item = archive_of(request, archive_id)
    guard(request, csrf)
    rel_dir = safe_dir(dir)
    seconds = review.parse_offset(offset.strip())

    if confirm != "1":
        from ... import dependencies as deps  # noqa: PLC0415

        conn = item.read_only()
        try:
            scope = review.folder_key(rel_dir)
            media = review.media_in_scope(conn, review.SCOPE_FOLDER, scope)
            impacts = deps.preview_dates(conn, media)
        finally:
            conn.close()
        return page(request, "date-confirm.html", title="Сдвинуть дату папки",
                    rel_dir=rel_dir, offset=offset.strip(), reason=reason.strip(),
                    seconds=seconds, frames=len(media), impacts=impacts,
                    origin=outward(request,
                                   safe_return_to(request, origin, archive_id, "/events")))

    write(item, lambda conn: review.add_override(
        conn, scope_type=review.SCOPE_FOLDER, scope_value=rel_dir,
        kind=review.KIND_SHIFT, seconds=seconds, reason=reason.strip() or None))
    return _completed(request, archive_id, origin, "/events", "date-shift")


@archive.post("/series/best")
def series_best(request: Request, archive_id: str, csrf: str = Form(""),
                series: str = Form(""), media: str = Form("")):
    item = archive_of(request, archive_id)
    guard(request, csrf)
    series_id = required_number(series.strip(), "серии")
    media_id = required_number(media.strip(), "кадра")
    write(item, lambda conn: quality.set_best(conn, series_id, media_id))
    return back(request, f"/a/{archive_id}/media/{media_id}")


@archive.post("/face/label")
def face_label(request: Request, archive_id: str, csrf: str = Form(""),
               face: str = Form(""), action: str = Form(""),
               person: str = Form(""), origin: str = Form("")):
    """Решение по одному лицу. Три действия, и ни одно не выбирается само."""
    item = archive_of(request, archive_id)
    guard(request, csrf)
    module = faces_people()

    if action == "not-in-directory":
        write_face(item, face, lambda conn, face_id: module.mark_not_in_directory(conn, face_id))
    elif action in ("confirm", "reject"):
        person_id = required_number(person.strip(), "человека")
        if action == "confirm":
            write_face(item, face, lambda conn, face_id: module.confirm(
                conn, face_id, person_id, crops_root=item.face_crops,
                keep_crops=item.keep_crops), confirming=True)
        else:
            write_face(item, face, lambda conn, face_id: module.reject(conn, face_id, person_id))
    else:
        raise Denied(400, "Неизвестное действие над лицом")
    return _completed(request, archive_id, origin, "/faces/queue", "face-label")


@archive.post("/face/defer")
def face_defer(request: Request, archive_id: str, csrf: str = Form(""),
               face: str = Form(""), reason: str = Form(""), until: str = Form(""),
               origin: str = Form("")):
    item = archive_of(request, archive_id)
    guard(request, csrf)
    from ...faces import tasks  # noqa: PLC0415
    write_face(item, face, lambda conn, face_id: tasks.defer(
        conn, face_id, reason=reason, until=until.strip() or None))
    return _completed(request, archive_id, origin, "/faces/queue", "face-defer")


@archive.post("/face/resume")
def face_resume(request: Request, archive_id: str, csrf: str = Form(""),
                deferred: str = Form("")):
    item = archive_of(request, archive_id)
    guard(request, csrf)
    from ...faces import tasks  # noqa: PLC0415
    deferred_id = required_number(deferred.strip(), "отсрочки")
    write(item, lambda conn: tasks.cancel(conn, deferred_id))
    return back(request, f"/a/{archive_id}/faces/deferred")


@archive.post("/faces/orphans/{assignment_id}/attach")
def face_reattach(request: Request, archive_id: str, assignment_id: str,
                  csrf: str = Form(""), face: str = Form(""), label: str = Form("")):
    item = archive_of(request, archive_id)
    guard(request, csrf)
    label_id = required_number(assignment_id, "решения")
    module = faces_people()
    try:
        write_face(item, face, lambda conn, face_id: module.reattach(
            conn, label_id, label, face_id, keep_crops=item.keep_crops), confirming=True)
    except review.ReviewError as exc:
        raise Denied(409, str(exc)) from exc
    return back(request, f"/a/{archive_id}/faces/orphans?after={label_id}")


@archive.post("/session/decide")
def session_decide(request: Request, archive_id: str, csrf: str = Form(""),
                   kind: str = Form(""), action: str = Form(""),
                   done: str = Form("0"), face: str = Form(""),
                   person: str = Form(""), key: str = Form(""),
                   series: str = Form(""), media: str = Form(""),
                   batch: str = Form(""), revision: str = Form("")):
    """Одно решение сессии. Отличается от обычного только тем, куда возвращает.

    Домашние функции те же самые: сессия не заводит второго способа изменить
    решение о лице или координате. Иначе правила разошлись бы — сперва в
    мелочах, потом в проверках.

    Счётчик сделанного едет в параметре адреса, а не в состоянии на сервере:
    сессия — это способ смотреть на очередь, а не сущность, которую надо
    открывать, закрывать и чинить после падения браузера.
    """
    item = archive_of(request, archive_id)
    guard(request, csrf)
    from .. import session as session_mod  # noqa: PLC0415

    # Вид сессии уходит в адрес возврата как есть, поэтому сверяется со списком
    # раньше любого решения: отмена пакета принимала любой, и `faces&done=999`
    # дописывал в адрес второй счётчик, а `#` обрезал настоящий
    # (FINDINGS, 2026-10-17).
    if kind not in session_mod.KINDS:
        raise Denied(400, "Неизвестный вид сессии")
    # `isascii` — по той же причине, что в `add_person`: счётчик «²» ронял
    # решение сессии в 500, хотя нечитаемый счётчик здесь просто ноль.
    made = int(done) if done.isascii() and done.isdigit() and len(done) <= 6 else 0
    module = faces_people()

    def home(step: int = 1) -> RedirectResponse:
        return back(request,
                    f"/a/{archive_id}/session?kind={kind}&done={made + step}")

    if action == "undo":
        try:
            write(item, lambda conn: module.undo_batch(conn, batch.strip()))
        except review.ReviewError as exc:
            raise Denied(409, str(exc)) from exc
        return home(0)

    if kind == "faces":
        if action == "not-in-directory":
            write_face(item, face, lambda conn, face_id: module.mark_not_in_directory(conn, face_id))
            return home()
        # Отклонения («это не он») в сессии нет намеренно: у карточки два ответа,
        # «это он» и «чужой». Отказ относится к конкретному предположению и
        # делается на странице человека, где его предположения видны рядом
        # (`face_label`); функции записи у обоих путей одни и те же.
        if action != "confirm":
            raise Denied(400, "Неизвестное решение о лице")
        person_id = required_number(person.strip(), "человека")
        write_face(item, face, lambda conn, face_id: module.confirm(
            conn, face_id, person_id, crops_root=item.face_crops,
            keep_crops=item.keep_crops), confirming=True)
        return home()

    if kind == "geo":
        write_geo_decision(item, key, action, revision)
        return home()

    if kind == "series":
        series_id = required_number(series.strip(), "серии")
        media_id = required_number(media.strip(), "кадра")
        write(item, lambda conn: quality.set_best(conn, series_id, media_id))
        return home()

    raise Denied(400, "Неизвестный вид сессии")


@archive.post("/faces/active/decide")
def faces_active_decide(request: Request, archive_id: str, csrf: str = Form(""),
                        face: str = Form(""), action: str = Form(""),
                        first: str = Form(""), second: str = Form(""),
                        cluster: str = Form("")):
    """Ответ на задание очереди активного обучения. Четыре ответа, все явные.

    «Ни один» — это два отказа, а не «нет в справочнике»: человек сказал, что
    лицо не принадлежит **этим двоим**, и превращать это в «его нет среди всех
    заведённых» значило бы приписать ему утверждение, которого он не делал.

    «Смешанный кластер» ничего не решает о людях и ничего не пишет в производные
    данные. Кластеры пересобираются с нуля, и флаг на строке кластера исчез бы
    при следующем `faces cluster`; долговечный ответ на склейку — разделение, а
    оно делается на странице кластера, где лица видны. Здесь остаётся запись в
    журнале решений и переход туда.
    """
    item = archive_of(request, archive_id)
    guard(request, csrf)
    module = faces_people()

    if action == "mixed":
        cluster_id = required_number(cluster.strip(), "кластера")
        write_face(item, face, lambda conn, face_id: review.audit(
            conn, action="cluster-mixed", object_type="face_cluster",
            object_id=cluster_id, old_value=None, new_value=str(face_id),
            batch_id=uuid.uuid4().hex))
        return back(request, f"/a/{archive_id}/faces/cluster/{cluster_id}")

    if action in ("first", "second"):
        raw = first if action == "first" else second
        person_id = required_number(raw.strip(), "человека")
        write_face(item, face, lambda conn, face_id: module.confirm(
            conn, face_id, person_id, crops_root=item.face_crops,
            keep_crops=item.keep_crops), confirming=True)
        return back(request, f"/a/{archive_id}/faces/active")

    if action != "none":
        raise Denied(400, "Неизвестное действие над заданием")

    both = [required_number(first.strip(), "первого человека"),
            required_number(second.strip(), "второго человека")]

    def reject_both(conn, face_id):
        batch_id = uuid.uuid4().hex
        for person_id in dict.fromkeys(both):
            module.reject(conn, face_id, person_id, batch_id=batch_id)

    write_face(item, face, reject_both)
    return back(request, f"/a/{archive_id}/faces/active")


@archive.post("/faces/confirm-batch")
def confirm_batch(request: Request, archive_id: str, csrf: str = Form(""),
                  person: str = Form(""), face: list[str] = Form([])):
    item = archive_of(request, archive_id)
    guard(request, csrf)
    person_id = required_number(person.strip(), "человека")
    # Тот же потолок разбора формы, что и у списков кадров: список лиц приходит
    # такой же разметкой и такой же галочкой, а без ограничения испорченная
    # страница превращалась в один пакет на миллион записей (FINDINGS, 2026-09-19).
    chosen = face_choices(face)
    if not chosen:
        raise Denied(400, "Не отмечено ни одного лица")
    module = faces_people()
    def confirm_all(conn):
        guard_faces(conn, chosen)
        module.confirm_batch(conn, list(chosen), person_id, crops_root=item.face_crops,
                             keep_crops=item.keep_crops)
    write_confirming(item, confirm_all)
    return back(request, f"/a/{archive_id}/person/{person_id}")


# --- кластеры лиц (этап 1b) -------------------------------------------------

def _manifest_guard(conn) -> None:
    """Разметка запрещена, пока проверочная выборка не зафиксирована.

    Первая же массовая разметка кластеров без замороженного манифеста втягивает
    проверочные лица в прототипы, и измеренная точность распознавания начинает
    стремиться к ста процентам при неизменном реальном качестве. Второго
    незатронутого набора взять неоткуда — это единственный необратимый риск
    плана, поэтому здесь отказ, а не предупреждение.
    """
    from ...faces import validation  # noqa: PLC0415 — faces тянет NumPy

    if validation.manifest_hash(conn) is None:
        raise Denied(409, "Проверочная выборка не зафиксирована. Разметка "
                          "кластеров запрещена до неё: иначе измерить качество "
                          "распознавания станет нечем и уже никогда. Выполните "
                          "photoorg faces validation freeze.")


def _cluster_faces(conn, cluster_id: int, chosen: dict[int, str]) -> list[int]:
    """Отмеченные лица, оставленные только те, что действительно в кластере."""
    guard_faces(conn, chosen)
    members = {int(row["face_id"]) for row in conn.execute(
        "SELECT face_id FROM face_cluster_members WHERE cluster_id = ?",
        (cluster_id,))}
    if not members:
        raise Denied(404, "Кластера нет: после пересчёта прежние номера не живут")
    faces = [face_id for face_id in chosen if face_id in members]
    if not faces:
        raise Denied(400, "Не отмечено ни одного лица этого кластера")
    return faces


@archive.post("/faces/cluster/{cluster_id}")
def cluster_decision(request: Request, archive_id: str, cluster_id: int,
                     csrf: str = Form(""), action: str = Form(""),
                     person: str = Form(""), name: str = Form(""),
                     face: list[str] = Form([])):
    """Решение по отмеченным лицам кластера. Ни одно не принимается само.

    Четыре действия. Три из них производят решения человека («это такой-то»,
    «это новый человек», «никого из справочника»), четвёртое ничего не решает о
    людях и лишь отделяет отмеченные лица в отдельный кластер — единственный
    ответ на склейку двух людей, не требующий пересчёта всего.
    """
    item = archive_of(request, archive_id)
    guard(request, csrf)
    chosen = face_choices(face)
    module = faces_people()
    back_to = f"/a/{archive_id}/faces/cluster/{cluster_id}"

    if action == "split":
        write(item, lambda conn: _split_cluster(
            conn, cluster_id, _cluster_faces(conn, cluster_id, chosen)))
        return back(request, f"/a/{archive_id}/faces/clusters")

    if action == "person":
        person_id = required_number(person.strip(), "человека")

        def assign(conn):
            _manifest_guard(conn)
            module.confirm_batch(conn, _cluster_faces(conn, cluster_id, chosen),
                                 person_id, crops_root=item.face_crops,
                                 keep_crops=item.keep_crops)

        write_confirming(item, assign)
        return back(request, f"/a/{archive_id}/person/{person_id}")

    if action == "none":
        def reject_all(conn):
            _manifest_guard(conn)
            faces = _cluster_faces(conn, cluster_id, chosen)
            batch_id = uuid.uuid4().hex
            for face_id in faces:
                # Пересчёт подсказки — один на всю сетку, а не на каждое лицо:
                # кластер иначе перечитывается целиком двести раз подряд.
                module.mark_not_in_directory(conn, face_id, batch_id=batch_id, refresh=False)
            module.refresh_cluster_hints(conn, faces)

        write(item, reject_all)
        return back(request, back_to)

    if action != "new":
        raise Denied(400, "Неизвестное действие над кластером")

    # Проверки — до создания человека, а не внутри записи следом. Справочник
    # общий на всё пространство и коммитится своей транзакцией: отказ
    # `_cluster_faces` (кластер пересчитан, лица чужие, ничего не отмечено)
    # откатывал архивную запись, но заведённого человека не отменял, и повторная
    # отправка формы плодила его в справочнике и во всех архивах
    # (FINDINGS, 2026-09-19).
    probe = item.read_only()
    try:
        _manifest_guard(probe)
        _cluster_faces(probe, cluster_id, chosen)
    finally:
        probe.close()

    name = name.strip()
    operation = json.dumps([archive_id, cluster_id, name, sorted(chosen.items())])
    batch_id = hashlib.sha256(operation.encode()).hexdigest()[:32]
    pending_key = f"cluster-create:{batch_id}"
    app = application(request)
    handle = app.directory()
    try:
        handle.execute("BEGIN IMMEDIATE")
        pending = handle.execute(
            "SELECT p.id FROM directory_state s JOIN directory_people p ON p.id = s.value "
            "WHERE s.key = ? AND p.name = ?", (pending_key, name)).fetchone()
        try:
            person_id = pending["id"] if pending else directory_mod.add_person(handle, name)
        except directory_mod.DirectoryError as exc:
            raise Denied(400, str(exc)) from exc
        handle.execute("INSERT OR REPLACE INTO directory_state (key, value, updated_at) "
                       "VALUES (?,?,?)", (pending_key, str(person_id), db.utcnow()))

        def confirm_new(conn):
            if not conn.execute("SELECT 1 FROM audit_log WHERE batch_id = ? "
                                "AND action = 'face-confirm'", (batch_id,)).fetchone():
                _manifest_guard(conn)
                directory_mod.project(handle, conn)
                module.note_added(conn, person_id)
                module.confirm_batch(conn, _cluster_faces(conn, cluster_id, chosen),
                                     person_id, crops_root=item.face_crops,
                                     keep_crops=item.keep_crops, batch_id=batch_id)
            # После всех проверок, до фиксации ссылки на человека в архиве.
            # Запись о начатом действии позволяет повторить второй коммит.
            handle.commit()

        write(item, confirm_new)
        commit_and_project(app, handle, already_projected=item, created_id=person_id)
        handle.execute("DELETE FROM directory_state WHERE key = ?", (pending_key,))
        handle.commit()
    finally:
        handle.close()
    sweep_confirmed_crops(item)
    return back(request, f"/a/{archive_id}/person/{person_id}")


def _split_cluster(conn, cluster_id: int, faces: list[int]) -> None:
    """Отделяет отмеченные лица в новый кластер того же прогона.

    Операция целиком в производных данных: решений человека она не создаёт и не
    отменяет. Смысл её в другом — смешанный кластер иначе нечем разобрать,
    кроме пересчёта всего архива с другим порогом.
    """
    row = conn.execute("SELECT * FROM face_clusters WHERE id = ?",
                       (cluster_id,)).fetchone()
    if row is None:
        raise Denied(404, "Кластера нет")
    if len(faces) >= row["size"]:
        raise Denied(400, "Отделить весь кластер целиком нельзя: это ничего не "
                          "разделяет, а лишь меняет его номер")

    label = conn.execute(
        "SELECT COALESCE(MAX(label), -1) + 1 AS next FROM face_clusters "
        "WHERE analysis_run_id = ?", (row["analysis_run_id"],)).fetchone()["next"]
    cursor = conn.execute(
        "INSERT INTO face_clusters (analysis_run_id, label, size, core_size, "
        "medoid_face_id, eps, min_samples, split_from, created_at) "
        "VALUES (?,?,?,0,?,?,?,?,?)",
        (row["analysis_run_id"], label, len(faces), faces[0], row["eps"],
         row["min_samples"], cluster_id, db.utcnow()))
    new_id = int(cursor.lastrowid)

    placeholders = ",".join("?" * len(faces))
    conn.execute(
        f"INSERT INTO face_cluster_members (cluster_id, face_id, similarity, is_core) "
        f"SELECT ?, face_id, similarity, 0 FROM face_cluster_members "
        f"WHERE cluster_id = ? AND face_id IN ({placeholders})",
        (new_id, cluster_id, *faces))
    conn.execute(
        f"DELETE FROM face_cluster_members WHERE cluster_id = ? "
        f"AND face_id IN ({placeholders})", (cluster_id, *faces))
    # Ядро пересчитывается, а не уменьшается на глаз: среди перенесённых лиц
    # бывают члены ядра (в новую группу они уходят с `is_core = 0` сознательно),
    # и исходный кластер заявлял ядро больше фактического — `refresh_hints`
    # этого числа не трогает (FINDINGS, 2026-09-20).
    conn.execute(
        "UPDATE face_clusters SET size = size - ?, core_size = "
        "(SELECT COUNT(*) FROM face_cluster_members WHERE cluster_id = ? "
        " AND is_core = 1) WHERE id = ?",
        (len(faces), cluster_id, cluster_id))
    review.audit(conn, action="cluster-split", object_type="face_cluster",
                 object_id=cluster_id, old_value=None,
                 new_value=f"{new_id}:{len(faces)}", batch_id=uuid.uuid4().hex)
    # Состав обеих групп изменился, значит изменились и подсказки: отделённый
    # кластер иначе рождается безымянным, а исходный продолжает называть
    # человека, лица которого из него только что вынули.
    from ...faces import cluster as cluster_mod  # noqa: PLC0415
    # Представителем отделённой группы был первый отмеченный в форме кадр, а
    # исходная, если её медоид ушёл в отделённые, показывала чужое лицо.
    # Исходный пересчитывается только в этом случае: его векторов бывают тысячи.
    _restate_medoid(conn, new_id, cluster_mod)
    if row["medoid_face_id"] in faces:
        _restate_medoid(conn, cluster_id, cluster_mod)
    cluster_mod.refresh_hints(conn, [cluster_id, new_id])


def _restate_medoid(conn, cluster_id: int, cluster_mod) -> None:
    """Медоид и сходства членов с ним — той же функцией, что у `faces cluster`.

    Векторы читаются из базы только для членов этой группы, а не матрицей
    архива: разделение — правка одного кластера, и платить за загрузку всех
    эмбеддингов ради одной картинки на экране незачем.
    """
    import numpy as np  # noqa: PLC0415 — веб открывается и без NumPy

    rows = conn.execute(
        "SELECT m.face_id, e.vector FROM face_cluster_members m "
        "JOIN face_embeddings e ON e.face_id = m.face_id "
        "WHERE m.cluster_id = ? ORDER BY m.face_id", (cluster_id,)).fetchall()
    if not rows:
        return
    vectors = np.stack([np.frombuffer(item["vector"], dtype=np.float32)
                        for item in rows])
    center, similarity = cluster_mod.medoid_of(vectors, list(range(len(rows))))
    conn.execute("UPDATE face_clusters SET medoid_face_id = ? WHERE id = ?",
                 (int(rows[center]["face_id"]), cluster_id))
    conn.executemany(
        "UPDATE face_cluster_members SET similarity = ? "
        "WHERE cluster_id = ? AND face_id = ?",
        [(float(value), cluster_id, int(item["face_id"]))
         for item, value in zip(rows, similarity)])


@archive.post("/faces/lab/decide")
def faces_lab_decide(request: Request, archive_id: str, csrf: str = Form(""),
                     high: str = Form(""), margin: str = Form(""),
                     note: str = Form("")):
    """Смена порогов — решение, записываемое журналом с метриками до и после.

    Автоматическое подтверждение этим не включается: у него своя планка и своя
    приёмка. Решение здесь означает «показывать сеткой начиная отсюда», а не
    «считать предположение фактом».
    """
    item = archive_of(request, archive_id)
    guard(request, csrf)
    from ...faces import lab  # noqa: PLC0415

    try:
        similarity = float(high)
        minimal = float(margin)
    except ValueError as exc:
        raise Denied(400, "Порог и отрыв — числа") from exc
    # `float()` разбирает «nan» и «inf» без исключения, а NaN-порог не ошибка
    # только на вид: любое сравнение с ним ложно, и все зоны решений схлопнулись
    # бы в «неизвестно» молча (FINDINGS, 2026-09-19).
    if not (math.isfinite(similarity) and math.isfinite(minimal)):
        raise Denied(400, "Порог и отрыв — числа")

    try:
        probe = item.read_only()
        try:
            decision = lab.prepare_decision(probe, similarity_high=similarity, margin_min=minimal)
        finally:
            probe.close()
        write(item, lambda conn: lab.record_decision(conn, decision, note=note.strip() or None))
    except review.ReviewError as exc:
        raise Denied(409, str(exc)) from exc
    return back(request, f"/a/{archive_id}/faces/lab")


@archive.post("/place/{action}")
def place_action(request: Request, archive_id: str, action: str,
                 csrf: str = Form(""), id: str = Form(""),  # noqa: A002
                 name: str = Form(""), lat: str = Form(""), lon: str = Form(""),
                 radius: str = Form(""), eps: str = Form(""),
                 source: str = Form(""), target: str = Form(""), coords: str = Form("")):
    """Операции над местом: они меняют то, что человек уже назвал сам."""
    item = archive_of(request, archive_id)
    guard(request, csrf)
    from ...geo import places as places_mod  # noqa: PLC0415

    if action == "add":
        latitude, longitude = coordinates(lat, lon, coords)
        size = distance(radius, default=300.0)
        write(item, lambda conn: places_mod.add_place(
            conn, name.strip(), latitude, longitude, size))
        return back(request, f"/a/{archive_id}/places")

    place_id = required_number((source if action == "merge" else id).strip(), "места")
    if action == "rename":
        write(item, lambda conn: places_mod.rename(conn, place_id, name.strip()))
    elif action == "radius":
        value = distance(radius)
        write(item, lambda conn: places_mod.set_radius(conn, place_id, value))
    elif action == "merge":
        into = required_number(target.strip(), "места-приёмника")
        write(item, lambda conn: places_mod.merge(conn, place_id, into))
        return back(request, f"/a/{archive_id}/place/{into}")
    elif action == "split":
        value = distance(eps, default=50.0)
        try:
            with contextlib.closing(item.read_only()) as conn:
                conn.execute("BEGIN")
                snapshot = places_mod.split_input(conn, place_id)
            plan = places_mod.plan_split(snapshot, eps_m=value)
        except review.ReviewError as exc:
            raise Denied(409, str(exc)) from exc
        write(item, lambda conn: places_mod.split(conn, place_id, eps_m=value,
                                                   prepared=(snapshot, plan)))
    else:
        raise Denied(404, "Нет такого действия над местом")
    return back(request, f"/a/{archive_id}/place/{place_id}")


def write_geo_decision(item, key: str, action: str, revision: str) -> None:
    key = key.strip()
    if not key:
        raise Denied(400, "Не указана съёмка")
    from ...geo import candidates as candidates_mod  # noqa: PLC0415

    operations = {"confirm": candidates_mod.confirm_group, "reject": candidates_mod.reject_group}
    operation = operations.get(action)
    if operation is None:
        raise Denied(400, "Неизвестное решение по съёмке")

    def apply(conn):
        decision = candidates_mod.decision_snapshot(conn, key)
        if revision != decision["revision"] and (revision or decision["suggested"]):
            raise Denied(409, "Состав или координаты съёмки изменились. Откройте "
                              "её карточку заново перед принятием решения.")
        if not decision["suggested"]:
            raise Denied(400, "В съёмке нет предложений к рассмотрению")
        operation(conn, key)

    write(item, apply)


@archive.post("/geo/decide")
def geo_decide(request: Request, archive_id: str, csrf: str = Form(""),
               key: str = Form(""), action: str = Form(""), revision: str = Form("")):
    item = archive_of(request, archive_id)
    guard(request, csrf)
    write_geo_decision(item, key, action, revision)
    return back(request, f"/a/{archive_id}/geo/candidates")


@archive.post("/geo/place-event")
def geo_place_event(request: Request, archive_id: str, csrf: str = Form(""),
                    dir: str = Form(""), lat: str = Form(""),  # noqa: A002
                    lon: str = Form(""), radius: str = Form(""), coords: str = Form("")):
    item = archive_of(request, archive_id)
    guard(request, csrf)
    rel_dir = safe_dir(dir)
    latitude, longitude = coordinates(lat, lon, coords)
    accuracy = distance(radius, default=500.0)
    from ...geo import candidates as candidates_mod  # noqa: PLC0415

    placed = {}
    write(item, lambda conn: placed.update(candidates_mod.place_event(
        conn, rel_dir, latitude, longitude, accuracy_m=accuracy, detailed=True)))
    return back(request, f"/a/{archive_id}/geo/manual?batch={placed['id']}")


@archive.post("/geo/place-media")
def geo_place_media(request: Request, archive_id: str, csrf: str = Form(""),
                    media: list[str] = Form(default=[]), lat: str = Form(""),
                    lon: str = Form(""), radius: str = Form(""),
                    only_without: str = Form(""), coords: str = Form("")):
    """Ручная координата выбранным кадрам: одному с карточки или пачке из галереи.

    Область здесь — список кадров, а не папка; запись у обоих способов одна
    (`candidates.place_media`), иначе «поставить координату» означало бы разное
    в двух местах интерфейса.
    """
    item = archive_of(request, archive_id)
    guard(request, csrf)
    from ...geo import candidates as candidates_mod  # noqa: PLC0415

    chosen = media_ids_of(media, limit=candidates_mod.MAX_SELECTION)
    if not chosen:
        raise Denied(400, "Не выбрано ни одного кадра")
    latitude, longitude = coordinates(lat, lon, coords)
    accuracy = distance(radius, default=500.0)

    placed = {}
    write(item, lambda conn: placed.update(candidates_mod.place_media(
        conn, chosen, latitude, longitude, accuracy_m=accuracy,
        only_without_gps=checked(only_without), detailed=True)))
    return back(request, f"/a/{archive_id}/geo/manual?batch={placed['id']}")


@archive.post("/geo/manual/undo")
def geo_manual_undo(request: Request, archive_id: str, csrf: str = Form(""),
                    batch: str = Form("")):
    item = archive_of(request, archive_id)
    guard(request, csrf)
    from ...geo import candidates as candidates_mod  # noqa: PLC0415

    if not re.fullmatch(r"[0-9a-f]{32}", batch):
        raise Denied(400, "Неверный номер пакета привязки")
    result = {}
    write(item, lambda conn: result.update(candidates_mod.undo_placement(conn, batch)))
    url = f"/a/{archive_id}/geo/manual?batch={batch}"
    if not result["undone_at"]:
        return message(request, title="Пакет не отменён", heading="Привязка сохранена",
                       text="Состав пакета изменился. Откройте его, чтобы увидеть "
                            "кадры, для которых отмена больше недоступна.",
                       back=outward(request, url), status=409)
    return back(request, url)


# --- корзина (этап 2) -------------------------------------------------------

def with_writer_lock(item, operation):
    """Файловая операция под `WriterLock`.

    Писателей в файловую систему теперь двое: длительная CLI-команда и веб.
    Блокировка одна и та же, что у базы, — операция, меняющая файлы архива,
    обязана её взять, а при занятости отказать с именем удерживающего процесса,
    а не ждать и не работать параллельно.

    Своей транзакции здесь нет намеренно: перенос сотни файлов по сети длится
    секунды, и держать всё это время `BEGIN IMMEDIATE` значило бы останавливать
    интерфейс. Транзакциями управляет сам `trash`, двумя короткими.
    """
    lock = locking.WriterLock(item.config.storage.lock_file, purpose="trash (web)")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        raise Denied(503, str(exc)) from exc
    # Открытие базы — внутри защищённой области: его отказ оставлял замок за
    # веб-процессом до сборки мусора, и ночной этап получал «база занята» от
    # процесса, который уже ничего не делает (FINDINGS, 2026-09-26).
    try:
        conn = item.writable()
        try:
            return operation(conn)
        finally:
            conn.close()
    finally:
        lock.release()


#: Куда «отмена» возвращает человека. Значение приходит формой, поэтому здесь
#: не «поправить, если что», а проверка формы: только собственный относительный
#: адрес. `//host` — это адрес чужого сайта, и открытый редирект на него
#: получился бы из одной пропущенной проверки.
_ORIGIN_PATH = re.compile(r"^/[A-Za-z0-9_\-/.]*$")
_ORIGIN_QUERY = re.compile(r"[A-Za-z0-9~_+\-/.?=&%]*")


def safe_return_to(request: Request, origin: str, archive_id: str,
                   fallback: str = "/gallery") -> str:
    """Адрес возврата из формы — внутренний, без внешнего префикса прокси.

    Формы присылают его в двух видах: карточка кадра и сравнение — внешним
    (`/photos/a/main/media/7`, как и любая ссылка в разметке), прежние формы —
    внутренним (`/a/main/dups/5`). Внешний получал здесь префикс архива поверх
    своего, и возврат после «дата файла как дата съёмки» уводил в 404
    (FINDINGS, 2026-09-26). Поэтому префикс прокси снимается, а наружу адрес
    выпускает только `outward` — у редиректа и у ссылки на странице одинаково.
    """
    archive_path = f"/a/{archive_id}"
    default = archive_path + fallback
    path, _, query = origin.partition("?")
    # Маршруты форм используют ASCII в пути. Кодированные значения выходят
    # только в параметрах запроса, где точки и разделители не меняют маршрут.
    if (len(origin) > 4096 or not _ORIGIN_PATH.fullmatch(path)
            or not _ORIGIN_QUERY.fullmatch(query) or "//" in path
            or any(segment in {".", ".."} for segment in path.split("/"))):
        return default
    root = root_of(request)
    if root and origin.startswith(root + "/"):
        origin = origin[len(root):]
    # Тела страниц моста писались, когда архив был один, и адресуют `/media/7`.
    # Префикс приставляется здесь по тому же правилу, что и в `legacy.py`.
    path = origin.partition("?")[0]
    if path.startswith("/a/"):
        return origin if path == archive_path or path.startswith(archive_path + "/") else default
    return archive_path + origin


def _completed(request: Request, archive_id: str, origin: str, fallback: str,
               status: str) -> RedirectResponse:
    target = safe_return_to(request, origin, archive_id, fallback)
    path, _, query = target.partition("?")
    params = [(name, value) for name, value in parse_qsl(query, keep_blank_values=True)
              if name != "ok"]
    params.append(("ok", status))
    return back(request, f"{path}?{urlencode(params)}")


def _trash_enabled(item) -> None:
    if not item.config.trash.enabled:
        raise Denied(409, "Корзина не настроена: в config.toml нет [trash].path. "
                          "Удаления без корзины в приложении не существует.")


def _preview_snapshot(item, operation, payload) -> bytes:
    # Вместе с планом подписывается и адрес архива: та же выборка id в другом
    # каталоге не должна принимать подтверждение из соседней вкладки.
    return json.dumps(
        [item.config.archive_id, item.config.archive.path, str(item.config.trash.path),
         item.config.trash.batch_max, operation, payload],
        sort_keys=True, ensure_ascii=False).encode()


@archive.post("/trash/send")
def trash_send(request: Request, archive_id: str, csrf: str = Form(""),
               media: list[str] = Form(default=[]), reason: str = Form("manual"),
               confirm: str = Form(""), large: str = Form(""),
               preferred: str = Form(""), origin: str = Form(""),
               preview_signature: str = Form("")):
    """Удаление выбранных кадров — в два шага, и первый шаг не удаляет ничего.

    Страница подтверждения обязательна и не пропускается «опытным
    пользователем»: она называет не «вы уверены?», а то, что здесь на самом деле
    происходит — файл уедет из синхронизируемого архива, и на репликах это
    выглядит как удаление.
    """
    item = archive_of(request, archive_id)
    guard(request, csrf)
    _trash_enabled(item)
    chosen = media_ids_of(media, limit=MAX_SELECTION)
    if not chosen:
        raise Denied(400, "Не выбрано ни одного кадра")
    if reason not in trash_mod.REASONS:
        reason = "manual"
    back_to = safe_return_to(request, origin, archive_id)

    session = application(request).session

    def inspect_selection(conn):
        found = trash_mod.problems(
            conn, chosen, batch_max=item.config.trash.batch_max)
        versions = trash_mod.preview_versions(item.config, conn, chosen)
        found.extend(trash_mod.preview_problems(versions))
        snapshot = _preview_snapshot(
            item, "trash", [reason, chosen, [vars(problem) for problem in found], versions])
        return found, versions, snapshot

    def show_preview(conn, found, snapshot, *, changed=False):
        frames = queries.media_by_ids(conn, chosen)
        # Наружу — с префиксом прокси: адрес уходит в ссылку «отмена», и
        # внутренний `/a/main/…` увёл бы браузер в корень чужого сайта.
        return page(request, "trash-confirm.html", title="Удалить в корзину",
                    frames=frames, media=chosen, problems=found, reason=reason,
                    preview_changed=changed, preview_signature=session.sign_preview(snapshot),
                    origin=outward(request, back_to),
                    trash_root=str(item.config.trash.path),
                    waivers=sorted({problem.waiver for problem in found
                                    if problem.waiver}),
                    blocked=any(problem.blocking for problem in found))

    def run(conn):
        found, versions, snapshot = inspect_selection(conn)
        changed = not session.preview_ok(preview_signature, snapshot)
        if changed or any(problem.blocking for problem in found):
            return found, snapshot, changed
        waivers = {problem.waiver for problem in found}
        return trash_mod.send(
            item.config, conn, chosen, reason=reason, confirmed_versions=versions,
            force_large=checked(large) and "large" in waivers,
            allow_preferred=checked(preferred) and "preferred" in waivers)

    try:
        if confirm != "1":
            with contextlib.closing(item.read_only()) as conn:
                found, _, snapshot = inspect_selection(conn)
                return show_preview(conn, found, snapshot)
        result = with_writer_lock(item, run)
    except review.ReviewError as exc:
        raise Denied(409, str(exc)) from exc
    if not isinstance(result, trash_mod.BatchResult):
        found, snapshot, changed = result
        with contextlib.closing(item.read_only()) as conn:
            return show_preview(conn, found, snapshot, changed=changed)
    if result.skipped:
        return back(request, f"/a/{archive_id}/trash?batch={result.batch_id}")
    return back(request, f"/a/{archive_id}/trash")


@archive.post("/trash/restore")
def trash_restore(request: Request, archive_id: str, csrf: str = Form(""),
                  batch: str = Form("")):
    item = archive_of(request, archive_id)
    guard(request, csrf)
    _trash_enabled(item)
    try:
        result = with_writer_lock(item, lambda conn: trash_mod.restore(
            item.config, conn, batch.strip()))
    except review.ReviewError as exc:
        raise Denied(409, str(exc)) from exc
    return _journal_result(request, archive_id, "trash", result.batch_id,
                           "Возврат в архив", len(result.restored), result.failed,
                           result.unresolved)


@archive.post("/trash/purge")
def trash_purge(request: Request, archive_id: str, csrf: str = Form(""),
                batch: str = Form(""), understood: str = Form("")):
    """Окончательное уничтожение пакета. Отдельная отметка, а не вторая кнопка."""
    item = archive_of(request, archive_id)
    guard(request, csrf)
    _trash_enabled(item)
    if not checked(understood):
        raise Denied(400, "Уничтожение необратимо: файлы исчезнут и из корзины. "
                          "Отметьте согласие рядом с кнопкой.")
    try:
        result = with_writer_lock(item, lambda conn: trash_mod.purge(
            item.config, conn, [batch.strip()]))
    except review.ReviewError as exc:
        raise Denied(409, str(exc)) from exc
    return _journal_result(request, archive_id, "trash", batch.strip(),
                           "Уничтожение пакета", result.purged, result.failed,
                           result.unresolved.get(batch.strip(), []))


def _journal_result(request, archive_id, journal, batch, title, completed, failures, remaining=()):
    query = urlencode({"batch": batch})
    target = f"/a/{archive_id}/{journal}?{query}"
    if not failures and not remaining:
        return back(request, target)
    problems = dict(failures)
    for row in remaining:
        problems.setdefault(row["rel_path"], row["detail"] or row["status"])
    return page(request, "journal-result.html", title=title, status=409,
                completed=completed, refused=len(problems), problems=problems,
                journal_url=outward(request, target))


# --- запись в оригиналы (этап 4) --------------------------------------------

def _exif_kind(value: str) -> str:
    if value not in exifwrite.KINDS:
        raise Denied(400, f"Неизвестный вид записи: {value!r}")
    return value


@archive.post("/exif/plan")
def exif_plan(request: Request, archive_id: str, csrf: str = Form(""),
              media: list[str] = Form(default=[]), kind: str = Form("tags"),
              origin: str = Form(""), values: str = Form(""),
              tag_DateTimeOriginal: str = Form(""),  # noqa: N803
              tag_CreateDate: str = Form(""),  # noqa: N803
              tag_Artist: str = Form(""),  # noqa: N803
              tag_Copyright: str = Form(""),  # noqa: N803
              tag_ImageDescription: str = Form(""),  # noqa: N803
              tag_UserComment: str = Form("")):  # noqa: N803
    """Предпросмотр записи. Ничего не пишет — ни в базу, ни в файлы.

    Для тегов страница показывается дважды: сначала пустой редактор, потом diff
    «было → стало». Это не лишний шаг: значение, набранное в поле, и значение,
    которое реально ляжет в файл, — разные вещи, пока их не сравнили с тем, что
    в файле уже есть.
    """
    item = archive_of(request, archive_id)
    guard(request, csrf)
    operation = _exif_kind(kind)
    origin = outward(request, safe_return_to(request, origin, archive_id))
    chosen = media_ids_of(media, limit=MAX_SELECTION)
    if not chosen:
        raise Denied(400, "Не выбрано ни одного кадра")

    # Поля редактора объявлены поимённо, а не собраны из формы: список тегов,
    # которые приложению разрешено писать, закрыт, и форма не должна уметь
    # назвать тег, которого в нём нет.
    entered = {
        "DateTimeOriginal": tag_DateTimeOriginal, "CreateDate": tag_CreateDate,
        "Artist": tag_Artist, "Copyright": tag_Copyright,
        "ImageDescription": tag_ImageDescription, "UserComment": tag_UserComment,
    }
    tags = {name: value.strip() for name, value in entered.items() if value.strip()}
    if operation == exifwrite.KIND_TAGS and not tags and values != "1":
        return page(request, "exif-editor.html", title="Редактор EXIF",
                    media=chosen, kind=operation,
                    tags=sorted(exifwrite.WRITABLE_TAGS.items()),
                    origin=origin)

    conn = item.read_only()
    try:
        try:
            plan = exifwrite.plan(item.config, conn, chosen, kind=operation,
                                  values=tags)
        except review.ReviewError as exc:
            raise Denied(409, str(exc)) from exc
    finally:
        conn.close()
    return _show_exif_preview(request, item, chosen, plan, tags, origin)


def _exif_snapshot(item, chosen, plan, tags) -> bytes:
    files = [(entry.media_id, entry.rel_path, entry.sha256, entry.size, entry.mtime_ns,
              entry.tags_before, entry.tags_after) for entry in plan.items]
    return _preview_snapshot(
        item, "exif", [plan.kind, chosen, tags, files, [vars(row) for row in plan.refused]])


def _show_exif_preview(request, item, chosen, plan, tags, origin, *, changed=False):
    signature = application(request).session.sign_preview(_exif_snapshot(item, chosen, plan, tags))
    return page(request, "exif-confirm.html", title="Записать в оригиналы",
                plan=plan, kind=plan.kind, tags=tags, origin=origin, media=chosen,
                preview_signature=signature, preview_changed=changed,
                titles=exifwrite.KIND_TITLES,
                batch_max=item.config.trash.batch_max)


@archive.post("/exif/write")
def exif_write(request: Request, archive_id: str, csrf: str = Form(""),
               media: list[str] = Form(default=[]), kind: str = Form("tags"),
               understood: str = Form(""), large: str = Form(""),
               payload: str = Form(""), origin: str = Form(""),
               preview_signature: str = Form("")):
    """Собственно запись. Отдельный обработчик, отдельная отметка согласия."""
    item = archive_of(request, archive_id)
    guard(request, csrf)
    operation = _exif_kind(kind)
    chosen = media_ids_of(media, limit=MAX_SELECTION)
    if not chosen:
        raise Denied(400, "Не выбрано ни одного кадра")
    if not checked(understood):
        raise Denied(400, "Запись меняет содержимое файлов архива. Отметьте "
                          "согласие рядом с кнопкой.")
    # `RecursionError` — не `ValueError`: десятки тысяч открывающих скобок
    # укладываются в предел тела, а разбор отвечает на них переполнением стека,
    # и мимо этого `except` оно уходило в 500.
    try:
        tags = json.loads(payload) if payload else {}
    except (ValueError, RecursionError) as exc:
        raise Denied(400, "Значения тегов не разобраны") from exc
    # Страница подтверждения кладёт в поле объект тегов. Список, строка и число
    # тоже разбираются как JSON, но планом не становятся: `plan()` падал на них
    # `TypeError`, то есть пятисотой ошибкой вместо отказа формы
    # (FINDINGS, 2026-10-10).
    if not isinstance(tags, dict):
        raise Denied(400, "Значения тегов не разобраны")

    def run(conn):
        plan = exifwrite.plan(item.config, conn, chosen, kind=operation,
                              values=tags)
        if not application(request).session.preview_ok(
                preview_signature, _exif_snapshot(item, chosen, plan, tags)):
            return plan
        return exifwrite.apply(item.config, conn, plan, force_large=checked(large))

    try:
        result = with_writer_lock(item, run)
    except review.ReviewError as exc:
        raise Denied(409, str(exc)) from exc
    if not isinstance(result, exifwrite.WriteResult):
        target = outward(request, safe_return_to(request, origin, archive_id))
        return _show_exif_preview(request, item, chosen, result, tags, target, changed=True)
    return back(request, f"/a/{archive_id}/exif?batch={result.batch_id}")


@archive.post("/exif/rollback")
def exif_rollback(request: Request, archive_id: str, csrf: str = Form(""),
                  batch: str = Form("")):
    item = archive_of(request, archive_id)
    guard(request, csrf)
    try:
        result = with_writer_lock(item, lambda conn: exifwrite.rollback(
            item.config, conn, batch.strip()))
    except review.ReviewError as exc:
        raise Denied(409, str(exc)) from exc
    problems = [(row["rel_path"], row["reason"]) for row in [*result.refused, *result.mismatched]]
    return _journal_result(request, archive_id, "exif", result.batch_id,
                           "Откат EXIF", result.restored, problems)


@archive.post("/dates/from-mtime")
def dates_from_mtime(request: Request, archive_id: str, csrf: str = Form(""),
                     media: list[str] = Form(default=[]), origin: str = Form(""),
                     snapshot: str = Form(""), signature: str = Form("")):
    """Дата файла становится действующей датой съёмки. В базе, обратимо."""
    item = archive_of(request, archive_id)
    guard(request, csrf)
    chosen = media_ids_of(media, limit=MAX_SELECTION)
    if not chosen:
        raise Denied(400, "Не выбрано ни одного кадра")
    return_to = safe_return_to(request, origin, archive_id)
    problem = None
    session = application(request).session
    if snapshot:
        if not session.preview_ok(signature, f"mtime:{snapshot}".encode()):
            raise Denied(409, "Откройте предпросмотр коррекции заново")
        try:
            write(item, lambda conn: review.dates_from_mtime(
                conn, chosen, snapshot=snapshot, scope=archive_id))
        except review.ReviewError as exc:
            problem = str(exc)
        else:
            return _completed(request, archive_id, return_to, "/gallery", "date-mtime")
    conn = item.read_only()
    try:
        rows = review.mtime_candidates(conn, media_ids=chosen, limit=len(chosen))
    finally:
        conn.close()
    snapshot = review.mtime_snapshot(rows, scope=archive_id, media_ids=chosen)
    return page(request, "mtime-confirm.html", status=409 if problem else 200,
                title="Дата съёмки из времени файла", rows=rows, chosen=chosen,
                problem=problem, origin=outward(request, return_to),
                snapshot=snapshot, signature=session.sign_preview(f"mtime:{snapshot}".encode()))


@archive.post("/recovery")
def recovery_apply(request: Request, archive_id: str, csrf: str = Form(""),
                   digest: str = Form(""), signature: str = Form(""),
                   copies: list[str] = Form(default=[])):
    from ... import recovery  # noqa: PLC0415

    item = archive_of(request, archive_id)
    guard(request, csrf)
    app = application(request)
    if not app.session.preview_ok(signature, f"recovery:{archive_id}:{digest}".encode()):
        raise Denied(409, "Откройте предпросмотр пакета заново")
    choices = {}
    for value in copies:
        if not value:
            continue
        token, _, media_id = value.partition(":")
        if not re.fullmatch(r"[0-9a-f]{64}", token) or token in choices:
            raise Denied(400, "Некорректный выбор копии")
        choices[token] = required_number(media_id, "кадра")

    def run(conn):
        with contextlib.closing(app.directory()) as handle:
            return recovery.apply(conn, handle, item.config.storage.exports / recovery.BUNDLE_NAME,
                                  dry_run=False, choices=choices, expected_bundle=digest,
                                  archive_root=item.config.archive.path)

    try:
        result = with_writer_lock(item, run)
    except (OSError, recovery.BundleError) as exc:
        raise Denied(409, str(exc)) from exc
    return page(request, "recovery.html", title="Восстановление разметки", result=result)


# --- курируемые события ------------------------------------------------------

@archive.post("/curated/create")
def curated_create(request: Request, archive_id: str, csrf: str = Form(""),
                   title: str = Form(""), reason: str = Form(""),
                   folders: str = Form("")):
    """Собирает курируемое событие из папок. Оригиналы не трогаются вовсе."""
    from ... import curated  # noqa: PLC0415

    item = archive_of(request, archive_id)
    guard(request, csrf)
    chosen = [line.strip() for line in (folders or "").splitlines() if line.strip()]
    built: dict = {}

    def run(conn):
        built["id"] = curated.create(conn, title, chosen,
                                     reason=(reason or "").strip() or None)

    try:
        write(item, run)
    except review.ReviewError as exc:
        raise Denied(409, str(exc)) from exc
    return back(request, f"/a/{archive_id}/curated/{built['id']}")


@archive.post("/curated/{event_id}/drop")
def curated_drop(request: Request, archive_id: str, event_id: int,
                 csrf: str = Form("")):
    """Убирает курируемое событие. Кадры и папки остаются на месте."""
    from ... import curated  # noqa: PLC0415

    item = archive_of(request, archive_id)
    guard(request, csrf)
    write(item, lambda conn: curated.drop(conn, event_id))
    return back(request, f"/a/{archive_id}/curated")


# --- семейные истории (этап 8) ----------------------------------------------

@archive.post("/story/build")
def story_build(request: Request, archive_id: str, csrf: str = Form(""),
                scope: str = Form(""), value: str = Form(""),
                title: str = Form(""), limit: str = Form("")):
    """Сборка подборки. Ничего не удаляет и ничего не помечает в архиве."""
    from ... import stories  # noqa: PLC0415

    item = archive_of(request, archive_id)
    guard(request, csrf)
    if scope not in stories.SCOPES:
        raise Denied(400, f"Неизвестная область подборки: {scope!r}")
    chosen = (value or "").strip()
    if not chosen:
        raise Denied(400, "Область не указана")
    size = required_number(limit.strip() or str(stories.DEFAULT_LIMIT), "размера")

    snapshot = item.read_only()
    built: dict = {}
    try:
        revision = snapshot.execute("PRAGMA data_version").fetchone()[0]
        snapshot.execute("BEGIN")
        planned = stories.plan(snapshot, scope, chosen, title=title.strip() or None,
                               limit=size)
        snapshot.commit()

        def publish(conn):
            if snapshot.execute("PRAGMA data_version").fetchone()[0] != revision:
                raise review.ReviewError("каталог изменился во время подбора — повторите сборку")
            built["id"] = stories.save(conn, planned)

        write(item, publish)
    except review.ReviewError as exc:
        raise Denied(409, str(exc)) from exc
    finally:
        snapshot.close()
    return back(request, f"/a/{archive_id}/story/{built['id']}")


@archive.post("/story/{story_id}/replace")
def story_replace(request: Request, archive_id: str, story_id: int,
                  csrf: str = Form(""), position: str = Form(""),
                  media: str = Form(""), expected: str = Form("")):
    from ... import stories  # noqa: PLC0415

    item = archive_of(request, archive_id)
    guard(request, csrf)
    place = required_number(position.strip(), "позиции")
    media_id = required_number(media.strip(), "кадра")
    expected_media = required_number(expected, "кадра") if expected else None
    try:
        write(item, lambda conn: stories.replace(
            conn, story_id, place, media_id, expected_media=expected_media))
    except review.ReviewError as exc:
        raise Denied(409, str(exc)) from exc
    return back(request, f"/a/{archive_id}/story/{story_id}")


@archive.post("/story/{story_id}/unpin")
def story_unpin(request: Request, archive_id: str, story_id: int,
                csrf: str = Form(""), position: str = Form(""),
                media: str = Form("")):
    from ... import stories  # noqa: PLC0415

    item = archive_of(request, archive_id)
    guard(request, csrf)
    place = required_number(position.strip(), "позиции")
    media_id = required_number(media.strip(), "кадра")
    try:
        write(item, lambda conn: stories.unpin(conn, story_id, place, media_id))
    except review.ReviewError as exc:
        raise Denied(409, str(exc)) from exc
    return back(request, f"/a/{archive_id}/story/{story_id}")


@archive.post("/story/{story_id}/export")
def story_export(request: Request, archive_id: str, story_id: int,
                 csrf: str = Form(""), pdf: str = Form(""), previews: str = Form(""),
                 captions: list[str] = Form(default=[]), budget_mb: str = Form(""),
                 for_sharing: str = Form("")):
    """Выпуск подборки файлом. Пишет в `[storage].exports`, архив не трогает.

    POST, а не GET, и с CSRF: обработчик создаёт на диске файл с личными
    кадрами. По ссылке он выпускал копию при каждом переходе, prefetch'е
    браузера и запросе соседнего приложения того же origin — то есть нарушал
    правило «состояние меняет только POST», записанное в шапке этого модуля
    (FINDINGS, 2026-08-12).
    """
    from ... import exports, stories, storyexport  # noqa: PLC0415

    item = archive_of(request, archive_id)
    guard(request, csrf)
    conn = item.read_only()
    try:
        conn.execute("BEGIN")
        found = stories.manifest(conn, story_id)
        if found is None:
            raise Denied(404, f"Манифеста {story_id} в этом архиве нет")
        rows = stories.items(conn, story_id)
        policy = exports.release_policy(conn)
        if checked(for_sharing):
            found, rows = storyexport.sharing_view(conn, found, rows)
    finally:
        conn.close()

    try:
        if previews == "1":
            try:
                budget = float(budget_mb or 25)
            except ValueError as exc:
                raise Denied(400, "Бюджет галереи должен быть числом") from exc
            if not 0 < budget <= 256:
                raise Denied(400, "Бюджет галереи должен быть в диапазоне от 0 до 256 МБ")
            plan = storyexport.preview_plan(item.config, found, rows, captions=tuple(captions))
            target = storyexport.publish_previews(item.config, found, plan,
                                                  max_bytes=int(budget * 1024 * 1024),
                                                  policy=policy)
        elif pdf == "1":
            target = storyexport.contact_sheet(item.config, found, rows, policy=policy)
        else:
            target = storyexport.html(item.config, found, rows, policy=policy)
    except review.ReviewError as exc:
        raise Denied(409, str(exc)) from exc
    # Файл называется, а не отдаётся потоком: он остаётся в выгрузках, и человек
    # должен знать, где именно, — иначе следующая копия ляжет туда же незаметно.
    return message(request, title="Подборка выпущена", heading="Готово",
                   text=f"Файл: {target}",
                   back=outward(request, f"/a/{archive_id}/story/{story_id}"))


@archive.post("/story/{story_id}/drop")
def story_drop(request: Request, archive_id: str, story_id: int,
               csrf: str = Form("")):
    from ... import stories  # noqa: PLC0415

    item = archive_of(request, archive_id)
    guard(request, csrf)
    write(item, lambda conn: stories.drop(conn, story_id))
    return back(request, f"/a/{archive_id}/stories")


@archive.post("/calendar/note")
def calendar_note(request: Request, archive_id: str, csrf: str = Form(""),
                  start: str = Form(""), end: str = Form(""),
                  note: str = Form(""), drop: str = Form("")):
    """Отметка «в этот период не снимали» — объяснение пропуска, а не его скрытие.

    Числа календаря отметка не меняет: пропуск остаётся в списке, рядом с ним
    появляется причина. Флаг «игнорировать» прятал бы строку, и через год никто
    не помнил бы, почему её нет.
    """
    from ... import completeness  # noqa: PLC0415

    item = archive_of(request, archive_id)
    guard(request, csrf)
    if drop.strip():
        note_id = required_number(drop.strip(), "отметки")
        write(item, lambda conn: completeness.drop_note(conn, note_id))
        return back(request, f"/a/{archive_id}/calendar")
    try:
        write(item, lambda conn: completeness.add_note(
            conn, start_month=start, end_month=end, note=note, author="web"))
    except review.ReviewError as exc:
        raise Denied(400, str(exc)) from exc
    return back(request, f"/a/{archive_id}/calendar")


@archive.post("/override/revoke")
def override_revoke(request: Request, archive_id: str, csrf: str = Form(""),
                    id: str = Form(""), origin: str = Form("")):  # noqa: A002
    item = archive_of(request, archive_id)
    guard(request, csrf)
    override_id = required_number(id.strip(), "коррекции")
    write(item, lambda conn: review.revoke_override(conn, override_id))
    return _completed(request, archive_id, origin, "/", "date-revoke")


@archive.post("/reconcile")
def reconcile_record(request: Request, archive_id: str, csrf: str = Form(""),
                     source: str = Form(""), month: str = Form(""), verdict: str = Form(""),
                     note: str = Form(""), signature: str = Form("")):
    from ... import reconcile  # noqa: PLC0415

    item = archive_of(request, archive_id)
    guard(request, csrf)
    if verdict not in reconcile.VERDICTS:
        raise Denied(400, "Выберите решение о сверке")
    found, _, stamp, snapshot = reconcile_preview(request, item, source, month)
    if not application(request).session.preview_ok(signature, snapshot):
        raise Denied(409, "Состав сверки изменился — откройте результат заново")
    write(item, lambda conn: reconcile.open_session(
        conn, found, month=month, scratch_id=source, stamp=stamp,
        verdict=verdict, note=note.strip()[:1000] or None))
    return back(request, f"/a/{archive_id}/calendar?ok=reconcile")


router.include_router(archive)
