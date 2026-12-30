r"""Приёмка этапа 1a дашборда: рабочее пространство, справочник, каркас.

Проверяется ровно то, что этап обещает и что легко нарушить незаметно:

* два архива изолированы — своя база, свой кэш, свои счётчики;
* человек справочника виден в обоих, а его эталон, выложенный из одного
  архива, участвует в узнавании во втором;
* прототип, посчитанный другой моделью, в матрицу сравнения НЕ попадает и
  числится отброшенным — молчаливое отбрасывание выглядело бы как «человека
  просто нет на снимках»;
* корзина на чужом томе — отказ конфигурации, а не переход к копированию;
* адрес страницы всегда содержит архив.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from photoorg import cli, db, directory, privacy, workspace
from photoorg.config import ConfigError, writable_dirs
from photoorg.faces import identity, runner, suggest
from photoorg.media import cache
from photoorg.review import ReviewError

from ..conftest import Client, serve, write_config


# --- рабочее пространство ---------------------------------------------------

def make_workspace(root: Path, entries: list[tuple[str, Path]], *,
                   default: str | None = None) -> Path:
    lines = ["[workspace]"]
    if default:
        lines.append(f'default = "{default}"')
    for archive_id, config_path in entries:
        lines += ["", "[[archive]]", f'id = "{archive_id}"',
                  f'title = "Архив {archive_id}"',
                  f'config = "{config_path.name}"']
    path = root / "photoorg.toml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def two_archives(tmp_path: Path) -> dict:
    """Два архива с разным числом кадров и общим справочником."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")

    entries = []
    for name, count in (("main", 3), ("egor", 5)):
        archive_dir = tmp_path / f"archive-{name}"
        archive_dir.mkdir()
        config_path = root / f"config-{name}.toml"
        write_config(config_path, archive_dir, root, storage_root=f"data-{name}")
        entries.append((name, config_path))

    make_workspace(root, entries)
    space = workspace.load(root / "photoorg.toml", project_root=root)

    connections = {}
    for entry, (_, count) in zip(space.archives, (("main", 3), ("egor", 5)),
                                 strict=True):
        config = entry.load(root)
        for path in writable_dirs(config):
            path.mkdir(parents=True, exist_ok=True)
        conn = db.connect(config.storage.database)
        db.apply_migrations(conn)
        conn.execute(
            "INSERT INTO archive_roots (unc_path, read_only, created_at) "
            "VALUES (?, 1, '2026-08-06T00:00:00+00:00')", (str(config.archive.path),))
        for index in range(count):
            rel = f"2020\\{entry.id}-{index}\\IMG.jpg"
            conn.execute(
                "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, "
                "size, state, format, first_seen_at) "
                "VALUES (1, ?, ?, 1000, 'indexed', 'jpeg', '2020-05-01T10:00:00')",
                (rel, rel.lower()))
        conn.commit()
        connections[entry.id] = (config, conn)

    yield {"root": root, "space": space, "archives": connections}
    for _, conn in connections.values():
        conn.close()


def test_workspace_is_synthesized_from_a_single_config(project: Path):
    """Проект без photoorg.toml остаётся работоспособным и получает архив «main»."""
    space = workspace.load(project_root=project)
    assert space.path is None
    assert space.ids == ("main",)
    assert space.config().archive_id == "main"


def test_duplicate_archive_identifier_is_refused(tmp_path: Path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    archive_dir = tmp_path / "archive"
    archive_dir.mkdir()
    first = write_config(root / "config-a.toml", archive_dir, root)
    make_workspace(root, [("main", first), ("main", first)])

    with pytest.raises(ConfigError, match="дважды"):
        workspace.load(root / "photoorg.toml", project_root=root)


def test_unknown_archive_is_named_not_guessed(two_archives):
    with pytest.raises(ConfigError, match="Известны"):
        two_archives["space"].config("nobody")


def test_default_archive_is_the_declared_one(tmp_path: Path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    archive_dir = tmp_path / "archive"
    archive_dir.mkdir()
    first = write_config(root / "config-a.toml", archive_dir, root)
    second = write_config(root / "config-b.toml", archive_dir, root,
                          storage_root="data-b")
    make_workspace(root, [("a", first), ("b", second)], default="b")

    space = workspace.load(root / "photoorg.toml", project_root=root)
    assert space.default_id == "b"


# --- изоляция ---------------------------------------------------------------

def test_archives_do_not_share_a_database(two_archives):
    databases = {name: config.storage.database
                 for name, (config, _) in two_archives["archives"].items()}
    assert databases["main"] != databases["egor"]
    counts = {name: conn.execute("SELECT COUNT(*) AS n FROM media_files").fetchone()["n"]
              for name, (_, conn) in two_archives["archives"].items()}
    assert counts == {"main": 3, "egor": 5}


def test_each_archive_shows_its_own_counters(two_archives):
    for server in serve(two_archives["space"]):
        session = Client(server)
        session.login()
        for name, expected in (("main", 3), ("egor", 5)):
            session.prefix = f"/a/{name}"
            status, _, payload = session.get("/")
            assert status == 200, name
            assert str(expected) in payload.decode("utf-8"), name


def test_unknown_archive_in_the_address_is_not_substituted(two_archives):
    """Неизвестный архив — 404 с перечнем, а не молчаливая подстановка первого."""
    for server in serve(two_archives["space"]):
        session = Client(server)
        session.login()
        status, _, payload = session.get("/a/nobody/", raw=True)
        assert status == 404
        assert b"main" in payload and b"egor" in payload


# --- общий справочник -------------------------------------------------------

def unit(values) -> np.ndarray:
    vector = np.asarray(values, dtype=np.float32)
    return (vector / np.linalg.norm(vector)).astype(np.float32)


def person_vector(seed: int, size: int = 16) -> np.ndarray:
    base = np.zeros(size, dtype=np.float32)
    base[seed % size] = 1.0
    return unit(base)


def store_face(conn, config, rel_path: str, vector: np.ndarray, *,
               model_sha256: str = "0" * 64,
               preprocessing_id: str | None = None) -> int:
    cursor = conn.execute(
        "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
        "state, format, first_seen_at) "
        "VALUES (1, ?, ?, 1000, 'indexed', 'jpeg', '2020-05-01T10:00:00')",
        (rel_path, rel_path.lower()))
    media_id = int(cursor.lastrowid)
    conn.execute(
        "INSERT INTO media_metadata (media_id, datetime_original, updated_at) "
        "VALUES (?, '2020-05-01T10:00:00', '2020-05-01T10:00:00')", (media_id,))
    run = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, model_name, started_at, "
        "status) VALUES ('faces', '0', ?, '2026-08-06T00:00:00+00:00', 'completed')",
        (runner.signature(),))
    box = (0.1, 0.1, 0.15, 0.15)
    payload = [{
        "ordinal": 0, "bbox": box, "geom_key": identity.geom_key(*box),
        "landmarks": json.dumps([[0.1, 0.1]] * 5), "det_score": 0.9,
        "face_px": 200.0, "sharpness": 120.0, "frontality": 1.0, "quality": 0.9,
        "quality_bin": identity.BIN_HIGH, "truncated": 0, "vector": vector,
        "crop": b"crop",
    }]
    counters, staged = runner.FaceCounters(), []
    crops = cache.face_crops_root(config.storage.cache)
    ids = runner.replace_faces(
        conn, int(run.lastrowid), media_id, payload, crops_root=crops,
        model_name="test.onnx", model_sha256=model_sha256,
        counters=counters, staged=staged)
    conn.commit()
    runner.publish_crops(conn, crops, staged, counters=counters)
    if preprocessing_id is not None:
        conn.execute("UPDATE face_embeddings SET preprocessing_id = ? "
                     "WHERE face_id = ?", (preprocessing_id, ids[0]))
    conn.commit()
    return ids[0]


def test_person_is_created_once_and_seen_in_every_archive(two_archives):
    space = two_archives["space"]
    handle = directory.connect(space.directory)
    try:
        person_id = directory.add_person(handle, "Анна", birth_year=1985)
        for _, conn in two_archives["archives"].values():
            directory.project(handle, conn)
            conn.commit()
        handle.commit()
    finally:
        handle.close()

    for name, (_, conn) in two_archives["archives"].items():
        row = conn.execute("SELECT id, name, alias FROM people").fetchone()
        assert row is not None, name
        # Идентификатор один и тот же во всех базах: `face_assignments.person_id`
        # обязан означать одного человека, а не «седьмого в этой базе».
        assert row["id"] == person_id, name
        assert row["name"] == "Анна", name


@pytest.mark.chaos
@pytest.mark.timeout(45)
def test_forget_resumes_after_process_death_with_web_and_suggestions(two_archives,
                                                                   monkeypatch):
    from photoorg.faces import people

    space = two_archives["space"]
    root = two_archives["root"]
    configs = {name: pair[0] for name, pair in two_archives["archives"].items()}
    handle = directory.connect(space.directory)
    try:
        with handle:
            person_id = directory.add_person(handle, "Synthetic person", alias="FIXTURE")
        identities = {}
        for name, (config, conn) in two_archives["archives"].items():
            directory.project(handle, conn)
            face_id = store_face(conn, config, f"{name}-fixture.jpg", person_vector(3))
            people.confirm(conn, face_id, person_id, keep_crops=True)
            identities[name] = face_id
            store_face(conn, config, f"{name}-other.jpg", person_vector(4))
            conn.commit()
    finally:
        handle.close()

    ready = root / "forget-paused"
    script = """
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from photoorg import cli, workspace
root, person_id, ready = sys.argv[1:]
root = Path(root)
space = workspace.load(root / 'photoorg.toml', project_root=root)
cli.purge.replica_notices = lambda config: []
commands = sys.modules[cli.cmd_person_forget.__module__]
cleanup = commands._forget_archive_cache
def after_archive(config):
    cleanup(config)
    if config.archive_id == 'main':
        Path(ready).touch()
        assert sys.stdin.buffer.read(1) == b'x'
        os._exit(79)
commands._forget_archive_cache = after_archive
raise SystemExit(cli.cmd_person_forget(space.config('main'),
                 SimpleNamespace(id=int(person_id), purge=True)))
"""
    with subprocess.Popen([sys.executable, "-c", script, str(root), str(person_id), str(ready)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.is_file() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.03)
            if not ready.is_file():
                child.kill()
                stdout, stderr = child.communicate(timeout=5)
                pytest.fail((stdout + stderr).decode("utf-8", "replace"))
            for server in serve(space):
                client = Client(server)
                client.login()
                status, _, _ = client.get("/a/egor/")
                assert status == 200
                assert cli.cmd_faces_suggest(configs["egor"], SimpleNamespace(quiet=True)) == (
                    cli.EXIT_OK)
            stdout, stderr = child.communicate(b"x", timeout=10)
            assert child.returncode == 79, (stdout + stderr).decode("utf-8", "replace")
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)

    monkeypatch.setattr(cli.purge, "replica_notices", lambda config: [])
    assert cli.cmd_person_forget(configs["main"], SimpleNamespace(id=person_id, purge=True)) == (
        cli.EXIT_OK)
    receipt = privacy.latest_receipt(configs["main"], person_id)
    assert receipt and not privacy.verify_receipt(space, receipt).residue
    assert {key: receipt["removed"][key] for key in ("assignments", "embeddings", "crops")} == {
        "assignments": 2, "embeddings": 2, "crops": 2}
    for name, (_, conn) in two_archives["archives"].items():
        assert conn.execute("SELECT 1 FROM face_embeddings WHERE face_id = ?",
                            (identities[name],)).fetchone() is None
        assert db.integrity(conn) == (True, [])


def test_storage_map_of_a_person_covers_every_archive(two_archives):
    """Карта хранения по человеку считается по всему пространству, а не по архиву.

    Ответ «его данные лежат вот здесь» из одного архива был бы неполным ровно
    настолько, насколько существуют остальные, и заметить это было бы нечем.
    """
    from photoorg import privacy                                  # noqa: PLC0415

    space = two_archives["space"]
    handle = directory.connect(space.directory)
    try:
        person_id = directory.add_person(handle, "Анна")
        for _, conn in two_archives["archives"].values():
            directory.project(handle, conn)
            conn.commit()
        handle.commit()
    finally:
        handle.close()

    found = privacy.person_map(space, person_id)
    assert found.known
    places = {item.where for item in found.places}
    assert {"справочник", "архив main", "архив egor"} <= places
    # Проекция заведена в обоих архивах — значит счётчики не молчат про второй.
    projections = [item for item in found.places if "проекция" in item.what]
    assert len(projections) == 2 and all(item.count == 1 for item in projections)

    for server in serve(space):
        session = Client(server)
        session.login()
        status, _, payload = session.get(f"/privacy/person/{person_id}", raw=True)
        assert status == 200
        body = payload.decode("utf-8")
        assert "архив egor" in body and "архив main" in body
        # Матрица эмбеддингов адресуется кадром, а не человеком, и стоит в
        # отдельном списке — иначе страница обещала бы точечное удаление.
        assert "адресовать его нечем" in body


def test_prototype_published_from_one_archive_is_used_by_the_other(two_archives):
    space = two_archives["space"]
    source_config, source_conn = two_archives["archives"]["main"]
    other_config, other_conn = two_archives["archives"]["egor"]

    handle = directory.connect(space.directory)
    try:
        person_id = directory.add_person(handle, "Анна")
        for _, conn in two_archives["archives"].values():
            directory.project(handle, conn)
            conn.commit()

        # Эталон живёт в первом архиве.
        face_id = store_face(source_conn, source_config, "2020\\a\\anna.jpg",
                             person_vector(1))
        source_conn.execute(
            "INSERT INTO person_prototypes (person_id, face_id, interval_start, "
            "interval_end, origin, analysis_run_id, created_at) "
            "VALUES (?,?,2020,2022,'manual',1,'2026-08-06T00:00:00+00:00')",
            (person_id, face_id))
        source_conn.commit()

        assert directory.publish(handle, source_conn, "main") == 1
        # Второму архиву нужны те же векторы, но своих эталонов у него нет.
        store_face(other_conn, other_config, "2020\\b\\somebody.jpg", person_vector(1))
        assert directory.refresh_cache(handle, other_conn, "egor") == 1
        other_conn.commit()
        handle.commit()
    finally:
        handle.close()

    matcher = suggest.Matcher(other_conn)
    assert matcher, "справочные эталоны не попали в матрицу второго архива"
    assert matcher.people == [person_id]
    assert matcher.dropped == 0
    # Свои прототипы во втором архиве отсутствуют — значит матрица собрана
    # целиком из справочника, а не «сработала бы и без него».
    local = other_conn.execute(
        "SELECT COUNT(*) AS n FROM person_prototypes").fetchone()["n"]
    assert local == 0


def test_mixed_local_models_refuse_before_building_the_matrix(two_archives):
    """Смешанные локальные векторы требуют завершить пересчёт одной моделью.

    Косинус между векторами разных препроцессингов вычисляется и выглядит
    правдоподобно, но смысла не имеет: пороги привязаны к препроцессингу. Без
    фильтра такой эталон дал бы чужое имя в зоне пакетного подтверждения.
    Отбросить только эталон недостаточно: кандидат старой модели тоже способен
    пройти числовой порог. Поэтому смешанный локальный набор целиком отказывает.
    """
    space = two_archives["space"]
    config, conn = two_archives["archives"]["main"]

    handle = directory.connect(space.directory)
    try:
        person_id = directory.add_person(handle, "Анна")
        directory.project(handle, conn)
        conn.commit()

        # Рабочие эмбеддинги архива: два лица одной моделью.
        store_face(conn, config, "2020\\a\\one.jpg", person_vector(1))
        store_face(conn, config, "2020\\a\\two.jpg", person_vector(2))
        # Эталон, посчитанный другим препроцессингом.
        foreign = store_face(conn, config, "2020\\a\\foreign.jpg", person_vector(1),
                             preprocessing_id="arcface-v0-legacy")
        conn.execute(
            "INSERT INTO person_prototypes (person_id, face_id, interval_start, "
            "interval_end, origin, analysis_run_id, created_at) "
            "VALUES (?,?,2020,2022,'manual',1,'2026-08-06T00:00:00+00:00')",
            (person_id, foreign))
        conn.commit()
        handle.commit()
    finally:
        handle.close()

    with pytest.raises(ReviewError, match="несовместим"):
        suggest.Matcher(conn)


def test_a_foreign_model_prototype_from_the_directory_is_dropped_too(two_archives):
    space = two_archives["space"]
    config, conn = two_archives["archives"]["main"]
    other_config, other_conn = two_archives["archives"]["egor"]

    handle = directory.connect(space.directory)
    try:
        person_id = directory.add_person(handle, "Анна")
        for _, item in two_archives["archives"].values():
            directory.project(handle, item)
            item.commit()

        face_id = store_face(conn, config, "2020\\a\\anna.jpg", person_vector(1),
                             model_sha256="f" * 64)
        conn.execute(
            "INSERT INTO person_prototypes (person_id, face_id, interval_start, "
            "interval_end, origin, analysis_run_id, created_at) "
            "VALUES (?,?,2020,2022,'manual',1,'2026-08-06T00:00:00+00:00')",
            (person_id, face_id))
        conn.commit()
        directory.publish(handle, conn, "main")

        store_face(other_conn, other_config, "2020\\b\\x.jpg", person_vector(3))
        directory.refresh_cache(handle, other_conn, "egor")
        other_conn.commit()
        handle.commit()
    finally:
        handle.close()

    matcher = suggest.Matcher(other_conn)
    assert matcher.dropped == 1
    assert not matcher


# --- корзина ----------------------------------------------------------------

def test_trash_is_optional_and_absent_by_default(config):
    assert config.trash.path is None
    assert config.trash.enabled is False


def test_map_tiles_are_off_by_default(config):
    """Офлайн остаётся умолчанием: тайлы включаются осознанно, а не сами."""
    assert config.map.tiles == "none"
    assert config.map.online is False
