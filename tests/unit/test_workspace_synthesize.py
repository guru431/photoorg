"""Одноархивное пространство проверяет справочник людей так же, как `photoorg.toml`.

`load()` после сборки пространства зовёт `validate()`: справочник с именами и
биометрией не должен лежать внутри корня ни одного архива. `synthesize()` эту
проверку пропускал, и временный архив, открытый поверх `data/`, проходил молча
(ревью 2026-10-26). Модели и GeoNames здесь вынесены из `data/`: иначе
конфигурация такого временного архива непригодна сама по себе и до проверки
справочника дело не доходит.
"""

from __future__ import annotations

import pytest

from photoorg import config as config_mod
from photoorg import scratch, workspace
from photoorg.config import ConfigError


def test_scratch_archive_over_the_directory_is_refused(tmp_path, project,
                                                      archive_dir, make_config):
    make_config(project / "config.toml", archive_dir, project,
                models=str(tmp_path / "models").replace("\\", "/"),
                geodata=str(tmp_path / "geodata").replace("\\", "/"))
    config = config_mod.load(project / "config.toml", project_root=project)
    config.storage.root.mkdir(parents=True, exist_ok=True)
    space = workspace.load(project_root=project)
    scratch.open_folder(config, space, str(config.storage.root),
                        archive_id="over-data")

    with pytest.raises(ConfigError, match=r"\[workspace\]\.directory"):
        workspace.load(project_root=project)
    with pytest.raises(ConfigError, match=r"\[workspace\]\.directory"):
        workspace.of_config(config)


@pytest.mark.parametrize("content, field", [
    ('archive = "not tables"', "archive"),
    ('archive = ["not a table"]', "archive"),
    ('[[archive]]\nid = 5', "id"),
    ('[[archive]]\nid = "main"\nconfig = ["config.toml"]', "config"),
    ('[[archive]]\nid = "main"\nconfig = "config.toml"\ntitle = 42', "title"),
    ('workspace = false\n[[archive]]\nid = "main"\nconfig = "config.toml"', "workspace"),
    ('[workspace]\ndefault = ["main"]\n[[archive]]\nid = "main"\nconfig = "config.toml"',
     "default"),
    ('[workspace]\ndirectory = 42\n[[archive]]\nid = "main"\nconfig = "config.toml"',
     "directory"),
])
def test_wrong_toml_field_types_are_config_errors(project, content, field):
    setting = project / "photoorg.toml"
    setting.write_text(content, encoding="utf-8")

    with pytest.raises(ConfigError, match=rf"photoorg\.toml.*{field}"):
        workspace.load(project_root=project)


def test_plain_single_archive_still_loads(project):
    space = workspace.load(project_root=project)
    assert space.ids == ("main",)


def test_explicit_scratch_config_uses_the_shared_people_directory(project, tmp_path):
    space = workspace.load(project_root=project)
    folder = tmp_path / "scratch-source"
    folder.mkdir()
    entry = scratch.open_folder(space.config(), space, str(folder), archive_id="s-test")
    settings = config_mod.load(entry.config_path, project_root=project)

    from_config = workspace.of_config(settings)

    assert from_config.directory == space.directory
    assert from_config.ids == ("main", "s-test")
