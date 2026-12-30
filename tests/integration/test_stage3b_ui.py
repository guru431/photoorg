"""Приёмка этапа 3б: минимальный интерфейс просмотра и разметки.

Проверки плана: лента открывается на metadata-индексе **без чтения оригиналов**,
поиск по фрагменту имени папки находит нужный период, сдвиг даты для папки
применяется и обратим. Плюс требования безопасности, которые вводятся сразу:
сессионный токен, проверка `Host`, CSRF-токен и доступ к файлам по `media_id`.

Транспорт сменился на FastAPI (этап 1a дашборда), утверждения — нет: они те же,
и это главное, что здесь проверяется. Изменилось одно — адреса страниц архива
получили префикс `/a/<id>/`, и его приставляет клиент, а не каждый тест.
"""

from __future__ import annotations

import os
import re
import socket
from pathlib import Path
from urllib.parse import quote

import pytest

from photoorg import cli, db
from photoorg.config import load

from ..conftest import Client, link_dir, serve


def run_cli(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


def query(config, sql, params=()):
    conn = db.connect(config.storage.database, read_only=True)
    try:
        return [dict(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    (tmp_path / "previews").mkdir()
    make_config(root / "config.toml", archive_dir, root, previews=tmp_path / "previews")
    return root


@pytest.fixture
def indexed(archive_dir: Path, project_dir: Path, exiftool_path, jpeg_factory):
    """Два события: поездка 2020 года и один кадр 2021-го."""
    trip = archive_dir / "2020" / "Поездка (лето) & дача"
    jpeg_factory(trip / "IMG_1.jpg", size=(320, 240), color=(200, 60, 60),
                 datetime_original="2020:07:04 12:30:45")
    jpeg_factory(trip / "IMG_2.jpg", size=(320, 240), color=(60, 200, 60),
                 datetime_original="2020:07:04 18:05:00")
    jpeg_factory(archive_dir / "2021" / "Новый год" / "IMG_9.jpg", size=(240, 320),
                 color=(60, 60, 200), datetime_original="2021:01:01 00:10:00")

    assert run_cli(project_dir, "init") == cli.EXIT_OK
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    assert run_cli(project_dir, "thumbnails", "build") == cli.EXIT_OK
    return load(project_dir / "config.toml", project_root=project_dir)


@pytest.fixture
def server(indexed):
    yield from serve(indexed)


@pytest.fixture
def client(server):
    session = Client(server)
    session.login()
    return session


def text_of(payload: bytes) -> str:
    return payload.decode("utf-8")


# --- доступ -----------------------------------------------------------------

@pytest.mark.parametrize("path", ["/", "/events", "/event?dir=2020", "/media/1",
                                  "/thumb/1", "/preview/1", "/search",
                                  "/year/2020", "/day/2020-07-04"])
def test_no_route_returns_data_without_a_session(server, path):
    status, _, payload = Client(server).get(path)
    assert status == 401
    assert b"IMG" not in payload


def test_token_in_url_moves_to_a_httponly_cookie(server):
    session = Client(server)
    status, headers, _ = session.get(f"/?token={session.session.token}", raw=True)
    assert status == 302
    assert headers["Location"] == "/"
    cookie = headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    # Случайный идентификатор не раскрывает секрет входа.
    value = cookie.split(";", 1)[0].split("=", 1)[1]
    assert session.session.token not in value
    assert session.session.matches(value)


def test_a_post_with_the_token_in_the_query_is_not_redirected(server):
    """302 на POST браузер переигрывает как GET без тела: действие с действующей
    сессией терялось молча. Переезд токена в cookie — только для GET/HEAD."""
    session = Client(server)
    session.login()
    status, _, _ = session.post(f"/media/1/tag?token={session.session.token}",
                                {"tag": "отпуск"})
    assert status == 303, "POST обязан дойти до обработчика, а не до редиректа"

    # Без cookie токен в адресе POST не открывает: это не путь входа.
    session.cookie = None
    status, _, _ = session.post(f"/media/1/tag?token={session.session.token}",
                                {"tag": "отпуск"})
    assert status == 401


def test_wrong_token_is_refused(server):
    session = Client(server)
    status, _, _ = session.get("/?token=" + "0" * 43, raw=True)
    assert status == 401


def test_a_cookie_with_a_superscript_stamp_is_no_session_not_a_crash(server):
    """Cookie `²…` — это отсутствие сессии, а не пятисотая до входа.

    `str.isdigit()` истинен и для «²», а `int()` его не берёт: проверка метки
    времени падала `ValueError`, и любой, кто дошёл до сервера, без единого
    секрета получал 500 и строку с трассировкой в журнале на каждый запрос.
    """
    status, _, payload = Client(server).get(
        "/", raw=True, headers={"Cookie": "photoorg_session=².abc"})
    assert status == 401
    assert b'name="token"' in payload


@pytest.mark.parametrize("method, path, fields, expected", [
    ("GET", "/next?minutes=%C2%B2", None, 200),
    ("POST", "/people/add", {"name": "Анна", "birth_year": "²"}, 400),
    ("POST", "/session/decide", {"kind": "нет-такого", "done": "²"}, 400),
])
def test_a_superscript_digit_in_a_number_field_is_not_a_server_error(
        client, method, path, fields, expected):
    """Числовое поле с «²» отвечает как любое нечисло, а не пятисотой.

    Один класс в трёх обработчиках: `isdigit()` пропускал надстрочную цифру, и
    следующий за ним `int()` падал. Бюджет очереди обязан стать умолчанием, год
    рождения — отказом формы, счётчик сессии — нулём (и отказ тогда приходит
    уже по существу: вида сессии нет).
    """
    if method == "GET":
        status, _, _ = client.get(path)
    else:
        status, _, _ = client.post(path, fields)
    assert status == expected


def test_token_can_be_exchanged_by_a_form_without_the_query(server):
    """За обратным прокси полный query проходит через access log до редиректа,
    который его убирает: постоянный токен оседал бы там навсегда."""
    from urllib.parse import urlencode                          # noqa: PLC0415

    session = Client(server)
    status, _, payload = session.get("/", raw=True)
    assert status == 401
    assert b'name="token"' in payload, "форма входа обязана быть на странице"

    status, headers, _ = session.request(
        "POST", "/", raw=True,
        body=urlencode({"token": session.session.token}),
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Origin": f"http://127.0.0.1:{session.port}"})
    assert status == 303
    assert session.session.matches(
        headers["Set-Cookie"].split(";", 1)[0].split("=", 1)[1])


def test_a_configured_token_is_refused_in_the_query(indexed):
    """Постоянный токен из адресной строки не принимается вовсе.

    Форма появилась, но query-вход остался безусловным, и обещанный режим не
    работал: адрес с постоянным токеном по-прежнему проходил через access log
    Apache до редиректа (воспроизведение 2026-08-09).
    """
    from photoorg import web                                     # noqa: PLC0415

    token = "persistent-token-longer-than-thirty-two-characters"
    for instance in serve(indexed, token=token):
        session = Client(instance)
        status, _, payload = session.get(f"/?token={token}", raw=True)
        assert status == 401, "постоянный токен принят из адреса"
        assert b'name="token"' in payload

        # Форма — единственный вход, и она работает.
        assert session.login_by_form() == 303
        status, _, _ = session.get("/")
        assert status == 200

        # В печатаемом адресе постоянного токена нет.
        assert "token=" not in web.url_of(instance)


def test_a_password_opens_the_interface_and_never_reaches_the_cookie(indexed):
    """Вход по паролю: секрет уходит телом формы, а в браузере оказывается
    производное от записи — ни пароля, ни самой записи там нет.

    Токену значение cookie равно ему самому, и это допустимо: он случаен и живёт
    только в этом запуске. Пароль человек помнит и, скорее всего, знает
    откуда-то ещё, поэтому его копия в браузере на открытом http недопустима.
    """
    from urllib.parse import urlencode                            # noqa: PLC0415

    from photoorg import passwords                                # noqa: PLC0415

    password = "пароль-этого-архива"
    record = passwords.hash_password(password)
    for instance in serve(indexed, password_hash=record):
        session = Client(instance)

        status, _, payload = session.get("/", raw=True)
        assert status == 401
        assert b'name="token"' in payload
        assert "Пароль".encode() in payload, "форма обязана говорить о пароле"

        # Из адресной строки не принимается ни пароль, ни производное: query
        # проходит через access log прокси до редиректа, который его убирает.
        assert session.get(f"/?token={quote(password)}", raw=True)[0] == 401
        assert session.get(f"/?token={session.session.token}", raw=True)[0] == 401

        assert session.request(
            "POST", "/", raw=True, body=urlencode({"token": "не-тот-пароль"}),
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Origin": f"http://127.0.0.1:{session.port}"})[0] == 401

        assert session.login_by_form(password) == 303
        assert password not in session.cookie
        assert record not in session.cookie
        assert session.get("/")[0] == 200


def test_the_session_is_extended_on_every_request(server):
    """Срок отсчитывается от последнего захода, а не от входа: иначе сессия
    истекает посреди работы, а продлить её можно только сходив за секретом."""
    session = Client(server)
    session.login()
    _, headers, _ = session.get("/")
    assert "Max-Age=604800" in headers["Set-Cookie"], (
        "cookie обязана переставляться на каждом запросе")


def test_logout_revokes_only_that_browser_until_logout_all(server):
    a, b = Client(server), Client(server)
    a.login()
    b.login()
    assert a.post("/logout", {"csrf": "wrong"}, raw=True, csrf=False)[0] == 403
    status, headers, _ = a.post("/logout", {}, raw=True)
    assert status == 303 and "Max-Age=0" in headers["Set-Cookie"]
    assert a.get("/")[0] == 401
    assert b.get("/")[0] == 200
    a.login()
    assert b.post("/logout-all", {}, raw=True)[0] == 303
    assert b.get("/")[0] == a.get("/")[0] == 401


def test_repeated_wrong_passwords_start_to_wait(indexed):
    """Пароль короткий по определению, интерфейс отвечает всей локальной сети:
    без паузы после промахов он подбирается за вечер."""
    from urllib.parse import urlencode                            # noqa: PLC0415

    from photoorg import passwords                                # noqa: PLC0415
    from photoorg.web import security                             # noqa: PLC0415

    password = "пароль-под-перебором"
    for instance in serve(indexed, password_hash=passwords.hash_password(password)):
        session = Client(instance)

        def attempt(secret: str):
            return session.request(
                "POST", "/", raw=True, body=urlencode({"token": secret}),
                headers={"Content-Type": "application/x-www-form-urlencoded",
                         "Origin": f"http://127.0.0.1:{session.port}"})

        for _ in range(security.Throttle.FREE_ATTEMPTS + 1):
            assert attempt("мимо")[0] == 401

        status, headers, payload = attempt("мимо")
        assert status == 429
        assert int(headers["Retry-After"]) > 0
        assert "Повторите через".encode() in payload

        # Пауза стоит до проверки, а не после: верный пароль в это окно тоже
        # отказывается. Иначе подбор шёл бы своим чередом, платя ту же цену.
        assert attempt(password)[0] == 429


def test_a_bodiless_login_attempt_gets_the_form_not_a_parse(server):
    """Разбор формы идёт снаружи `BodyLimit`: тело без объявленной длины сюда
    не пускается вовсе, иначе предел тела обходился бы через страницу входа."""
    session = Client(server)
    status, _, payload = session.request(
        "POST", "/", raw=True, body=b"token=x",
        headers={"Content-Type": "application/octet-stream",
                 "Origin": f"http://127.0.0.1:{session.port}"})
    assert status == 401
    assert b'name="token"' in payload


def test_the_session_cookie_stays_inside_the_mount_prefix(server):
    """`Path=/` отправлял бы токен архива backend'ам соседних путей того же
    origin — `SameSite=Strict` разделяет сайты, а не пути одного сайта."""
    session = Client(server)
    _, headers, _ = session.get(f"/?token={session.session.token}", raw=True)
    assert "Path=/;" in headers["Set-Cookie"]


def test_foreign_host_header_is_refused(client):
    """Единственная защита от DNS rebinding: чужое имя приносит своё Host."""
    status, _, payload = client.get("/", host="attacker.example:80")
    assert status == 403
    assert b"Host" in payload


def test_bound_address_joins_the_allowed_hosts(project_dir):
    """Сокет, слушающий сетевой адрес, обязан принимать его же в `Host`.

    Иначе выход в сеть даёт 403 на каждой странице. Расширение — ровно на
    адрес привязки: `0.0.0.0` адресом обращения не бывает, а loopback в списке
    и без того.
    """
    from photoorg import workspace                       # noqa: PLC0415
    from photoorg.web.deps import build                  # noqa: PLC0415

    space = workspace.of_config(load(project_dir / "config.toml",
                                     project_root=project_dir))
    assert build(space, port=8765, host="127.0.0.1").bound == ()
    assert build(space, port=8765, host="0.0.0.0").bound == ()
    assert build(space, port=8765, host="192.0.2.7").bound == ("192.0.2.7",)


# Страницы, по которым проверяется «ни одного внешнего ресурса». Список
# перечислен поимённо, а не собран обходом ссылок: обход нашёл бы только то, на
# что уже ссылаются, и страница, потерявшая ссылку, выпала бы из проверки молча.
PAGES = ["/", "/timeline", "/gallery", "/events", "/blur", "/places", "/map",
         "/geo/candidates", "/errors", "/history", "/faces/queue", "/search",
         "/year/2020", "/day/2020-07-04", "/media/1", "/people"]

_ATTRIBUTE = re.compile(r'\b(?:href|src|action)="([^"]*)"')
_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.DOTALL)


def test_security_headers_on_every_kind_of_response(client):
    """Заголовки — на всех ответах, а не только на успешных страницах."""
    for path, expected in [("/", 200), ("/no-such-page", 404),
                           ("/static/app.css", 200), ("/thumb/1", 200)]:
        status, headers, _ = client.get(path)
        assert status == expected, path
        assert headers["Cache-Control"] == "no-store", path
        # `same-origin`, а не `no-referrer`: последний заставлял Firefox слать
        # `Origin: null` на отправке формы, и запись отбивалась 403 у своего же
        # браузера (docs/decisions.md, разбор 2026-08-06).
        assert headers["Referrer-Policy"] == "same-origin", path
        assert headers["X-Frame-Options"] == "DENY", path
        assert headers["X-Content-Type-Options"] == "nosniff", path
        assert "Content-Security-Policy" in headers, path


def test_referrer_policy_never_returns_to_no_referrer(client):
    """Ни в заголовке, ни в разметке: `meta` — тот же спусковой крючок.

    Политика `no-referrer` возвращает `Origin: null` в Firefox на любой отправке
    формы, а `null` интерфейс отвергает и обязан отвергать. Значит запрещён сам
    источник аномалии, а не проверка.
    """
    status, headers, payload = client.get("/")
    assert status == 200
    assert "no-referrer" not in headers["Referrer-Policy"]
    assert b'content="no-referrer"' not in payload


def test_literal_null_origin_stays_refused(client, indexed):
    """`Origin: null` бывает и у песочницы в чужой странице — это не свой браузер."""
    status, _, _ = client.post("/event/rename",
                               {"dir": "2021\\Новый год", "name": "Взлом"},
                               origin="null")
    assert status == 403
    assert query(indexed, "SELECT COUNT(*) AS n FROM events")[0]["n"] == 0


def test_script_source_is_exactly_self(client):
    """Ровно `'self'`: ни стороннего хоста, ни `'unsafe-inline'`, ни `'unsafe-eval'`.

    До этапа 3 здесь стояло `'none'` — интерфейс обходился без единой строки
    JavaScript. Карте нужен Leaflet, и послабление сделано ровно на одно
    значение: список директивы проверяется целиком, поэтому дописать к ней
    что-нибудь ещё молча не получится.
    """
    policy = client.get("/")[1]["Content-Security-Policy"]
    directive = [part.strip() for part in policy.split(";")
                 if part.strip().startswith("script-src")]
    assert directive == ["script-src 'self'"], policy


def test_image_source_is_exactly_self_and_data(client):
    policy = client.get("/")[1]["Content-Security-Policy"]
    directive = [part.strip() for part in policy.split(";")
                 if part.strip().startswith("img-src")]
    assert directive == ["img-src 'self' data:"], policy


def test_no_page_references_an_external_host(client):
    """Ни одного `http(s)://` в атрибутах и ни одного встроенного скрипта.

    Тег `<script>` перестал быть запрещённым совсем (этап 3, карта), но остался
    запрещённым встроенный код: `script-src 'self'` пропустил бы его только
    вместе с `'unsafe-inline'`, а проверка здесь ловит попытку добавить его
    раньше, чем она дойдёт до заголовка.
    """
    for path in PAGES:
        status, _, payload = client.get(path)
        assert status == 200, f"{path} → {status}"
        body = payload.decode("utf-8")
        for attributes, inline in _SCRIPT.findall(body):
            assert not inline.strip(), f"{path}: встроенный скрипт"
            source = _ATTRIBUTE.findall(f"<script{attributes}>")
            assert len(source) == 1 and source[0].startswith("/static/"), \
                f"{path}: скрипт не из своей статики: {attributes}"
        for value in _ATTRIBUTE.findall(body):
            assert not value.lower().startswith(("http://", "https://", "//")), \
                f"{path}: внешний ресурс {value}"


def test_no_archive_link_escapes_the_prefix(client):
    """Ссылка страницы архива ведёт в тот же архив или в рабочее пространство.

    Мост подставляет префикс телам этапа 8; без этого `/media/7` со страницы
    архива `egor` открыл бы седьмой кадр архива `main` — молча и правдоподобно.
    """
    # `/privacy/` — тоже адрес рабочего пространства: карта хранения по человеку
    # считается по всем архивам сразу, и префикс одного из них означал бы, что
    # у справочника есть архив-владелец.
    allowed = ("/a/main/", "/static/", "/people", "/archives", "/privacy/")
    exact_routes = {"/a/main", "/logout", "/logout-all"}
    for path in PAGES:
        body = client.get(path)[2].decode("utf-8")
        for value in _ATTRIBUTE.findall(body):
            if not value.startswith("/"):
                continue
            assert value in exact_routes or value.startswith(allowed), \
                f"{path}: ссылка мимо префикса {value}"


# --- лента ------------------------------------------------------------------

def test_timeline_opens_without_reading_originals(client, indexed):
    """Архив недоступен — лента, день и карточка обязаны открываться."""
    archive = Path(indexed.archive.path)
    archive.rename(archive.with_name("archive-gone"))
    try:
        for path in ["/", "/timeline", "/year/2020", "/day/2020-07-04", "/events",
                     "/media/1", "/thumb/1"]:
            status, _, _ = client.get(path)
            assert status == 200, f"{path} → {status}"
    finally:
        archive.with_name("archive-gone").rename(archive)


def test_timeline_groups_by_year_and_day(client):
    # С этапа 8 на «/» стоит сводка, а лента переехала на «/timeline».
    body = text_of(client.get("/timeline")[2])
    assert "2020" in body and "2021" in body

    year = text_of(client.get("/year/2020")[2])
    assert "2020-07-04" in year
    assert "июль" in year

    day = text_of(client.get("/day/2020-07-04")[2])
    assert day.count('class="cell"') == 2


# --- события ----------------------------------------------------------------

def test_event_is_the_source_folder_and_can_be_renamed(client, indexed):
    body = text_of(client.get("/events")[2])
    assert "Поездка (лето) &amp; дача" in body        # экранирование амперсанда

    status, headers, _ = client.post("/event/rename",
                                     {"dir": "2020\\Поездка (лето) & дача",
                                      "name": "Дача, июль"})
    assert status == 303
    assert query(indexed, "SELECT name FROM events")[0]["name"] == "Дача, июль"
    assert "Дача, июль" in text_of(client.get("/events")[2])


def test_event_list_takes_the_folder_key_from_review(client, indexed, monkeypatch):
    """Формат ключа задаёт один `review.folder_key` (ревью 2026-10-26).

    Шаблон списка собирал ключ сам, нижним регистром и обратным слэшем, и
    любая другая нормализация в `review` молча прятала имя, заданное
    человеком. Ключ здесь подменён другим форматом: имя обязано найтись.
    """
    from photoorg import review  # noqa: PLC0415

    original = review.folder_key
    monkeypatch.setattr(review, "folder_key",
                        lambda rel_dir: original(rel_dir).upper().rstrip("\\"))
    status, _, _ = client.post("/event/rename",
                               {"dir": "2021\\Новый год", "name": "Праздник"})
    assert status == 303
    assert "Праздник" in text_of(client.get("/events")[2])


def test_rename_is_written_to_the_audit_log(client, indexed):
    client.post("/event/rename", {"dir": "2021\\Новый год", "name": "Праздник"})
    entries = query(indexed, "SELECT action, new_value FROM audit_log "
                             "WHERE action = 'event-rename'")
    assert entries and entries[0]["new_value"] == "Праздник"


def test_event_page_names_own_files_apart_from_subfolders(client):
    """Список событий считает файлы самой папки, страница — поддерево: у папки
    с подпапками названы оба числа, у папки без подпапок — одно, как прежде."""
    parent = text_of(client.get("/event?dir=2020")[2])
    assert "в самой папке 0 файлов" in parent
    assert "с подпапками 2" in parent

    trip = text_of(client.get("/event?dir=" + quote("2020\\Поездка (лето) & дача"))[2])
    assert "2 файлов" in trip
    assert "в самой папке" not in trip


# --- коррекция даты ---------------------------------------------------------

def dates_of(config, folder: str) -> list[str]:
    return [row["effective"] for row in query(
        config,
        "SELECT COALESCE(d.effective_at, m.datetime_original) AS effective "
        "FROM media_files f LEFT JOIN media_metadata m ON m.media_id = f.id "
        "LEFT JOIN media_dates d ON d.media_id = f.id "
        "WHERE substr(f.rel_path_key, 1, ?) = ? ORDER BY f.id",
        (len(folder), folder))]


def test_folder_date_shift_applies_and_is_reversible(client, indexed):
    folder = "2020\\поездка (лето) & дача\\"
    before = dates_of(indexed, folder)
    assert before == ["2020-07-04T12:30:45", "2020-07-04T18:05:00"]

    # Сдвиг папки двухшаговый (раздел 12.2): первый шаг показывает, что станет
    # устаревшим, и ничего не меняет. Здесь проверяется применение, поэтому
    # подтверждение передаётся сразу; сам предпросмотр проверяется отдельно
    # в `test_stage12_dependencies.py`.
    status, _, _ = client.post("/event/date-shift",
                               {"dir": "2020\\Поездка (лето) & дача",
                                "offset": "-2:00:00", "reason": "часы камеры спешили",
                                "confirm": "1"})
    assert status == 303
    assert dates_of(indexed, folder) == ["2020-07-04T10:30:45", "2020-07-04T16:05:00"]

    override_id = query(indexed, "SELECT id FROM date_overrides")[0]["id"]
    status, _, _ = client.post("/override/revoke", {"id": str(override_id)})
    assert status == 303
    assert dates_of(indexed, folder) == before

    # Отмена — это пометка, а не удаление истории.
    history = query(indexed, "SELECT revoked_at FROM date_overrides WHERE id = ?",
                    (override_id,))
    assert history[0]["revoked_at"] is not None


def test_folder_shift_does_not_touch_neighbours(client, indexed):
    client.post("/event/date-shift", {"dir": "2020\\Поездка (лето) & дача",
                                      "offset": "+1:00:00", "confirm": "1"})
    assert dates_of(indexed, "2021\\") == ["2021-01-01T00:10:00"]


def test_original_exif_date_is_never_overwritten(client, indexed):
    client.post("/event/date-shift", {"dir": "2020\\Поездка (лето) & дача",
                                      "offset": "+5:00:00", "confirm": "1"})
    stored = query(indexed, "SELECT m.datetime_original FROM media_metadata m "
                            "JOIN media_files f ON f.id = m.media_id "
                            "WHERE f.rel_path LIKE '%IMG_1.jpg'")
    assert stored[0]["datetime_original"] == "2020-07-04T12:30:45"


def test_single_file_date_replacement(client, indexed):
    media_id = query(indexed, "SELECT id FROM media_files ORDER BY id")[0]["id"]
    status, _, _ = client.post(f"/media/{media_id}/date",
                               {"value": "1999-12-31 23:59:00"})
    assert status == 303
    card = text_of(client.get(f"/media/{media_id}")[2])
    assert "1999-12-31 23:59:00" in card


def test_unparsable_date_is_refused_without_changing_anything(client, indexed):
    media_id = query(indexed, "SELECT id FROM media_files ORDER BY id")[0]["id"]
    status, _, payload = client.post(f"/media/{media_id}/date", {"value": "вчера"})
    assert status == 400
    assert "не разбирается" in text_of(payload)
    assert query(indexed, "SELECT COUNT(*) AS n FROM date_overrides")[0]["n"] == 0


# --- CSRF и метод -----------------------------------------------------------

def test_post_without_csrf_changes_nothing(client, indexed):
    status, _, _ = client.post("/event/rename",
                               {"dir": "2021\\Новый год", "name": "Взлом"},
                               csrf=False)
    assert status == 403
    assert query(indexed, "SELECT COUNT(*) AS n FROM events")[0]["n"] == 0


def test_cross_origin_post_is_refused(client, indexed):
    status, _, _ = client.post("/event/rename",
                               {"dir": "2021\\Новый год", "name": "Взлом"},
                               origin="http://evil.example")
    assert status == 403
    assert query(indexed, "SELECT COUNT(*) AS n FROM events")[0]["n"] == 0


def test_get_never_changes_state(client, indexed):
    """Если бы менял GET, `<img src>` на чужом сайте правил бы чужую базу."""
    media_id = query(indexed, "SELECT id FROM media_files ORDER BY id")[0]["id"]
    status, _, _ = client.get(f"/media/{media_id}/tag?tag=intruder&action=add")
    # 405: адрес существует, но только для POST. Прежний сервер отвечал 404 —
    # разница в коде, а не в поведении: состояние не менялось и не меняется.
    assert status in (404, 405)
    assert query(indexed, "SELECT COUNT(*) AS n FROM media_tags")[0]["n"] == 0


# --- теги и карточка --------------------------------------------------------

def test_tag_is_added_and_removed(client, indexed):
    media_id = query(indexed, "SELECT id FROM media_files ORDER BY id")[0]["id"]
    client.post(f"/media/{media_id}/tag", {"tag": "дача", "action": "add"})
    assert "дача" in text_of(client.get(f"/media/{media_id}")[2])

    client.post(f"/media/{media_id}/tag", {"tag": "дача", "action": "remove"})
    assert query(indexed, "SELECT COUNT(*) AS n FROM media_tags")[0]["n"] == 0


def test_card_shows_metadata_and_duplicates(client, indexed):
    media_id = query(indexed, "SELECT id FROM media_files "
                              "WHERE rel_path LIKE '%IMG_1.jpg'")[0]["id"]
    body = text_of(client.get(f"/media/{media_id}")[2])
    assert "Метаданные" in body
    assert "IMG_1.jpg" in body
    assert "2020-07-04T12:30:45" in body


# --- изображения по media_id ------------------------------------------------

def test_image_is_served_by_media_id_only(client, indexed):
    media_id = query(indexed, "SELECT media_id FROM media_derivatives "
                              "ORDER BY media_id")[0]["media_id"]
    status, headers, payload = client.get(f"/thumb/{media_id}")
    assert status == 200
    assert headers["Content-Type"] == "image/jpeg"
    assert payload.startswith(b"\xff\xd8\xff")

    status, _, _ = client.get("/thumb/999999")
    assert status == 404


def test_the_original_is_served_by_media_id(client, indexed):
    """Максимумом интерфейса было превью 1024 px — по нему решали, резкий ли кадр."""
    row = query(indexed, "SELECT id, rel_path, size FROM media_files "
                         "WHERE state = 'indexed' ORDER BY id")[0]
    status, headers, payload = client.get(f"/full/{row['id']}")
    assert status == 200
    assert headers["Content-Type"] == "image/jpeg"
    assert len(payload) == row["size"]
    assert payload.startswith(b"\xff\xd8\xff")

    assert client.get("/full/999999")[0] == 404


def test_the_original_is_refused_when_its_folder_became_a_link(
        client, indexed, archive_dir, tmp_path):
    """Дерево архива могли изменить после скана: чтение обязано идти через шлюз.

    `/full` читал оригинал простым соединением строк, поэтому подменённый
    компонент пути уводил чтение за корень архива, а объявленный предел памяти
    считался по устаревающей `media_files.size` (FINDINGS, 2026-08-12).
    """
    row = query(indexed, "SELECT id, rel_path FROM media_files "
                         "WHERE rel_path LIKE '%IMG_1.jpg'")[0]
    folder = archive_dir / row["rel_path"].replace("\\", os.sep).rsplit(os.sep, 1)[0]
    outside = tmp_path / "чужое"
    outside.mkdir(exist_ok=True)
    (outside / row["rel_path"].rsplit("\\", 1)[-1]).write_bytes(
        b"\xff\xd8\xff\xe0" + "секрет".encode())

    moved = folder.with_name(folder.name + "-скрыт")
    folder.rename(moved)
    try:
        link_dir(folder, outside)
        status, _, payload = client.get(f"/full/{row['id']}")
        assert status == 403
        assert "секрет".encode() not in payload
    finally:
        # Подмена снимается по-разному, и это та же разница платформ, ради
        # которой существует `link_dir`: symlink на POSIX удаляется `unlink`
        # (`rmdir` на нём — `NotADirectoryError`), junction на Windows — как
        # каталог, потому что `is_symlink()` его ссылкой не считает.
        if folder.is_symlink():
            folder.unlink()
        elif folder.exists():
            os.rmdir(folder)
        moved.rename(folder)


def test_downloading_names_the_file_without_its_folders(client, indexed):
    """Путь внутри архива — личные данные, и в диалоге сохранения ему не место."""
    row = query(indexed, "SELECT id, rel_path FROM media_files "
                         "WHERE rel_path LIKE '%IMG_1.jpg'")[0]
    status, headers, _ = client.get(f"/full/{row['id']}?download=1")
    assert status == 200
    disposition = headers["Content-Disposition"]
    assert disposition.startswith("attachment;")
    assert "IMG_1.jpg" in disposition
    assert "2020" not in disposition


def test_the_card_offers_the_original(client, indexed):
    media_id = query(indexed, "SELECT id FROM media_files ORDER BY id")[0]["id"]
    body = text_of(client.get(f"/media/{media_id}")[2])
    assert f"/full/{media_id}" in body
    assert f"/full/{media_id}?download=1" in body


def test_client_cannot_ask_for_a_path(client):
    """Путь в запросе не участвует: спрашивать нечего, кроме идентификатора."""
    for path in ["/thumb/../../catalog.sqlite3", "/thumb/C:\\Windows\\win.ini",
                 "/media/1/../../etc"]:
        status, _, _ = client.get(path)
        assert status in (400, 404), path


def test_event_dir_outside_the_archive_is_refused(client):
    for value in ["\\Windows", "C:\\Windows", "2020\\..\\..\\Windows"]:
        status, _, _ = client.get("/event?dir=" + value.replace("\\", "%5C"))
        assert status == 400, value


# --- поиск ------------------------------------------------------------------

def test_search_by_a_folder_fragment_finds_the_period(client):
    status, _, payload = client.post("/search", {"q": "Поезд"})
    assert status == 200
    body = text_of(payload)
    assert body.count('class="cell"') == 2      # оба кадра поездки
    assert "IMG_9" not in body


def test_search_finds_by_file_name(client):
    body = text_of(client.post("/search", {"q": "IMG_9"})[2])
    assert body.count('class="cell"') == 1


def test_search_displays_that_results_were_truncated(client, monkeypatch):
    from photoorg import search

    monkeypatch.setattr(search, "RESULT_LIMIT", 1)
    status, _, payload = client.post("/search", {"q": "Поезд"})
    assert status == 200
    body = text_of(payload)
    assert "Первые 1 совпадений" in body
    assert body.count('class="cell"') == 1


def test_search_query_language_is_not_executed(client):
    """`NOT` в поле поиска — это текст, а не оператор FTS5."""
    status, _, payload = client.post("/search", {"q": "NOT"})
    assert status == 200
    assert "Найдено: 0" in text_of(payload)


def test_search_body_is_checked_and_legacy_query_is_ignored(client):
    phrase = "test_private_input"
    assert phrase not in text_of(client.get(f"/search?q={phrase}")[2])
    assert client.post("/search", {"q": phrase}, csrf=False)[0] == 403
    assert client.post("/search", {"q": phrase}, origin="https://example.invalid")[0] == 403
    assert phrase in text_of(client.post("/search", {"q": phrase})[2])


def test_live_search_filters_old_rows_before_limit_and_refreshes_on_post(client, indexed, monkeypatch):
    from contextlib import closing

    from photoorg import search

    with closing(db.connect(indexed.storage.database)) as conn, conn:
        conn.execute("UPDATE media_files SET state='missing' WHERE rel_path_key LIKE '%img_1.jpg'")
        conn.execute(
            "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, state, first_seen_at) "
            "SELECT archive_root_id, ?, ?, 'indexed', first_seen_at FROM media_files LIMIT 1",
            ("Поезд\\IMG_3.jpg", "поезд\\img_3.jpg"))
    monkeypatch.setattr(search, "RESULT_LIMIT", 1)
    first = text_of(client.post("/search", {"q": "Поезд"})[2])
    assert first.count('class="cell"') == 1
    assert "IMG_2.jpg" in first and "Обновить индекс" in first
    monkeypatch.setattr(search, "RESULT_LIMIT", 10)
    refreshed = text_of(client.post("/search", {"q": "Поезд", "refresh": "1"})[2])
    assert refreshed.count('class="cell"') == 2
    assert "IMG_3.jpg" in refreshed and "Обновить индекс" not in refreshed


def test_mtime_preview_protects_camera_date_and_refuses_a_stale_selection(client, indexed):
    from contextlib import closing

    rows = query(indexed, "SELECT id FROM media_files ORDER BY id LIMIT 2")
    first, second = [row["id"] for row in rows]
    with closing(db.connect(indexed.storage.database)) as conn, conn:
        conn.execute("UPDATE media_metadata SET datetime_source = NULL, datetime_original = NULL "
                     "WHERE media_id = ?", (first,))

    def fields(body):
        return {name: re.search(rf'name="{name}" value="([0-9a-f]+)"', body)[1]
                for name in ("snapshot", "signature")}

    selection = {"media": [str(first), str(second)]}
    status, _, payload = client.post("/dates/from-mtime", selection)
    preview = text_of(payload)
    assert status == 200 and "Подходит кадров: 1 из 2" in preview
    assert not query(indexed, "SELECT id FROM date_overrides")
    with closing(db.connect(indexed.storage.database)) as conn, conn:
        conn.execute("UPDATE media_files SET mtime_ns = mtime_ns + ? WHERE id = ?", (10**9, first))
    status, _, payload = client.post("/dates/from-mtime", {**selection, **fields(preview)})
    assert status == 409 and "Выборка изменилась" in text_of(payload)
    assert not query(indexed, "SELECT id FROM date_overrides")
    assert client.post("/dates/from-mtime", {**selection, **fields(text_of(payload))})[0] == 303
    assert query(indexed, "SELECT scope_value FROM date_overrides") == [{"scope_value": str(first)}]


# --- поиск по сущностям -------------------------------------------------------
#
# До 2026-08-10 поиск умел ровно одно: FTS по пути и названию события. Запрос
# «Крым 2019» или имя человека давал пустую страницу — при том, что места, годы,
# подтверждённые люди и теги в базе есть и уже питают фильтры галереи.

def test_a_year_is_recognised_as_an_entity(client):
    body = text_of(client.post("/search", {"q": "2021"})[2])
    assert "Похоже, вы искали" in body
    assert "/gallery?year=2021" in body


def test_a_person_leads_to_a_filter_by_identifier(client, indexed, project_dir):
    assert run_cli(project_dir, "person", "add", "Анна") == cli.EXIT_OK
    person_id = query(indexed, "SELECT id FROM people")[0]["id"]

    body = text_of(client.post("/search", {"q": "Анна"})[2])
    assert f"/gallery?person={person_id}" in body
    assert "person=%D0%90%D0%BD%D0%BD%D0%B0" not in body


def test_a_tag_is_found_by_its_own_text(client, indexed):
    media_id = query(indexed, "SELECT id FROM media_files ORDER BY id")[0]["id"]
    assert client.post(f"/media/{media_id}/tag",
                       {"tag": "на печать", "action": "add"})[0] == 303

    body = text_of(client.post("/search", {"q": "печать"})[2])
    assert "Похоже, вы искали" in body
    assert "tag_key=" in body


def test_two_entities_offer_their_intersection_first(client, indexed):
    """«Крым 2019» — это просьба о пересечении, а не о двух списках."""
    media_id = query(indexed, "SELECT id FROM media_files ORDER BY id")[0]["id"]
    assert client.post(f"/media/{media_id}/tag",
                       {"tag": "печать", "action": "add"})[0] == 303

    body = text_of(client.post("/search", {"q": "печать 2020"})[2])
    combined = body.index("tag_key=") < body.index("year=2020")
    assert combined or "year=2020&amp;tag_key=" in body
    assert "всё сразу" in body


def test_a_query_matching_nothing_shows_no_guesses(client):
    body = text_of(client.post("/search", {"q": "такого-нет-нигде"})[2])
    assert "Похоже, вы искали" not in body


# --- CLI --------------------------------------------------------------------

def test_serve_refuses_a_non_loopback_address(project_dir, indexed, capsys):
    assert cli.main(["--config", str(project_dir / "config.toml"),
                     "serve", "--host", "0.0.0.0", "--port", "0"]) == cli.EXIT_ERROR
    assert "не loopback" in capsys.readouterr().err


# --- за обратным прокси -------------------------------------------------------

@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"),
                    reason="unix-сокетов на этой платформе нет")
def test_serves_over_unix_socket(tmp_path, indexed):
    """Интерфейс обязан отвечать через сокет и убирать за собой его файл."""
    import http.client
    import threading
    from urllib.parse import urlencode

    from photoorg import web
    from photoorg.web import security

    socket_path = str(tmp_path / "web.sock")
    token = "qPS4fUuxmyWuBgp711F2RQKqfYiEl_DQoXs98K_ltkg"
    server = web.create(indexed, socket_path=socket_path,
                        root_path="/photos", allowed_hosts=("192.0.2.10",),
                        token=token, public_url="https://192.0.2.10/photos/")
    thread = threading.Thread(target=web.run, args=(server,), daemon=True)
    thread.start()

    def ask(path: str, host: str, cookie: str | None = None,
            body: str | None = None):
        """Один запрос — одно соединение.

        Переиспользовать `HTTPConnection` тут нельзя: объект держит состояние
        разбора ответа, и второй `request` на нём отказывает `ResponseNotReady`
        раньше, чем дело дойдёт до сервера.
        """
        connection = http.client.HTTPConnection("localhost")
        connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.sock.connect(socket_path)
        headers = {"Host": host}
        if cookie:
            headers["Cookie"] = cookie
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            headers["Origin"] = f"https://{host}"
        try:
            connection.request("POST" if body is not None else "GET", path,
                               body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    try:
        assert os.path.exists(socket_path)
        assert web.address_of(server) == "https://192.0.2.10/photos/"

        # Здесь постоянный токен (`[web].token`), и из адресной строки он не
        # принимается вовсе: за прокси полный query проходит через access log
        # Apache до редиректа, который его убирает, и оседает там навсегда.
        status, _, payload = ask(f"/?token={token}", "192.0.2.10")
        assert status == 401
        assert b'name="token"' in payload

        status, headers, _ = ask("/", "192.0.2.10",
                                 body=urlencode({security.TOKEN_FIELD: token}))
        assert status == 303
        # Прокси срезает префикс, и приложение видит путь без него. Значит
        # `Location` обязано его вернуть: иначе первый же переход после входа
        # уводит браузер из `/photos/` в корень чужого сайта.
        assert headers["Location"].startswith("/photos/")
        assert "; Secure" in headers["Set-Cookie"]
        session = headers["Set-Cookie"].split(";", 1)[0]

        status, headers, _ = ask("/", "192.0.2.10", session)
        assert status == 307
        assert headers["Location"] == "/photos/a/main/"

        status, _, body = ask("/a/main/gallery", "192.0.2.10", session)
        assert status == 200
        page = body.decode("utf-8")
        # Ни одной ссылки мимо префикса: адрес, начинающийся не с `/photos`, —
        # это выход из интерфейса, и заметен он только в браузере.
        outside = [link for link in re.findall(r'(?:href|src|action)="(/[^"]*)"', page)
                   if not link.startswith("/photos/")]
        assert not outside, outside

        assert ask("/", "evil.example")[0] == 403
    finally:
        web.shutdown(server)
        thread.join(timeout=10)
    assert not os.path.exists(socket_path)
