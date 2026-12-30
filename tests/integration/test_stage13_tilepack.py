"""Приёмка офлайн-пакета подложки карты.

Пакет существует ради двух вещей, и проверяются именно они:

* просмотр области, которая есть в пакете, **не уходит наружу** — даже при
  включённом сетевом источнике;
* при `tiles = "pack"` сетевого источника нет вовсе: промах пакета остаётся
  промахом, а не тихим запросом к тайл-серверу.

Плюс то, без чего пакет опасен: индекс, собранный для другого контейнера,
считается непригодным целиком. «Частично правильный индекс» означает чужие
картинки под правильными координатами, а на карте это неотличимо от правды.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from photoorg.config import MapConfig
from photoorg.geo import tilepack, tiles as tiles_mod

PNG = tiles_mod.PNG_MAGIC


def esc(value) -> str:
    """Путь в TOML: обратный слэш там — экранирующий символ."""
    return str(value).replace("\\", "\\\\")


def write_tile(root: Path, z: int, x: int, y: int, body: bytes) -> Path:
    path = root / str(z) / str(x) / f"{y}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(PNG + body)
    return path


@pytest.fixture
def cache(tmp_path: Path) -> Path:
    root = tmp_path / "tiles"
    write_tile(root, 5, 1, 2, b"five")
    write_tile(root, 6, 3, 4, b"six")
    write_tile(root, 7, 5, 6, b"seven")
    return root


@pytest.fixture
def pack(tmp_path: Path, cache: Path) -> tilepack.PackInfo:
    return tilepack.build(cache, tmp_path / "pack.bin", tmp_path / "index.sqlite3")


# --- сборка -------------------------------------------------------------------

def test_pack_contains_every_cached_tile(pack, tmp_path):
    assert pack.tiles == 3
    assert pack.zooms == (5, 6, 7)
    handle = tilepack.Pack(pack.container, pack.index)
    try:
        assert handle.get(5, 1, 2) == PNG + b"five"
        assert handle.get(6, 3, 4) == PNG + b"six"
        assert handle.get(9, 9, 9) is None
    finally:
        handle.close()


def test_zoom_range_limits_the_pack(tmp_path, cache):
    info = tilepack.build(cache, tmp_path / "small.bin", tmp_path / "small.sqlite3",
                          zooms=(5, 6))
    assert info.zooms == (5, 6)
    handle = tilepack.Pack(info.container, info.index)
    try:
        assert handle.get(7, 5, 6) is None
    finally:
        handle.close()


def test_empty_cache_is_refused_with_an_explanation(tmp_path):
    (tmp_path / "empty").mkdir()
    with pytest.raises(tilepack.PackError, match="ни одного тайла"):
        tilepack.build(tmp_path / "empty", tmp_path / "p.bin",
                       tmp_path / "i.sqlite3")


def test_missing_cache_is_refused(tmp_path):
    with pytest.raises(tilepack.PackError, match="кэша тайлов нет"):
        tilepack.build(tmp_path / "нет", tmp_path / "p.bin", tmp_path / "i.sqlite3")


def test_interrupted_build_leaves_no_container_under_the_real_name(tmp_path, cache):
    """Наполовину записанный пакет под рабочим именем — это индекс в никуда."""
    info = tilepack.build(cache, tmp_path / "pack.bin", tmp_path / "index.sqlite3")
    assert info.container.is_file()
    assert not info.container.with_suffix(".bin.part").exists()


def test_an_unreadable_tile_stops_the_build(tmp_path, cache):
    """Нечитаемый тайл — отказ, а не пакет без него.

    При пересборке пропущенный тайл просто исчезал из индекса, после чего
    `os.replace` заменял прежний исправный контейнер деградированным: подложка
    пропадала там, где карта работала (воспроизведение 2026-08-09).
    """
    broken = cache / "6" / "3" / "4.png"
    broken.unlink()
    broken.mkdir()          # каталог вместо файла: чтение отказывает

    with pytest.raises(tilepack.PackError, match="не прочитано"):
        tilepack.build(cache, tmp_path / "pack.bin", tmp_path / "index.sqlite3")
    assert not (tmp_path / "pack.bin").exists()
    assert not (tmp_path / "pack.bin.part").exists()


def test_a_non_png_tile_stops_the_build(tmp_path, cache):
    (cache / "6" / "3" / "4.png").write_bytes(b"fixture")
    with pytest.raises(tilepack.PackError, match="не прочитано"):
        tilepack.build(cache, tmp_path / "pack.bin", tmp_path / "index.sqlite3")


def test_invalid_tile_range_is_rejected(pack):
    with closing(sqlite3.connect(pack.index)) as index:
        with index:
            index.execute("UPDATE pack_tiles SET length = -1")
    with pytest.raises(tilepack.PackError, match="недопустимый диапазон"):
        tilepack.Pack(pack.container, pack.index)


def test_a_rebuild_that_loses_tiles_keeps_the_previous_pack(tmp_path, cache, pack):
    """Пересборка из обеднённого кэша не заменяет полный пакет неполным."""
    before = pack.container.read_bytes()
    (cache / "7" / "5" / "6.png").unlink()

    with pytest.raises(tilepack.PackError, match="беднее прежнего"):
        tilepack.build(cache, pack.container, pack.index, replace=True)
    assert pack.container.read_bytes() == before

    handle = tilepack.Pack(pack.container, pack.index)
    try:
        assert handle.get(7, 5, 6) == PNG + b"seven"
    finally:
        handle.close()


def test_a_rebuild_with_the_same_coverage_is_allowed(tmp_path, cache, pack):
    """Прежний состав на месте — пересборка проходит как раньше."""
    info = tilepack.build(cache, pack.container, pack.index, replace=True)
    assert info.tiles == 3


def test_a_failing_index_leaves_the_previous_pair_intact(tmp_path, cache, pack):
    """Воспроизведение находки: индекс строился после замены контейнера.

    Ошибка SQLite оставляла новый контейнер со старым индексом: прежняя
    согласованная пара уже уничтожена, новой нет. Теперь индекс собирается до
    замены, и его отказ прежнюю пару не трогает. Отказ здесь настоящий: на месте
    отложенного индекса каталог, и открыть базу невозможно.
    """
    before = pack.container.read_bytes()
    tilepack.staging_index(pack.index).mkdir()

    with pytest.raises(tilepack.PackError, match="индекс пакета"):
        tilepack.build(cache, pack.container, pack.index, replace=True)

    assert pack.container.read_bytes() == before
    assert not pack.container.with_suffix(".bin.part").exists()
    handle = tilepack.Pack(pack.container, pack.index)
    try:
        assert handle.get(7, 5, 6) == PNG + b"seven"
    finally:
        handle.close()


def test_an_interrupted_publication_is_finished_by_the_next_build(tmp_path,
                                                                   cache, pack):
    """Окно между двумя переименованиями самоизлечимо.

    Смоделировано ровно то состояние, которое остаётся при обрыве: контейнер уже
    новый, индекс ещё старый, отложенный индекс лежит рядом.
    """
    write_tile(cache, 8, 7, 8, b"eight")
    fresh = tilepack.build(cache, tmp_path / "second.bin",
                           tmp_path / "second.sqlite3")
    # Контейнер подменён новым, а индекс остался прежним — и рядом лежит тот,
    # который публикация не успела поставить на место.
    pack.container.write_bytes(fresh.container.read_bytes())
    staging = tilepack.staging_index(pack.index)
    staging.write_bytes(fresh.index.read_bytes())
    _rewrite_container_path(staging, pack.container)

    resumed = tilepack.build(cache, pack.container, pack.index)
    assert (resumed.tiles, resumed.bytes, resumed.zooms) == (fresh.tiles, fresh.bytes, fresh.zooms)
    assert not staging.exists()
    handle = tilepack.Pack(pack.container, pack.index)
    try:
        assert handle.get(8, 7, 8) == PNG + b"eight"
    finally:
        handle.close()


def _rewrite_container_path(index: Path, container: Path) -> None:
    conn = tilepack.sqlite3.connect(index)
    try:
        conn.execute("UPDATE pack_meta SET value = ? WHERE key = 'container'",
                     (str(container),))
        conn.commit()
    finally:
        conn.close()


def test_an_unrecognized_staging_file_is_left_alone(cache, pack):
    staging = tilepack.staging_index(pack.index)
    staging.write_bytes(b"not a database at all")
    assert tilepack._resume_publication(pack.container, pack.index) is False
    with pytest.raises(tilepack.PackError, match="отложенный индекс"):
        tilepack.build(cache, pack.container, pack.index, replace=True)
    assert staging.read_bytes() == b"not a database at all"


# --- защита чужого файла --------------------------------------------------------
#
# `--container` принимает произвольный путь, а сборка заканчивается безусловным
# `os.replace`. Опечатка в команде или в `[map].pack` означала бы, что кадр,
# лежавший по этому пути, заменён четырьмя байтами тайла — без предупреждения и
# без возможности вернуть.

def test_existing_foreign_file_is_never_overwritten(tmp_path, cache):
    victim = tmp_path / "victim.jpg"
    victim.write_bytes("ОРИГИНАЛ".encode() * 50)
    with pytest.raises(tilepack.PackError, match="не является пакетом"):
        tilepack.build(cache, victim, tmp_path / "index.sqlite3")
    assert victim.read_bytes() == "ОРИГИНАЛ".encode() * 50


def test_leftover_partial_file_is_refused(tmp_path, cache):
    partial = tmp_path / "pack.bin.part"
    partial.write_bytes("чужое".encode() * 10)
    with pytest.raises(tilepack.PackError, match="part"):
        tilepack.build(cache, tmp_path / "pack.bin", tmp_path / "index.sqlite3")
    assert partial.is_file()


@pytest.mark.parametrize("replace", [False, True])
def test_existing_foreign_index_is_never_overwritten(tmp_path, cache, replace):
    container, index = tmp_path / "pack.bin", tmp_path / "catalog.sqlite3"
    original = b"catalog contents"
    index.write_bytes(original)
    with pytest.raises(tilepack.PackError, match="не является индексом пакета"):
        tilepack.build(cache, container, index, replace=replace)

    assert index.read_bytes() == original
    assert not container.exists()
    assert not tilepack.staging_index(index).exists()


def test_recovery_does_not_replace_a_foreign_index(cache, pack):
    staging = tilepack.staging_index(pack.index)
    pack.index.rename(staging)
    original = b"catalog contents"
    pack.index.write_bytes(original)
    with pytest.raises(tilepack.PackError, match="не является индексом пакета"):
        tilepack.build(cache, pack.container, pack.index)

    assert pack.index.read_bytes() == original
    assert tilepack.recognized(pack.container, staging)


def test_rebuilding_own_pack_requires_an_explicit_flag(tmp_path, cache, pack):
    with pytest.raises(tilepack.PackError, match="--replace"):
        tilepack.build(cache, pack.container, pack.index)
    again = tilepack.build(cache, pack.container, pack.index, replace=True)
    assert again.tiles == 3


def test_cli_refuses_a_container_inside_the_archive(project, archive_dir,
                                                    make_config):
    """`--container` — такой же путь записи, как всё в конфигурации."""
    from photoorg import cli  # noqa: PLC0415 — cli тянет весь пакет

    path = project / "config.toml"
    make_config(path, archive_dir, project)
    tiles = project / "data" / "cache" / "tiles"
    write_tile(tiles, 5, 1, 2, b"five")
    path.write_text(path.read_text(encoding="utf-8")
                    + f'\n[map]\ntiles = "osm"\ncache = "{esc(tiles)}"\n',
                    encoding="utf-8")

    victim = archive_dir / "2020" / "IMG.jpg"
    victim.parent.mkdir(parents=True, exist_ok=True)
    victim.write_bytes("ОРИГИНАЛ".encode())
    assert cli.main(["--config", str(path), "--quiet", "map", "pack",
                     "--container", str(victim)]) == cli.EXIT_CONFIG
    assert victim.read_bytes() == "ОРИГИНАЛ".encode()


def test_replace_does_not_open_the_door_to_a_foreign_file(tmp_path, cache):
    """`--replace` разрешает пересобрать свой пакет, а не стереть что угодно."""
    victim = tmp_path / "photo.jpg"
    victim.write_bytes("ОРИГИНАЛ".encode())
    with pytest.raises(tilepack.PackError, match="не является пакетом"):
        tilepack.build(cache, victim, tmp_path / "index.sqlite3", replace=True)
    assert victim.read_bytes() == "ОРИГИНАЛ".encode()


# --- защита от рассогласования ------------------------------------------------

def test_index_of_another_container_is_refused_entirely(tmp_path, cache, pack):
    other = tmp_path / "other.bin"
    other.write_bytes("совсем другое содержимое".encode() * 100)
    with pytest.raises(tilepack.PackError, match="другого контейнера"):
        tilepack.Pack(other, pack.index)


def test_container_changed_after_indexing_is_refused(tmp_path, pack):
    with open(pack.container, "r+b") as handle:
        handle.write(b"\x00" * 16)
    with pytest.raises(tilepack.PackError, match="другого контейнера"):
        tilepack.Pack(pack.container, pack.index)


def test_missing_container_is_named(tmp_path, pack):
    pack.container.unlink()
    with pytest.raises(tilepack.PackError, match="контейнера пакета нет"):
        tilepack.Pack(pack.container, pack.index)


def test_missing_index_is_named(tmp_path, pack):
    pack.index.unlink()
    with pytest.raises(tilepack.PackError, match="индекс пакета не создан"):
        tilepack.Pack(pack.container, pack.index)


# --- откуда пришёл тайл --------------------------------------------------------

def test_pack_hit_does_not_reach_the_network(tmp_path, pack, monkeypatch):
    """Главное свойство: область из пакета не сообщает никому ничего."""
    def forbidden(*args, **kwargs):
        raise AssertionError("обращение в сеть при попадании в пакет")

    monkeypatch.setattr(tiles_mod, "fetch", forbidden)
    settings = MapConfig(tiles="osm", cache=tmp_path / "cache")
    handle = tilepack.Pack(pack.container, pack.index)
    try:
        data, source = tiles_mod.load(settings, 5, 1, 2, pack=handle)
    finally:
        handle.close()
    assert source == tilepack.SOURCE_PACK
    assert data == PNG + b"five"


def test_pack_only_mode_has_no_network_fallback(tmp_path, pack, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("сетевой запрос при tiles = \"pack\"")

    monkeypatch.setattr(tiles_mod, "fetch", forbidden)
    settings = MapConfig(tiles="pack", pack=pack.container)
    handle = tilepack.Pack(pack.container, pack.index)
    try:
        with pytest.raises(tiles_mod.TileError, match="сетевой источник"):
            tiles_mod.load(settings, 9, 9, 9, pack=handle)
    finally:
        handle.close()


def test_pack_miss_falls_back_to_cache_when_online(tmp_path, pack):
    cache_root = tmp_path / "cache"
    write_tile(cache_root, 9, 9, 9, b"cached")
    settings = MapConfig(tiles="osm", cache=cache_root)
    handle = tilepack.Pack(pack.container, pack.index)
    try:
        data, source = tiles_mod.load(settings, 9, 9, 9, pack=handle)
    finally:
        handle.close()
    assert source == tiles_mod.SOURCE_CACHE
    assert data == PNG + b"cached"


def test_tiles_none_stays_off_even_with_a_pack(tmp_path, pack):
    settings = MapConfig(tiles="none")
    handle = tilepack.Pack(pack.container, pack.index)
    try:
        with pytest.raises(tiles_mod.TileError, match="тайлы выключены"):
            tiles_mod.load(settings, 5, 1, 2, pack=handle)
    finally:
        handle.close()
