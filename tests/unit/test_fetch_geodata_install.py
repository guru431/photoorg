"""Установка справочника GeoNames: комплект меняется целиком.

Проверяется не «файлы скопировались», а поведение при сбое на каждом шаге
переключения. Пофайловый перенос оставлял смесь версий — город из нового дампа
с регионом из старого — и `manifest.json`, описывающий не тот набор, который
лежит рядом с ним.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "fetch_geodata.py"

NAMES = ("cities1000.txt", "admin1CodesASCII.txt", "countryInfo.txt", "manifest.json")


def _load():
    spec = importlib.util.spec_from_file_location("fetch_geodata", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fetch_geodata = _load()


def make_set(directory: Path, mark: str) -> dict[str, str]:
    """Комплект из четырёх файлов, узнаваемый по метке внутри каждого."""
    directory.mkdir(parents=True, exist_ok=True)
    for name in NAMES:
        (directory / name).write_text(f"{mark} {name}\n", encoding="utf-8")
    return {name: fetch_geodata.sha256_of(directory / name) for name in NAMES[:3]}


def marks_of(directory: Path) -> set[str]:
    return {(directory / name).read_text(encoding="utf-8").split()[0]
            for name in NAMES if (directory / name).is_file()}


def test_the_whole_set_is_replaced_at_once(tmp_path):
    geodata = tmp_path / "geodata"
    make_set(geodata, "old")
    staging = tmp_path / "staging"
    expected = make_set(staging, "new")

    fetch_geodata.install(staging, geodata, NAMES, expected)

    assert marks_of(geodata) == {"new"}
    assert not (tmp_path / "geodata.new").exists()
    assert not (tmp_path / "geodata.old").exists()


def test_a_first_install_needs_no_previous_set(tmp_path):
    geodata = tmp_path / "geodata"
    staging = tmp_path / "staging"
    expected = make_set(staging, "new")

    fetch_geodata.install(staging, geodata, NAMES, expected)
    assert marks_of(geodata) == {"new"}


def test_a_checksum_that_changed_in_transit_leaves_the_old_set(tmp_path):
    """Проверяется тот набор, который будет подставлен, а не исходный."""
    geodata = tmp_path / "geodata"
    make_set(geodata, "old")
    staging = tmp_path / "staging"
    expected = make_set(staging, "new")
    expected["countryInfo.txt"] = "0" * 64

    with pytest.raises(RuntimeError, match="не совпала"):
        fetch_geodata.install(staging, geodata, NAMES, expected)

    assert marks_of(geodata) == {"old"}
    assert not (tmp_path / "geodata.new").exists()


def test_a_failure_at_the_switch_restores_the_old_set(tmp_path, monkeypatch):
    """Между двумя переименованиями справочника нет — но и смеси нет тоже."""
    geodata = tmp_path / "geodata"
    make_set(geodata, "old")
    staging = tmp_path / "staging"
    expected = make_set(staging, "new")

    original = Path.rename
    seen: list[Path] = []

    def failing(self: Path, target):
        seen.append(self)
        if self.name.endswith(".new"):
            raise PermissionError(32, "каталог занят")
        return original(self, target)

    monkeypatch.setattr(Path, "rename", failing)
    with pytest.raises(PermissionError):
        fetch_geodata.install(staging, geodata, NAMES, expected)

    monkeypatch.undo()
    assert marks_of(geodata) == {"old"}
    assert not (tmp_path / "geodata.old").exists()


def test_a_set_stranded_in_old_survives_a_failed_retry(tmp_path):
    """Прошлая установка не вернула прежний набор: он остался только в `.old`.

    Повторный запуск удалял `.old` первым же действием — раньше, чем выяснится,
    годится ли новый набор, — и при несошедшейся сумме справочника не
    оставалось вовсе (FINDINGS, 2026-10-17).
    """
    geodata = tmp_path / "geodata"
    make_set(tmp_path / "geodata.old", "old")
    staging = tmp_path / "staging"
    expected = make_set(staging, "new")
    expected["countryInfo.txt"] = "0" * 64

    with pytest.raises(RuntimeError, match="не совпала"):
        fetch_geodata.install(staging, geodata, NAMES, expected)

    assert marks_of(geodata) == {"old"}


def test_a_leftover_from_an_earlier_failure_does_not_leak_into_the_new_set(tmp_path):
    geodata = tmp_path / "geodata"
    make_set(geodata, "old")
    make_set(tmp_path / "geodata.new", "leftover")
    staging = tmp_path / "staging"
    expected = make_set(staging, "new")

    fetch_geodata.install(staging, geodata, NAMES, expected)
    assert marks_of(geodata) == {"new"}
