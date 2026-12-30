r"""Удаление производных данных (этап 11, раздел 2.5 плана).

Производные восстановимы: миниатюры, превью и вырезки лиц пересчитываются из
оригиналов, ручные решения живут в базе и от очистки не страдают. Но две вещи
делают эту команду не «очисткой кэша»:

* **вырезка лица и эмбеддинг — биометрия, а не кэш.** Из эмбеддинга частично
  восстановимо изображение лица, поэтому их удаление предусмотрено отдельно и
  называется своим именем;

* **часть производных лежит не на этой машине.** Превью хранятся на сетевом
  каталоге `PhotoPreview`, и они не покрываются ни BitLocker рабочей станции, ни
  подготовкой к передаче устройства. Недоступность этого каталога — **отказ**
  команды, а не молчаливый пропуск: иначе превью удалённой фотографии осталось
  бы на сервере навсегда, а человек считал бы, что всё вычищено.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from . import db, paths
from .config import ConfigError, check_cleanup_target
from .media import cache, packstore
from .review import ReviewError, audit


class PurgeError(ReviewError):
    """Очистка невозможна выполнить полностью: команда отказывается, а не частично чистит."""


@dataclass
class PurgeResult:
    scope: str
    dry_run: bool
    requested: int = 0
    thumbnails: int = 0
    previews: int = 0
    face_crops: int = 0
    packed_files: int = 0
    packed_objects: int = 0
    packed_bytes: int = 0
    #: Матрица эмбеддингов на диске. Производная — пересобирается из базы за
    #: минуты, — но содержимое биометрическое, и место хранения своё.
    embedding_cache: int = 0
    derivative_rows: int = 0
    faces: int = 0
    embeddings: int = 0
    #: Кэш прототипов справочника. Производная, но биометрическая: вектор
    #: чужого архива — такой же эмбеддинг, и он уходит вместе с остальными.
    cached_prototypes: int = 0
    geo_points: int = 0
    geo_candidates: int = 0
    geo_undo: int = 0
    memberships: int = 0
    quality_rows: int = 0
    media: int = 0
    external: list = field(default_factory=list)
    #: Пути, которые команда не смогла удалить, и причина по каждому. Пока
    #: список непуст, очистка не выполнена — сколько бы файлов ни исчезло.
    failed: list = field(default_factory=list)
    #: Только намерения этого результата: файлы трогает finalize после коммита.
    _embedding_deletions: list[str] = field(default_factory=list, repr=False)
    _all_batch: str | None = field(default=None, repr=False)
    _all_trees: list[tuple[str, Path | str]] = field(default_factory=list, repr=False)
    _all_embeddings: bool = field(default=False, repr=False)
    _all_protected: tuple = field(default=(), repr=False)

    @property
    def removed(self) -> int:
        return (self.thumbnails + self.previews + self.face_crops
                + self.embedding_cache + self.packed_files)

    def as_dict(self) -> dict:
        data = {key: value for key, value in self.__dict__.items()
                if key not in ("external", "failed") and not key.startswith("_")}
        data["failed"] = len(self.failed)
        return data


def preview_root_check(config) -> str | None:
    """Сетевой каталог превью, проверенный на доступность.

    Настроен, но недоступен — это отказ. Не настроен вовсе — превью и не
    создавались, чистить нечего.
    """
    root = config.storage.previews
    if not root:
        return None
    if not os.path.isdir(paths.extended(root)):
        raise PurgeError(
            f"Каталог превью недоступен: {root}. Там лежат уменьшенные копии "
            "личных фотографий, и пропустить его молча нельзя — иначе превью "
            "останутся на сервере навсегда. Подключите каталог и повторите.")
    return root


@dataclass
class TreeOutcome:
    """Итог удаления одного дерева кэша: запрошено, удалено, не удалено.

    Три числа разделены намеренно. Отчёт «удалено N», посчитанный до операции,
    ничего не доказывает: `Access denied`, блокировка антивирусом или обрыв SMB
    оставляют файлы на месте, а человек уже считает архив вычищенным.
    """
    requested: int = 0
    removed: int = 0
    failed: list = field(default_factory=list)


def remove_file(target: str) -> str | None:
    """Удаляет файл и подтверждает отсутствие. Возвращает причину отказа или None."""
    try:
        os.remove(target)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return str(exc)
    if os.path.exists(target):
        return "файл остался на месте после успешного удаления"
    return None


def _remove_key(root, key: str, result: PurgeResult) -> int:
    """Удаление одного объекта кэша по ключу с подтверждением.

    Объект бывает и россыпью, и в контейнере, и одновременно в обоих — упаковка
    идёт постепенно. Из контейнера он не вырезается: убирается строка индекса, и
    место возвращает компактирование.
    """
    removed = 0
    target = cache.path_for(root, key)
    if os.path.exists(target):
        reason = remove_file(target)
        if reason is not None:
            result.requested += 1
            result.failed.append((target, reason))
            return 0
        removed = 1

    kind = cache.kind_of(root)
    if kind and cache.store(root).drop(kind, key):
        removed = 1
    result.requested += removed
    return removed


def walk_tree(root, failed: list):
    """Обходит дерево и явно сообщает о путях, которые не удалось проверить."""
    base = paths.extended(root)
    try:
        if not stat.S_ISDIR(os.stat(base).st_mode):
            failed.append((str(root), "ожидался каталог"))
            return
    except FileNotFoundError:
        return
    except OSError as exc:
        failed.append((str(root), str(exc)))
        return

    def onerror(exc: OSError) -> None:
        failed.append((exc.filename or str(root), str(exc)))

    for directory, subdirs, files in os.walk(base, onerror=onerror):
        # Junction в Windows может быть каталогом для os.walk даже с
        # followlinks=False. Оба вида ссылок требуют отдельного разбора.
        for name in subdirs[:]:
            child = os.path.join(directory, name)
            try:
                info = os.lstat(child)
            except OSError as exc:
                onerror(exc)
                subdirs.remove(name)
                continue
            if (stat.S_ISLNK(info.st_mode)
                    or os.path.isjunction(child)
                    or paths.is_mount_point(child)):
                failed.append((child, "ссылка на каталог или точка монтирования"))
                subdirs.remove(name)
        yield directory, files


def clear_tree(root, dry_run: bool, *, exclude: frozenset[str] = frozenset()) -> TreeOutcome:
    """Полное удаление содержимого каталога кэша. Сам каталог остаётся.

    Без `ignore_errors`: неудача удаления должна быть видна поимённо, иначе
    команда выдаёт свидетельство очистки, которого не получала.
    """
    outcome = TreeOutcome()
    base = paths.extended(root)
    directories: list[str] = []
    for directory, files in walk_tree(root, outcome.failed):
        if directory != base:
            directories.append(directory)
        for name in files:
            target = os.path.join(directory, name)
            if exclude and paths.path_key(target) in exclude:
                continue
            outcome.requested += 1
            if dry_run:
                continue
            reason = remove_file(target)
            if reason is None:
                outcome.removed += 1
            else:
                outcome.failed.append((target, reason))

    if not dry_run:
        # Пустые каталоги-осколки убираются последними и молча: их имена — это
        # префиксы хешей, персональных данных в них нет.
        for directory in sorted(directories, key=len, reverse=True):
            try:
                os.rmdir(directory)
            except OSError:
                pass
    return outcome


def _queue_embedding_cache(config, conn, result: PurgeResult, *,
                           include_current: bool = False) -> None:
    """Запоминает матрицы в той же транзакции, которая снимает строки лиц."""
    root = cache.embeddings_root(config.storage.cache)
    keys = {row["cache_key"] for row in conn.execute(
        "SELECT cache_key FROM cache_deletions WHERE kind = ?",
        (cache.KIND_EMBEDDINGS,))}
    if include_current:
        def failed_walk(exc):
            if not isinstance(exc, FileNotFoundError):
                # Без перечня нельзя записать повторяемые ключи. Отказываем
                # всю транзакцию, сохраняя строки лиц для следующей попытки.
                raise PurgeError(
                    f"не удалось прочитать кэш эмбеддингов {root}: {exc}. "
                    "Проверьте доступ и повторите очистку") from exc

        for directory, _, files in os.walk(paths.extended(root), onerror=failed_walk):
            for name in files:
                keys.add(os.path.relpath(os.path.join(directory, name),
                                         paths.extended(root)).replace("\\", "/"))
    for key in sorted(keys):
        result.requested += 1
        if result.dry_run:
            result.embedding_cache += 1
            continue
        cache.enqueue_deletion(conn, cache.KIND_EMBEDDINGS, key, reason="purge")
        result._embedding_deletions.append(key)


def finalize(config, conn, result: PurgeResult) -> None:
    """Исполняет подтверждённые намерения и дополняет исходный результат.

    Чужую транзакцию завершать нельзя: её откат должен сохранить и матрицу.
    Поэтому вызывающая сторона сначала коммитит deleted/everything, затем
    зовёт finalize, пока ещё держит catalog.lock.
    """
    if result.dry_run:
        return
    if conn.in_transaction:
        raise PurgeError("сначала завершите транзакцию очистки, затем вызовите finalize")
    root = cache.embeddings_root(config.storage.cache)
    for key in result._embedding_deletions:
        if conn.execute("SELECT 1 FROM cache_deletions WHERE kind = ? AND cache_key = ?",
                        (cache.KIND_EMBEDDINGS, key)).fetchone() is None:
            # Вызвавшая сторона могла откатить намерение или другой свод уже
            # закрыл его. Без строки очереди удалять файл права нет.
            continue
        target = cache.path_for(root, key)
        reason = remove_file(target)
        conn.execute("BEGIN IMMEDIATE")
        if reason is not None:
            result.failed.append((target, reason))
            conn.execute("UPDATE cache_deletions SET attempts = attempts + 1, "
                         "last_error = ? WHERE kind = ? AND cache_key = ?",
                         (reason, cache.KIND_EMBEDDINGS, key))
            conn.commit()
            continue
        result.embedding_cache += 1
        conn.execute("DELETE FROM cache_deletions WHERE kind = ? AND cache_key = ?",
                     (cache.KIND_EMBEDDINGS, key))
        conn.commit()
    result._embedding_deletions.clear()
    if result._all_batch:
        _finalize_everything(config, conn, result)


# Файл, лежащий в корзине, помечен `deleted`, но исчез не навсегда: пока пакет
# восстановим, миниатюра и превью обязаны быть восстановимы вместе с ним. Иначе
# возврат из корзины давал бы кадр без единой производной, и «обратимо»
# означало бы «обратимо наполовину». Производные таких файлов чистит
# `trash purge` — тогда, когда возвращать уже нечего.
#
# Берутся только кадры, у которых ещё есть что удалять. Строки `media_files` не
# удаляются никогда, и без этого условия каждый запуск заново проходил все
# кадры, когда-либо ушедшие в `deleted`: отчёт насчитывал их как обработанные, а
# матрица эмбеддингов на диске стиралась, хотя ни одного вектора не удалено, и
# пересобиралась при следующем обращении к лицам (2026-10-25). Перечень таблиц —
# тот же, что у удаления ниже; кадр, чью очистку заблокировал отказ удаления,
# сохраняет свои строки и попадает сюда снова.
DELETED_QUERY = """
SELECT f.id, md.cache_key
FROM media_files f
LEFT JOIN media_derivatives md ON md.media_id = f.id
WHERE f.state = 'deleted'
  AND NOT EXISTS (SELECT 1 FROM trash_items t
                   WHERE t.media_id = f.id AND t.status = 'moved')
  AND (md.media_id IS NOT NULL
       OR EXISTS (SELECT 1 FROM face_detections d WHERE d.media_id = f.id)
       OR EXISTS (SELECT 1 FROM geo_points g WHERE g.media_id = f.id)
       OR EXISTS (SELECT 1 FROM geo_candidates g WHERE g.media_id = f.id)
       OR EXISTS (SELECT 1 FROM geo_place_undo u WHERE u.media_id = f.id)
       OR EXISTS (SELECT 1 FROM place_memberships p WHERE p.media_id = f.id)
       OR EXISTS (SELECT 1 FROM quality_results q WHERE q.media_id = f.id)
       OR EXISTS (SELECT 1 FROM quality_face_results r WHERE r.media_id = f.id))
"""

#: Порция IN-списка — та же, что в `review.py`. Без `media_ids` очистка берёт
#: все кадры, когда-либо ушедшие в `deleted`, а строки `media_files` не
#: удаляются никогда: переименование крупной папки одним махом даёт десятки
#: тысяч таких id, а предел переменных SQLite в сборке Python для Windows —
#: 32 766 (`getlimit`, 2026-10-25). Выше него `purge derived --deleted` падал
#: `too many SQL variables` (ревью 2026-10-25).
CHUNK = 400


def _chunks(ids: list[int]):
    """Порции id вместе с готовой строкой плейсхолдеров к каждой."""
    for start in range(0, len(ids), CHUNK):
        chunk = ids[start:start + CHUNK]
        yield chunk, ",".join("?" * len(chunk))


def deleted(config, conn, *, dry_run: bool = False,
            media_ids: list[int] | None = None, protected_roots=None) -> PurgeResult:
    """Удаляет производные файлов, которых больше нет в архиве.

    Запись в `media_files` остаётся: без неё счётчики «было / стало» перестают
    сходиться, а факт существования фотографии исчезает из истории. Остаются
    идентификатор, контрольная сумма и дата — ни пикселей, ни биометрии.

    Эмбеддинги и детекции удаляются всегда, переключателя нет: раздел 2.5 плана
    требует, чтобы удаление оригинала удаляло и биометрию. Параметр
    `embeddings`, который никто не передавал, вёл в ветку, где вырезки уходили
    с диска, а `crop_key` оставался ссылкой в пустоту (FINDINGS, 2026-10-17).

    `media_ids` сужает очистку до конкретных кадров: этим пользуется
    `trash purge`, которому нужны производные своего пакета, а не всего, что
    когда-либо исчезало из архива.

    Матрицы здесь только ставятся в очередь: после коммита вызывающая сторона
    обязана вызвать `finalize`, чтобы удалить файлы и получить полный итог.
    """
    result = PurgeResult(scope="deleted", dry_run=dry_run)
    preview_root = preview_root_check(config)
    thumbnails = cache.thumbnails_root(config.storage.cache)
    crops = cache.face_crops_root(config.storage.cache)
    _check_targets(config, (("thumbnails", thumbnails), ("face_crops", crops),
                            ("previews", preview_root)), protected_roots)

    query, parameters = DELETED_QUERY, ()
    if media_ids is not None:
        if not media_ids:
            return result
        # Порции здесь не нужны: `media_ids` передаёт только `trash purge` —
        # кадры одного пакета, а пакет собирается из выбора в вебе, который
        # режется до 5 000 (FINDINGS-archive, 2026-10-12).
        query += f" AND f.id IN ({','.join('?' * len(media_ids))})"
        parameters = tuple(media_ids)
    rows = [dict(row) for row in conn.execute(query, parameters)]
    result.media = len(rows)
    if not rows:
        _queue_embedding_cache(config, conn, result)
        return result

    ids = [row["id"] for row in rows]
    crop_rows = [(row["media_id"], row["crop_key"])
                 for chunk, marks in _chunks(ids)
                 for row in conn.execute(
                     "SELECT media_id, crop_key FROM face_detections WHERE media_id "
                     f"IN ({marks}) AND crop_key IS NOT NULL", chunk)]
    try:
        blind = cache.blind_kinds(config.storage.cache, {cache.KIND_THUMBNAILS,
                                                        cache.KIND_FACE_CROPS})
    except OSError as exc:
        raise PurgeError(f"не удалось проверить контейнеры: {exc}") from exc
    if blind:
        raise PurgeError("; ".join(blind.values()))

    # Файл, производные которого удалить не удалось, из очистки БД исключается:
    # запись в БД — единственное, по чему остаток потом можно найти.
    blocked: set[int] = set()

    for row in rows:
        if not row["cache_key"]:
            continue
        if dry_run:
            hit = cache.exists(thumbnails, row["cache_key"])
            result.requested += 1 if hit else 0
            result.thumbnails += 1 if hit else 0
            # То же условие, что у настоящего прогона ниже: файл на месте. Сверка
            # с `preview_state = 'done'` прятала из предпросмотра превью,
            # которое прогон всё равно удалит (FINDINGS, 2026-10-17).
            if preview_root:
                hit = cache.exists(preview_root, row["cache_key"])
                result.requested += 1 if hit else 0
                result.previews += 1 if hit else 0
            continue
        before = len(result.failed)
        result.thumbnails += _remove_key(thumbnails, row["cache_key"], result)
        if preview_root:
            result.previews += _remove_key(preview_root, row["cache_key"], result)
        if len(result.failed) > before:
            blocked.add(row["id"])

    cleared: list[tuple[int, str]] = []
    for media_id, key in crop_rows:
        if dry_run:
            hit = cache.exists(crops, key)
            result.requested += 1 if hit else 0
            result.face_crops += 1 if hit else 0
            continue
        before = len(result.failed)
        result.face_crops += _remove_key(crops, key, result)
        if len(result.failed) > before:
            blocked.add(media_id)
        else:
            cleared.append((media_id, key))

    if dry_run:
        result.derivative_rows = _count(conn, "media_derivatives", ids)
        result.faces = _count(conn, "face_detections", ids)
        result.embeddings = sum(conn.execute(
            "SELECT COUNT(*) FROM face_embeddings e JOIN face_detections d "
            f"ON d.id = e.face_id WHERE d.media_id IN ({marks})",
            chunk).fetchone()[0] for chunk, marks in _chunks(ids))
        result.geo_points = _count(conn, "geo_points", ids)
        result.geo_candidates = _count(conn, "geo_candidates", ids)
        result.geo_undo = _count(conn, "geo_place_undo", ids)
        result.memberships = _count(conn, "place_memberships", ids)
        result.quality_rows = (_count(conn, "quality_results", ids)
                               + _count(conn, "quality_face_results", ids))
        _queue_embedding_cache(config, conn, result,
                               include_current=bool(result.embeddings))
        return result

    # Вырезку заблокированного кадра не возвращают: это биометрия, и раз файл
    # стёрт — тем лучше. Но строка детекции у такого кадра остаётся до
    # следующего прогона, и её `crop_key` указывал на удалённый файл (ревью
    # 2026-10-26). Ссылка снимается ровно у тех вырезок, что действительно
    # ушли с диска.
    for media_id, key in cleared:
        if media_id in blocked:
            conn.execute("UPDATE face_detections SET crop_key = NULL "
                         "WHERE media_id = ? AND crop_key = ?", (media_id, key))

    ids = [value for value in ids if value not in blocked]
    if not ids:
        _queue_embedding_cache(config, conn, result)
        return result

    for chunk, placeholders in _chunks(ids):
        result.derivative_rows += conn.execute(
            f"DELETE FROM media_derivatives WHERE media_id IN ({placeholders})",
            chunk).rowcount
        result.geo_points += conn.execute(
            f"DELETE FROM geo_points WHERE media_id IN ({placeholders})",
            chunk).rowcount
        result.geo_candidates += conn.execute(
            f"DELETE FROM geo_candidates WHERE media_id IN ({placeholders})",
            chunk).rowcount
        result.geo_undo += conn.execute(
            f"DELETE FROM geo_place_undo WHERE media_id IN ({placeholders})",
            chunk).rowcount
        result.memberships += conn.execute(
            f"DELETE FROM place_memberships WHERE media_id IN ({placeholders})",
            chunk).rowcount
        result.quality_rows += conn.execute(
            f"DELETE FROM quality_results WHERE media_id IN ({placeholders})",
            chunk).rowcount
        result.quality_rows += conn.execute(
            f"DELETE FROM quality_face_results WHERE media_id IN ({placeholders})",
            chunk).rowcount
        result.embeddings += conn.execute(
            "DELETE FROM face_embeddings WHERE face_id IN (SELECT id FROM "
            f"face_detections WHERE media_id IN ({placeholders}))", chunk).rowcount
        result.faces += conn.execute(
            f"DELETE FROM face_detections WHERE media_id IN ({placeholders})",
            chunk).rowcount
    # В матрице на диске лежат те же векторы. Удалить строки в базе и оставить
    # их копию в кэше значило бы объявить биометрию удалённой, не удалив её.
    # Матрица стирается целиком, а не построчно: её имя — отпечаток набора
    # (`faces/embcache.py`), и любое удаление векторов делает её чужой, она
    # пересобирается из базы за секунды. Но только когда векторы правда
    # удалены: кадр без лиц матрицы не касается. Файлы матрицы входят в
    # `removed`, поэтому и в `requested` (ревью 2026-10-26).
    _queue_embedding_cache(config, conn, result,
                           include_current=bool(result.embeddings))
    audit(conn, action="purge-derived-deleted", object_type="media", object_id=None,
          old_value=str(len(ids)), new_value=str(result.thumbnails + result.previews),
          batch_id=uuid.uuid4().hex)
    return result


# Таблицы, у которых `media_id` — ключ производного результата. Список нужен не
# для красоты: имя таблицы подставляется в текст запроса, а параметризовать
# идентификатор нельзя, поэтому он проверяется по перечню.
COUNTABLE_TABLES = frozenset({
    "media_derivatives", "face_detections", "geo_points", "place_memberships",
    "quality_results", "quality_face_results", "geo_candidates", "geo_place_undo",
})


def _count(conn, table: str, ids: list[int]) -> int:
    if table not in COUNTABLE_TABLES:
        raise PurgeError(f"неизвестная таблица производных: {table!r}")
    return sum(conn.execute(
        f'SELECT COUNT(*) AS n FROM "{table}" WHERE media_id IN ({placeholders})',
        chunk).fetchone()["n"] for chunk, placeholders in _chunks(ids))


def _check_targets(config, trees, protected_roots) -> None:
    roots = list(protected_roots) if protected_roots is not None else []
    roots.extend((config.archive.path, config.storage.database, config.backup.path))
    if config.trash.enabled:
        roots.append(config.trash.path)
    try:
        for name, root in trees:
            if root is not None:
                check_cleanup_target(name, root, roots)
        check_cleanup_target("embeddings", cache.embeddings_root(config.storage.cache), roots)
    except ConfigError as exc:
        raise PurgeError(str(exc)) from exc


def everything(config, conn, *, dry_run: bool = False,
               embeddings: bool = False, protected_roots=None) -> PurgeResult:
    """Полная очистка производных — шаг подготовки к передаче машины или диска.

    Кэш удаляется целиком, включая сетевые превью. Эмбеддинги удаляются только по
    явному требованию: они восстановимы лишь повторным полным прогоном детектора
    по всему архиву, поэтому решение принимает человек, а не команда за него.
    Матрицы эмбеддингов исполняются `finalize` после коммита этой транзакции.
    """
    result = PurgeResult(scope="all", dry_run=dry_run)
    preview_root = preview_root_check(config)
    thumbnails = cache.thumbnails_root(config.storage.cache)
    crops = cache.face_crops_root(config.storage.cache)

    pack_root = packstore.packs_root(config.storage.cache)
    index = packstore.index_path(config)
    trees = [("thumbnails", thumbnails), ("face_crops", crops),
             ("packed_files", pack_root)]
    if preview_root:
        trees.append(("previews", preview_root))
    _check_targets(config, (*trees, ("индекс контейнеров", index)), protected_roots)
    for name, root in trees:
        outcome = clear_tree(root, True)
        result.requested += outcome.requested
        if dry_run:
            setattr(result, name, outcome.requested)
        result.failed.extend(outcome.failed)
    objects, bytes_on_disk = _packed_state(index, pack_root)
    if result.failed:
        return result
    _queue_embedding_cache(config, conn, result, include_current=True)

    if dry_run:
        result.packed_objects = objects
        result.packed_bytes = bytes_on_disk
        result.derivative_rows = conn.execute(
            "SELECT COUNT(*) AS n FROM media_derivatives").fetchone()["n"]
        if embeddings:
            result.embeddings = conn.execute(
                "SELECT COUNT(*) AS n FROM face_embeddings").fetchone()["n"]
            result.faces = conn.execute(
                "SELECT COUNT(*) AS n FROM face_detections").fetchone()["n"]
            result.quality_rows = conn.execute(
                "SELECT COUNT(*) AS n FROM quality_face_results").fetchone()["n"]
        result.cached_prototypes = conn.execute(
            "SELECT COUNT(*) AS n FROM directory_prototype_cache").fetchone()["n"]
    else:
        result._all_batch = uuid.uuid4().hex
        result._all_trees = trees
        result._all_embeddings = embeddings
        result._all_protected = tuple(protected_roots or ())
        audit(conn, action="purge-derived-all-planned", object_type="cache", object_id=None,
              old_value=None, new_value=f"files={result.requested}; packed={objects}; "
              f"embeddings={int(embeddings)}", batch_id=result._all_batch)

    result.external = list(external_remainders(config, embeddings=embeddings))
    return result


def _packed_state(index: Path, root: Path) -> tuple[int, int]:
    failed = []
    bytes_on_disk = 0
    has_files = False
    for directory, files in walk_tree(root, failed):
        for name in files:
            has_files = True
            try:
                bytes_on_disk += os.lstat(os.path.join(directory, name)).st_size
            except OSError as exc:
                failed.append((name, str(exc)))
    if failed:
        raise PurgeError(f"Нельзя проверить контейнеры: {failed[0][1]}")
    try:
        index.stat()
    except FileNotFoundError as exc:
        if has_files:
            raise PurgeError(f"Есть контейнеры без индекса: {index}") from exc
        return 0, 0
    try:
        with closing(sqlite3.connect(db.file_uri(index, "mode=ro"), uri=True)) as handle:
            if handle.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise PurgeError(f"Повреждён индекс контейнеров: {index}")
            return handle.execute("SELECT COUNT(*) FROM pack_objects").fetchone()[0], bytes_on_disk
    except sqlite3.Error as exc:
        raise PurgeError(f"Нельзя прочитать индекс контейнеров {index}: {exc}") from exc


def _finalize_everything(config, conn, result: PurgeResult) -> None:
    if conn.execute("SELECT 1 FROM audit_log WHERE action = 'purge-derived-all-planned' "
                    "AND batch_id = ?", (result._all_batch,)).fetchone() is None:
        return
    index = packstore.index_path(config)
    pack_root = packstore.packs_root(config.storage.cache)
    _check_targets(config, (*result._all_trees, ("индекс контейнеров", index)),
                   result._all_protected)
    objects, bytes_on_disk = _packed_state(index, pack_root)
    connected = cache.store(cache.thumbnails_root(config.storage.cache))
    if connected:
        connected.release_handles()
    try:
        # Уборка дерева идёт по SMB. Отказ у превью не должен затронуть
        # индекс контейнеров, поэтому контейнеры обрабатываются последними.
        for name, root in result._all_trees:
            if name == "packed_files":
                continue
            outcome = clear_tree(root, False)
            setattr(result, name, outcome.removed)
            result.failed.extend(outcome.failed)
        if result.failed:
            return
        if index.is_file():
            # Номера контейнеров не переиспользуются, даже когда всё удалено.
            # Веб мог сохранить открытые дескрипторы прежних номеров.
            with closing(sqlite3.connect(db.file_uri(index, "mode=rw"), uri=True,
                                         timeout=30)) as handle:
                with handle:
                    handle.execute("BEGIN IMMEDIATE")
                    handle.execute(packstore.SEQUENCE)
                    handle.execute(
                        "INSERT INTO pack_sequence (kind, last) "
                        "SELECT kind, MAX(number) FROM pack_files GROUP BY kind "
                        "ON CONFLICT(kind) DO UPDATE SET last = MAX(last, excluded.last)")
                    handle.execute("DELETE FROM pack_objects")
                    handle.execute("DELETE FROM pack_files")
                    if handle.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                      "AND name='pack_tombstones'").fetchone():
                        handle.execute("DELETE FROM pack_tombstones")
        outcome = clear_tree(pack_root, False)
        result.packed_files = outcome.removed
        result.failed.extend(outcome.failed)
        if result.failed:
            return
        if _packed_state(index, pack_root) != (0, 0):
            raise PurgeError("после очистки остались упакованные объекты")
        result.packed_objects = objects
        result.packed_bytes = bytes_on_disk

        conn.execute("BEGIN IMMEDIATE")
        result.derivative_rows = conn.execute("DELETE FROM media_derivatives").rowcount
        conn.execute("UPDATE face_detections SET crop_key = NULL WHERE crop_key IS NOT NULL")
        # Кэш прототипов справочника — производная целиком: он собирается
        # заново одной командой и не содержит ни одного решения человека.
        # Поэтому чистится всегда, а не только с `--embeddings`.
        result.cached_prototypes = conn.execute(
            "DELETE FROM directory_prototype_cache").rowcount
        if result._all_embeddings:
            result.embeddings = conn.execute("DELETE FROM face_embeddings").rowcount
            result.faces = conn.execute("DELETE FROM face_detections").rowcount
            # Уточнение резкости по лицам описывает рамки конкретного прогона.
            # Без рамок оно описывать нечего, а действующая резкость берётся
            # `COALESCE(qf.score, q.score)` — оставленная строка перекрывала бы
            # честную оценку 4a. Пофайловая очистка так и делает (`deleted`).
            result.quality_rows += conn.execute(
                "DELETE FROM quality_face_results").rowcount
        audit(conn, action="purge-derived-all", object_type="cache", object_id=None,
              old_value=None, new_value=str(result.thumbnails + result.previews
                                            + result.face_crops),
              batch_id=result._all_batch)
        conn.commit()
    except (OSError, sqlite3.Error) as exc:
        conn.rollback()
        raise PurgeError(f"Не завершена очистка контейнеров: {exc}") from exc
    except BaseException:
        conn.rollback()
        raise


def replica_notices(config) -> list[str]:
    """Известные копии `data/` вне этой машины — из `[privacy].replicas`.

    Список задаётся конфигурацией, а не зашит в код: состав хостов — свойство
    конкретной установки. Пустой список тоже сообщение: молчание здесь читалось
    бы как «копий нет», а это утверждение команда проверить не может.
    """
    values = [str(item).strip() for item in config.privacy.get("replicas", ())
              if str(item).strip()]
    if values:
        return [f"копия вне этой машины: {item} — команда до неё не достаёт"
                for item in values]
    return ["копии data/ вне этой машины в [privacy].replicas не описаны. "
            "Пока перечень не заполнен, очистку нельзя считать полной — "
            "см. docs/privacy.md"]


def external_remainders(config, *, embeddings: bool) -> list[str]:
    """Всё, что очистка производных затронуть не может, включая активную базу."""
    items = [
        f"активная база {config.storage.database} — пути, координаты, имена и "
        "аудит. Очистка производных её не удаляет: для этого есть "
        "photoorg privacy wipe --machine",
        f"экспорты в {config.storage.exports} — пути, имена и координаты",
        f"отчёты в {config.storage.reports} — реальные имена папок",
        f"резервные копии базы в {config.backup.path} — прежнее состояние целиком",
        f"журналы в {config.storage.logs}",
        "кэш браузера, в котором открывался интерфейс",
    ]
    if not embeddings:
        items.append("эмбеддинги лиц остались в базе: это биометрия. Для полной "
                     "очистки повторите с --embeddings")
    items.extend(replica_notices(config))
    return items


def preview_state(config) -> tuple[bool, str | None]:
    """Доступен ли каталог превью. Используется `doctor` и командой purge."""
    root = config.storage.previews
    if not root:
        return True, None
    return os.path.isdir(paths.extended(root)), root


def cache_size(config) -> dict[str, int]:
    """Размер кэша по разделам — для отчёта и для `jobs status`."""
    sizes: dict[str, int] = {}
    for name, root in (("thumbnails", cache.thumbnails_root(config.storage.cache)),
                       ("face-crops", cache.face_crops_root(config.storage.cache))):
        total = 0
        base = paths.extended(root)
        if os.path.isdir(base):
            for directory, _, files in os.walk(base):
                for item in files:
                    try:
                        total += os.path.getsize(os.path.join(directory, item))
                    except OSError:
                        pass
        sizes[name] = total
    return sizes


def as_path(value: str | os.PathLike[str]) -> Path:
    return Path(paths.normalize(value))
