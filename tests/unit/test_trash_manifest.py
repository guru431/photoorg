"""Манифест пакета корзины читается без базы — это и есть сценарий его чтения.

`read_manifest` нужен ровно тогда, когда база потеряна, а файлы в корзине есть.
Манифест пишется построчно, и процесс, погибший посреди записи, оставляет
оборванную последнюю строку; `reconcile` её пропускает, а `read_manifest` на ней
падал (FINDINGS, 2026-10-17).
"""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from photoorg import cli, db, trash

HEADER = {"kind": "batch", "batch_id": "b1", "archive_id": "main"}
ITEM = {"kind": "item", "rel_path": "2020\\a.jpg", "trash_path": "t/a.jpg",
        "sha256": "0" * 64}
PLANNED = {"kind": "planned", "rel_path": "2020\\b.jpg", "trash_path": "t/b.jpg"}


def written(tmp_path, *lines: str):
    path = tmp_path / "manifest.jsonl"
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def test_a_torn_last_line_does_not_stop_a_manual_restore(tmp_path):
    path = written(tmp_path, json.dumps(HEADER), json.dumps(ITEM),
                   json.dumps(PLANNED)[:17])

    header, items = trash.read_manifest(path)

    assert header == HEADER
    assert items == [ITEM]


def test_a_broken_line_in_the_middle_is_damage_not_a_tear(tmp_path):
    """Пропустить её молча значило бы потерять запись о перенесённом файле."""
    path = written(tmp_path, json.dumps(HEADER), json.dumps(ITEM)[:17],
                   json.dumps(PLANNED))

    with pytest.raises(ValueError, match="запись 2 манифеста повреждена"):
        trash.read_manifest(path)


def test_a_truncated_utf8_character_preserves_the_readable_prefix(tmp_path):
    path = written(tmp_path, json.dumps(HEADER), json.dumps(ITEM))
    with path.open("ab") as handle:
        handle.write(b'{"rel_path":"\xd0')

    assert trash.read_manifest(path) == (HEADER, [ITEM])


def test_offline_cli_plan_classifies_mixed_package_without_moving_anything(
        tmp_path, monkeypatch, capsys):
    files = tmp_path / "files"
    archive = tmp_path / "archive"
    files.mkdir()
    archive.mkdir()
    content = b"synthetic photo payload"
    digest = sha256(content).hexdigest()
    manifest_lines = [json.dumps(HEADER)]
    for name in ("ready.jpg", "occupied.jpg", "missing.jpg", "changed.jpg", "planned.jpg"):
        rel = {"rel_path": name, "trash_path": "old-machine/" + name}
        manifest_lines.append(json.dumps({**rel, "kind": "planned"}))
        if name != "planned.jpg":
            manifest_lines.append(json.dumps({**rel, "kind": "item", "sha256": digest}))
        if name != "missing.jpg":
            (files / name).write_bytes(content if name != "changed.jpg" else b"changed")
    (archive / "occupied.jpg").write_bytes(b"already there")
    manifest = written(tmp_path, *manifest_lines)
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    def unexpected_config(*_args):
        pytest.fail("Офлайн-команде не нужно загружать конфигурацию")

    monkeypatch.setattr(cli, "_select_config", unexpected_config)
    assert cli.main(["trash", "restore-plan", "--manifest", str(manifest),
                     "--archive-root", str(archive)]) == cli.EXIT_OK
    output = capsys.readouterr().out
    assert "ready.jpg — корзина: SHA-256 совпадает, назначение: свободно" in output
    assert "occupied.jpg — корзина: SHA-256 совпадает, назначение: занято" in output
    assert "missing.jpg — корзина: файла в корзине нет" in output
    assert "changed.jpg — корзина: SHA-256 или размер не совпадает" in output
    assert "planned.jpg — корзина: исходная SHA-256 не записана" in output
    assert "Готовы к возврату: 1 из 5" in output
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_purge_keeps_batch_open_until_its_volume_can_be_verified(config, tmp_path):
    trash_root = tmp_path / "trash"
    config = replace(config, trash=replace(config.trash, path=str(trash_root)))
    batch_id = "a" * 32
    batch = trash.batch_root(config, batch_id)
    stored = batch / "files" / "a.jpg"
    conn = db.connect(":memory:")
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO trash_batches (batch_id, archive_id, reason, root, "
                     "requested, author, created_at) "
                     "VALUES (?, 'main', 'manual', ?, 1, 'test', 'fixed')",
                     (batch_id, str(batch)))
        conn.execute("INSERT INTO trash_items (batch_id, rel_path, trash_path, "
                     "size, sha256, mtime_ns, status, created_at) "
                     "VALUES (?, 'a.jpg', ?, 0, '', 0, 'moved', 'fixed')",
                     (batch_id, str(stored)))
        conn.commit()
        # Вместо отключённого тома видна пустая точка подключения.
        trash_root.mkdir()
        first = trash.purge(config, conn, [batch_id], derived=False)
        assert not first.ok and first.purged == 0
        assert trash.batch_of(conn, batch_id)["purged_at"] is None
        assert trash.items_of(conn, batch_id)[0]["status"] == "moved"

        # На подтверждённом томе отсутствие файла допускает повтор после
        # обрыва между unlink и коммитом.
        stored.parent.mkdir(parents=True)
        manifest = batch / trash.MANIFEST_NAME
        header = {
            "kind": "batch", "batch_id": batch_id, "archive_id": config.archive_id,
            "archive_path": config.archive.path,
        }
        manifest.write_text(json.dumps({**header, "archive_volume": {
            "serial": -1, "label": "wrong-source",
        }}) + "\n", encoding="utf-8")
        wrong_source = trash.purge(config, conn, [batch_id], derived=False)
        assert not wrong_source.ok and wrong_source.purged == 0
        assert trash.batch_of(conn, batch_id)["purged_at"] is None

        # И item-записи ранних пакетов без planned, и прерванный хвост
        # проходят через тот же читатель, что проверял план без базы.
        extra = stored.with_name("b.jpg")
        extra.write_bytes(b"extra")
        body = {"kind": "item", "rel_path": "b.jpg", "size": 5,
                "sha256": sha256(b"extra").hexdigest()}
        manifest.write_bytes((json.dumps(header) + "\n" + json.dumps(body) + "\n").encode()
                             + b'{"rel_path":"\xd0')
        assert trash.reconcile(config, conn, batch_id) == 1
        retried = trash.purge(config, conn, [batch_id], derived=False)
        assert retried.ok and retried.purged == 2
        assert not extra.exists()
        assert trash.batch_of(conn, batch_id)["purged_at"] is not None
    finally:
        conn.close()


def test_pending_manifest_never_learns_original_digest_from_corrupt_quarantine(
        config, tmp_path):
    config = replace(config, trash=replace(config.trash, path=str(tmp_path / "trash")))
    batch_id = "b" * 32
    root = trash.batch_root(config, batch_id)
    source = root / "files" / "a.jpg"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"wrong")
    manifest = root / trash.MANIFEST_NAME
    header = trash._manifest_header(config, batch_id, "manual", 1)
    intent = {"kind": "planned", "rel_path": "a.jpg", "size": 5,
              "sha256": sha256(b"right").hexdigest()}
    with closing(db.connect(":memory:")) as conn:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO trash_batches (batch_id, archive_id, reason, root, "
                     "requested, author, created_at) VALUES (?, ?, 'manual', ?, 1, 'test', 'fixed')",
                     (batch_id, config.archive_id, str(root)))
        conn.commit()
        legacy = {"kind": "planned", "rel_path": "a.jpg"}
        manifest.write_text(json.dumps(header) + "\n" + json.dumps(legacy) + "\n",
                            encoding="utf-8")
        with pytest.raises(trash.TrashError, match="старом намерении"):
            trash.restore(config, conn, batch_id)
        assert trash.items_of(conn, batch_id) == []

        manifest.write_text(json.dumps(header) + "\n" + json.dumps(intent) + "\n",
                            encoding="utf-8")
        outcome = trash.restore(config, conn, batch_id)
        assert not outcome.ok and outcome.failed
        assert not (Path(config.archive.path) / "a.jpg").exists()
        assert source.read_bytes() == b"wrong"
        assert trash.items_of(conn, batch_id)[0]["sha256"] == intent["sha256"]
