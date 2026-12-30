"""Verify an archive relocation against the existing catalog without modifying files."""

from __future__ import annotations

import os
from contextlib import closing
from dataclasses import replace
from uuid import uuid4

from . import archivegate, db, locking, paths, review
from .config import ConfigError, validate
from .scanner.content import EDGE_BYTES, FULL_HASH_ALGO, quick_key_bytes


def _sample(conn, root_id: int, limit: int):
    return conn.execute(
        "SELECT id, rel_path, size, content_hash, content_hash_algo, quick_key "
        "FROM media_files WHERE archive_root_id=? AND state='indexed' ORDER BY random() LIMIT ?",
        (root_id, limit)).fetchall()


def _matches(gate: archivegate.Gate, row) -> bool:
    if row["content_hash"] and row["content_hash_algo"] == FULL_HASH_ALGO:
        digest, size, _, _ = gate.digest(row["rel_path"])
        return digest == row["content_hash"] and size == row["size"]
    stream, identity, stat = gate.open(row["rel_path"])
    with stream:
        size = stat.st_size
        head = stream.read(EDGE_BYTES)
        if size > EDGE_BYTES:
            stream.seek(max(size - EDGE_BYTES, EDGE_BYTES))
            tail = stream.read(EDGE_BYTES)
        else:
            tail = b""
        after = os.fstat(stream.fileno())
    return (after.st_mtime_ns == stat.st_mtime_ns and after.st_size == size
            and archivegate.identity_of(gate.read_path(row["rel_path"])) == identity
            and size == row["size"] and quick_key_bytes(head, tail, size) == row["quick_key"])


def apply(config, new_path: str, *, sample: int, confirmed: bool) -> int:
    if not 1 <= sample <= 10_000:
        raise ConfigError("--sample должен быть от 1 до 10000.")
    if not config.storage.database.is_file():
        raise ConfigError("Каталог SQLite ещё не создан.")
    target = paths.resolve_drive(new_path)
    if not paths.same_path(config.archive.path, target):
        validate(replace(config, archive=replace(config.archive, path=target)))
    lock = locking.WriterLock(config.storage.lock_file, purpose="archive rebind")
    with lock, closing(db.connect(config.storage.database, read_only=not confirmed)) as conn:
        roots = conn.execute("SELECT id, unc_path FROM archive_roots ORDER BY id").fetchall()
        root = next((row for row in roots if paths.same_path(row["unc_path"], config.archive.path)),
                    roots[0] if len(roots) == 1 else None)
        if root is None:
            raise ConfigError("Невозможно однозначно определить прежний корень каталога.")
        if any(row["id"] != root["id"] and paths.same_path(row["unc_path"], target)
               for row in roots):
            raise ConfigError("Этот путь уже относится к другому архивному корню.")
        rows = _sample(conn, root["id"], sample)
        if not rows:
            raise ConfigError("В каталоге нет проиндексированных файлов для проверки.")
        volume = paths.volume_id(target)
        gate = archivegate.Gate(target)
        for row in rows:
            try:
                matches = _matches(gate, row)
            except (OSError, ValueError, RuntimeError, archivegate.UnsafePath) as exc:
                raise ConfigError(f"Файл #{row['id']} на новом томе не прошёл проверку.") from exc
            if not matches:
                raise ConfigError(f"Размер или контрольная сумма файла #{row['id']} отличаются.")
        if (volume["serial"] is None or volume["filesystem"] == "autofs"
                or volume != paths.volume_id(target)):
            raise ConfigError("Источник архива изменился во время проверки.")
        if confirmed:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE archive_roots SET unc_path=?, host=?, volume_serial=?, volume_label=?, "
                "filesystem=?, last_seen_at=? WHERE id=?",
                (target, paths.host_of(target), volume["serial"], volume["label"],
                 volume["filesystem"], db.utcnow(), root["id"]))
            review.audit(conn, action="archive-rebind", object_type="archive-root",
                         object_id=root["id"], old_value=root["unc_path"], new_value=target,
                         batch_id=uuid4().hex)
            conn.commit()
        return len(rows)
