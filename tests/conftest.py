"""Общие фикстуры.

Персональные фотографии в тестах не используются: фикстуры синтетические и
создаются Pillow во временном каталоге (раздел 12.4 плана).
"""

from __future__ import annotations

import http.client
import os
import shutil
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

import pytest

from photoorg import config as config_mod


REPO_ROOT = Path(__file__).resolve().parent.parent


def run_crash_child(script: str, *args: str) -> None:
    """Запускает сценарий с os._exit(79) на явно переданной тестовой фикстуре."""
    completed = subprocess.run([sys.executable, "-c", script, *args],
                               capture_output=True, timeout=22, check=False)
    assert completed.returncode == 79, (
        completed.stdout + completed.stderr).decode("utf-8", "replace")


def pytest_collection_modifyitems(config, items):
    """Всё из `tests/integration/` — `integration`, без ручной пометки файлов.

    Замер 2026-08-17: 924 теста этого каталога идут 28 минут (поднимают сервер,
    базу и ExifTool на каждый тест), и ставить маркер в каждый новый файл никто
    не будет — забудут ровно так же, как забыли исключить `archive` из дефолта.
    """
    for item in items:
        if "integration" in Path(str(item.fspath)).parts:
            item.add_marker(pytest.mark.integration)


def _exiftool() -> Path:
    """Где взять ExifTool на этой машине.

    На Windows его кладёт `scripts/fetch_exiftool.py` в `data/tools`, на debian
    он ставится пакетом и лежит в PATH. Жёсткий путь на `.exe` означал бы, что
    восемьдесят пять тестов на сервере падают не по делу, а по имени файла.
    """
    bundled = REPO_ROOT / "data" / "tools" / "exiftool" / "exiftool.exe"
    # Файл виден, а его каталог — нет: так выглядит `data/` из-под учётной записи,
    # которой он закрыт ACL (decisions, «Права на `data/`»). Фикстурам такой путь
    # не годится — они создают каталог инструмента и падали на `mkdir` всем
    # набором, — а ExifTool из PATH годится (разбор 2026-10-12).
    if bundled.is_file() and bundled.parent.is_dir():
        return bundled
    found = shutil.which("exiftool")
    return Path(found) if found else bundled


EXIFTOOL = _exiftool()


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return f'"{value}"' if isinstance(value, str) else str(value)


def write_config(path: Path, archive: Path, project_root: Path, **overrides) -> Path:
    """Пишет минимальный config.toml, указывающий на временный архив."""
    def esc(value: str | os.PathLike[str]) -> str:
        return str(value).replace("\\", "\\\\")

    storage = overrides.get("storage_root", "data")
    backup_path = overrides.get("backup_path", f"{storage}/backup")
    previews = overrides.get("previews", "")
    # Модели весят 190 МБ и в репозиторий не входят: тесту, которому они нужны,
    # проще указать на уже загруженный каталог, чем копировать его во временный.
    models = overrides.get("models", f"{storage}/models")
    geodata = overrides.get("geodata", f"{storage}/geodata")
    database = overrides.get("database", f"{storage}/catalog.sqlite3")
    cache = overrides.get("cache", f"{storage}/cache")
    exports = overrides.get("exports", f"{storage}/exports")
    reports = overrides.get("reports", f"{storage}/reports")
    logs = overrides.get("logs", f"{storage}/logs")

    text = f"""
[archive]
path = "{esc(archive)}"

[storage]
root     = "{esc(storage)}"
database = "{esc(database)}"
cache    = "{esc(cache)}"
models   = "{esc(models)}"
geodata  = "{esc(geodata)}"
exports  = "{esc(exports)}"
reports  = "{esc(reports)}"
logs     = "{esc(logs)}"
previews = "{esc(previews)}"

[backup]
path = "{esc(backup_path)}"
keep = {overrides.get("keep", 3)}

[tools]
exiftool_path = "{esc(overrides.get("exiftool", EXIFTOOL))}"

[processing]
offline     = true
io_workers  = 2
cpu_workers = 2
"""
    web = overrides.get("web")
    if web:
        text += "\n[web]\n" + "".join(f"{key} = {_toml_value(value)}\n"
                                      for key, value in web.items())
    trash_path = overrides.get("trash_path")
    if trash_path:
        text += f"""
[trash]
path      = "{esc(trash_path)}"
keep_days = {overrides.get("trash_keep_days", 90)}
batch_max = {overrides.get("trash_batch_max", 100)}
"""
    path.write_text(text, encoding="utf-8")
    return path


def make_jpeg(path: Path, *, size=(64, 48), color=(120, 90, 60),
              datetime_original: str | None = None, orientation: int | None = None,
              camera: str | None = None, gps: tuple[float, float] | None = None,
              quality: int = 90, pattern: int | None = None) -> Path:
    """Синтетический JPEG с нужными тегами. Персональные фотографии не нужны.

    `pattern` рисует детерминированный узор. Он нужен там, где проверяется
    перцептивный хеш: однотонный кадр хеша не получает вовсе, и такие тесты
    молча проверяли бы поведение «хеша нет», а не то, ради чего написаны.
    Одинаковый `pattern` даёт одинаковый хеш, разный — далёкий.
    """
    from PIL import Image, ImageDraw  # noqa: PLC0415

    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", size, color)
    if pattern is not None:
        draw = ImageDraw.Draw(image)
        for index in range(8):
            left = (pattern * 13 + index * 29) % max(size[0] - 20, 1)
            top = (pattern * 7 + index * 17) % max(size[1] - 20, 1)
            shade = (index * 30 + pattern * 11) % 256
            draw.rectangle((left, top, left + 18, top + 18),
                           fill=(shade, 255 - shade, (shade * 2) % 256))
    exif = Image.Exif()
    if orientation is not None:
        exif[0x0112] = orientation
    if camera:
        exif[0x010F] = camera
        exif[0x0110] = camera
    if datetime_original:
        exif.get_ifd(0x8769)[0x9003] = datetime_original
    if gps is not None:
        lat, lon = gps
        gps_ifd = exif.get_ifd(0x8825)
        gps_ifd[1] = "N" if lat >= 0 else "S"
        gps_ifd[2] = _to_dms(abs(lat))
        gps_ifd[3] = "E" if lon >= 0 else "W"
        gps_ifd[4] = _to_dms(abs(lon))
    image.save(path, exif=exif.tobytes(), quality=quality)
    return path


def _to_dms(value: float) -> tuple[float, float, float]:
    degrees = int(value)
    minutes_full = (value - degrees) * 60
    minutes = int(minutes_full)
    seconds = round((minutes_full - minutes) * 60, 2)
    return (float(degrees), float(minutes), float(seconds))


@pytest.fixture
def jpeg_factory():
    return make_jpeg


@pytest.fixture
def exiftool_path() -> Path:
    if not EXIFTOOL.is_file():
        pytest.skip("ExifTool не установлен: python scripts/fetch_exiftool.py")
    return EXIFTOOL


def link_dir(link: Path, target: Path) -> None:
    """Каталог-подмена: junction на Windows, символическая ссылка на Linux.

    Понятия у платформ разные, а проверяемое свойство одно — путь внутри архива
    обязан быть настоящим каталогом. Пропускать эти тесты на сервере значило бы
    не проверять там ровно то, ради чего заведён шлюз.
    """
    if os.name == "nt":
        import subprocess  # noqa: PLC0415

        done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                              capture_output=True, text=True, check=False)
        if done.returncode != 0:
            pytest.skip(f"junction создать не удалось: {done.stdout} {done.stderr}")
        return
    try:
        Path(link).symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"символическую ссылку создать не удалось: {exc}")


@pytest.fixture
def make_config():
    """Доступ к `write_config` из тестов без импортов между модулями тестов."""
    return write_config


def open_destructive(config) -> None:
    """Снимает предохранитель необратимых операций для теста.

    Корзина и запись EXIF закрыты, пока нет проверенной копии базы и отметки о
    выполненной приёмке. Тест, проверяющий саму операцию, обязан пройти этот же
    путь целиком — иначе он проверял бы поведение, недоступное в работе.
    """
    from photoorg import backup as backup_mod  # noqa: PLC0415
    from photoorg import db as db_mod  # noqa: PLC0415
    from photoorg import preflight  # noqa: PLC0415

    backup_mod.create(config.storage.database, config.backup.path,
                      keep=config.backup.keep)
    handle = db_mod.connect(config.storage.database)
    try:
        handle.execute("BEGIN IMMEDIATE")
        preflight.accept(handle, "приёмка в тесте")
        handle.commit()
    finally:
        handle.close()


@pytest.fixture
def archive_dir(tmp_path: Path) -> Path:
    """Временный «архив» — только чтение со стороны приложения."""
    archive = tmp_path / "archive"
    (archive / "2020" / "Поездка (лето) & дача").mkdir(parents=True)
    return archive


@pytest.fixture
def project(tmp_path: Path, archive_dir: Path) -> Path:
    """Временный корень проекта с pyproject.toml и config.toml."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    write_config(root / "config.toml", archive_dir, root)
    return root


@pytest.fixture
def config(project: Path):
    return config_mod.load(project / "config.toml", project_root=project)


def seed_people(config, conn, rows):
    """Записывает тестовых людей в общий справочник и проецирует в каталог."""
    from photoorg import directory, workspace

    with closing(directory.connect(workspace.of_config(config).directory)) as handle:
        handle.executemany(
            "INSERT INTO directory_people (id, name, alias, birth_year, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?)", rows)
        directory.project(handle, conn)
        handle.commit()


# --- живой сервер -----------------------------------------------------------
#
# Запросы идут через настоящий сокет, а не через `TestClient`. Это не
# перестраховка: `TestClient` подставляет заголовок `Host` сам, и проверки
# DNS-rebinding, чужого `Origin` и cross-origin POST на нём проходили бы вхолостую
# — то есть ровно те, ради которых они и написаны.

def serve(source, *, token: str | None = None, password_hash: str | None = None):
    """Поднимает интерфейс в отдельном потоке и отдаёт объект сервера.

    `token` — постоянный токен, как из `[web].token`. Без него сессия
    одноразовая, и вход идёт из адресной строки; с ним — только формой.
    `password_hash` — запись пароля, как из `[web].password_hash`: вход тоже
    только формой, но секрет в cookie не попадает вовсе.
    """
    from photoorg import web  # noqa: PLC0415 — web тянет FastAPI

    instance = web.create(source, host="127.0.0.1", port=0, token=token,
                          password_hash=password_hash)
    thread = threading.Thread(target=web.run, args=(instance,), daemon=True)
    thread.start()
    try:
        yield instance
    finally:
        web.shutdown(instance)
        thread.join(timeout=10)


class Client:
    """Минимальный клиент: cookie хранится вручную, чтобы её было видно в тесте.

    Адреса страниц архива пишутся без префикса — клиент добавляет его сам.
    Так проверки этапа 8 переезжают дословно, а адреса рабочего пространства
    (`/people`, `/static/…`) остаются как есть и видны в тесте отличием.
    """

    GLOBAL = ("/static/", "/people", "/copies", "/archives", "/tiles/", "/a/")

    def __init__(self, server, archive: str = "main", *, face_conn=None) -> None:
        self.port = server.port
        self.session = server.app.session
        self.prefix = f"/a/{archive}"
        self.cookie: str | None = None
        self.face_conn = face_conn

    def resolve(self, path: str) -> str:
        if path.startswith(self.GLOBAL) or path.startswith("/?"):
            return path
        return self.prefix + (path if path != "/" else "/")

    def request(self, method: str, path: str, *, headers=None, body=None,
                host: str | None = None, cookie: bool = True, raw: bool = False):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        head = {"Host": host or f"127.0.0.1:{self.port}"}
        if cookie and self.cookie:
            head["Cookie"] = self.cookie
        if body is not None:
            head["Content-Type"] = "application/x-www-form-urlencoded"
        head.update(headers or {})
        try:
            connection.request(method, path if raw else self.resolve(path),
                               body=body, headers=head)
            response = connection.getresponse()
            payload = response.read()
            # `response.headers` — регистронезависимое отображение. Словарь тут
            # не годится: uvicorn шлёт имена строчными, и `headers["Set-Cookie"]`
            # молча не находил бы существующий заголовок.
            return response.status, response.headers, payload
        finally:
            connection.close()

    def login(self):
        """Вход тем способом, который допустим для этого токена.

        Одноразовый принимается из адреса, постоянный — только формой: он
        переживает перезапуски и оседает в журнале прокси. Клиент выбирает сам,
        чтобы тесты не приходилось помнить об этом различии по одному.
        """
        if not self.session.ephemeral:
            return self.login_by_form()
        status, headers, _ = self.request("GET", f"/?token={self.session.token}",
                                          raw=True)
        assert status == 302, status
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        return status

    def login_by_form(self, secret: str | None = None):
        """Обмен секрета телом POST: в журнале остаётся только путь.

        `secret` называется явно там, где его неоткуда взять из сессии, —
        пароль по хэшу не восстанавливается, в том и смысл.
        """
        from photoorg.web import security  # noqa: PLC0415 — только ради имени поля

        body = urlencode({security.TOKEN_FIELD: secret or self.session.token})
        status, headers, _ = self.request(
            "POST", "/", body=body, raw=True,
            headers={"Origin": f"http://127.0.0.1:{self.port}"})
        assert status == 303, status
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        return status

    def get(self, path: str, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path: str, fields: dict, *, csrf: bool = True,
             origin: str | None = None, **kwargs):
        data = dict(fields)
        if self.face_conn is not None and "face" in data:
            # Обычные сценарии отправляют свежую форму. Явно заданный снимок
            # сохраняется дословно: тесты устаревшей вкладки подставляют его сами.
            from photoorg.faces.tasks import snapshot  # noqa: PLC0415
            def field(value):
                raw = str(value)
                if "|" in raw or not raw.isascii() or not raw.isdigit():
                    return raw
                row = self.face_conn.execute(
                    "SELECT * FROM face_detections WHERE id=?", (int(raw),)).fetchone()
                return f"{raw}|{snapshot(row)}" if row else raw
            values = data["face"]
            data["face"] = ([field(value) for value in values] if isinstance(values, list)
                            else field(values))
        if csrf:
            data["csrf"] = self.session.csrf
        headers = kwargs.pop("headers", {})
        headers.setdefault("Origin", origin or f"http://127.0.0.1:{self.port}")
        # `doseq=True` — чтобы список значений уходил повторяющимся полем, как
        # его отправляет форма с несколькими отмеченными лицами. Без него
        # список кодировался бы своим `repr`, и сервер видел бы одно поле с
        # текстом «['1', '2']».
        return self.request("POST", path,
                            body=urlencode(data, doseq=True, encoding="utf-8"),
                            headers=headers, **kwargs)
