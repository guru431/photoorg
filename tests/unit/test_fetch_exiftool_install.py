"""Установка ExifTool не стирает каталог, который не похож на прежнюю установку.

`--dest` приходит из командной строки, и `install()` делал `rmtree` по нему
без проверки: опечатка в пути удаляла чужое дерево целиком (ревью 2026-10-26).
"""

from __future__ import annotations

import importlib.util
import zipfile
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "fetch_exiftool.py"


def _load():
    spec = importlib.util.spec_from_file_location("fetch_exiftool", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fetch_exiftool = _load()


def release(tmp_path: Path) -> Path:
    """Архив той же формы, что официальная Windows-сборка."""
    archive = tmp_path / "exiftool-13.59_64.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("exiftool-13.59_64/exiftool(-k).exe", b"MZ")
        zf.writestr("exiftool-13.59_64/exiftool_files/perl.dll", b"dll")
    return archive


def test_a_foreign_directory_is_refused_and_kept(tmp_path):
    foreign = tmp_path / "home"
    foreign.mkdir()
    (foreign / "notes.txt").write_text("личное", encoding="utf-8")

    with pytest.raises(RuntimeError, match="не похож на установку"):
        fetch_exiftool.install(release(tmp_path), foreign)

    assert (foreign / "notes.txt").read_text(encoding="utf-8") == "личное"


def test_the_parent_of_an_installation_is_not_an_installation(tmp_path):
    tools = tmp_path / "tools"
    (tools / "exiftool").mkdir(parents=True)
    (tools / "other.txt").write_text("x", encoding="utf-8")

    assert not fetch_exiftool.is_replaceable(tools)


def test_a_previous_installation_and_an_empty_directory_are_replaced(tmp_path):
    archive = release(tmp_path)
    previous = tmp_path / "exiftool"
    fetch_exiftool.install(archive, previous)
    (previous / "stale.txt").write_text("old", encoding="utf-8")

    exe = fetch_exiftool.install(archive, previous)
    assert exe.is_file() and not (previous / "stale.txt").exists()

    empty = tmp_path / "empty"
    empty.mkdir()
    assert fetch_exiftool.install(archive, empty).is_file()
