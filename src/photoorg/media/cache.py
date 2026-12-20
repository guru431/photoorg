r"""Кэш производных изображений: имена и атомарная запись.

Имя файла составлено из id записи, сигнатуры содержимого и версии конвейера.
Каждая из трёх частей нужна: id делает имя уникальным, сигнатура меняется вместе
с содержимым (пересохранённый файл не получит чужую миниатюру), версия
конвейера отделяет результаты разных версий кода друг от друга.

Запись всегда идёт через временный файл **в том же каталоге**. Для сетевого
каталога превью это принципиально: временный файл на локальном диске превратил
бы `os.replace` в копирование через сеть и потерял бы атомарность.

Кэш целиком восстановим из БД и оригиналов, поэтому его можно удалять: ручные
метки живут в БД и от этого не страдают.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
from pathlib import Path

from .. import paths
from .decode import PIPELINE_VERSION

# Каталогов-осколков 256, по ~190 файлов на архив в 47 814 фотографий. Без
# разбиения один каталог получил бы 47 тысяч записей, а на сетевой шаре это
# заметно и при перечислении, и при создании файла.
SHARD_LENGTH = 2
SIGNATURE_LENGTH = 16

#: Виды кэша, которые складываются в контейнеры (`packstore.py`). Имена совпадают
#: с именами каталогов внутри `[storage].cache` — по ним вид и определяется.
PACKED_KINDS = ("thumbnails", "face-crops")


def cache_key(media_id: int, signature: str) -> str:
    """Относительный путь внутри кэша: `<осколок>/<id>-<сигнатура>-<версия>.jpg`."""
    short = (signature or "").strip().lower()[:SIGNATURE_LENGTH]
    if len(short) < SHARD_LENGTH:
        raise ValueError("сигнатура содержимого слишком коротка для имени в кэше")
    return f"{short[:SHARD_LENGTH]}/{media_id:08d}-{short}-{PIPELINE_VERSION}.jpg"


def path_for(root: str | os.PathLike[str], key: str) -> str:
    """Абсолютный путь в префиксной форме: кэш превью лежит на сетевой шаре.

    Отвечает только про пофайловую раскладку. У объекта, уехавшего в контейнер,
    собственного пути нет вовсе — его читает `read`.
    """
    return os.path.join(paths.extended(root), *key.split("/"))


# --- контейнеры ---------------------------------------------------------------
#
# Хранилища контейнеров живут здесь модульным словарём. Альтернатива — протащить
# их параметром через полтора десятка вызовов в восьми модулях, ни один из
# которых о хранении ничего не знает и знать не должен: этап миниатюр пишет
# миниатюру, а не выбирает раскладку.
#
# Словарь, а не одна переменная: у каждого архива рабочего пространства свой
# `[storage].cache`, свои контейнеры и свой индекс. Пока хранилище было одно на
# процесс, веб подключал только архив по умолчанию, и упакованные миниатюры и
# вырезки лиц второго архива отдавались как 404 — то есть `cache pack` ломал
# половину интерфейса (обнаружено 2026-08-09). Ключ — корень кэша: именно он
# отличает хранилища друг от друга, и именно он известен каждому вызову.

_STORES: dict[str, object] = {}


def _key(root: str | os.PathLike[str]) -> str:
    # Ключ платформенный: на Linux `/data/A` и `/data/a` — разные каталоги, и
    # общий `.lower()` отдавал бы кэшу одного архива хранилище другого.
    return paths.path_key(root)


def set_store(store) -> None:
    """Регистрирует хранилище своего корня кэша. `None` — забыть все."""
    if store is None:
        _STORES.clear()
        return
    _STORES[_key(store.cache_root)] = store


def forget_store(instance) -> None:
    key = _key(instance.cache_root)
    if _STORES.get(key) is instance:
        del _STORES[key]


def store(root: str | os.PathLike[str] | None = None):
    """Хранилище, обслуживающее корень вида кэша (`<cache>/thumbnails`).

    Без аргумента — единственное зарегистрированное. Такой вызов допустим лишь
    там, где архив заведомо один (CLI одной команды): при двух архивах угадывать
    нечего, и молчаливый выбор первого попавшегося — это ровно тот дефект,
    ради которого здесь появился словарь.
    """
    if root is not None:
        return _STORES.get(_key(Path(root).parent))
    return next(iter(_STORES.values())) if len(_STORES) == 1 else None


def kind_of(root: str | os.PathLike[str]) -> str | None:
    """Какой вид кэша лежит по этому корню, если он вообще упаковывается.

    Упаковываются миниатюры и вырезки лиц — те самые сто шестьдесят тысяч мелких
    объектов внутри `[storage].cache`. Превью не упаковываются: их дерево
    внешнее (`[storage].previews`), файлов там меньше, а сами они крупные, то
    есть та проблема, ради которой заведены контейнеры, к ним не относится.
    """
    path = Path(root)
    if path.name not in PACKED_KINDS:
        return None
    return path.name if store(root) is not None else None


def read(root: str | os.PathLike[str], key: str) -> bytes | None:
    """Содержимое объекта кэша: сперва россыпью, потом из контейнера.

    Порядок именно такой: упаковка — состояние, в которое архив переходит
    постепенно, и «часть объектов ещё россыпью» обязано работать. Обратный
    порядок означал бы серые прямоугольники на время миграции.
    """
    try:
        with open(path_for(root, key), "rb") as handle:
            return handle.read()
    except OSError:
        pass
    kind = kind_of(root)
    return store(root).read(kind, key) if kind else None


def exists(root: str | os.PathLike[str], key: str) -> bool:
    if os.path.isfile(path_for(root, key)):
        return True
    kind = kind_of(root)
    return bool(kind and store(root).has(kind, key))


def write(root: str | os.PathLike[str], key: str, data: bytes) -> int:
    """Атомарная запись. Возвращает число записанных байтов."""
    target = path_for(root, key)
    # В имени временного файла не только PID: веб пишет миниатюры из пула нитей
    # одного процесса, и два потока, вызвавшие `write` для одного ключа,
    # получали один и тот же `.tmp` — один успевал переименовать файл, который
    # второй ещё писал (FINDINGS, 2026-08-15).
    temporary = (f"{target}.{os.getpid()}.{threading.get_ident():x}"
                 f".{os.urandom(4).hex()}.tmp")
    try:
        _replace(temporary, target, data)
    except FileNotFoundError:
        # Каталог-осколок создаётся по факту промаха, а не проверкой перед каждым
        # файлом: на сетевой шаре лишний stat стоит десятки миллисекунд.
        os.makedirs(os.path.dirname(target), exist_ok=True)
        _replace(temporary, target, data)
    kind = kind_of(root)
    if kind:
        # Публикация ключа отменяет его надгробие. Ключ вырезки лица собран из
        # id файла и номера лица, поэтому повторная детекция публикует **тот же**
        # ключ: надгробие прежнего удаления, оставшись, заставило бы упаковку
        # выбросить новую, ещё нужную вырезку.
        #
        # Снимается надгробие **после** `os.replace`, а не до него. Обратный
        # порядок оставлял окно, в котором надгробия уже нет, а нового объекта
        # ещё нет: обрыв в этом окне (или параллельная упаковка, успевшая
        # прочитать прежние байты) публиковал в контейнер вырезку, которую
        # человек велел стереть (FINDINGS, 2026-08-30). Зеркальное окно — файл
        # уже есть, надгробие ещё стоит — закрывает `pack_loose`: он сверяет
        # время файла с временем надгробия и свежий не удаляет.
        store(root).untomb(kind, key)
    return len(data)


def remove(root: str | os.PathLike[str], key: str) -> bool:
    removed = False
    try:
        os.remove(path_for(root, key))
        removed = True
    except FileNotFoundError:
        pass
    kind = kind_of(root)
    if kind and store(root).drop(kind, key):
        # Из контейнера объект не вырезается: удаляется строка индекса, и он
        # становится недостижим. Место возвращает компактирование — иначе одна
        # удалённая миниатюра стоила бы перезаписи гигабайта.
        removed = True
    return removed


def _replace(temporary: str, target: str, data: bytes) -> None:
    try:
        with open(temporary, "wb") as handle:
            handle.write(data)
        os.replace(temporary, target)
    except Exception:
        # Оборванная запись не должна оставить ни частичного `.tmp`, ни
        # полуфайла на месте прежней целой миниатюры.
        try:
            os.remove(temporary)
        except OSError:
            pass
        raise


# --- очередь удалений ---------------------------------------------------------
#
# Удаление производного объекта состоит из двух шагов в разных хранилищах: ссылка
# исчезает в базе каталога, байты — на шаре и в индексе контейнеров. Атомарным
# это сочетание не бывает, поэтому порядок задан жёстко: сперва в той же
# транзакции, что снимает ссылку, заводится строка очереди, и только потом,
# после коммита, удаляются байты. Обрыв между шагами оставляет строку очереди —
# то есть задачу, которую кто-то доделает, — а не безымянную биометрию на диске
# (FINDINGS, 2026-08-12).

KIND_THUMBNAILS = "thumbnails"
KIND_FACE_CROPS = "face-crops"
KIND_EMBEDDINGS = "embeddings"
KIND_PREVIEWS = "previews"


class CacheBlind(Exception):
    """Объект мог остаться в контейнере, а проверить это процессу нечем."""


def root_of_kind(cache: Path, kind: str) -> Path:
    if kind == KIND_FACE_CROPS:
        return face_crops_root(cache)
    if kind == KIND_THUMBNAILS:
        return thumbnails_root(cache)
    if kind == KIND_EMBEDDINGS:
        return embeddings_root(cache)
    raise ValueError(f"неизвестный вид кэша: {kind}")


def enqueue_deletion(conn, kind: str, key: str, *, reason: str) -> None:
    """Ставит объект в очередь на удаление. Вызывается **внутри** транзакции."""
    if not key:
        return
    from ..db import utcnow  # noqa: PLC0415 — единый формат времени проекта

    conn.execute(
        "INSERT INTO cache_deletions (kind, cache_key, reason, requested_at) "
        "VALUES (?,?,?,?) ON CONFLICT(kind, cache_key) DO UPDATE SET "
        "reason = excluded.reason, requested_at = excluded.requested_at",
        (kind, key, reason, utcnow()))


def cancel_deletion(conn, kind: str, key: str) -> None:
    conn.execute("DELETE FROM cache_deletions WHERE kind = ? AND cache_key = ?", (kind, key))


def preview_deletion_key(root, key: str) -> str:
    # Переезд каталога не даёт задаче на удаление права менять другой каталог.
    fingerprint = hashlib.sha256(paths.path_key(root).encode()).hexdigest()
    return f"{fingerprint}/{key}"


def pending_deletions(conn) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM cache_deletions").fetchone()
    return int(row["n"] if row is not None else 0)


def blind_kinds(cache_root: Path, kinds: set[str]) -> dict[str, str]:
    """Виды, чьи контейнеры на месте, а хранилище к процессу не подключено.

    Это состояние выглядит как «объект не упакован» и молча закрывает строку
    очереди: `kind_of` отвечает `None` и когда вид не упаковывается вовсе, и
    когда `attach` вернул `None` — например, веб запущен до первого
    `cache pack build`, а упаковали уже после. Вырезка при этом остаётся
    достижимой в контейнере, а единственная задача на её удаление уничтожается
    — ровно та потеря, ради которой очередь и заведена (FINDINGS, 2026-08-30).
    """
    from . import packstore  # noqa: PLC0415 — обратная сторона той же пары

    root = packstore.packs_root(cache_root)
    blind: dict[str, str] = {}
    names = None
    for kind in kinds:
        try:
            target = root_of_kind(cache_root, kind)
        except ValueError:
            continue
        if target.name not in PACKED_KINDS or store(target) is not None:
            continue
        if names is None:
            try:
                with os.scandir(paths.extended(root)) as items:
                    names = [item.name for item in items]
            except FileNotFoundError:
                return blind
        if any(name.startswith(f"{target.name}-") and name.endswith(".pack") for name in names):
            blind[kind] = (
                f"контейнеры вида {target.name} есть в {root}, но хранилище к "
                "процессу не подключено: объект мог остаться в контейнере. "
                "Повторите свод после photoorg cache pack build")
    return blind


def _queued_target(cache_root, previews_root, kind: str, key: str):
    if kind != KIND_PREVIEWS:
        return root_of_kind(cache_root, kind), key
    _, _, object_key = key.partition("/")
    if not previews_root or preview_deletion_key(previews_root, object_key) != key:
        raise CacheBlind("изменился путь каталога превью; восстановите конфигурацию")
    if not os.path.isdir(paths.extended(previews_root)):
        raise CacheBlind("каталог превью недоступен; повторите после подключения")
    return previews_root, object_key


def _live_reference(conn, kind: str, key: str) -> bool:
    if kind in (KIND_THUMBNAILS, KIND_PREVIEWS):
        return conn.execute(
            "SELECT 1 FROM media_derivatives d JOIN media_files f ON f.id = d.media_id "
            "WHERE d.cache_key = ? AND (f.state <> 'deleted' OR EXISTS "
            "(SELECT 1 FROM trash_items t WHERE t.media_id = f.id AND t.status = 'moved'))",
            (key,)).fetchone() is not None
    if kind == KIND_FACE_CROPS:
        return conn.execute("SELECT 1 FROM face_detections WHERE crop_key = ?", (key,)
                            ).fetchone() is not None
    return False


def sweep_deletions(conn, cache_root: Path, *, previews_root=None, limit: int | None = None) -> dict:
    """Доводит до конца отложенные удаления. Возвращает счётчики.

    Строка закрывается только после того, как объекта нет ни россыпью, ни в
    индексе контейнеров. Неудача не теряется: у строки растёт `attempts`, и
    следующий проход попробует снова.
    """
    from ..db import utcnow  # noqa: PLC0415

    query = "SELECT id, kind FROM cache_deletions ORDER BY id"
    if limit:
        query += f" LIMIT {int(limit)}"
    rows = [dict(row) for row in conn.execute(query)]
    done = failed = 0
    blind = blind_kinds(cache_root, {row["kind"] for row in rows}) if rows else {}
    for item in rows:
        # Публикация держит тот же пишущий замок до появления новой ссылки.
        # Уже прочитанному заданию нельзя доверять после захвата транзакции.
        # У матрицы нет живой ссылки в каталоге, а её намерение должно
        # переживать независимую проверку и удаление вне транзакции.
        if item["kind"] != KIND_EMBEDDINGS:
            conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM cache_deletions WHERE id = ?",
                               (item["id"],)).fetchone()
            if row is None:
                conn.commit()
                continue
            if row["kind"] in blind:
                raise CacheBlind(blind[row["kind"]])
            root, key = _queued_target(cache_root, previews_root, row["kind"], row["cache_key"])
            if not _live_reference(conn, row["kind"], key):
                if row["kind"] == KIND_PREVIEWS:
                    try:
                        os.remove(path_for(root, key))
                    except FileNotFoundError:
                        if not os.path.isdir(paths.extended(root)):
                            raise CacheBlind("каталог превью стал недоступен") from None
                else:
                    remove(root, key)
        except (OSError, ValueError, sqlite3.Error, CacheBlind) as exc:
            # `sqlite3.Error` — про индекс контейнеров: он открыт отдельным
            # соединением, и его `OperationalError` («database is locked» на
            # долгой упаковке) прежде проходил мимо этого `except` и ронял
            # свод очереди целиком.
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE cache_deletions SET attempts = attempts + 1, "
                         "last_error = ? WHERE id = ?", (str(exc), item["id"]))
            conn.commit()
            failed += 1
            continue
        except BaseException:
            conn.rollback()
            raise
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM cache_deletions WHERE id = ?", (item["id"],))
        conn.commit()
        done += 1
    if failed:
        # Молчать нельзя: неудавшееся удаление — это оставшаяся на диске копия
        # биометрии, а не отложенная уборка.
        import logging  # noqa: PLC0415

        from .. import logging as applog  # noqa: PLC0415

        applog.event(applog.get("cache"), logging.WARNING,
                     "cache deletions failed", failed=failed, done=done,
                     at=utcnow())
    return {"done": done, "failed": failed, "pending": pending_deletions(conn)}


def thumbnails_root(cache: Path) -> Path:
    return Path(cache) / "thumbnails"


def face_crops_root(cache: Path) -> Path:
    return Path(cache) / "face-crops"


def embeddings_root(cache: Path) -> Path:
    """Матрица эмбеддингов на диске (`faces/embcache.py`).

    Путь объявлен здесь, рядом с остальными корнями кэша, чтобы `purge` и
    `privacy audit` знали о нём, не втягивая NumPy ради одной строки.
    """
    return Path(cache) / "embeddings"


def face_crop_key(media_id: int, ordinal: int, version: str) -> str:
    """Имя вырезки лица. Осколок — по id файла: сигнатуры содержимого тут нет,
    зато есть порядковый номер лица, и пара (файл, номер) уже уникальна."""
    return f"{media_id % 256:02x}/{media_id:08d}-{ordinal:02d}-{version}.jpg"
