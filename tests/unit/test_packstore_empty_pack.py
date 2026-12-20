"""Компактирование, во время которого человек удалил всю порцию переноса.

Под каждую порцию `compact` заводит новый контейнер до того, как узнаёт, что в
него войдёт. Если все объекты порции удалены во время переноса, контейнер
оставался пустым файлом на шаре со строкой `bytes=0`. Такой пакет не берут ни
`compactable`, ни `overlong`, `fsck` расхождением его не считает, и пустые
пакеты копились бы от каждого такого прохода (ревью 2026-10-25). Байты без
единого живого объекта (второй тест) следующий compact подобрал бы и сам, но
убираются тем же путём.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg.media import packstore

KIND = packstore.KIND_THUMBNAILS
LIVE = ("dd/4.jpg", "ee/5.jpg")


@pytest.fixture
def store(tmp_path: Path):
    handle = packstore.PackStore(tmp_path / "cache", tmp_path / "index.sqlite3")
    yield handle
    handle.close()


def fill(store) -> None:
    """Пять объектов, три удалены: контейнер разрежён, живых два."""
    store.add_many(KIND, [(f"{name}/{number}.jpg", letter * 1000) for
                          number, (name, letter) in enumerate(
                              [("aa", b"a"), ("bb", b"b"), ("cc", b"c"),
                               ("dd", b"d"), ("ee", b"e")], start=1)])
    for key in ("aa/1.jpg", "bb/2.jpg", "cc/3.jpg"):
        store.drop(KIND, key)


def test_a_move_whose_every_object_was_dropped_leaves_no_pack(tmp_path, store):
    """Удаление пришло после снимка строк и до чтения: в контейнер не вошло ничего."""
    fill(store)
    web = packstore.PackStore(tmp_path / "cache", tmp_path / "index.sqlite3",
                              read_only=True)
    original = store._start_pack

    def start_then_web_drops(kind: str) -> int:
        for key in LIVE:
            web.drop(kind, key)
        return original(kind)

    try:
        store._start_pack = start_then_web_drops
        result = store.compact(KIND)
    finally:
        del store._start_pack
        web.close()

    assert result["moved"] == 0 and result["dropped"] == 2
    assert store.stats(KIND) == []
    assert not list(store.packs_root().glob("*.pack"))
    assert store.fsck(KIND)["ok"]


def test_a_move_whose_objects_were_dropped_after_reading_leaves_no_pack(
        tmp_path, store):
    """Удаление успело после чтения: байты в контейнере есть, живого — ни одного."""
    fill(store)
    web = packstore.PackStore(tmp_path / "cache", tmp_path / "index.sqlite3",
                              read_only=True)
    original = store.read

    def read_then_web_drops(kind: str, key: str):
        data = original(kind, key)
        for item in LIVE:
            web.drop(kind, item)
        return data

    try:
        store.read = read_then_web_drops
        result = store.compact(KIND)
    finally:
        del store.read
        web.close()

    assert result["moved"] == 0
    assert store.stats(KIND) == []
    assert not list(store.packs_root().glob("*.pack"))
    assert store.fsck(KIND)["ok"]
