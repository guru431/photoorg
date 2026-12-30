"""Журнал удаления переживает занятый архив и не доверяет ручной отметке техники."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from photoorg import cli, db, directory, doctor, locking, privacy
from photoorg.faces import people
from photoorg.media import cache, packstore


@pytest.fixture
def two_archives(config, tmp_path, monkeypatch):
    configurations = [replace(config, archive_id=name, storage=replace(
        config.storage, database=tmp_path / name / "catalog.sqlite3",
        cache=tmp_path / f"cache-{name}")) for name in ("first", "second")]
    directory_path = tmp_path / "people.sqlite3"
    handle = directory.connect(directory_path)
    person_id = directory.add_person(handle, "Тестовый человек", alias="P01")
    handle.commit()
    for item in configurations:
        conn = db.connect(item.storage.database)
        db.apply_migrations(conn)
        directory.project(handle, conn)
        conn.commit()
        conn.close()
    handle.close()
    space = SimpleNamespace(
        root=tmp_path, directory=directory_path, ids=("first", "second"),
        archives=tuple(SimpleNamespace(id=item.archive_id,
                                       load=lambda root, value=item: value)
                       for item in configurations))
    monkeypatch.setattr(cli.workspace, "of_config", lambda settings: space)
    monkeypatch.setattr(cli.purge, "replica_notices", lambda settings: [])
    return configurations, space, person_id


def test_forget_refuses_restored_catalog_of_a_different_directory(two_archives, tmp_path):
    configs, space, person_id = two_archives
    other = directory.connect(tmp_path / "other-people.sqlite3")
    foreign_db = db.connect(tmp_path / "foreign.sqlite3")
    try:
        db.apply_migrations(foreign_db)
        assert directory.add_person(other, "Другой человек", alias="P01") == person_id
        directory.project(other, foreign_db)
        foreign_db.commit()
        replaced = db.connect(configs[1].storage.database)
        try:
            foreign_db.backup(replaced)
        finally:
            replaced.close()
    finally:
        foreign_db.close()
        other.close()
    args = SimpleNamespace(id=person_id, purge=True)
    for _ in range(2):
        assert cli.cmd_person_forget(configs[0], args) == cli.EXIT_ERROR
        local = db.connect(configs[1].storage.database)
        try:
            assert local.execute("SELECT name FROM people WHERE id = ?", (person_id,)
                                 ).fetchone()[0] == "Другой человек"
        finally:
            local.close()
    receipt = privacy.latest_receipt(configs[0], person_id)
    assert {place["target"]: place["state"] for place in receipt["places"]}["archive:second"] == (
        "failed")


def test_forget_removes_packed_crop_and_history_from_second_archive(two_archives):
    configs, space, person_id = two_archives
    cfg = configs[1]
    key = "aa/00000001-00-test.jpg"
    packed = packstore.attach(cfg, writable=True)
    try:
        packed.add_many(cache.KIND_FACE_CROPS, [(key, b"test crop")])
        assert packed.has(cache.KIND_FACE_CROPS, key)
        container = packed.pack_path(cache.KIND_FACE_CROPS, packed.locate(cache.KIND_FACE_CROPS, key)[0])
    finally:
        cache.forget_store(packed)
        packed.close()
    conn = db.connect(cfg.storage.database)
    try:
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) VALUES (1, 'x','now')")
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key,"
            "state, first_seen_at) VALUES (1, 1, 'a.jpg', 'a.jpg', 'indexed','now')")
        conn.execute("INSERT INTO analysis_runs (id, stage, app_version, started_at, status) "
                     "VALUES (1, 'faces', 'test', 'now', 'completed')")
        conn.execute(
            "INSERT INTO face_detections (id, media_id, analysis_run_id, ordinal, "
            "bbox_x, bbox_y, bbox_w, bbox_h, landmarks, det_score, quality_bin, crop_key, "
            "created_at) VALUES (1,1,1,0,0,0,1,1,'[]',0.9,'high',?,'now')", (key,))
        people.confirm(conn, 1, person_id, keep_crops=True)
        conn.commit()
        assert conn.execute("SELECT person_key FROM face_assignment_undo").fetchone()[0] == (
            person_id)
        assert cli.cmd_person_forget(configs[0], SimpleNamespace(id=person_id, purge=True)) == (
            cli.EXIT_OK)
        assert conn.execute("SELECT COUNT(*) FROM face_assignment_undo").fetchone()[0] == 0
        log = conn.execute("SELECT object_id, new_value FROM audit_log "
                           "WHERE action = 'face-confirm'").fetchone()
        assert tuple(log) == (None, None)
    finally:
        conn.close()
    packed = packstore.attach(cfg)
    try:
        assert packed.read(cache.KIND_FACE_CROPS, key) is None
    finally:
        cache.forget_store(packed)
        packed.close()
    assert not container.exists()
    receipt = privacy.latest_receipt(configs[0], person_id)
    assert not privacy.verify_receipt(space, receipt).residue


def test_forget_resumes_only_the_busy_archive(two_archives, monkeypatch):
    configurations, space, person_id = two_archives
    write = cli._person_write
    calls = []

    def once_busy(settings, operation):
        calls.append(settings.archive_id)
        if settings.archive_id == "second":
            raise locking.LockBusy(None, settings.storage.lock_file)
        return write(settings, operation)

    args = SimpleNamespace(id=person_id, purge=True)
    monkeypatch.setattr(cli, "_person_write", once_busy)
    assert cli.cmd_person_forget(configurations[0], args) == cli.EXIT_ERROR
    handle = directory.connect(space.directory)
    assert directory.person(handle, person_id) is None
    assert not directory.forget_state(handle, person_id).complete
    handle.close()

    def available(settings, operation):
        calls.append(settings.archive_id)
        return write(settings, operation)

    monkeypatch.setattr(cli, "_person_write", available)
    assert cli.cmd_person_forget(configurations[0], args) == cli.EXIT_OK
    assert calls == ["first", "second", "second"]
    handle = directory.connect(space.directory)
    assert directory.forget_state(handle, person_id).complete
    handle.close()
    receipt = privacy.latest_receipt(configurations[0], person_id)
    assert all(row["state"] == "done" for row in receipt["places"])


def test_forget_reopens_archive_after_replica_restores_it(two_archives, tmp_path):
    configurations, space, person_id = two_archives
    config = configurations[0]
    snapshot = db.connect(tmp_path / "snapshot.sqlite3")
    conn = db.connect(config.storage.database)
    try:
        conn.backup(snapshot)
    finally:
        conn.close()
    args = SimpleNamespace(id=person_id, purge=True)
    try:
        assert cli.cmd_person_forget(config, args) == cli.EXIT_OK
        before = privacy.latest_receipt(config, person_id)
        conn = db.connect(config.storage.database)
        try:
            snapshot.backup(conn)
        finally:
            conn.close()
        assert privacy.verify_receipt(space, before).residue
        assert cli.cmd_person_forget(config, args) == cli.EXIT_OK
        after = privacy.latest_receipt(config, person_id)
        assert not privacy.verify_receipt(space, after).residue
        assert after["previous_receipt"] == before["fingerprint"]
    finally:
        snapshot.close()


def test_verify_reports_archive_removed_or_replaced_in_workspace(two_archives):
    configurations, space, person_id = two_archives
    config = configurations[0]
    assert cli.cmd_person_forget(config, SimpleNamespace(id=person_id, purge=True)) == cli.EXIT_OK
    receipt = privacy.latest_receipt(config, person_id)
    removed = SimpleNamespace(**(vars(space) | {"archives": space.archives[:1]}))
    assert any(note.startswith("second:") for note in
               privacy.verify_receipt(removed, receipt).unreadable)

    other = replace(configurations[1], storage=replace(
        configurations[1].storage, database=space.root / "replacement.sqlite3"))
    replaced = SimpleNamespace(**(vars(space) | {"archives": (
        space.archives[0], SimpleNamespace(id="second", load=lambda root: other))}))
    assert any(note.startswith("second:") for note in
               privacy.verify_receipt(replaced, receipt).unreadable)


def test_forget_deduplicates_replicas_and_keeps_confirmed_designations(two_archives, monkeypatch):
    configurations, space, person_id = two_archives
    first = replace(configurations[0], privacy={"replicas": ["shared", "first"]})
    second = replace(configurations[1], privacy={"replicas": ["second", "shared"]})
    space.archives = (SimpleNamespace(id="first", load=lambda root: first),
                      SimpleNamespace(id="second", load=lambda root: second))
    monkeypatch.setattr(cli.purge, "replica_notices", lambda config: config.privacy["replicas"])
    args = SimpleNamespace(id=person_id, purge=True)
    assert cli.cmd_person_forget(first, args) == cli.EXIT_ERROR
    assert cli.cmd_person_confirm_forget(first, SimpleNamespace(
        id=person_id, target="replica:1")) == cli.EXIT_ERROR
    space.archives = tuple(reversed(space.archives))
    assert cli.cmd_person_forget(first, args) == cli.EXIT_ERROR
    receipt = privacy.latest_receipt(first, person_id)
    replicas = {item["detail"]: item["state"] for item in receipt["places"]
                if item["kind"] == "human"}
    assert replicas == {"shared": "done", "first": "pending", "second": "pending"}


@pytest.mark.parametrize("target", ["archive:first", "cache:first", "directory"])
def test_confirm_forget_refuses_technical_targets(two_archives, target):
    configurations, space, person_id = two_archives
    handle = directory.connect(space.directory)
    directory.plan_forget(handle, person_id, archive_ids=list(space.ids), replicas=[])
    handle.commit()
    handle.close()

    result = cli.cmd_person_confirm_forget(
        configurations[0], SimpleNamespace(id=person_id, target=target))

    assert result == cli.EXIT_ERROR
    handle = directory.connect(space.directory)
    state = directory.forget_state(handle, person_id)
    handle.close()
    assert next(item.state for item in state.targets if item.target == target) == "pending"


def test_confirm_forget_accepts_human_targets(two_archives):
    configurations, space, person_id = two_archives
    handle = directory.connect(space.directory)
    directory.plan_forget(handle, person_id, archive_ids=[], replicas=["копия"])
    handle.commit()
    handle.close()

    assert cli.cmd_person_confirm_forget(
        configurations[0], SimpleNamespace(id=person_id, target="replica:1")) == cli.EXIT_ERROR
    handle = directory.connect(space.directory)
    state = directory.forget_state(handle, person_id)
    handle.close()
    assert next(item.state for item in state.targets if item.target == "replica:1") == "done"


@pytest.mark.parametrize("previous", [None, {"measured_at": "2026-11-01"}])
def test_completed_human_confirmation_reports_missing_measurements(
        two_archives, monkeypatch, capsys, previous):
    configurations, space, person_id = two_archives
    handle = directory.connect(space.directory)
    try:
        directory.plan_forget(handle, person_id, archive_ids=[], replicas=["копия"])
        directory.mark_forgotten(handle, person_id, "directory")
        handle.commit()
    finally:
        handle.close()
    config = configurations[0]
    with monkeypatch.context() as legacy:
        legacy.setattr(privacy, "latest_receipt", lambda *a: previous)
        assert cli.cmd_person_confirm_forget(
            config, SimpleNamespace(id=person_id, target="replica:1")) == cli.EXIT_OK
    assert "счётчики удаления недоступны" in capsys.readouterr().err
    payload = privacy.latest_receipt(config, person_id)
    assert payload["removed"] == {}
    assert payload["measured_at"] == (previous["measured_at"] if previous else None)


def test_forget_commits_each_target_and_keeps_counts_without_a_receipt(
        two_archives, monkeypatch):
    configurations, space, person_id = two_archives
    calls = []
    write = cli._person_write

    def interrupted(settings, operation):
        calls.append(settings.archive_id)
        if settings.archive_id == "second":
            raise KeyboardInterrupt
        return write(settings, operation) | {"assignments": 3, "embeddings": 5}

    monkeypatch.setattr(cli, "_person_write", interrupted)
    args = SimpleNamespace(id=person_id, purge=True)
    with pytest.raises(KeyboardInterrupt):
        cli.cmd_person_forget(configurations[0], args)
    handle = directory.connect(space.directory)
    try:
        state = directory.forget_state(handle, person_id)
        assert {item.target for item in state.targets if item.state == "done"} == {
            "archive:first", "cache:first"}
    finally:
        handle.close()
    assert privacy.latest_receipt(configurations[0], person_id) is None

    def resume(settings, operation):
        calls.append(settings.archive_id)
        return write(settings, operation)

    monkeypatch.setattr(cli, "_person_write", resume)
    assert cli.cmd_person_forget(configurations[0], args) == cli.EXIT_OK
    assert calls == ["first", "second", "second"]
    receipt = privacy.latest_receipt(configurations[0], person_id)
    assert receipt["removed"]["assignments"] == 3
    assert receipt["removed"]["embeddings"] == 5
    # Повтор уже завершённого удаления не удваивает счётчики из журнала.
    assert cli.cmd_person_forget(configurations[0], args) == cli.EXIT_OK
    assert privacy.latest_receipt(configurations[0], person_id)["removed"] == receipt["removed"]


def test_forget_combines_an_old_receipt_and_a_new_completed_target(
        two_archives, monkeypatch):
    configurations, _, person_id = two_archives
    write = cli._person_write

    def busy_second(settings, operation):
        if settings.archive_id == "second":
            raise locking.LockBusy(None, settings.storage.lock_file)
        return write(settings, operation) | {"assignments": 3}

    args = SimpleNamespace(id=person_id, purge=True)
    monkeypatch.setattr(cli, "_person_write", busy_second)
    assert cli.cmd_person_forget(configurations[0], args) == cli.EXIT_ERROR

    def measured(settings, operation):
        return write(settings, operation) | {"assignments": 2}

    drop = directory.drop_person

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_person_write", measured)
    monkeypatch.setattr(directory, "drop_person", interrupt)
    with pytest.raises(KeyboardInterrupt):
        cli.cmd_person_forget(configurations[0], args)
    monkeypatch.setattr(directory, "drop_person", drop)
    assert cli.cmd_person_forget(configurations[0], args) == cli.EXIT_OK
    assert privacy.latest_receipt(configurations[0], person_id)["removed"]["assignments"] == 5


def test_corrupt_journal_counts_are_refused_before_more_deletion(two_archives, monkeypatch, capsys):
    configurations, space, person_id = two_archives
    handle = directory.connect(space.directory)
    try:
        directory.plan_forget(handle, person_id, archive_ids=list(space.ids), replicas=[])
        directory.mark_forgotten(handle, person_id, "archive:first", detail='{"removed":')
        handle.commit()
    finally:
        handle.close()

    def unexpected(*args):
        pytest.fail("удаление не должно начинаться с повреждёнными счётчиками")

    monkeypatch.setattr(cli, "_person_write", unexpected)
    assert cli.cmd_person_forget(
        configurations[0], SimpleNamespace(id=person_id, purge=True)) == cli.EXIT_ERROR
    assert "повреждены счётчики цели archive:first" in capsys.readouterr().err


@pytest.mark.parametrize("error", [locking.LockBusy(None, "test"), cli.review.ReviewError("bad")])
def test_circle_projects_other_archives_after_a_refusal(two_archives, monkeypatch, capsys, error):
    configurations, _, person_id = two_archives
    calls = []
    write = cli._person_write

    def once_failing(settings, operation):
        calls.append(settings.archive_id)
        if settings.archive_id == "first":
            raise error
        return write(settings, operation)

    monkeypatch.setattr(cli, "_person_write", once_failing)
    assert cli.cmd_person_circle(
        configurations[0], SimpleNamespace(id=person_id, out=False)) == cli.EXIT_OK
    assert calls == ["first", "second"]
    assert "Архив first пропущен" in capsys.readouterr().err


def test_new_person_does_not_reuse_an_id_with_a_forget_journal(two_archives):
    _, space, person_id = two_archives
    handle = directory.connect(space.directory)
    try:
        directory.plan_forget(handle, person_id, archive_ids=list(space.ids), replicas=[])
        directory.drop_person(handle, person_id)
        with pytest.raises(directory.DirectoryError, match="псевдоним"):
            directory.add_person(handle, "Другой человек", alias="P01")
        new_id = directory.add_person(handle, "Другой человек")
        assert directory.person(handle, new_id)["alias"] == "P02"
        with pytest.raises(directory.DirectoryError, match="псевдоним"):
            directory.update_person(handle, new_id, alias="P01")
        handle.commit()
        assert new_id > person_id
        assert not directory.forget_state(handle, new_id).targets
        assert directory.forget_state(handle, person_id).targets
    finally:
        handle.close()


def test_cli_add_projects_every_initialized_archive_and_records_audit(two_archives):
    configs, _space, person_id = two_archives
    args = SimpleNamespace(name="Новый тестовый человек", alias=None, birth_year="1985")
    assert cli.cmd_person_add(configs[0], args) == cli.EXIT_OK
    for config in configs:
        conn = db.connect(config.storage.database, read_only=True)
        try:
            assert tuple(conn.execute("SELECT id, birth_year FROM people ORDER BY id DESC "
                                      "LIMIT 1").fetchone()) == (person_id + 1, 1985)
            assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'person-add' "
                                "AND object_id = ?", (person_id + 1,)).fetchone()[0] == 1
        finally:
            conn.close()


def test_doctor_warns_about_a_lagging_projection(two_archives):
    configs, space, _person_id = two_archives
    config = configs[0]
    assert doctor.check_people_projection(config).status == doctor.OK
    handle = directory.connect(space.directory)
    try:
        with directory.write_transaction(handle):
            directory.add_person(handle, "Ещё один тестовый человек")
        check = doctor.check_people_projection(config)
        assert check.status == doctor.WARN
        assert check.details == {"pending": 1}
    finally:
        handle.close()


def test_committed_forget_plan_blocks_projection_before_directory_is_dropped(two_archives):
    configs, space, person_id = two_archives
    writer = directory.connect(space.directory)
    reader = directory.connect(space.directory, read_only=True)
    archive = db.connect(configs[0].storage.database)
    try:
        directory.plan_forget(writer, person_id, archive_ids=list(space.ids), replicas=[])
        writer.commit()
        archive.execute("DELETE FROM people WHERE id = ?", (person_id,))
        directory.project(reader, archive)
        assert directory.person(writer, person_id) is not None
        assert people.person(archive, person_id) is None
    finally:
        archive.close()
        reader.close()
        writer.close()


def test_pending_crop_prevents_a_clean_receipt_and_is_retried(two_archives, monkeypatch):
    configs, space, person_id = two_archives
    config = configs[0]
    key = "aa/00000001-test.jpg"
    crop = cache.face_crops_root(config.storage.cache) / key
    crop.parent.mkdir(parents=True)
    crop.write_bytes(b"synthetic face crop")
    conn = db.connect(config.storage.database)
    try:
        cache.enqueue_deletion(conn, cache.KIND_FACE_CROPS, key, reason="confirm")
        conn.commit()
    finally:
        conn.close()

    def unavailable(*_args, **_kwargs):
        raise OSError("cache temporarily unavailable")

    args = SimpleNamespace(id=person_id, purge=True)
    with monkeypatch.context() as patch:
        patch.setattr(cache, "remove", unavailable)
        assert cli.cmd_person_forget(config, args) == cli.EXIT_ERROR
    assert crop.exists()
    assert privacy.person_map(space, person_id).residue >= 1
    assert cli.cmd_person_forget(config, args) == cli.EXIT_OK
    assert not crop.exists()
    assert privacy.person_map(space, person_id).residue == 0


def test_matrix_failure_keeps_archive_data_retryable(two_archives, monkeypatch):
    configurations, space, person_id = two_archives
    from photoorg.faces import embcache

    settings = configurations[0]
    matrix = embcache.root(settings.storage.cache) / "vectors-test.npy"
    matrix.parent.mkdir(parents=True)
    matrix.write_bytes(b"biometrics")
    remove = embcache.os.remove

    def denied(item):
        if getattr(item, "name", None) == matrix.name:
            raise PermissionError("нет доступа")
        return remove(item)

    monkeypatch.setattr(embcache.os, "remove", denied)
    args = SimpleNamespace(id=person_id, purge=True)
    assert cli.cmd_person_forget(settings, args) == cli.EXIT_ERROR
    conn = db.connect(settings.storage.database)
    assert conn.execute("SELECT id FROM people WHERE id = ?", (person_id,)).fetchone()
    conn.close()
    assert matrix.exists()
    handle = directory.connect(space.directory)
    state = directory.forget_state(handle, person_id)
    handle.close()
    assert next(item.state for item in state.targets
                if item.target == "archive:first") == "failed"

    monkeypatch.setattr(embcache.os, "remove", remove)
    assert cli.cmd_person_forget(settings, args) == cli.EXIT_OK
    assert not matrix.exists()
