r"""Изоляция архивов не должна ломаться на общих для процесса объектах.

Архивы разведены по базам, кэшам и префиксам адреса, но три вещи веб держал
одним экземпляром на процесс: хранилище контейнеров кэша, офлайн-пакет карты и
ONNX-конвейер лиц. У каждого из них путь берётся из конкретного архива, а
выбирался он тем, чью страницу открыли первой.

Заметнее всего это на контейнерах: при старте подключался **только** архив по
умолчанию, поэтому упакованные миниатюры и вырезки второго архива давали 404 —
то есть после `cache pack` половина интерфейса переставала показывать картинки.
Тесты покрывали multiarchive и контейнеры порознь и этого сочетания не видели.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import db, workspace
from photoorg.config import writable_dirs
from photoorg.media import cache as cache_mod
from photoorg.media import packstore

from ..conftest import Client, serve, write_config

BODY = {"main": b"\xff\xd8main-thumb".ljust(64, b"\x00"),
        "egor": b"\xff\xd8egor-thumb".ljust(64, b"\x00")}
KEY = "aa/00000001-aabbccdd-v1.jpg"


@pytest.fixture
def packed_workspace(tmp_path: Path):
    """Два архива, у каждого свои контейнеры со своей миниатюрой."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n",
                                         encoding="utf-8")

    lines = ['[workspace]', 'default = "main"']
    for archive_id in ("main", "egor"):
        archive_dir = tmp_path / f"archive-{archive_id}"
        archive_dir.mkdir()
        write_config(root / f"config-{archive_id}.toml", archive_dir, root,
                     storage_root=f"data-{archive_id}")
        lines += ["", "[[archive]]", f'id = "{archive_id}"',
                  f'config = "config-{archive_id}.toml"']
    (root / "photoorg.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")

    space = workspace.load(root / "photoorg.toml", project_root=root)
    for entry in space.archives:
        config = entry.load(root)
        for path in writable_dirs(config):
            path.mkdir(parents=True, exist_ok=True)
        conn = db.connect(config.storage.database)
        try:
            db.apply_migrations(conn)
            conn.execute(
                "INSERT INTO archive_roots (unc_path, read_only, created_at) "
                "VALUES (?, 1, '2026-08-09T00:00:00+00:00')",
                (str(config.archive.path),))
            rel = f"2020\\{entry.id}\\IMG.jpg"
            conn.execute(
                "INSERT INTO media_files (id, archive_root_id, rel_path, "
                "rel_path_key, size, state, format, first_seen_at) "
                "VALUES (1, 1, ?, ?, 1000, 'indexed', 'jpeg', "
                "'2020-05-01T10:00:00')", (rel, rel.lower()))
            conn.execute(
                "INSERT INTO analysis_runs (stage, app_version, started_at, "
                "status) VALUES ('thumbnails', 'test', "
                "'2026-08-09T00:00:00+00:00', 'succeeded')")
            conn.execute(
                "INSERT INTO media_derivatives (media_id, analysis_run_id, "
                "pipeline_version, cache_key, preview_state, updated_at) "
                "VALUES (1, 1, 'v1', ?, 'deferred', "
                "'2026-08-09T00:00:00+00:00')", (KEY,))
            conn.commit()
        finally:
            conn.close()

        store = packstore.attach(config, writable=True)
        store.add_many(packstore.KIND_THUMBNAILS, [(KEY, BODY[entry.id])])
        store.close()
    cache_mod.set_store(None)
    yield space
    cache_mod.set_store(None)


@pytest.fixture
def server(packed_workspace):
    yield from serve(packed_workspace)


def test_packed_thumbnails_of_every_archive_are_served(server):
    """404 на миниатюре второго архива означал, что упаковка ломает интерфейс."""
    for archive_id in ("main", "egor"):
        client = Client(server, archive=archive_id)
        client.login()
        status, _, body = client.get("/thumb/1")
        assert status == 200, (archive_id, status)
        assert body == BODY[archive_id], archive_id


def test_the_order_of_the_first_request_changes_nothing(server):
    """Второй архив, открытый первым, не должен забирать себе весь процесс."""
    first = Client(server, archive="egor")
    first.login()
    assert first.get("/thumb/1")[2] == BODY["egor"]

    second = Client(server, archive="main")
    second.login()
    assert second.get("/thumb/1")[2] == BODY["main"]


def test_each_archive_keeps_its_own_container_store(packed_workspace):
    """Установка второго хранилища не должна отключать первое."""
    configs = {entry.id: entry.load(packed_workspace.root)
               for entry in packed_workspace.archives}
    stores = {name: packstore.attach(config)
              for name, config in configs.items()}
    try:
        for name, store in stores.items():
            assert store.read(packstore.KIND_THUMBNAILS, KEY) == BODY[name]
            root = cache_mod.thumbnails_root(configs[name].storage.cache)
            assert cache_mod.read(root, KEY) == BODY[name], name
    finally:
        for store in stores.values():
            store.close()
