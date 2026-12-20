r"""Подготовка машины к передаче: `privacy wipe --machine` на всём пространстве.

Область названа `--machine`, и проверять её нужно машиной, а не одним архивом.
Прежний тест создавал только пофайловый кэш одного архива и потому закреплял
ложноположительный результат: карта хранения не знала ни о контейнерах
(`<cache>/packs` и `cache-index.sqlite3`), ни об общем справочнике людей, ни о
втором архиве пространства, а постпроверка перечитывала тот же неполный список
и отчитывалась успехом поверх оставшейся биометрии.

Поэтому здесь собирается то состояние, в котором машина реально живёт: два
архива, общий справочник, вырезка лица **внутри контейнера**, офлайн-пакет
карты со своим индексом. Проверяется не «команда не вернула ошибку», а
отсутствие каждой явной цели на диске.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from photoorg import cli, db, directory, privacy, workspace
from photoorg.config import load, pack_index, writable_dirs
from photoorg.media import cache as cache_mod
from photoorg.media import packstore

from ..conftest import write_config

CROP_KEY = "ab/00000001-00-v1.jpg"
CROP_BYTES = (b"\xff\xd8\xff\xe0" + "вырезка лица".encode()).ljust(512, b"\x00")


def _archive(root: Path, tmp_path: Path, archive_id: str) -> Path:
    archive_dir = tmp_path / f"archive-{archive_id}"
    archive_dir.mkdir()
    config_path = root / f"config-{archive_id}.toml"
    write_config(config_path, archive_dir, root, storage_root=f"data-{archive_id}")
    return config_path


@pytest.fixture
def machine(tmp_path: Path) -> dict:
    """Два архива, общий справочник, упакованная вырезка и пакет карты."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n",
                                         encoding="utf-8")

    for archive_id in ("main", "egor"):
        _archive(root, tmp_path, archive_id)

    # Пакет карты лежит там, где есть место, — обычно на сервере; индекс к нему
    # всегда локальный, рядом с базой. Обе половины обязаны исчезнуть.
    container = tmp_path / "tiles.pack"
    container.write_bytes(b"\x89PNG" * 64)
    extra = (f'\n[map]\ntiles = "pack"\n'
             f'pack = "{str(container).replace(chr(92), chr(92) * 2)}"\n')
    egor_path = root / "config-egor.toml"
    egor_path.write_text(egor_path.read_text(encoding="utf-8") + extra,
                         encoding="utf-8")

    (root / "photoorg.toml").write_text(
        '[workspace]\ndefault = "main"\n'
        '\n[[archive]]\nid = "main"\nconfig = "config-main.toml"\n'
        '\n[[archive]]\nid = "egor"\nconfig = "config-egor.toml"\n',
        encoding="utf-8")

    space = workspace.load(root / "photoorg.toml", project_root=root)
    configs = {}
    for entry in space.archives:
        config = entry.load(root)
        for path in writable_dirs(config):
            path.mkdir(parents=True, exist_ok=True)
        conn = db.connect(config.storage.database)
        try:
            db.apply_migrations(conn)
        finally:
            conn.close()
        configs[entry.id] = config

    # Справочник людей — общий на пространство и владелец записи о человеке:
    # имена, годы рождения и эталоны лиц живут только там.
    handle = directory.connect(space.directory)
    try:
        directory.add_person(handle, "Аня")
    finally:
        handle.close()

    # Вырезка лица уезжает в контейнер ровно так, как это делает `cache pack`:
    # loose-файла после этого нет, байты биометрии лежат внутри пакета.
    store = packstore.attach(configs["egor"], writable=True)
    store.add_many(packstore.KIND_FACE_CROPS, [(CROP_KEY, CROP_BYTES)])
    assert store.read(packstore.KIND_FACE_CROPS, CROP_KEY) == CROP_BYTES
    store.close()
    cache_mod.set_store(None)

    # Индекс пакета карты: сам по себе он персональных данных не содержит, но
    # перечисляет области, которые человек открывал.
    index = pack_index(configs["egor"])
    index.write_bytes(b"SQLite format 3\x00")

    yield {"root": root, "space": space, "configs": configs,
           "container": container, "index": index}
    cache_mod.set_store(None)


def run_cli(root: Path, archive_id: str, *args: str) -> int:
    return cli.main(["--config", str(root / f"config-{archive_id}.toml"),
                     "--quiet", *args])


def test_storage_map_names_the_containers_and_the_shared_directory(machine):
    """Карта хранения обязана называть то, где байты лежат на самом деле."""
    names = {item.name for item in privacy.space_inventory(machine["space"])}
    assert any("packs" in name for name in names), names
    assert any("cache-index" in name for name in names), names
    assert any("directory" in name for name in names), names
    assert any(name.startswith("архив egor") for name in names), names
    assert any(name.startswith("архив main") for name in names), names


def test_wipe_machine_reaches_every_archive_the_directory_and_the_containers(machine):
    root, configs = machine["root"], machine["configs"]
    packs = Path(configs["egor"].storage.cache) / "packs"
    assert list(packs.glob("*.pack")), "контейнер обязан существовать до очистки"

    assert run_cli(root, "main", "privacy", "wipe", "--machine",
                   "--yes") == cli.EXIT_OK

    assert not list(packs.glob("*.pack")), "контейнер с биометрией остался"
    assert not packstore.index_path(configs["egor"]).exists()
    assert not machine["space"].directory.exists(), "общий справочник остался"
    assert not machine["index"].exists(), "индекс пакета карты остался"
    assert not machine["container"].exists(), "контейнер пакета карты остался"
    for config in configs.values():
        assert not config.storage.database.exists(), config.archive_id


def test_wipe_machine_dry_run_counts_the_containers_and_removes_nothing(machine):
    root, configs = machine["root"], machine["configs"]
    assert run_cli(root, "main", "privacy", "wipe", "--machine",
                   "--dry-run") == cli.EXIT_OK
    assert machine["space"].directory.is_file()
    assert configs["egor"].storage.database.is_file()
    assert list((Path(configs["egor"].storage.cache) / "packs").glob("*.pack"))


def test_two_case_distinct_roots_are_two_places_on_posix(machine):
    """`/data/A` и `/data/a` на Linux — два места, и wipe обязан видеть оба.

    Дедупликация мест приводила путь к нижнему регистру безусловно, поэтому
    второй каталог исчезал из карты хранения: постпроверка перечитывала тот же
    неполный список и отчитывалась успехом поверх оставшейся биометрии.
    """
    from photoorg.privacy import Location                        # noqa: PLC0415

    upper = Location("кэш A", str(machine["root"] / "data-A"), "files", "", True)
    lower = Location("кэш a", str(machine["root"] / "data-a"), "files", "", True)
    space = machine["space"]
    found = privacy.space_locations(space, configs=[])
    extra = privacy.dedupe_locations([*found, upper, lower])
    names = [item.name for item in extra]
    if os.name == "nt":
        assert "кэш a" not in names, "на NTFS регистр имени не значим"
    else:
        assert "кэш A" in names and "кэш a" in names


def test_cache_stores_are_keyed_by_platform_rules(tmp_path):
    """Два архива с корнями, различающимися регистром, — два хранилища."""
    cache_mod.set_store(None)
    try:
        for name in ("Кэш", "кэш"):
            root = tmp_path / name
            store = packstore.PackStore(root, tmp_path / f"index-{name}.sqlite3")
            cache_mod.set_store(store)
        first = cache_mod.store((tmp_path / "Кэш") / "thumbnails")
        second = cache_mod.store((tmp_path / "кэш") / "thumbnails")
        assert (first is second) == (os.name == "nt")
    finally:
        cache_mod.set_store(None)


def test_unreadable_archive_is_a_refusal_not_a_silent_skip(machine):
    """«Не смогли посмотреть» и «там ничего нет» — разные ответы."""
    (machine["root"] / "config-egor.toml").write_text("[archive]\n", encoding="utf-8")
    assert run_cli(machine["root"], "main", "privacy", "wipe", "--machine",
                   "--yes") != cli.EXIT_OK
    assert load(machine["root"] / "config-main.toml",
                project_root=machine["root"]).storage.database.is_file()
