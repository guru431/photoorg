"""`compact --diverged`: контейнер с хвостом, которого индекс не знает.

Оборванная запись оставляет файл длиннее индекса, и дописывать в него нельзя.
Плотный контейнер обычное компактирование не берёт, только что заведённый — тем
более, и упаковка вида останавливалась без выхода командой. Выход — явный флаг,
а не автоматика, и довод против автоматики проверяется здесь же: вместе с
контейнером пропадает хвост, которого индекс не знает, а «не знает» бывает и
про чужое. Поэтому команда берёт только то, о чём в индексе есть строка, и
строка эта не заводится для файла, который лежал на шаре раньше неё.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg.media import packstore

KIND = packstore.KIND_THUMBNAILS
TAIL = b"z" * 700


@pytest.fixture
def store(tmp_path: Path):
    handle = packstore.PackStore(tmp_path / "cache", tmp_path / "index.sqlite3")
    yield handle
    handle.close()


def body(number: int) -> bytes:
    return bytes([65 + number]) * 1000


def fill(store, count: int = 4) -> None:
    store.add_many(KIND, [(f"aa/{number}.jpg", body(number))
                          for number in range(count)])


def tear_the_next_write(store, monkeypatch) -> None:
    """Обрывает следующую дописку: байты в файл ушли, `fsync` отказал."""
    def refuse(descriptor):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(packstore.os, "fsync", refuse)
        with pytest.raises(OSError):
            store.add_many(KIND, [("zz/9.jpg", TAIL)])


def rows(store) -> list[tuple]:
    return [tuple(row) for row in store._conn.execute(
        "SELECT number, bytes FROM pack_files WHERE kind = ? ORDER BY number",
        (KIND,))]


# --- что флаг берёт ---------------------------------------------------------------

def test_without_the_flag_a_dense_container_with_a_tail_is_left_alone(
        store, monkeypatch):
    fill(store)
    tear_the_next_write(store, monkeypatch)

    result = store.compact(KIND)

    assert result["packs"] == 0 and result["diverged"] == 0
    assert store.pack_path(KIND, 1).stat().st_size == 4700
    # Отказ дописки называет флаг — единственное, что из этого состояния выводит.
    with pytest.raises(packstore.PackError,
                       match="photoorg cache pack compact --diverged"):
        store.add_many(KIND, [("bb/1.jpg", b"b" * 10)])


def test_the_flag_moves_what_the_index_knows_and_reports_the_tail(
        store, monkeypatch):
    fill(store)
    tear_the_next_write(store, monkeypatch)

    result = store.compact(KIND, diverged=True)

    assert result["packs"] == 1 and result["moved"] == 4
    # Человек обязан видеть, что исчезло: один контейнер и 700 байт хвоста.
    assert result["diverged"] == 1 and result["tail"] == len(TAIL)
    assert result["failed"] == []
    assert not store.pack_path(KIND, 1).exists()
    for number in range(4):
        assert store.read(KIND, f"aa/{number}.jpg") == body(number)
    # Оборванный объект индексу неизвестен и появиться в нём не должен.
    assert store.locate(KIND, "zz/9.jpg") is None
    assert store.add_many(KIND, [("bb/1.jpg", b"b" * 10)]) == 1
    assert store.fsck()["ok"], store.fsck()["problems"]


def test_the_flag_takes_a_fresh_container_with_a_torn_first_write(
        store, monkeypatch):
    """Строка `bytes=0`, файл не пуст: живого нет, переносить нечего."""
    tear_the_next_write(store, monkeypatch)
    assert rows(store) == [(1, 0)]
    assert store.compact(KIND)["packs"] == 0, "без флага такой контейнер не берётся"

    result = store.compact(KIND, diverged=True)

    assert result["packs"] == 1 and result["moved"] == 0
    assert result["diverged"] == 1 and result["tail"] == len(TAIL)
    assert not store.pack_path(KIND, 1).exists()
    assert rows(store) == []
    assert store.add_many(KIND, [("bb/1.jpg", b"b" * 10)]) == 1
    # Имя удалённого контейнера новому не достаётся и здесь.
    assert not store.pack_path(KIND, 1).exists()
    assert store.fsck()["ok"], store.fsck()["problems"]


# --- чего флаг не трогает -----------------------------------------------------------

def test_the_flag_leaves_files_the_index_has_no_row_for(store, monkeypatch):
    fill(store)
    tear_the_next_write(store, monkeypatch)
    strangers = {
        store.packs_root() / f"{KIND}-0099.pack": b"foreign" * 100,
        store.packs_root() / "face-crops-0001.pack": b"biometry" * 100,
    }
    for path, data in strangers.items():
        path.write_bytes(data)

    result = store.compact(KIND, diverged=True)
    store.compact(packstore.KIND_FACE_CROPS, diverged=True)

    assert result["diverged"] == 1
    for path, data in strangers.items():
        assert path.read_bytes() == data, f"{path.name} тронут"


def test_a_fresh_index_next_to_a_foreign_container_never_claims_it(store):
    """Главный довод против автоматики: чужой файл под очередным номером.

    Свежий индекс рядом с контейнерами другого индекса выдаёт номер 1, а файл с
    таким именем уже лежит. Строка, заведённая под него, сделала бы чужой
    контейнер «своим с хвостом» — и `--diverged` удалил бы его целиком.
    """
    store.packs_root().mkdir(parents=True)
    foreign = store.pack_path(KIND, 1)
    foreign.write_bytes(b"F" * 5000)

    for _ in range(2):
        with pytest.raises(packstore.PackError, match="индекс о нём не знает"):
            store.add_many(KIND, [("aa/1.jpg", b"a" * 10)])
        assert store._conn.in_transaction is False
    assert rows(store) == []

    result = store.compact(KIND, diverged=True)

    assert result["packs"] == 0 and result["diverged"] == 0
    assert foreign.read_bytes() == b"F" * 5000


def test_a_refused_compaction_leaves_a_foreign_container_under_its_next_number(
        store):
    """Воспроизведение: отказ переноса удалял чужой файл как «свой пустой».

    Компактирование заводило контейнер под следующим номером, упиралось в чужой
    файл с этим именем и убирало «неудавшуюся попытку» — вместе с файлом,
    который лежал там до неё (опыт 2026-10-12).
    """
    fill(store)
    for number in range(3):
        store.drop(KIND, f"aa/{number}.jpg")
    foreign = store.pack_path(KIND, 2)
    foreign.write_bytes(b"F" * 5000)

    with pytest.raises(packstore.PackError, match="индекс о нём не знает"):
        store.compact(KIND)

    assert foreign.read_bytes() == b"F" * 5000
    assert rows(store) == [(1, 4000)]
    assert store.read(KIND, "aa/3.jpg") == body(3)


# --- файл короче индекса: флаг не лечит ---------------------------------------------

def test_the_flag_does_not_take_a_dense_container_shorter_than_the_index(store):
    fill(store)
    container = store.pack_path(KIND, 1)
    with open(container, "r+b") as handle:
        handle.truncate(3500)          # aa/3 за концом файла

    result = store.compact(KIND, diverged=True)

    assert result["packs"] == 0 and result["diverged"] == 0
    assert container.stat().st_size == 3500
    with pytest.raises(packstore.PackError, match="Выхода командой нет"):
        store.add_many(KIND, [("bb/1.jpg", b"b" * 10)])


def test_the_flag_still_refuses_when_a_live_object_cannot_be_read(store):
    fill(store, count=5)
    for number in range(3):
        store.drop(KIND, f"aa/{number}.jpg")
    container = store.pack_path(KIND, 1)
    with open(container, "r+b") as handle:
        handle.truncate(4500)          # aa/3 читается, aa/4 — уже нет

    # Контейнер разрежён, но обещать ему `compact` нельзя: живой объект за
    # концом файла остановит перенос.
    with pytest.raises(packstore.PackError, match="Выхода командой нет"):
        store.add_many(KIND, [("bb/1.jpg", b"b" * 10)])
    with pytest.raises(packstore.PackError, match="прочитать"):
        store.compact(KIND, diverged=True)

    assert container.stat().st_size == 4500
    assert store.locate(KIND, "aa/4.jpg")[0] == 1
