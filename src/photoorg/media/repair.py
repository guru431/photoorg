"""Точечный ремонт не сбрасывает этап и не перечитывает исправный архив.

План проверяет только производные выбранных кадров. Оригинал читается после
явного применения плана и сверяется с сигнатурой индекса до первой записи.
Замена публикуется атомарно под прежним ключом: обрыв оставляет либо прежние,
либо целые новые байты, а повтор сам находит ещё не исправленные производные.
"""

from __future__ import annotations

import io
import os
import sqlite3
from dataclasses import dataclass

from .. import archivegate, db, paths
from ..scanner.content import ChangedDuringRead, FULL_HASH_ALGO, indexed_digest, read_all
from . import cache, decode, runner


@dataclass
class RepairItem:
    media_id: int
    rel_path: str
    thumbnail: str
    preview: str
    status: str = "planned"
    detail: str = ""

    @property
    def needed(self) -> bool:
        return self.status == "planned" and (
            self.thumbnail != "ok" or self.preview not in ("ok", "not-configured"))


def _health_data(data: bytes | None, expected_size: int | None = None) -> str:
    from PIL import Image  # noqa: PLC0415

    if data is None:
        return "missing"
    if expected_size and len(data) != expected_size:
        return "corrupt"
    try:
        with Image.open(io.BytesIO(data)) as picture:
            if picture.format != "JPEG" or max(picture.size) > decode.PREVIEW_SIZE:
                return "corrupt"
            picture.load()
    except (OSError, ValueError, Image.DecompressionBombError):
        return "corrupt"
    return "ok"


def _health(root, key: str | None, expected_size: int | None = None) -> str:
    return _health_data(cache.read(root, key) if key else None, expected_size)


def _thumbnail_health(root, key: str | None, expected_size: int | None = None) -> str:
    health = _health(root, key, expected_size)
    store = cache.store(root)
    if health == "ok" and key and store is not None and store.has(cache.KIND_THUMBNAILS, key):
        # Обрыв после публикации россыпи, но до снятия битой строки индекса,
        # тоже виден следующему запуску и не оставляет вечный битый диапазон.
        if _health_data(store.read(cache.KIND_THUMBNAILS, key), expected_size) != "ok":
            return "packed-corrupt"
    return health


def plan(config, conn, media_ids: list[int]) -> list[RepairItem]:
    """Не читает оригиналы и не меняет состояние даже при найденном повреждении."""
    if not media_ids or any(value <= 0 for value in media_ids):
        raise ValueError("укажите положительные media_id для ремонта")
    blind = cache.blind_kinds(config.storage.cache, {cache.KIND_THUMBNAILS})
    if blind:
        raise ValueError(next(iter(blind.values())))
    items = []
    for media_id in dict.fromkeys(media_ids):
        row = conn.execute(
            "SELECT f.rel_path, f.state, d.cache_key, d.thumbnail_bytes, d.preview_bytes "
            "FROM media_files f "
            "LEFT JOIN media_derivatives d ON d.media_id = f.id WHERE f.id = ?",
            (media_id,)).fetchone()
        if row is None or row["state"] != "indexed":
            items.append(RepairItem(media_id, row["rel_path"] if row else "",
                                    "unknown", "unknown", "unavailable",
                                    "кадра нет среди проиндексированных"))
            continue
        thumbnail = _thumbnail_health(cache.thumbnails_root(config.storage.cache),
                                      row["cache_key"], row["thumbnail_bytes"])
        preview = (_health(config.storage.previews, row["cache_key"], row["preview_bytes"])
                   if config.storage.previews else "not-configured")
        item = RepairItem(media_id, row["rel_path"], thumbnail, preview)
        if not item.needed:
            item.status = "healthy"
        items.append(item)
    return items


def _verified_source(gate, row) -> tuple[bytes, str]:
    data = read_all(paths.extended(gate.path_of(row["rel_path"])))
    return data, indexed_digest(
        data, sha256=row["content_hash"] if row["content_hash_algo"] == FULL_HASH_ALGO else None,
        quick_key=row["quick_key"])


def _store(conn, run_id: int, row, key: str, rendered, sizes: dict) -> None:
    """Ссылка появляется после целой записи; ручные решения не затрагиваются."""
    now = db.utcnow()
    try:
        # После возврата прежних байтов сигнатура может выдать прежний ключ.
        # Старая очередь rescan не должна удалить уже снова живую миниатюру.
        cache.cancel_deletion(conn, cache.KIND_THUMBNAILS, key)
        conn.execute(
            "INSERT INTO media_derivatives (media_id, analysis_run_id, pipeline_version, "
            "cache_key, thumbnail_bytes, preview_bytes, preview_state, source_width, "
            "source_height, color_mode, oversized, decode_seconds, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(media_id) DO UPDATE SET "
            "analysis_run_id=excluded.analysis_run_id, cache_key=excluded.cache_key, "
            "thumbnail_bytes=excluded.thumbnail_bytes, preview_bytes=excluded.preview_bytes, "
            "preview_state=excluded.preview_state, updated_at=excluded.updated_at",
            (row["id"], run_id, decode.PIPELINE_VERSION, key,
             sizes.get("thumbnail", row["thumbnail_bytes"] or 0),
             sizes.get("preview", row["preview_bytes"] or 0),
             runner.PREVIEW_DONE if "preview" in sizes else (
                 row["preview_state"] or runner.PREVIEW_DEFERRED),
             rendered.width, rendered.height, rendered.color_mode,
             int(rendered.oversized), rendered.seconds, now))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def apply(config, conn, items: list[RepairItem]) -> list[RepairItem]:
    """Вызывающий держит catalog.lock; каждый кадр фиксируется отдельно."""
    run_id = runner.open_run(conn, previews=runner.previews_root(config))
    conn.commit()
    gate = archivegate.Gate(config.archive.path)
    status = "completed"
    try:
        for item in items:
            if not item.needed:
                continue
            try:
                row = conn.execute(
                    "SELECT f.*, d.cache_key, d.thumbnail_bytes, d.preview_bytes, "
                    "d.preview_state FROM media_files f LEFT JOIN media_derivatives d "
                    "ON d.media_id = f.id WHERE f.id = ?", (item.media_id,)).fetchone()
                if row is None or row["state"] != "indexed":
                    raise ValueError("кадр больше не проиндексирован; повторите план")
                # План может быть построен раньше применения: исправленное тем
                # временем пропускается, а новые повреждения выбранного кадра видны.
                current = plan(config, conn, [item.media_id])[0]
                if not current.needed:
                    item.status = "healthy"
                    continue
                if current.preview not in ("ok", "not-configured") and not os.path.isdir(
                        paths.extended(config.storage.previews)):
                    raise OSError("каталог превью недоступен; подключите его и повторите ремонт")
                data, digest = _verified_source(gate, row)
                rendered = decode.render(data)
                key = row["cache_key"] or cache.cache_key(item.media_id, digest)
                sizes = {}
                conn.execute("BEGIN IMMEDIATE")
                if current.thumbnail != "ok":
                    root = cache.thumbnails_root(config.storage.cache)
                    sizes["thumbnail"] = cache.write(root, key, rendered.thumbnail)
                    store = cache.store(root)
                    if store is not None and store.has(cache.KIND_THUMBNAILS, key):
                        # Целая россыпь уже опубликована. Убирается только битая
                        # строка контейнера, чтобы следующая упаковка взяла замену.
                        store.drop(cache.KIND_THUMBNAILS, key)
                        store.untomb(cache.KIND_THUMBNAILS, key)
                if current.preview not in ("ok", "not-configured"):
                    sizes["preview"] = cache.write(config.storage.previews, key, rendered.preview)
                    cache.cancel_deletion(conn, cache.KIND_PREVIEWS,
                                          cache.preview_deletion_key(config.storage.previews, key))
                _store(conn, run_id, row, key, rendered, sizes)
                item.status = "repaired"
                item.thumbnail = "repaired" if "thumbnail" in sizes else current.thumbnail
                item.preview = "repaired" if "preview" in sizes else current.preview
            except (OSError, ValueError, sqlite3.Error, ChangedDuringRead,
                    decode.CorruptImage, decode.UnsupportedFormat,
                    decode.MemoryBudgetExceeded, decode.ReadTimeout,
                    archivegate.UnsafePath) as exc:
                conn.rollback()
                item.status = "failed"
                item.detail = str(exc)
        if any(item.status in ("failed", "unavailable") for item in items):
            status = "failed"
    except BaseException:
        conn.rollback()
        status = "interrupted"
        raise
    finally:
        conn.execute("UPDATE analysis_runs SET status = ?, finished_at = ? WHERE id = ?",
                     (status, db.utcnow(), run_id))
        conn.commit()
    return items
