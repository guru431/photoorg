"""Backup and recovery commands against the official age executable."""

from __future__ import annotations

import os
import subprocess
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from photoorg import ageio, backup, cli, db, directory, doctor, exports, preflight, workspace


@pytest.mark.integration
@pytest.mark.parametrize("legacy", [False, True], ids=["hybrid", "x25519"])
def test_real_age_encrypts_verifies_and_restores_both_artifacts(config, tmp_path, legacy):
    available = os.environ.get("PHOTOORG_TEST_AGE_PATH")
    if not available:
        pytest.skip("set PHOTOORG_TEST_AGE_PATH to the official age executable")
    tool = Path(available)
    keygen = tool.with_name("age-keygen" + tool.suffix)
    identity = tmp_path / "test.key"
    wrong = tmp_path / "wrong.key"
    flags = ["-pq=false"] if legacy else []
    for path in (identity, wrong):
        subprocess.run([str(keygen), *flags, "-o", str(path)], capture_output=True, check=True, timeout=30)
    recipient = subprocess.run([str(keygen), "-y", str(identity)], capture_output=True,
                               check=True, timeout=30, text=True).stdout.strip()
    config = replace(config, age_path=tool,
                     backup=replace(config.backup, keep=1, encrypt_recipient=recipient))
    directory_path = workspace.of_config(config).directory
    with (closing(db.connect(config.storage.database)) as catalog,
          closing(directory.connect(directory_path)) as people):
        db.apply_migrations(catalog)
        directory.add_person(people, "Synthetic archive marker")
        people.commit()
        directory.project(people, catalog)
        catalog.commit()

    def run(*arguments):
        return cli.dispatch(config, cli.build_parser().parse_args(arguments))

    assert run("backup", "create") == cli.EXIT_OK
    previous = backup.latest(config.backup.path, database=config.storage.database)
    assert run("backup", "create", "--encrypt") == cli.EXIT_OK
    encrypted = backup.latest(config.backup.path, database=config.storage.database)
    assert encrypted.suffix == ".age"
    assert previous.exists()
    assert encrypted.read_bytes().startswith(ageio.HEADER)
    assert backup.companion_of(encrypted).read_bytes().startswith(ageio.HEADER)
    status = backup.status_of(encrypted)
    assert status["plaintext_sha256"] and status["people_plaintext_sha256"]
    assert preflight.backup_problem(config.backup.path, database=config.storage.database, full=True) is None
    assert doctor.check_backup(config).details["encrypted"]
    assert run("backup", "verify") == cli.EXIT_ERROR
    assert run("backup", "verify", "--decrypt", str(identity)) == cli.EXIT_OK
    assert run("backup", "drill", "--decrypt", str(wrong)) == cli.EXIT_ERROR
    assert run("backup", "drill", "--decrypt", str(identity)) == cli.EXIT_OK

    output = config.storage.exports / "manual.age"
    assert run("recovery", "export", "--encrypt", "--file", str(output)) == cli.EXIT_OK
    assert output.read_bytes().startswith(ageio.HEADER)
    assert output in exports.released_files(config)
    original = output.read_bytes()
    assert run("recovery", "export", "--encrypt", "--file", str(output)) == cli.EXIT_CONFIG
    assert output.read_bytes() == original
    assert run("recovery", "plan", "--file", str(output)) == cli.EXIT_ERROR
    assert run("recovery", "plan", "--file", str(output), "--decrypt", str(identity)) == cli.EXIT_OK
    assert run("recovery", "apply", "--file", str(output), "--decrypt", str(identity)) == cli.EXIT_OK
    assert not list(config.storage.database.parent.glob("photoorg-age-*"))
