r"""Прогноз места раскладывается по томам, а не по словам «локально» и «сервер».

Прежняя сумма `local_total` описывала одну-единственную раскладку — ту, при
которой на сервер уезжали только превью. Кэш целиком живёт там же с 2026-08-06,
и `doctor` требовал гигабайты на системном диске, ничего при этом не проверяя на
сервере. Здесь зафиксированы три раскладки, которые обязаны давать разный ответ.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from photoorg import _paths_posix, forecast

LOCAL = Path("C:\\AI\\projects\\photos\\data")
REMOTE = Path("\\\\fileserver\\dd$\\Shared\\PhotoOrgCache")

# Раскладки ниже записаны буквами дисков и UNC — это вопрос Windows. Проверить
# их на Linux нельзя не потому, что код туда не переехал, а потому, что тома там
# называются точками монтирования: см. `test_volumes_on_linux_are_mount_points`.
windows_only = pytest.mark.skipif(os.name != "nt",
                                  reason="раскладка по буквам дисков — правило Windows")


def needs(cache: Path, *, previews: Path | None = None) -> dict[str, int]:
    estimate = forecast.estimate(1000, backup_keep=5)
    grouped = forecast.by_volume(
        estimate, database=LOCAL / "catalog.sqlite3", cache=cache,
        models=LOCAL / "models", backup=LOCAL / "backup", previews=previews)
    return {need.volume: need.total for need in grouped}


@windows_only
def test_everything_local_is_one_volume():
    result = needs(LOCAL / "cache")
    assert list(result) == ["C:\\"]


@windows_only
def test_a_cache_on_the_server_moves_three_artifacts_off_the_system_drive():
    """Миниатюры, вырезки лиц и эмбеддинги уезжают вместе с кэшем, а не только превью."""
    both = needs(REMOTE / "cache")
    assert set(both) == {"C:\\", "\\\\fileserver\\dd$\\"}

    estimate = forecast.estimate(1000, backup_keep=5)
    assert both["\\\\fileserver\\dd$\\"] == (estimate.thumbs + estimate.crops
                                        + estimate.embeddings)
    assert both["C:\\"] == estimate.db + estimate.models + estimate.backups


@windows_only
def test_a_fully_remote_layout_leaves_only_the_database_on_the_system_drive():
    estimate = forecast.estimate(1000, backup_keep=5)
    grouped = forecast.by_volume(
        estimate, database=LOCAL / "catalog.sqlite3", cache=REMOTE / "cache",
        models=REMOTE / "models", backup=REMOTE / "backup")
    result = {need.volume: need.total for need in grouped}
    assert result["C:\\"] == estimate.db
    assert result["\\\\fileserver\\dd$\\"] == (estimate.thumbs + estimate.crops
                                          + estimate.embeddings
                                          + estimate.models + estimate.backups)


@windows_only
def test_previews_count_on_their_own_root():
    """Расчёт шёл наоборот: превью учитывались ровно тогда, когда не строились.

    `[storage].previews` не задан — `previews_root()` возвращает `None` и превью
    не создаются вовсе, а прогноз как раз добавлял их объём к тому кэша.
    """
    estimate = forecast.estimate(1000, backup_keep=5)
    without = needs(LOCAL / "cache")
    assert list(without) == ["C:\\"], "не строятся — не занимают места"

    with_previews = needs(LOCAL / "cache", previews=REMOTE / "previews")
    assert with_previews["\\\\fileserver\\dd$\\"] == estimate.previews
    assert with_previews["C:\\"] == without["C:\\"]


@windows_only
def test_previews_beside_the_cache_land_on_the_same_volume():
    estimate = forecast.estimate(1000, backup_keep=5)
    both = needs(REMOTE / "cache", previews=REMOTE / "previews")
    assert both["\\\\fileserver\\dd$\\"] == (estimate.thumbs + estimate.crops
                                        + estimate.embeddings + estimate.previews)


@windows_only
def test_a_unc_path_and_its_mapped_letter_are_one_volume(monkeypatch):
    """`S:` и `\\\\fileserver\\dd$` — один том: требовать место дважды нельзя."""
    monkeypatch.setattr(
        forecast.paths, "resolve_drive",
        lambda path: str(path).replace("S:", "\\\\fileserver\\dd$"))
    assert forecast.volume_of("S:\\Shared\\cache") == "\\\\fileserver\\dd$\\"
    assert forecast.volume_of("\\\\fileserver\\dd$\\Shared\\cache") \
        == "\\\\fileserver\\dd$\\"


@pytest.mark.skipif(os.name == "nt", reason="точки монтирования — правило Linux")
def test_volumes_on_linux_are_mount_points(tmp_path):
    r"""На Linux том — точка монтирования, а не подставленная буква `C:`.

    Прежний код отвечал `C:\` на любой путь, и `shutil.disk_usage` падал на
    несуществующем томе: прогноз места на сервере не работал вовсе.
    """
    volume = forecast.volume_of(tmp_path / "cache")
    assert volume.startswith("/")
    assert forecast.volume_of(tmp_path / "models") == volume


def test_escaped_mount_is_used_in_one_snapshot(tmp_path, monkeypatch):
    source = tmp_path / "mountinfo"
    source.write_text(r"42 30 8:1 / /mnt/photo\040backup rw - cifs //test/share rw" + "\n",
                      encoding="utf-8")
    read_mount_points = _paths_posix.mount_points
    reads = []

    def mount_points():
        reads.append(source)
        return read_mount_points(source)

    monkeypatch.setattr(forecast, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(forecast.paths, "normalize", lambda path: str(path).replace("\\", "/"))
    monkeypatch.setattr(_paths_posix, "mount_points", mount_points)
    estimate = forecast.estimate(1000)
    result = forecast.by_volume(estimate, database=Path("/data/catalog.sqlite3"),
                                cache=Path("/data/cache"), models=Path("/data/models"),
                                backup=Path("/mnt/photo backup/copies"))

    assert {need.volume: need.total for need in result}["/mnt/photo backup"] == estimate.backups
    assert reads == [source]
