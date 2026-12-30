r"""Локальный интерфейс: сборка приложения, защита и запуск.

Транспорт сменился с сервера стандартной библиотеки на FastAPI и uvicorn,
защита — нет. Все четыре рубежа раздела 2.2 плана остались теми же и проверяются
теми же утверждениями: сессионный токен, проверка `Host` (единственная защита от
DNS rebinding), CSRF-токен вместе с `Origin`/`Sec-Fetch-Site` и правило «состояние
меняет только POST».

Заголовки безопасности вешаются посредником на **каждый** ответ, включая 404,
500, статику и изображения. Список исключений тут был бы списком страниц, на
которых защиты нет, — а такие страницы находят именно потому, что их считали
неважными.

Один процесс, один рабочий (`workers=1`). Второй означал бы второго писателя
SQLite, а инвариант «один писатель» держится lock-файлом, а не удачей.
"""

from __future__ import annotations

import logging
import os
import socket
import stat
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from python_multipart.exceptions import FormParserError
from starlette.datastructures import MutableHeaders
from starlette.formparsers import MultiPartParser
from starlette.requests import ClientDisconnect
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .. import logging as applog
from ..config import Config, ConfigError
from ..review import ReviewError
from ..workspace import Workspace, of_config
from . import security
from .deps import Application, build
from .render import Denied, environment, message
from .routes import actions_router, assets_router, map_router, pages_router

log = applog.get("web")

#: Обычная форма интерфейса. Двести пятьдесят шесть килобайт — это тысяча
#: отмеченных галочек с запасом; больше отправляет не форма.
MAX_BODY_BYTES = 256 * 1024

#: Путь, по которому приходит фотография-образец, и его собственный предел.
#: Значение — потолок `faces.probe.MAX_UPLOAD` плюс накладные расходы multipart
#: (границы, заголовки частей, поле csrf). Общий предел 256 КиБ отклонял любую
#: настоящую фотографию, то есть заявленная загрузка до 30 МиБ не работала
#: вовсе. Совпадение с доменным потолком проверяется тестом: два числа в разных
#: слоях расходятся молча.
UPLOAD_PATH_SUFFIX = "/faces/probe"
MAX_UPLOAD_BODY_BYTES = 30 * 1024 * 1024 + 64 * 1024

#: Сколько загрузок разбирается одновременно. Плата за обещание «на диск не
#: пишется даже временно» — тело живёт в памяти целиком, поэтому потолок памяти
#: должен быть назван числом, а не оставлен на усмотрение пула потоков uvicorn
#: (сорок его нитей — это 1.2 ГБ). Третья одновременная загрузка получает отказ,
#: а не ожидание: интерфейс однопользовательский, и очередь тут означала бы
#: зависшую страницу.
MAX_CONCURRENT_UPLOADS = 2


def _replay(body: bytes) -> Receive:
    """Тело, уже прочитанное посредником, — обработчику одним куском."""
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    return receive


def _length_fits(length: bytes | None, limit: int) -> bool | None:
    """Неизвестная длина — `None`. Огромный заголовок не нужно превращать в int."""
    if not length or not length.isdigit():
        return None
    digits = length.lstrip(b"0")
    maximum = str(limit).encode("ascii")
    return (len(digits), digits) <= (len(maximum), maximum)


class BodyLimit:
    """Предел тела запроса, который нельзя обойти заголовком.

    Проверка `Content-Length` отсекает честного клиента и ничего не говорит о
    нечестном: тело с `Transfer-Encoding: chunked` заголовка длины не имеет
    вовсе и раньше проходило целиком. Поэтому тело читается здесь, байт за
    байтом, и приложение получает его только когда оно уложилось в предел.

    Отказ отдаётся отсюда, а не исключением сквозь разбор формы: FastAPI
    оборачивает **любую** ошибку `request.form()` в «There was an error parsing
    the body» с кодом 400, и предел превратился бы в невнятную жалобу на
    разметку запроса.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        # Счётчик, а не семафор: приложение живёт в одном цикле событий, и
        # проверка вместе с увеличением здесь не прерывается.
        self.uploads = 0

    @staticmethod
    def limit_of(path: str) -> int:
        return (MAX_UPLOAD_BODY_BYTES if path.endswith(UPLOAD_PATH_SUFFIX)
                else MAX_BODY_BYTES)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in security.SAFE_METHODS:
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        limit = self.limit_of(path)
        length = dict(scope["headers"]).get(b"content-length")
        if _length_fits(length, limit) is False:
            # Заголовок не доказательство, но если клиент сам объявил лишнее —
            # тело можно не принимать.
            await _too_large(send)
            return

        upload = limit != MAX_BODY_BYTES
        if upload:
            if self.uploads >= MAX_CONCURRENT_UPLOADS:
                await _busy(send)
                return
            self.uploads += 1

        try:
            chunks: list[bytes] = []
            seen = 0
            while True:
                message = await receive()
                if message["type"] != "http.request":
                    # Клиент ушёл посреди тела. Прочитанное обработчику не
                    # отдаётся: `_replay` подал бы его как законченное, и
                    # оборванный хвост `media=123` стал бы `media=12` — другим
                    # кадром в подтверждённом удалении (FINDINGS, 2026-09-26).
                    # Ответ всё равно отправляется, хотя читать его некому:
                    # посредник `gate` без него падает на «No response
                    # returned», и каждый обрыв оставлял бы в журнале
                    # трассировку вместо тишины. Сервер пишет в закрытое
                    # соединение молча.
                    await _plain(send, 400, "Тело запроса оборвано")
                    return
                chunks.append(message.get("body", b""))
                seen += len(chunks[-1])
                if seen > limit:
                    await _too_large(send)
                    return
                if not message.get("more_body", False):
                    break
            await self.app(scope, _replay(b"".join(chunks)), send)
        finally:
            if upload:
                self.uploads -= 1


async def _plain(send: Send, status: int, text: str) -> None:
    body = text.encode("utf-8")
    headers = [(b"content-type", b"text/plain; charset=utf-8"),
               (b"content-length", str(len(body)).encode("ascii"))]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


async def _too_large(send: Send) -> None:
    await _plain(send, 413, "Слишком большой запрос")


async def _busy(send: Send) -> None:
    await _plain(send, 503, "Другая фотография уже разбирается — повторите через "
                            "несколько секунд")


class SecurityHeaders:
    """Заголовки безопасности на каждый ответ, каким бы кодом он ни завершился."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def wrapped(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in security.SECURITY_HEADERS:
                    headers[name] = value
            await send(message)

        await self.app(scope, receive, wrapped)


def _deny(status: int, text: str) -> PlainTextResponse:
    return PlainTextResponse(text, status_code=status)


def _too_many(seconds: int) -> PlainTextResponse:
    """Отказ по счётчику попыток. Срок называется — иначе он выглядит поломкой."""
    response = _deny(429, "Слишком много неудачных попыток входа. Повторите "
                          f"через {seconds} с.")
    response.headers["Retry-After"] = str(seconds)
    return response


def _session_cookie(request: Request, application: Application, *,
                    identifier: str | None = None, clear: bool = False) -> str:
    """Заголовок установки сессии, ограниченный префиксом монтирования.

    Префикс берётся из запроса, а не из конфигурации: `root_path` знает ASGI, и
    второй источник того же значения разошёлся бы с первым молча.
    """
    return application.session.cookie_header(request.scope.get("root_path", ""),
                                             secure=application.port is None,
                                             identifier=identifier, clear=clear)


def _small_form(request: Request) -> bool:
    """Можно ли разобрать тело этого запроса до того, как его посчитал `BodyLimit`.

    Форма входа обрабатывается посредником `gate`, а он стоит **снаружи**
    `BodyLimit`: тело там ещё не считано и ничем не ограничено. Поэтому
    разбирается только то, что заведомо мало и заведомо форма — объявленная
    длина в пределах обычной формы и `application/x-www-form-urlencoded`.

    Тело без объявленной длины (`Transfer-Encoding: chunked`) сюда не попадает
    вовсе: «неизвестный размер до проверки размера» — это ровно то, от чего
    `BodyLimit` и защищает. Такой запрос просто получит страницу входа.
    """
    if not request.headers.get("Content-Type", "").startswith(
            "application/x-www-form-urlencoded"):
        return False
    length = request.headers.get("Content-Length")
    return bool(length and _length_fits(length.encode("latin-1"), MAX_BODY_BYTES))


def _outward_path(request: Request) -> str:
    root = request.scope.get("root_path", "").rstrip("/")
    path = request.scope["path"]
    if root and (path == root or path.startswith(root + "/")):
        return path
    return root + path


def _sign_in(request: Request, *, password: bool = False) -> HTMLResponse:
    """Страница входа. Отдаётся с 401: сессии нет, данных не отдано."""
    return HTMLResponse(
        environment.get_template("signin.html").render(
            action=_outward_path(request),
            field=security.TOKEN_FIELD, password=password),
        status_code=401)


def _refused(request: Request, reason: str) -> None:
    """Отказ рубежа — в журнал, с заголовками, по которым он принят.

    Без этой записи отказ выглядит для человека как «интерфейс сломался»: на
    экране строка текста, в журнале ничего, и отличить чужой запрос от своего
    же браузера, не приславшего заголовок, нечем. Пишутся только заголовки
    происхождения — ни пути, ни тела, ни cookie.
    """
    applog.event(log, logging.WARNING, "request refused", reason=reason,
                 method=request.method,
                 host=request.headers.get("Host"),
                 origin=request.headers.get("Origin"),
                 fetch_site=request.headers.get("Sec-Fetch-Site"),
                 agent=(request.headers.get("User-Agent") or "")[:120])


def create_app(application: Application, *, root_path: str = "") -> FastAPI:
    # `root_path` — префикс, под которым отдаёт обратный прокси. Прокси его
    # срезает, приложению он нужен, чтобы ссылки и статика указывали в префикс,
    # а не в корень чужого сайта.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None,
                  root_path=root_path)
    app.state.application = application

    # Счётчик неудачных входов живёт столько же, сколько приложение, и не
    # хранится нигде: перезапуск службы обнуляет его вместе с попытками. Это
    # приемлемо ровно потому, что перезапуск требует доступа к серверу, который
    # подбирающему пароль и так закрыт.
    throttle = security.Throttle()

    # Загруженная фотография держится в памяти целиком. Разбор multipart в
    # Starlette по умолчанию переводит файловую часть на диск после первого
    # мегабайта, то есть обещание «не пишется на диск даже временно» переставало
    # быть верным ровно на настоящих фотографиях. Память ограничена сверху тем
    # же пределом тела, который считает `BodyLimit`.
    MultiPartParser.spool_max_size = MAX_UPLOAD_BODY_BYTES

    # Добавляется первым и потому оказывается **внутри** `gate`: чужой Host,
    # чужой источник и отсутствие сессии — это отказ до чтения тела, а не после
    # того, как тридцать мегабайт уже приняты в память.
    app.add_middleware(BodyLimit)

    @app.middleware("http")
    async def gate(request: Request, call_next):
        """Host, сессия и происхождение запроса — до любого обработчика."""
        host = request.headers.get("Host")
        if not security.host_allowed(host, application.port,
                                     application.bound):
            # Чужое имя, ведущее на 127.0.0.1, обходит и политику одного
            # источника, и cookie SameSite, но заголовок Host остаётся чужим.
            _refused(request, "host")
            return _deny(403, "Недопустимый заголовок Host")

        for path in (request.scope.get("root_path", ""), request.scope["path"]):
            if (path and (not path.startswith("/") or path.startswith("//")
                          or "\\" in path or any(ord(char) < 32 for char in path))):
                return _deny(400, "Недопустимый путь запроса")

        if request.method not in security.SAFE_METHODS:
            if not security.same_origin_request(request.headers.get("Origin"),
                                                request.headers.get("Sec-Fetch-Site"),
                                                application.port, application.bound,
                                                host=host):
                _refused(request, "origin")
                return _deny(403, "Запрос пришёл со стороннего источника")

        token = request.query_params.get("token")
        # Только GET/HEAD: на 302 браузер переигрывает POST как GET без тела, и
        # действие с действующей сессией и токеном в адресе молча терялось бы.
        # Остальные методы идут обычным порядком — cookie либо форма входа.
        if (request.method in security.SAFE_METHODS
                and application.session.matches_in_url(token)):
            # Токен из адресной строки переезжает в cookie и исчезает из
            # истории браузера и из заголовка Referer. Остальные параметры
            # адреса сохраняются: иначе `/search?q=…&token=…` терял бы запрос.
            rest = [(key, value) for key, value in request.query_params.multi_items()
                    if key != "token"]
            # С внешним префиксом: за прокси приложение видит путь без него, и
            # `Location` без префикса уводил бы браузер из `/photos/` в корень
            # чужого сайта — то есть первый же переход по ссылке с токеном
            # выбрасывал бы из интерфейса.
            target = _outward_path(request) + (f"?{urlencode(rest)}" if rest else "")
            response = RedirectResponse(target, status_code=302)
            response.headers["Set-Cookie"] = _session_cookie(request, application)
            return response

        cookie = request.cookies.get(security.SESSION_COOKIE)
        if application.session.matches(cookie, touch=True):
            root = request.scope.get("root_path", "").rstrip("/")
            route = request.scope["path"]
            if root and route.startswith(root + "/"):
                route = route[len(root):]
            if request.method == "POST" and route in ("/logout", "/logout-all"):
                if not _small_form(request):
                    return _deny(400, "Недопустимая форма выхода")
                try:
                    value = (await request.form()).get(security.CSRF_FIELD)
                except (FormParserError, ClientDisconnect):
                    return _deny(400, "Недопустимая форма выхода")
                if (not isinstance(value, str) or not value.isascii()
                        or not application.session.csrf_ok(value)):
                    return _deny(403, "Форма выхода не прошла проверку")
                application.session.revoke(cookie, all_sessions=route == "/logout-all")
                response = RedirectResponse(root + "/", status_code=303)
                response.headers["Set-Cookie"] = _session_cookie(request, application, clear=True)
                if application.port is None and not root:
                    response.headers["Clear-Site-Data"] = '"cache"'
                return response
            response = await call_next(request)
            # Cookie переставляется на каждом запросе, и срок отсчитывается от
            # последнего захода, а не от входа. Иначе сессия истекала бы прямо
            # посреди работы, а её продление стоило бы человеку похода за
            # секретом на сервер — ровно то, от чего пароль и заводился.
            response.headers.append("Set-Cookie",
                                    _session_cookie(request, application, identifier=cookie))
            return response

        password_mode = application.session.password_hash is not None

        # Обмен секрета без адресной строки. За обратным прокси полный query
        # проходит через обычный access log Apache **до** редиректа, который его
        # убирает, и постоянный секрет оседает там навсегда. Форма отдаёт его
        # телом запроса: в журнале остаётся только путь.
        if request.method == "POST" and _small_form(request):
            wait = throttle.retry_after(time.monotonic())
            if wait:
                # Отказ до проверки: иначе пауза стоила бы ровно столько же,
                # сколько сама проверка, и подбор шёл бы своим чередом.
                _refused(request, "throttled")
                return _too_many(wait)
            # Попытка засчитывается до разбора тела и до scrypt: между
            # проверкой и увеличением счётчика не должно быть ни одного `await`,
            # иначе пачка одновременно начатых запросов проходит проверку до
            # первой неудачи (FINDINGS, 2026-08-12).
            throttle.attempt(time.monotonic())
            try:
                given = (await request.form()).get(security.TOKEN_FIELD)
            except (FormParserError, ClientDisconnect):
                given = None
            if application.session.accepts_secret(given):
                throttle.passed()
                response = RedirectResponse(
                    _outward_path(request),
                    status_code=303)
                response.headers["Set-Cookie"] = _session_cookie(request, application)
                return response
            _refused(request, "secret")
        return _sign_in(request, password=password_mode)

    # `SecurityHeaders` добавляется последним и потому остаётся снаружи всех:
    # заголовки безопасности получает и 413, отданный `BodyLimit`.
    app.add_middleware(SecurityHeaders)

    @app.exception_handler(Denied)
    def denied(request: Request, exc: Denied):
        return _deny(exc.status, exc.text)

    @app.exception_handler(RequestValidationError)
    def malformed(request: Request, exc: RequestValidationError):
        # Разбор адреса и формы отвечает 400, а не 422 с описанием схемы:
        # интерфейс локальный и человеческий, а перечень полей модели в ответе
        # на `/thumb/C:\Windows` — это подсказка, а не диагностика.
        return _deny(400, "Запрос разобрать не удалось")

    @app.exception_handler(ReviewError)
    def rejected(request: Request, exc: ReviewError):
        return message(request, title="Отклонено", status=400,
                       heading="Операция отклонена", text=str(exc))

    @app.exception_handler(404)
    def missing(request: Request, exc):
        return message(request, title="Нет такой страницы", status=404,
                       heading="404", text="Страница не найдена")

    @app.exception_handler(Exception)
    def failed(request: Request, exc: Exception):
        # Трассировка уходит в журнал, а не в сокет: страница ошибки не место
        # для внутренних путей и имён таблиц. Без `exc_info` обещание не
        # выполнялось вовсе — в журнале оставалась строка «request failed» и
        # путь запроса, то есть причина 500 терялась целиком.
        applog.event(log, logging.ERROR, "request failed", exc_info=exc,
                     path=request.url.path)
        response = message(request, title="Ошибка", status=500,
                           heading="Внутренняя ошибка",
                           text="Подробности — в журнале приложения.")
        for name, value in security.SECURITY_HEADERS:
            response.headers[name] = value
        return response

    app.include_router(assets_router)
    app.include_router(actions_router)
    app.include_router(map_router)
    app.include_router(pages_router)
    return app


def prepare_socket_path(socket_path: str) -> None:
    """Освобождает путь под `bind` — но только если там действительно сокет.

    Оставшийся от прошлого запуска сокет удалить обязаны: `bind` на
    существующий путь отказывает, и служба, перезапущенная после падения, не
    поднялась бы вовсе. А вот обычный файл, каталог или символическая ссылка на
    этом имени — это чужие данные под путём, взятым из конфигурации, и
    безусловный `os.unlink` уничтожал их без единого слова.
    """
    if not os.path.isabs(socket_path):
        raise ConfigError(
            f"[web].socket = {socket_path!r} обязан быть абсолютным путём: "
            "служба стартует не из каталога проекта, и относительный путь "
            "означал бы сокет неизвестно где.")
    try:
        st = os.lstat(socket_path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ConfigError(
            f"[web].socket = {socket_path}: путь недоступен ({exc})") from exc
    if not stat.S_ISSOCK(st.st_mode):
        raise ConfigError(
            f"[web].socket = {socket_path} существует и это не сокет. "
            "Приложение освобождает путь только от собственного сокета "
            "прошлого запуска; удалять по этому имени чужой файл, каталог или "
            "ссылку оно не будет. Уберите его вручную либо укажите другой путь.")
    os.unlink(socket_path)


def socket_identity(socket_path: str) -> tuple[int, int] | None:
    """Том и номер объекта, лежащего сейчас по этому пути."""
    try:
        st = os.lstat(socket_path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def release_socket_path(socket_path: str, identity: tuple[int, int] | None) -> None:
    """Убирает **свой** сокет при остановке, сверяя объект по `st_dev`/`st_ino`.

    Имя после `bind` может начать указывать на другой объект: служба
    перезапустилась, кто-то положил файл, каталог пересоздали. Удаление по имени
    уносило бы его вместе с сокетом, которого там уже нет.
    """
    if identity is None or socket_identity(socket_path) != identity:
        return
    try:
        os.unlink(socket_path)
    except OSError:
        pass


@dataclass
class Server:
    """Связка «приложение + слушающий сокет». Адрес известен до начала обслуживания."""
    app: Application
    asgi: FastAPI
    sock: socket.socket
    host: str
    port: int
    #: Путь unix-сокета, если слушаем его. `None` — обычный TCP.
    socket_path: str | None = None
    #: `st_dev`/`st_ino` сокета сразу после `bind`. По ним и только по ним он
    #: удаляется при остановке.
    socket_identity: tuple[int, int] | None = None
    #: Внешний адрес, под которым интерфейс виден человеку. За прокси он не
    #: выводится ни из host, ни из порта — его называет конфигурация.
    public_url: str = ""
    _server: uvicorn.Server | None = None

    @property
    def server_address(self) -> tuple[str, int] | str:
        return self.socket_path if self.socket_path is not None else (self.host, self.port)


def _systemd_listener(socket_path: str | None) -> socket.socket | None:
    if os.name != "posix" or os.environ.get("LISTEN_PID") != str(os.getpid()):
        return None
    count = os.environ.pop("LISTEN_FDS", "")
    os.environ.pop("LISTEN_PID", None)
    os.environ.pop("LISTEN_FDNAMES", None)
    if count != "1" or not socket_path:
        raise ConfigError("photoorg serve ожидает один сокет systemd и настроенный [web].socket")
    try:
        inherited = socket.socket(fileno=3)
    except OSError as exc:
        raise ConfigError(f"Не удалось принять сокет systemd: {exc}") from exc
    try:
        inherited.set_inheritable(False)
        if (inherited.family != socket.AF_UNIX or inherited.type != socket.SOCK_STREAM
                or not inherited.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
                or inherited.getsockname() != socket_path):
            raise ConfigError(f"Сокет systemd не слушает ожидаемый путь {socket_path}")
    except BaseException:
        inherited.close()
        raise
    return inherited


def create(source: Config | Workspace, *, host: str = "127.0.0.1", port: int = 8765,
           token: str | None = None, password_hash: str | None = None,
           socket_path: str | None = None,
           root_path: str = "", allowed_hosts: tuple[str, ...] = (),
           public_url: str = "") -> Server:
    """Собирает приложение и занимает сокет.

    Сокет создаётся здесь, а не внутри uvicorn: при `--port 0` настоящий порт
    нужен до старта — его печатает команда, и по нему же проверяется заголовок
    `Host`. Узнать его после начала обслуживания было бы поздно.

    При `socket_path` слушается unix-сокет. Оставшийся от прошлого запуска файл
    удаляется: `bind` на существующий путь отказывает, и служба, перезапущенная
    после падения, не поднялась бы вовсе. Сокетом от systemd управляет его unit.
    """
    workspace = source if isinstance(source, Workspace) else of_config(source)

    identity: tuple[int, int] | None = None
    inherited = _systemd_listener(socket_path)
    if inherited is not None:
        sock = inherited
        bound = None
    elif socket_path:
        if not hasattr(socket, "AF_UNIX"):
            raise ConfigError(
                "unix-сокетов на этой платформе нет: слушать [web].socket "
                "нечем. Это режим рабочего сервера на Linux; здесь запускайте "
                "интерфейс по TCP — photoorg serve --port 8765.")
        prepare_socket_path(socket_path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(socket_path)
            identity = socket_identity(socket_path)
            if os.name == "posix":
                os.chmod(socket_path, 0o660)
            sock.listen(128)
        except BaseException:
            sock.close()
            release_socket_path(socket_path, identity)
            raise
        bound = None
    else:
        sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET,
                             socket.SOCK_STREAM)
        # Порт, занятый чужим процессом, — это отказ, а не повод разделить его.
        sock.bind((host, port))
        sock.listen(128)
        bound = sock.getsockname()[1]

    try:
        application = build(workspace, port=bound, token=token,
                            password_hash=password_hash, host=host,
                            allowed_hosts=allowed_hosts)
        application.prepare()
    except Exception:
        # Сокет занимается до сборки приложения, потому что его адрес нужен
        # проверке `Host`. Значит и освобождать его при неудаче обязаны здесь:
        # иначе следующая попытка запуска упёрлась бы в собственный сокет.
        sock.close()
        if socket_path:
            release_socket_path(socket_path, identity)
        raise
    return Server(app=application, asgi=create_app(application, root_path=root_path),
                  sock=sock, host=host, port=bound or 0,
                  socket_path=socket_path or None, socket_identity=identity,
                  public_url=public_url)


def address_of(server: Server) -> str:
    """Адрес без токена — тем, кому токен печатать нельзя."""
    if server.public_url:
        return server.public_url
    host = f"[{server.host}]" if ":" in server.host else server.host
    return f"http://{host}:{server.port}/"


def url_of(server: Server) -> str:
    """Адрес для человека. Постоянный токен в него не встраивается.

    Одноразовый токен живёт до остановки команды, и его место в адресной строке
    — то, ради чего он и одноразовый. Постоянный переживает перезапуски и
    оседает в журнале прокси: он вводится формой, и печатать его в готовом
    адресе значило бы предлагать сделать ровно то, от чего форма и защищает.
    """
    if not server.app.session.ephemeral:
        return address_of(server)
    return f"{address_of(server)}?token={server.app.session.token}"


def run(server: Server) -> None:
    thread = threading.current_thread()
    applog.event(log, logging.INFO, "serve started",
                 listen=server.socket_path or server.port,
                 pid=os.getpid(), thread=thread.name,
                 archives=list(server.app.archives))
    config = uvicorn.Config(server.asgi, log_config=None, access_log=False,
                            workers=1, lifespan="off")
    server._server = uvicorn.Server(config)
    try:
        server._server.run(sockets=[server.sock])
    finally:
        server.sock.close()
        server.app.close()
        if server.socket_path:
            release_socket_path(server.socket_path, server.socket_identity)


def shutdown(server: Server) -> None:
    """Останавливает обслуживание. Нужен тестам, которым сервер живёт в потоке."""
    if server._server is not None:
        server._server.should_exit = True
