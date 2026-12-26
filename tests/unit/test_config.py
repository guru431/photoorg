"""Проверки конфигурации: рабочий каталог не может оказаться внутри архива."""

from __future__ import annotations

import pytest

from photoorg import config as config_mod
from photoorg.config import ConfigError


def test_relative_paths_resolve_from_project_root(project, config):
    assert config.storage.database == project / "data" / "catalog.sqlite3"
    assert config.storage.lock_file == project / "data" / "catalog.lock"


@pytest.mark.parametrize("count,expected", [(6, 6), (None, 8)])
def test_cpu_default_matches_loaded_config(project, monkeypatch, count, expected):
    monkeypatch.setattr(config_mod.os, "cpu_count", lambda: count)
    path = project / "config.toml"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("cpu_workers = 2", ""), encoding="utf-8")
    assert config_mod.load(path, project_root=project).processing.cpu_workers == expected
    assert config_mod.ProcessingConfig().cpu_workers == expected


def test_cache_inside_archive_is_rejected(archive_dir, project, make_config):
    make_config(project / "config.toml", archive_dir, project,
                storage_root=str(archive_dir / "photoorg-data"))
    with pytest.raises(ConfigError, match="внутри архивного корня"):
        config_mod.load(project / "config.toml", project_root=project)


def test_backup_inside_archive_is_rejected(archive_dir, project, make_config):
    make_config(project / "config.toml", archive_dir, project,
                backup_path=str(archive_dir / "backup"))
    with pytest.raises(ConfigError, match="внутри архивного корня"):
        config_mod.load(project / "config.toml", project_root=project)


def test_backup_in_cloud_folder_is_rejected(tmp_path, archive_dir, project,
                                            make_config, monkeypatch):
    cloud = tmp_path / "OneDrive"
    (cloud / "photos-backup").mkdir(parents=True)
    monkeypatch.setenv("OneDrive", str(cloud))
    make_config(project / "config.toml", archive_dir, project,
                backup_path=str(cloud / "photos-backup"))
    with pytest.raises(ConfigError, match="синхронизируемом каталоге"):
        config_mod.load(project / "config.toml", project_root=project)


# Каждый писательский путь проверяется отдельно: неполный список в `validate`
# однажды уже пропускал models, geodata и каталог ExifTool.
WRITABLE_OVERRIDES = {
    "[storage].root": "storage_root",
    "[storage].database": "database",
    "[storage].cache": "cache",
    "[storage].models": "models",
    "[storage].geodata": "geodata",
    "[storage].exports": "exports",
    "[storage].reports": "reports",
    "[storage].logs": "logs",
    "[backup].path": "backup_path",
    "[tools].exiftool_path": "exiftool",
}


@pytest.mark.parametrize("name,override", sorted(WRITABLE_OVERRIDES.items()))
def test_every_writable_path_is_rejected_inside_archive(archive_dir, project,
                                                        make_config, name, override):
    target = archive_dir / "внутри" / "путь"
    if override == "exiftool":
        target = target / "exiftool.exe"
    make_config(project / "config.toml", archive_dir, project, **{override: str(target)})
    with pytest.raises(ConfigError, match="внутри архивного корня"):
        config_mod.load(project / "config.toml", project_root=project)


@pytest.mark.parametrize("name,override", sorted(WRITABLE_OVERRIDES.items()))
def test_every_writable_path_is_rejected_in_cloud(tmp_path, archive_dir, project,
                                                  make_config, monkeypatch,
                                                  name, override):
    cloud = tmp_path / "OneDrive"
    cloud.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OneDrive", str(cloud))
    target = cloud / "photos" / "путь"
    if override == "exiftool":
        target = target / "exiftool.exe"
    make_config(project / "config.toml", archive_dir, project, **{override: str(target)})
    with pytest.raises(ConfigError, match="синхронизируемом каталоге"):
        config_mod.load(project / "config.toml", project_root=project)


def test_writable_dirs_creates_parent_for_database(config):
    dirs = config_mod.writable_dirs(config)
    assert config.storage.database not in dirs
    assert config.storage.database.parent in dirs
    assert config.exiftool_path not in dirs
    assert config.exiftool_path.parent in dirs


def test_missing_archive_path_is_rejected(project):
    (project / "config.toml").write_text("[storage]\nroot = 'data'\n", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"\[archive\].path"):
        config_mod.load(project / "config.toml", project_root=project)


def test_previews_inside_archive_is_rejected(archive_dir, project, make_config):
    make_config(project / "config.toml", archive_dir, project,
                previews=str(archive_dir / "previews"))
    with pytest.raises(ConfigError, match="previews"):
        config_mod.load(project / "config.toml", project_root=project)


def test_previews_in_cloud_folder_is_rejected(tmp_path, archive_dir, project,
                                              make_config, monkeypatch):
    """Конвейер пишет туда каждый preview — это место записи, а не чужое дерево.

    При рабочем объёме там 6.97 ГБ личных изображений, и «только читаем» в
    комментарии не мешало им уехать в облако.
    """
    cloud = tmp_path / "OneDrive"
    (cloud / "previews").mkdir(parents=True)
    monkeypatch.setenv("OneDrive", str(cloud))
    make_config(project / "config.toml", archive_dir, project,
                previews=str(cloud / "previews"))
    with pytest.raises(ConfigError, match="синхронизируемом каталоге"):
        config_mod.load(project / "config.toml", project_root=project)


def test_previews_is_in_the_writable_registry(archive_dir, project, make_config,
                                              tmp_path):
    previews = tmp_path / "previews"
    make_config(project / "config.toml", archive_dir, project, previews=previews)
    config = config_mod.load(project / "config.toml", project_root=project)
    assert "[storage].previews" in dict(config_mod.writable_paths(config))


def test_map_pack_inside_archive_is_rejected(archive_dir, project, make_config):
    """Сборка пакета заменяет цель целиком — путь внутри архива стёр бы кадр."""
    path = project / "config.toml"
    make_config(path, archive_dir, project)
    container = str(archive_dir / "tiles.pack").replace("\\", "\\\\")
    path.write_text(path.read_text(encoding="utf-8")
                    + f'\n[map]\ntiles = "pack"\npack = "{container}"\n',
                    encoding="utf-8")
    with pytest.raises(ConfigError, match="внутри архивного корня"):
        config_mod.load(path, project_root=project)


def test_previews_and_map_pack_are_not_created_by_init(archive_dir, project,
                                                       make_config, tmp_path):
    """Оба живут на сервере: пустой каталог на месте неподключённой шары хуже,
    чем его отсутствие — превью начали бы строиться на локальный диск."""
    previews = tmp_path / "previews"
    make_config(project / "config.toml", archive_dir, project, previews=previews)
    config = config_mod.load(project / "config.toml", project_root=project)
    assert previews not in config_mod.writable_dirs(config)


def test_writable_target_check_refuses_an_ad_hoc_path(config, archive_dir):
    """Путь, пришедший аргументом команды, проходит тот же реестр."""
    with pytest.raises(ConfigError, match="внутри архивного корня"):
        config_mod.check_writable_target(config, "--container",
                                         archive_dir / "tiles.pack")
    config_mod.check_writable_target(config, "--container",
                                     config.storage.root / "tiles.pack")


def test_output_target_refuses_a_foreign_existing_file(config, tmp_path):
    """`--output` поверх чужого файла — отказ до первой записи.

    Воспроизведение 2026-08-09: `recovery export --file <архив>/family-photo.jpg`
    возвращал 0 и оставлял на месте кадра JSONL. Вне архива было то же самое,
    только без единственной проверки, которая тогда существовала.
    """
    photo = tmp_path / "family-photo.jpg"
    photo.write_bytes(b"\xff\xd8\xff\xe0 not a bundle")
    with pytest.raises(ConfigError, match="не является прежним выпуском"):
        config_mod.check_output_target(config, "--file", photo,
                                       marker='{"archive_id":')


def test_output_target_accepts_its_own_previous_release(config, tmp_path):
    """Свой прежний выпуск того же формата заменяется без вопросов."""
    bundle = tmp_path / "recovery-bundle.jsonl"
    bundle.write_text('{"archive_id": "main", "kind": "header"}\n', encoding="utf-8")
    config_mod.check_output_target(config, "--file", bundle,
                                   marker='{"archive_id":')


def test_output_target_accepts_csv_with_bom(config, tmp_path):
    """CSV-выгрузки пишутся в `utf-8-sig`: свой файл узнаётся и с BOM."""
    report = tmp_path / "duplicates.csv"
    report.write_text("group_id;kind;class\n", encoding="utf-8-sig")
    config_mod.check_output_target(config, "--output", report,
                                   marker="group_id;kind;class")


def test_output_target_refuses_a_directory(config, tmp_path):
    target = tmp_path / "каталог"
    target.mkdir()
    with pytest.raises(ConfigError, match="не обычный файл"):
        config_mod.check_output_target(config, "--output", target, marker="x")


def test_output_target_inside_archive_is_rejected(config, archive_dir):
    """Реестр остаётся первым рубежом: путь в архив отвергается до чтения."""
    with pytest.raises(ConfigError, match="внутри архивного корня"):
        config_mod.check_output_target(config, "--file",
                                       archive_dir / "bundle.jsonl", marker="x")


def test_output_target_allows_a_new_file(config, tmp_path):
    config_mod.check_output_target(config, "--output", tmp_path / "нового-нет.csv",
                                   marker="x")


def test_keep_must_be_positive(archive_dir, project, make_config):
    make_config(project / "config.toml", archive_dir, project, keep=0)
    with pytest.raises(ConfigError, match="keep"):
        config_mod.load(project / "config.toml", project_root=project)


def test_missing_config_file_is_rejected(project):
    with pytest.raises(ConfigError, match="не найден"):
        config_mod.load(project / "нет-такого.toml", project_root=project)


# --- [web] ------------------------------------------------------------------

def test_web_defaults_to_loopback(config):
    """Конфигурация без секции `[web]` работает как работала."""
    assert config.web.host == "127.0.0.1"
    assert config.web.port == 8765
    assert config.web.allow_non_loopback is False
    assert config.web.token is None


def test_web_section_is_read(archive_dir, project, make_config):
    make_config(project / "config.toml", archive_dir, project,
                web={"host": "192.0.2.7", "port": 8765,
                     "allow_non_loopback": True, "token": "т" * 43})
    loaded = config_mod.load(project / "config.toml", project_root=project)
    assert loaded.web.host == "192.0.2.7"
    assert loaded.web.allow_non_loopback is True
    assert loaded.web.token == "т" * 43


def test_short_permanent_token_is_rejected(archive_dir, project, make_config):
    """При выходе в сеть токен — единственный оставшийся рубеж."""
    make_config(project / "config.toml", archive_dir, project,
                web={"host": "192.0.2.7", "allow_non_loopback": True,
                     "token": "секрет"})
    with pytest.raises(ConfigError, match="token"):
        config_mod.load(project / "config.toml", project_root=project)


# --- [web] за обратным прокси ------------------------------------------------

TOKEN = "qPS4fUuxmyWuBgp711F2RQKqfYiEl_DQoXs98K_ltkg"


def test_web_socket_is_read(archive_dir, project, make_config):
    make_config(project / "config.toml", archive_dir, project,
                web={"socket": "/run/photoorg/web.sock", "root_path": "/photos",
                     "allowed_hosts": ["192.0.2.10"], "token": TOKEN})
    loaded = config_mod.load(project / "config.toml", project_root=project)
    assert loaded.web.socket == "/run/photoorg/web.sock"
    assert loaded.web.root_path == "/photos"
    assert loaded.web.allowed_hosts == ("192.0.2.10",)
    assert loaded.web.on_socket is True


def test_web_socket_together_with_host_is_refused(archive_dir, project, make_config):
    """Два взаимоисключающих способа слушать — это неопределённость."""
    make_config(project / "config.toml", archive_dir, project,
                web={"socket": "/run/photoorg/web.sock", "host": "192.0.2.10",
                     "token": TOKEN})
    with pytest.raises(ConfigError, match="одновременно"):
        config_mod.load(project / "config.toml", project_root=project)


def test_web_socket_requires_allowed_hosts(archive_dir, project, make_config):
    make_config(project / "config.toml", archive_dir, project,
                web={"socket": "/run/photoorg/web.sock", "token": TOKEN})
    with pytest.raises(ConfigError, match="allowed_hosts"):
        config_mod.load(project / "config.toml", project_root=project)


@pytest.mark.parametrize("value", ["photo.example.org", [1]])
def test_web_allowed_hosts_must_be_an_array_of_strings(archive_dir, project, make_config, value):
    make_config(project / "config.toml", archive_dir, project,
                web={"socket": "/run/photoorg/web.sock", "token": TOKEN,
                     "allowed_hosts": value})
    with pytest.raises(ConfigError, match=r"\[web\]\.allowed_hosts"):
        config_mod.load(project / "config.toml", project_root=project)


def test_web_root_path_must_start_with_slash(archive_dir, project, make_config):
    make_config(project / "config.toml", archive_dir, project,
                web={"socket": "/run/photoorg/web.sock", "root_path": "photos",
                     "allowed_hosts": ["192.0.2.10"], "token": TOKEN})
    with pytest.raises(ConfigError, match="root_path"):
        config_mod.load(project / "config.toml", project_root=project)


def test_web_root_path_is_checked_without_a_configured_socket(archive_dir, project,
                                                              make_config):
    """`serve --socket` берёт префикс из секции, где сокета нет.

    Проверка стояла внутри ветки `[web].socket`, и префикс без слэша доходил до
    приложения: ссылки и `Location` из него получались относительными
    (FINDINGS, 2026-10-10).
    """
    make_config(project / "config.toml", archive_dir, project,
                web={"root_path": "photos", "allowed_hosts": ["192.0.2.10"],
                     "token": TOKEN})
    with pytest.raises(ConfigError, match="root_path"):
        config_mod.load(project / "config.toml", project_root=project)


def test_serve_on_a_socket_from_the_flag_still_requires_allowed_hosts(
        archive_dir, project, make_config, monkeypatch):
    """`serve --socket` не слабее `[web].socket`: без списка имён не стартует.

    Требование `[web].allowed_hosts` стоит в ветке `[web].socket`, и флаг,
    перекрывающий отсутствующий ключ, его обходил. Служба поднималась с пустым
    списком: чужое имя по-прежнему отвергалось, но и собственный адрес сервера
    тоже — 403 на каждой странице через прокси, а команда печатала адрес
    `http://127.0.0.1:0/`, которого не существует.
    """
    import argparse  # noqa: PLC0415

    from photoorg import cli, db  # noqa: PLC0415

    make_config(project / "config.toml", archive_dir, project,
                web={"root_path": "/photos", "token": TOKEN})
    loaded = config_mod.load(project / "config.toml", project_root=project)
    handle = db.connect(loaded.storage.database)
    try:
        db.apply_migrations(handle)
    finally:
        handle.close()

    monkeypatch.setattr(cli.web, "create",
                        lambda *args, **kwargs: pytest.fail("сервер создан"))
    args = argparse.Namespace(socket="/run/photoorg/web.sock", host=None, port=None,
                              allow_non_loopback=False)
    with pytest.raises(ConfigError, match="allowed_hosts"):
        cli.cmd_serve(loaded, args)
