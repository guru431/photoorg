r"""Публикация файла через временного соседа.

`check_output_target` защищает конечный путь выпуска, но не соседний временный,
а тот до 2026-08-09 назывался предсказуемо — `<цель>.tmp` — и открывался на
запись без единой проверки. Проверяется здесь ровно это: чужой файл рядом с
целью остаётся нетронутым, оборванная запись не оставляет мусора и не подменяет
прежний выпуск, а публикация атомарна.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from photoorg import fileops


def test_atomic_move_preserves_a_file_created_after_the_exists_check(tmp_path, monkeypatch):
    source = tmp_path / "source.jpg"
    target = tmp_path / "restored.jpg"
    source.write_bytes(b"quarantined version")
    make_parent = os.makedirs

    def receive_replica(*args, **kwargs):
        make_parent(*args, **kwargs)
        target.write_bytes(b"replica version")

    monkeypatch.setattr(fileops.os, "makedirs", receive_replica)
    with pytest.raises(fileops.FileOpError):
        fileops.move(source, target)
    assert source.read_bytes() == b"quarantined version"
    assert target.read_bytes() == b"replica version"


def test_a_foreign_neighbour_survives_the_release(tmp_path: Path):
    """Воспроизведение находки: `<цель>.tmp` уничтожался молча.

    Конечной цели при этом могло не быть вовсе — защита конечного пути тут не
    срабатывала ни разу.
    """
    target = tmp_path / "отчёт.csv"
    neighbour = tmp_path / "отчёт.csv.tmp"
    neighbour.write_text("чужие данные", encoding="utf-8")

    fileops.publish_text(target, "первая строка\n")

    assert target.read_text(encoding="utf-8") == "первая строка\n"
    assert neighbour.read_text(encoding="utf-8") == "чужие данные"


def test_an_interrupted_release_keeps_the_previous_file(tmp_path: Path):
    target = tmp_path / "отчёт.csv"
    fileops.publish_text(target, "прежний выпуск\n")

    with pytest.raises(RuntimeError, match="обрыв"):
        with fileops.publishing(target, encoding="utf-8") as handle:
            handle.write("половина ")
            raise RuntimeError("обрыв на середине")

    assert target.read_text(encoding="utf-8") == "прежний выпуск\n"


def test_an_interrupted_release_leaves_nothing_behind(tmp_path: Path):
    """Наполовину записанный сосед — мусор рядом с выпуском, а не след."""
    target = tmp_path / "отчёт.csv"
    with pytest.raises(RuntimeError):
        with fileops.publishing(target, encoding="utf-8") as handle:
            handle.write("половина ")
            raise RuntimeError("обрыв")

    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_two_releases_side_by_side_do_not_share_a_name(tmp_path: Path):
    """Имя выдаёт `mkstemp`, поэтому у двух одновременных выпусков оно разное."""
    first = tmp_path / "первый.csv"
    second = tmp_path / "второй.csv"
    with fileops.publishing(first, encoding="utf-8") as one, \
            fileops.publishing(second, encoding="utf-8") as two:
        one.write("один")
        two.write("два")
        names = {path.name for path in tmp_path.iterdir()}
        assert len(names) == 2, names

    assert first.read_text(encoding="utf-8") == "один"
    assert second.read_text(encoding="utf-8") == "два"


def test_the_parent_folder_is_created(tmp_path: Path):
    target = tmp_path / "новый" / "каталог" / "выпуск.json"
    fileops.publish_text(target, "{}")
    assert target.read_text(encoding="utf-8") == "{}"


def test_binary_mode_writes_bytes(tmp_path: Path):
    target = tmp_path / "данные.bin"
    with fileops.publishing(target, binary=True) as handle:
        handle.write(b"\xff\xd8\xff\xe0")
    assert target.read_bytes() == b"\xff\xd8\xff\xe0"
