"""Ремонт выбранных производных на синтетическом архиве без сканера и моделей."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from photoorg import cli, db, media
from photoorg.media import cache, packstore, repair


@pytest.fixture
def catalog(config, tmp_path, jpeg_factory):
    previews = tmp_path / "previews"
    previews.mkdir()
    config = replace(config, storage=replace(config.storage, previews=previews))
    conn = db.connect(config.storage.database)
    db.apply_migrations(conn)
    conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) VALUES (1,?,?)",
                 (str(config.archive.path), db.utcnow()))
    for media_id in (1, 2):
        source = jpeg_factory(Path(config.archive.path) / f"{media_id}.jpg",
                              size=(320, 240), pattern=media_id)
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
            "size, state, content_hash, content_hash_algo, first_seen_at) "
            "VALUES (?,1,?,?,?,'indexed',?,'sha256',?)",
            (media_id, source.name, source.name, source.stat().st_size,
             hashlib.sha256(source.read_bytes()).hexdigest(), db.utcnow()))
    conn.execute("INSERT INTO audit_log (action, object_type, object_id, author, "
                 "created_at) VALUES ('manual-keep','media',1,'user',?)", (db.utcnow(),))
    conn.commit()
    media.build(config, conn)
    yield config, conn
    cache.set_store(None)
    conn.close()


def keys(conn):
    return {row["media_id"]: row["cache_key"] for row in conn.execute(
        "SELECT media_id, cache_key FROM media_derivatives")}


def spy_sources(monkeypatch):
    seen = []
    original = repair.read_all

    def record(path):
        seen.append(Path(path).name)
        return original(path)

    monkeypatch.setattr(repair, "read_all", record)
    return seen


def test_preview_only_repair_reads_selected_original_once_and_preserves_good_cache(
        catalog, monkeypatch):
    config, conn = catalog
    key = keys(conn)
    thumbnail = cache.read(cache.thumbnails_root(config.storage.cache), key[1])
    other = cache.read(config.storage.previews, key[2])
    audit = [tuple(row) for row in conn.execute("SELECT * FROM audit_log")]
    Path(cache.path_for(config.storage.previews, key[1])).unlink()
    seen = spy_sources(monkeypatch)

    plan = repair.plan(config, conn, [1, 1])
    assert len(plan) == 1 and plan[0].thumbnail == "ok"
    assert plan[0].preview == "missing" and seen == []
    repair.apply(config, conn, plan)

    assert plan[0].status == "repaired" and seen == ["1.jpg"]
    assert cache.read(cache.thumbnails_root(config.storage.cache), key[1]) == thumbnail
    assert cache.read(config.storage.previews, key[2]) == other
    assert [tuple(row) for row in conn.execute("SELECT * FROM audit_log")] == audit
    again = repair.plan(config, conn, [1])
    repair.apply(config, conn, again)
    assert again[0].status == "healthy" and seen == ["1.jpg"]


def test_a_decodable_jpeg_with_wrong_stored_length_is_not_called_healthy(catalog):
    config, conn = catalog
    key = keys(conn)[1]
    root = cache.thumbnails_root(config.storage.cache)
    # Превью — тоже исправный JPEG, но не те байты, которые обещает строка миниатюры.
    cache.write(root, key, cache.read(config.storage.previews, key))
    plan = repair.plan(config, conn, [1])
    assert plan[0].thumbnail == "corrupt" and plan[0].preview == "ok"
    repair.apply(config, conn, plan)
    assert repair.plan(config, conn, [1])[0].status == "healthy"


def test_corrupt_packed_thumbnail_is_replaced_and_can_be_packed_again(catalog, tmp_path):
    config, conn = catalog
    key = keys(conn)
    root = cache.thumbnails_root(config.storage.cache)
    intact = cache.read(root, key[2])
    store = packstore.PackStore(config.storage.cache, tmp_path / "packs.sqlite3")
    cache.set_store(store)
    try:
        store.add_many(cache.KIND_THUMBNAILS, [(key[1], b"broken jpeg"), (key[2], intact)])
        for value in key.values():
            Path(cache.path_for(root, value)).unlink()
        plan = repair.plan(config, conn, [1])
        assert plan[0].thumbnail == "corrupt"
        repair.apply(config, conn, plan)
        assert plan[0].status == "repaired"
        assert not store.has(cache.KIND_THUMBNAILS, key[1])
        assert cache.read(root, key[2]) == intact
        assert store.pack_loose(cache.KIND_THUMBNAILS, root)["packed"] == 1
        assert repair.plan(config, conn, [1])[0].status == "healthy"
        assert store.fsck()["ok"]
    finally:
        store.close()


def test_changed_or_unavailable_original_has_explicit_result_and_no_cache_write(
        catalog, monkeypatch):
    config, conn = catalog
    key = keys(conn)
    for value in key.values():
        Path(cache.path_for(config.storage.previews, value)).unlink()
    source = Path(config.archive.path) / "1.jpg"
    source.write_bytes(source.read_bytes() + b"changed")
    (Path(config.archive.path) / "2.jpg").unlink()
    plan = repair.plan(config, conn, [1, 2, 999])
    repair.apply(config, conn, plan)
    assert [item.status for item in plan] == ["failed", "failed", "unavailable"]
    assert "изменился" in plan[0].detail
    assert not cache.exists(config.storage.previews, key[1])
    assert not cache.exists(config.storage.previews, key[2])


def test_interrupted_repair_can_resume_without_restart(catalog, monkeypatch):
    config, conn = catalog
    key = keys(conn)[1]
    root = cache.thumbnails_root(config.storage.cache)
    Path(cache.path_for(root, key)).unlink()
    Path(cache.path_for(config.storage.previews, key)).unlink()
    original = cache.write

    def interrupt(root, key, data):
        original(root, key, data)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(cache, "write", interrupt)
        with pytest.raises(KeyboardInterrupt):
            repair.apply(config, conn, repair.plan(config, conn, [1]))
    remaining = repair.plan(config, conn, [1])
    assert remaining[0].thumbnail == "ok" and remaining[0].preview == "missing"
    repair.apply(config, conn, remaining)
    assert remaining[0].status == "repaired"
    assert repair.plan(config, conn, [1])[0].status == "healthy"


@pytest.mark.integration
def test_cli_repair_plan_does_not_read_originals(catalog, monkeypatch, capsys):
    config, conn = catalog
    key = keys(conn)[1]
    Path(cache.path_for(config.storage.previews, key)).unlink()
    seen = spy_sources(monkeypatch)
    args = cli.build_parser().parse_args(["thumbnails", "repair", "1"])
    assert cli.COMMANDS[(args.command, args.thumbnails_command)](config, args) == cli.EXIT_OK
    assert "preview=missing" in capsys.readouterr().out and seen == []
    args = cli.build_parser().parse_args(["thumbnails", "repair", "1", "--apply"])
    assert cli.COMMANDS[(args.command, args.thumbnails_command)](config, args) == cli.EXIT_OK
    assert seen == ["1.jpg"]


def test_a_frame_without_derivative_row_is_rebuilt_using_its_scan_signature(catalog):
    from photoorg.scanner.content import probe  # noqa: PLC0415

    config, conn = catalog
    source = Path(config.archive.path) / "1.jpg"
    signature = probe(str(source)).quick_key
    old_key = keys(conn)[1]
    cache.enqueue_deletion(conn, cache.KIND_THUMBNAILS, old_key, reason="rescan")
    conn.execute("DELETE FROM media_derivatives WHERE media_id = 1")
    conn.execute("UPDATE media_files SET content_hash = NULL, content_hash_algo = NULL, "
                 "quick_key = ? WHERE id = 1", (signature,))
    conn.commit()
    plan = repair.plan(config, conn, [1])
    assert plan[0].thumbnail == plan[0].preview == "missing"
    repair.apply(config, conn, plan)
    assert plan[0].status == "repaired"
    assert cache.pending_deletions(conn) == 0
    assert repair.plan(config, conn, [1])[0].status == "healthy"


def test_an_interruption_before_bad_pack_reference_is_dropped_is_detected_on_retry(
        catalog, tmp_path, monkeypatch):
    config, conn = catalog
    key = keys(conn)[1]
    root = cache.thumbnails_root(config.storage.cache)
    store = packstore.PackStore(config.storage.cache, tmp_path / "packs.sqlite3")
    cache.set_store(store)
    try:
        store.add_many(cache.KIND_THUMBNAILS, [(key, b"broken")])
        Path(cache.path_for(root, key)).unlink()

        def interrupt(*args, **kwargs):
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(store, "drop", interrupt)
            with pytest.raises(KeyboardInterrupt):
                repair.apply(config, conn, repair.plan(config, conn, [1]))
        plan = repair.plan(config, conn, [1])
        assert plan[0].thumbnail == "packed-corrupt"
        repair.apply(config, conn, plan)
        assert plan[0].status == "repaired" and not store.has(cache.KIND_THUMBNAILS, key)
    finally:
        store.close()
