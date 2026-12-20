r"""Тайлы карты через свой прокси с дисковым кэшем (этап 3 дашборда).

Браузер за тайлами в OSM не ходит. Ходит приложение, и только оно:

* **политика одного источника остаётся целой.** `img-src` в CSP — это по-прежнему
  ровно `'self' data:`, стороннего хоста в заголовке нет. Разрешить `img-src
  https://tile.openstreetmap.org` было бы проще на одну строку и означало бы, что
  любая страница интерфейса может грузить картинки с внешнего адреса;
* **утечка координат ограничена первым просмотром и счётна.** Из кэша тайл
  отдаётся без обращения наружу, поэтому повторный просмотр той же области не
  сообщает никому ничего. Сколько областей уже уехало в лог чужого сервера —
  видно по числу файлов в кэше, а не по догадке;
* **usage policy OSM выполнима.** Свой User-Agent, отсутствие массовой загрузки
  (тайлы берутся только под открытый экран) и кэш вместо повторных запросов —
  это ровно то, чего она требует.

Выключатель один: `[map].tiles`. `"none"` (по умолчанию) означает, что этой
функции нет вовсе — маршрут отвечает 404, а карта рисует точки на пустом фоне.
`[processing].offline` тут ни при чём: он описывает конвейер обработки и нигде
не управляет поведением, а обещание «единственный исходящий вызов приложения»
обязано иметь собственный явный переключатель, а не зависеть от чужого.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

# Дальше 19-го зума OSM тайлов не отдаёт, а координаты `x`/`y` за пределами
# `2**z` не существуют. Проверка нужна не только от бессмыслицы: `z`, `x` и `y`
# идут в путь файла кэша, и диапазон — это то, что делает их безопасными там.
MAX_ZOOM = 19

# Тайл 256×256 в PNG весит килобайты. Мегабайт — это уже не тайл, и читать его
# целиком в память, чтобы потом выяснить это, незачем.
MAX_TILE_BYTES = 1 << 20

NETWORK_TIMEOUT_S = 10.0

# Usage policy OSM требует User-Agent, по которому приложение опознаётся.
# Безымянный клиент блокируется, и правильно делает.
USER_AGENT = "photoorg/1.0 (local personal photo archive; single user)"

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

SOURCE_CACHE = "cache"
SOURCE_NETWORK = "network"


class TileError(Exception):
    """Тайл не получен. Текст уходит в журнал и в код ответа, не в трассировку."""


class TileMissing(TileError):
    """Тайла нет и не будет: выключены тайлы, нет такой клетки, нет в пакете.

    Отдельный класс нужен маршруту: это 404, а не 502. Прежде код ответа
    выбирался по режиму карты, и при `tiles = "osm"` запрос `/tiles/99/0/0.png`
    отвечал «сервер недоступен», хотя до сервера дело не доходило.
    """


def valid(z: int, x: int, y: int) -> bool:
    if not 0 <= z <= MAX_ZOOM:
        return False
    limit = 1 << z
    return 0 <= x < limit and 0 <= y < limit


def cache_path(root: Path, z: int, x: int, y: int) -> Path:
    return Path(root) / str(z) / str(x) / f"{y}.png"


def cached(root: Path, z: int, x: int, y: int) -> bytes | None:
    try:
        return cache_path(root, z, x, y).read_bytes()
    except OSError:
        return None


def _stored(path: Path) -> bool:
    """Готовый тайл уже лежит на месте — значит, запись выиграл кто-то другой."""
    try:
        with path.open("rb") as handle:
            return handle.read(len(PNG_MAGIC)) == PNG_MAGIC
    except OSError:
        return False


def _store(path: Path, data: bytes) -> None:
    """Кладёт тайл в кэш через временный файл.

    Прямая запись оставила бы после сбоя обрезанный PNG, который потом читался
    бы как готовый: кэш не проверяет содержимое при чтении, он для этого и есть.

    Имя временного файла уникально в пределах потока, а не только процесса.
    Обработчики FastAPI синхронные и выполняются в пуле потоков, поэтому две
    вкладки, открывшие один непрогретый участок карты, приходят сюда
    одновременно с одним и тем же ключом кэша: на общем `.part` один поток
    переименовывал файл, а второй падал с `PermissionError`, и отказ уходил в
    500 вместо готового тайла.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.part")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    except OSError:
        temporary.unlink(missing_ok=True)
        # Windows отказывает в замене файла, открытого на чтение соседним
        # запросом. Тайл при этом на месте и валиден — это выигрыш другого
        # потока, а не потеря: свой байт-в-байт такой же.
        if _stored(path):
            return
        raise


def fetch(url_template: str, z: int, x: int, y: int) -> bytes:
    """Один тайл из сети. Единственное исходящее соединение приложения."""
    import httpx  # noqa: PLC0415 — веб-стек не нужен командам обработки

    url = url_template.format(z=z, x=x, y=y)
    # Тело читается порциями и бросается, как только перерастёт предел: прежнее
    # `response.content` забирало в память процесса веба всё, что прислал
    # сервер, и лишь потом сверяло размер (FINDINGS, 2026-10-17).
    data = bytearray()
    try:
        with httpx.stream("GET", url, timeout=NETWORK_TIMEOUT_S,
                          follow_redirects=False,
                          headers={"User-Agent": USER_AGENT}) as response:
            if response.status_code != 200:
                raise TileError(f"тайл-сервер ответил {response.status_code}")
            for chunk in response.iter_bytes():
                data += chunk
                if len(data) > MAX_TILE_BYTES:
                    raise TileError(f"ответ больше {MAX_TILE_BYTES} байт — это не тайл")
    except httpx.HTTPError as exc:
        raise TileError(f"тайл-сервер недоступен: {exc}") from exc

    data = bytes(data)
    if not data.startswith(PNG_MAGIC):
        # Содержимое проверяется по сигнатуре, а не по Content-Type: заголовок
        # пишет отвечающая сторона, и страница ошибки с типом image/png уехала
        # бы в кэш как тайл и осталась бы там навсегда.
        raise TileError("ответ не является PNG")
    return data


def load(map_config, z: int, x: int, y: int, *, pack=None) -> tuple[bytes, str]:
    """Тайл: сперва офлайн-пакет, затем кэш, и лишь потом сеть.

    Возвращает данные и то, откуда они пришли: без этого «утечка ограничена
    первым просмотром» осталось бы утверждением, которое нечем проверить.
    Порядок именно такой — пакет собран человеком осознанно, и подложка из него
    не сообщает никому ничего; сеть остаётся последней и только при
    `tiles = "osm"`.
    """
    if not map_config.enabled:
        raise TileMissing("тайлы выключены: [map].tiles = \"none\"")
    if not valid(z, x, y):
        raise TileMissing(f"нет тайла {z}/{x}/{y}")

    if pack is not None:
        from .tilepack import SOURCE_PACK  # noqa: PLC0415 — только ради имени

        data = pack.get(z, x, y)
        if data is not None:
            return data, SOURCE_PACK

    if not map_config.online:
        raise TileMissing(
            f"тайла {z}/{x}/{y} нет в офлайн-пакете, а сетевой источник "
            "выключен: [map].tiles = \"pack\"")

    root = map_config.cache
    if root is None:
        # Недостижимо при работающем `config.validate`, но проверка стоит здесь,
        # а не в комментарии: без кэша каждый просмотр уходил бы в сеть заново.
        raise TileError("[map].cache не задан")

    data = cached(root, z, x, y)
    if data is not None:
        return data, SOURCE_CACHE

    data = fetch(map_config.url, z, x, y)
    _store(cache_path(root, z, x, y), data)
    return data, SOURCE_NETWORK


def stats(root: Path | None) -> dict:
    """Сколько областей уже уехало наружу: число тайлов в кэше и их объём."""
    if root is None or not Path(root).is_dir():
        return {"tiles": 0, "bytes": 0}
    count = 0
    total = 0
    for path in Path(root).rglob("*.png"):
        try:
            total += path.stat().st_size
        except OSError:
            continue
        count += 1
    return {"tiles": count, "bytes": total}
