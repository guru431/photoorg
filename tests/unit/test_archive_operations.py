from __future__ import annotations

import json
from contextlib import closing

import pytest

from photoorg import backup, cli, db, doctor, paths, workspace
from photoorg.config import ConfigError
from photoorg.scanner import runner
from photoorg.scanner.content import FULL_HASH_ALGO
from photoorg.fileops import sha256_of


def test_archive_rebind_checks_bytes_and_preserves_catalog_identity(config, archive_dir, tmp_path):
    source = archive_dir / "frame.jpg"
    source.write_bytes(b"fixture image bytes")
    target = tmp_path / "new-volume"
    target.mkdir()
    copied = target / source.name
    copied.write_bytes(b"other image bytes")
    assert cli.cmd_init(config, cli.build_parser().parse_args(["init"])) == cli.EXIT_OK
    digest, size = sha256_of(str(source))
    with closing(db.connect(config.storage.database)) as conn:
        root_id = conn.execute("SELECT id FROM archive_roots").fetchone()[0]
        conn.execute(
            "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, state, "
            "content_hash, content_hash_algo, first_seen_at) "
            "VALUES (?, ?, ?, ?, 'indexed', ?, ?, 'then')",
            (root_id, source.name, source.name, size, digest, FULL_HASH_ALGO))
        conn.commit()
        args = cli.build_parser().parse_args(["archive", "rebind", "--new-path", str(target)])
        with pytest.raises(ConfigError, match="файла"):
            cli.dispatch(config, args)
        copied.write_bytes(source.read_bytes())
        assert cli.dispatch(config, args) == cli.EXIT_OK
        assert conn.execute("SELECT unc_path FROM archive_roots").fetchone()[0] == config.archive.path
        args.yes = True
        assert cli.dispatch(config, args) == cli.EXIT_OK
        row = conn.execute("SELECT id, unc_path FROM archive_roots").fetchone()
        assert row[0] == root_id and paths.same_path(row[1], target)
        assert conn.execute("SELECT action FROM audit_log").fetchone()[0] == "archive-rebind"
        with pytest.raises(RuntimeError, match="перепривязан"):
            runner.archive_root_id(conn, config)


def test_config_check_rejects_misspelled_options_before_opening_a_catalog(config, capsys):
    with config.config_path.open("a", encoding="utf-8") as handle:
        handle.write("\n[web]\nallow_non_loopbak = true\n")
    assert cli.main(["--config", str(config.config_path), "config", "check"]) == cli.EXIT_CONFIG
    assert "allow_non_loopback" in capsys.readouterr().err
    assert not config.storage.database.exists()


def test_workspace_rejects_a_network_people_database(config, monkeypatch):
    space = workspace.of_config(config)
    monkeypatch.setattr(paths, "network_filesystem", lambda _: "cifs")
    with pytest.raises(ConfigError, match="локальном диске"):
        workspace.validate(space)


@pytest.mark.integration
def test_workspace_all_operations_and_serve_preflight_share_the_same_selection(
        project, tmp_path, make_config, monkeypatch, capsys):
    source = tmp_path / "second"
    source.mkdir()
    make_config(project / "config-second.toml", source, project, storage_root="other")
    (project / "photoorg.toml").write_text(
        '[[archive]]\nid="main"\nconfig="config.toml"\n'
        '[[archive]]\nid="second"\nconfig="config-second.toml"\n', encoding="utf-8")
    monkeypatch.setattr(workspace, "find_project_root", lambda: project)
    assert cli.main(["init", "--all"]) == cli.EXIT_OK
    space = workspace.load(project_root=project)
    assert cli.main(["backup", "create", "--all"]) == cli.EXIT_OK
    for entry in space.archives:
        scope = entry.load(project)
        snapshot = backup.latest(scope.backup.path, database=scope.storage.database)
        assert snapshot and backup.companion_of(snapshot).is_file()
    monkeypatch.setattr(doctor, "run", lambda _: [doctor.Check("Fixture", doctor.OK, "ok")])
    capsys.readouterr()
    assert cli.main(["doctor", "--all", "--json"]) == cli.EXIT_OK
    assert set(json.loads(capsys.readouterr().out)["archives"]) == {"main", "second"}
    with closing(db.connect(space.config("second").storage.database)) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version=?", (db.schema_version(conn),))
        conn.commit()
    monkeypatch.setattr(cli.web, "create", lambda *_, **__: pytest.fail("serve opened a socket"))
    assert cli.main(["serve"]) == cli.EXIT_ERROR
    assert "second" in capsys.readouterr().err
