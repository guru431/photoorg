r"""Изображения и статика.

Всё адресуется по `media_id`: путь в запросе не участвует ни в одном маршруте.
Но «клиент называет только число» закрывает лишь подстановку пути — не выход за
корень: `rel_path` в базе указывает на дерево архива, которое между сканом и
показом кто-то мог изменить. Поэтому оригинал открывается через `ArchiveGate`,
как и все остальные операции с файлами архива. Пока `/full` читал файл простым
соединением строк (`Walker.absolute(...).read_bytes()`), подменённый после скана
компонент пути уводил чтение наружу, а обещанный предел памяти считался по
устаревающему `media_files.size` — при том что читался уже целевой файл целиком
(FINDINGS, 2026-08-12).

Оригинал отдаётся с 2026-08-10. До этого максимумом, который веб когда-либо
показывал, было превью 1024 px, и скачать нельзя было ничего: решение «какой
кадр серии резче» принималось по растянутой картинке, а вынести снимок из
архива интерфейс не умел вовсе. Читается файл **только на чтение** — архив
остаётся read-only, как и был.

Статика отдаётся своим маршрутом, а не `StaticFiles`. Причина одна: заголовки
безопасности и проверка сессии обязаны действовать на все ответы без
исключения, включая таблицу стилей. Смонтированное приложение — это отдельный
маршрутизатор со своими правилами, и «кроме статики» в требовании не написано.
"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Request
from starlette.responses import Response, StreamingResponse

from ... import archivegate
from ...media import cache
from .. import queries
from ..deps import Archive
from ..render import STATIC
from .common import archive_of

router = APIRouter()
archive = APIRouter(prefix="/a/{archive_id}")

# Отдаётся только то, что перечислено. Имя из адреса в путь не подставляется:
# белый список исключает и обход каталога, и случайную отдачу чужого файла,
# положенного рядом. Файлы `vendor-*` — сторонние и лежат в репозитории целиком:
# их происхождение и SHA-256 записаны в `docs/licenses.md`.
CSS = "text/css; charset=utf-8"
JS = "text/javascript; charset=utf-8"

ALLOWED_STATIC = {
    "app.css": CSS,
    "map.js": JS,
    "geo-map.js": JS,
    "trip.js": JS,
    "compare.js": JS,
    "session.js": JS,
    "media.js": JS,
    "picker.js": JS,
    "vendor-leaflet.js": JS,
    "vendor-leaflet.css": CSS,
}

MISSING = "text/plain; charset=utf-8"


def _bytes_of(root, key: str) -> bytes | None:
    # `cache.read`, а не открытие пути: миниатюра или вырезка лица может лежать
    # в контейнере (`media/packstore.py`), и собственного пути у неё тогда нет.
    return cache.read(root, key)


@router.get("/static/{name}")
def static(name: str) -> Response:
    content_type = ALLOWED_STATIC.get(name)
    if content_type is None:
        return Response("Нет такого файла", status_code=404, media_type=MISSING)
    try:
        data = (STATIC / name).read_bytes()
    except OSError:
        return Response("Файл недоступен", status_code=404, media_type=MISSING)
    return Response(data, media_type=content_type)


def _image(item: Archive, media_id: int, *, kind: str) -> Response:
    conn = item.read_only()
    try:
        row = conn.execute("SELECT cache_key, preview_state FROM media_derivatives "
                           "WHERE media_id = ?", (media_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return Response(status_code=404, media_type=MISSING)

    root = item.thumbnails
    if kind == "preview" and item.previews and row["preview_state"] == "done":
        root = item.previews
    data = _bytes_of(root, row["cache_key"])
    if data is None:
        return Response(status_code=404, media_type=MISSING)
    return Response(data, media_type="image/jpeg")


@archive.get("/thumb/{media_id}")
def thumb(request: Request, archive_id: str, media_id: int) -> Response:
    return _image(archive_of(request, archive_id), media_id, kind="thumb")


@archive.get("/preview/{media_id}")
def preview(request: Request, archive_id: str, media_id: int) -> Response:
    return _image(archive_of(request, archive_id), media_id, kind="preview")


#: Потолок отдачи оригинала одним ответом. Кадр архива — это единицы мегабайт;
#: всё, что больше, читать в память процесса веба (один worker, обработчики
#: синхронные) нельзя — один запрос заблокировал бы интерфейс целиком.
FULL_MAX_BYTES = 128 * 1024 * 1024

#: Кусок потока. Предел выше считается по открытому файлу, а не по строке базы,
#: и отдаётся файл кусками: `read_bytes()` держал бы в памяти столько, сколько
#: на диске лежит на самом деле, а не сколько записано в индексе.
FULL_CHUNK = 1024 * 1024

#: Регистр `format` в базе не нормализован (`JPEG` у сканера, `jpeg` у тестовых
#: фикстур), поэтому ключ приводится к нижнему.
CONTENT_TYPES = {"jpeg": "image/jpeg", "png": "image/png", "tiff": "image/tiff",
                 "heif": "image/heif", "webp": "image/webp"}


@archive.get("/full/{media_id}")
def full(request: Request, archive_id: str, media_id: int) -> Response:
    """Оригинал по идентификатору. `?download=1` — сохранить, а не показать.

    Имя файла в заголовке — только имя, без папок: путь внутри архива это
    личные данные, и в диалоге сохранения ему делать нечего.
    """
    item = archive_of(request, archive_id)
    conn = item.read_only()
    try:
        row = conn.execute(
            "SELECT rel_path, size, format FROM media_files "
            "WHERE id = ? AND state = 'indexed'", (media_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return Response("Кадра нет в индексе", status_code=404, media_type=MISSING)
    if row["size"] and row["size"] > FULL_MAX_BYTES:
        return Response("Файл слишком велик для отдачи через интерфейс",
                        status_code=413, media_type=MISSING)

    try:
        handle, _, st = archivegate.Gate(item.config.archive.path).open(
            row["rel_path"])
    except archivegate.UnsafePath:
        # Дерево архива изменилось после скана: путь ведёт наружу. Это не «нет
        # файла» и не ошибка носителя, а отказ шлюза, и назвать его надо так.
        return Response("Путь кадра не подтверждён шлюзом архива",
                        status_code=403, media_type=MISSING)
    except OSError:
        # Файл пропал с шары или шара отвалилась. Это не 500: индекс верен, а
        # носитель — нет, и человеку нужно именно это различие.
        return Response("Файл недоступен на носителе", status_code=404,
                        media_type=MISSING)

    # Размер берётся у открытого дескриптора: строка индекса стареет, а предел
    # обязан относиться к тому, что действительно будет прочитано.
    if st.st_size > FULL_MAX_BYTES:
        handle.close()
        return Response("Файл слишком велик для отдачи через интерфейс",
                        status_code=413, media_type=MISSING)

    headers = {"Content-Length": str(st.st_size)}
    if request.query_params.get("download") == "1":
        name = row["rel_path"].replace("/", "\\").rsplit("\\", 1)[-1]
        headers["Content-Disposition"] = (
            "attachment; filename*=UTF-8''" + quote(name))
    kind = CONTENT_TYPES.get((row["format"] or "").lower(),
                             "application/octet-stream")

    def stream():
        left = st.st_size
        try:
            while left > 0:
                block = handle.read(min(FULL_CHUNK, left))
                if not block:
                    raise OSError("Оригинал укоротился во время чтения")
                left -= len(block)
                yield block
        finally:
            handle.close()

    return StreamingResponse(stream(), media_type=kind, headers=headers)


@archive.get("/facecrop/{face_id}")
def face_crop(request: Request, archive_id: str, face_id: int) -> Response:
    """Вырезка лица по её id. Путь клиент не передаёт и передать не может."""
    item = archive_of(request, archive_id)
    conn = item.read_only()
    try:
        key = queries.face_crop_key(conn, face_id)
    finally:
        conn.close()
    if not key:
        return Response(status_code=404, media_type=MISSING)
    data = _bytes_of(item.face_crops, key)
    if data is None:
        return Response(status_code=404, media_type=MISSING)
    return Response(data, media_type="image/jpeg")


router.include_router(archive)
