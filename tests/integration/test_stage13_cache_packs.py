"""Приёмка контейнеров производного кэша.

Кэш восстановим целиком, поэтому упаковка ничем не рискует данными. Рискует она
другим — согласованностью: строка индекса, указывающая в ещё не записанный
кусок, означает чужие байты под правильным ключом, а на экране это неотличимо
от правды. Поэтому проверяется порядок операций, а не только результат:

* объект удаляется с шары только после того, как индекс зафиксировал его в
  контейнере; промежуточное «и в контейнере, и россыпью» безвредно;
* пофайловое чтение остаётся доступным во время постепенной миграции;
* удаление не переписывает контейнер: убирается строка индекса, место
  возвращает компактирование;
* контейнер, разошедшийся с индексом по длине, к дописыванию не допускается.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from photoorg.media import cache as cache_mod
from photoorg.media import packstore

KIND = packstore.KIND_THUMBNAILS


@pytest.fixture
def store(tmp_path: Path):
    handle = packstore.PackStore(tmp_path / "cache", tmp_path / "index.sqlite3")
    cache_mod.set_store(handle)
    yield handle
    cache_mod.set_store(None)
    handle.close()


@pytest.fixture
def loose(tmp_path: Path) -> Path:
    root = tmp_path / "cache" / KIND
    for index in range(5):
        path = root / f"{index:02x}" / f"{index:08d}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"кадр {index}".encode() * 20)
    return root


def key_of(index: int) -> str:
    return f"{index:02x}/{index:08d}.jpg"


def fill(store) -> None:
    """Пять объектов, три из которых удалены: контейнер стал разрежённым.

    Живых остаётся ровно два — чтобы одно удаление можно было устроить во время
    чтения другого, то есть посреди компактирования.
    """
    store.add_many(KIND, [(f"{name}/{number}.jpg", letter * 1000) for
                          number, (name, letter) in enumerate(
                              [("aa", b"a"), ("bb", b"b"), ("cc", b"c"),
                               ("dd", b"d"), ("ee", b"e")], start=1)])
    for name, number in (("aa", 1), ("bb", 2), ("cc", 3)):
        store.drop(KIND, f"{name}/{number}.jpg")


# --- запись и чтение ----------------------------------------------------------

def test_objects_survive_a_round_trip(store):
    store.add_many(KIND, [("aa/1.jpg", "первый".encode()),
                          ("bb/2.jpg", "второй".encode())])
    assert store.read(KIND, "aa/1.jpg") == "первый".encode()
    assert store.read(KIND, "bb/2.jpg") == "второй".encode()
    assert store.read(KIND, "cc/3.jpg") is None


def test_packing_removes_the_loose_files_only_after_indexing(store, loose):
    result = store.pack_loose(KIND, loose)
    assert result["packed"] == 5
    assert result["removed"] == 5
    for index in range(5):
        assert store.read(KIND, key_of(index)) == f"кадр {index}".encode() * 20
    assert not list(loose.rglob("*.jpg"))


def test_packing_twice_skips_what_is_already_inside(store, loose):
    store.pack_loose(KIND, loose)
    again = store.pack_loose(KIND, loose)
    assert again["packed"] == 0


def test_reading_prefers_the_loose_copy_during_migration(store, loose):
    """«Часть объектов ещё россыпью» обязано работать: миграция постепенная."""
    store.pack_loose(KIND, loose, delete=False)
    # Россыпь на месте, контейнер тоже: интерфейс читает и то и другое.
    assert cache_mod.exists(loose, key_of(0))
    assert cache_mod.read(loose, key_of(0)) == "кадр 0".encode() * 20

    (loose / "00" / "00000000.jpg").unlink()
    assert cache_mod.read(loose, key_of(0)) is not None
    assert cache_mod.exists(loose, key_of(0))


def test_missing_root_is_not_an_error(store, tmp_path):
    assert store.pack_loose(KIND, tmp_path / "нет такого")["packed"] == 0


# --- удаление и компактирование -----------------------------------------------

def test_drop_removes_the_index_row_not_the_bytes(store, loose):
    store.pack_loose(KIND, loose)
    before = store.stats(KIND)[0]

    assert store.drop(KIND, key_of(0)) is True
    assert store.read(KIND, key_of(0)) is None
    after = store.stats(KIND)[0]
    # Контейнер не переписывался: объём тот же, живого стало меньше.
    assert after.bytes == before.bytes
    assert after.live < before.live
    assert after.waste > 0


def test_cache_remove_reaches_the_container(store, loose):
    store.pack_loose(KIND, loose)
    assert cache_mod.remove(loose, key_of(1)) is True
    assert cache_mod.exists(loose, key_of(1)) is False


def test_compaction_rewrites_only_sparse_containers(store, loose):
    store.pack_loose(KIND, loose)
    assert store.compactable(KIND) == []

    for index in range(4):
        store.drop(KIND, key_of(index))
    assert store.compactable(KIND)

    result = store.compact(KIND)
    assert result["packs"] == 1
    assert result["moved"] == 1
    # Живой объект пережил переписывание, мусор ушёл.
    assert store.read(KIND, key_of(4)) == "кадр 4".encode() * 20
    assert store.stats(KIND)[0].waste == 0


def test_compaction_of_a_dense_container_does_nothing(store, loose):
    store.pack_loose(KIND, loose)
    result = store.compact(KIND)
    assert result["packs"] == 0 and result["moved"] == 0 and result["freed"] == 0


def test_a_drop_during_compaction_is_not_undone(tmp_path, store):
    """Воспроизведение находки: удаление во время переноса возвращалось обратно.

    Веб убирает вырезку лица подтверждением человека, компактирование в это же
    время переписывает контейнер по снятому раньше снимку строк — и UPSERT
    возвращал удалённый объект и в индекс, и в новый контейнер.
    """
    fill(store)
    assert store.compactable(KIND) == [1]

    web = packstore.PackStore(tmp_path / "cache", tmp_path / "index.sqlite3",
                              read_only=True)
    original = store.read

    def read_then_web_drops(kind: str, key: str):
        data = original(kind, key)
        if key == "dd/4.jpg":
            # Удаление приходит между снимком строк и записью объекта.
            web.drop(kind, "ee/5.jpg")
        return data

    try:
        store.read = read_then_web_drops
        result = store.compact(KIND)
    finally:
        del store.read
        web.close()

    assert result["dropped"] == 1
    assert store.locate(KIND, "ee/5.jpg") is None
    assert store.locate(KIND, "dd/4.jpg") is not None
    assert not store.pack_path(KIND, 1).exists()


def test_a_drop_after_the_object_was_read_is_not_undone(tmp_path, store):
    """Второй рубеж: удаление успело между чтением объекта и записью индекса."""
    fill(store)

    web = packstore.PackStore(tmp_path / "cache", tmp_path / "index.sqlite3",
                              read_only=True)
    original = store.read

    def read_then_web_drops(kind: str, key: str):
        data = original(kind, key)
        if key == "ee/5.jpg":
            web.drop(kind, key)
        return data

    try:
        store.read = read_then_web_drops
        store.compact(KIND)
    finally:
        del store.read
        web.close()

    assert store.locate(KIND, "ee/5.jpg") is None
    assert store.read(KIND, "ee/5.jpg") is None
    assert store.locate(KIND, "dd/4.jpg") is not None


def test_a_drop_during_the_first_packing_is_not_undone(tmp_path, store, loose):
    """Та же гонка на первой упаковке, где защиты `moving_from` нет вовсе.

    Упаковщик проверяет отсутствие ключа, читает файл россыпью и лишь потом
    пишет строку индекса. Подтверждение лица, попавшее в это окно, не находит
    строки — её ещё нет, — удаляет только россыпь, а упаковщик затем публикует
    в контейнере вырезку, которую человек велел стереть (FINDINGS, 2026-08-12).
    """
    web = packstore.PackStore(tmp_path / "cache", tmp_path / "index.sqlite3",
                              read_only=True)
    original = packstore.PackStore.add_many

    def drop_then_add(self, kind, items, **kwargs):
        items = list(items)
        web.drop(kind, key_of(2))       # человек подтвердил лицо в это окно
        return original(self, kind, items, **kwargs)

    try:
        packstore.PackStore.add_many = drop_then_add
        store.pack_loose(KIND, loose)
    finally:
        packstore.PackStore.add_many = original
        web.close()

    assert store.locate(KIND, key_of(2)) is None
    assert store.read(KIND, key_of(2)) is None
    assert store.read(KIND, key_of(3)) is not None


def test_packing_finishes_a_deletion_that_never_reached_the_loose_file(store, loose):
    """Остаток неудавшегося удаления не возвращается в кэш упаковкой.

    Единственное место, где такой файл вообще виден, — обход россыпи, поэтому
    удаление доводится до конца здесь же.
    """
    store.drop(KIND, key_of(1))         # надгробие есть, файл россыпью остался
    result = store.pack_loose(KIND, loose)

    assert result["packed"] == 4
    assert store.read(KIND, key_of(1)) is None
    assert not (loose / "01" / "00000001.jpg").exists()


def test_pack_read_reopens_a_failed_handle_without_restarting(store, monkeypatch):
    key = "aa/1.jpg"
    data = b"fixture"
    store.add_many(KIND, [(key, data)])
    assert store.read(KIND, key) == data
    _, previous = next(iter(store._handles.items()))
    operation = "pread" if hasattr(os, "pread") else "read"
    original = getattr(os, operation)
    calls = 0

    def broken_once(*args):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("temporarily disconnected")
        return original(*args)

    monkeypatch.setattr(os, operation, broken_once)
    assert store.read(KIND, key) == data and calls == 2
    assert next(iter(store._handles.values())) is not previous


def test_a_committed_index_reader_skips_uncommitted_removals(store):
    key = "aa/1.jpg"
    store.add_many(KIND, [(key, b"fixture")])
    store._conn.execute("DELETE FROM pack_objects WHERE kind = ? AND key = ?", (KIND, key))
    try:
        assert store.has(KIND, key)
        assert store.read(KIND, key) == b"fixture"
    finally:
        store._conn.rollback()


@pytest.mark.parametrize("offset,length", [(-1, 1), (0, -1), (0, 17 * 1024 * 1024)])
def test_invalid_object_ranges_are_rejected(store, offset, length):
    key = "aa/1.jpg"
    store.add_many(KIND, [(key, b"fixture")])
    with store._conn:
        store._conn.execute("UPDATE pack_objects SET offset = ?, length = ?",
                            (offset, length))
    assert store.read(KIND, key) is None
    assert not store.fsck()["ok"]


def test_a_new_object_under_a_buried_key_is_packed(store, loose):
    """Ключ вырезки детерминирован, поэтому надгробие обязано сниматься записью."""
    store.drop(KIND, key_of(1))
    cache_mod.write(loose, key_of(1), "новая вырезка".encode())

    store.pack_loose(KIND, loose)
    assert store.read(KIND, key_of(1)) == "новая вырезка".encode()


def test_a_rejected_compaction_leaves_no_empty_pack(store):
    """Отклонённая попытка не должна копить пустые контейнеры и строки."""
    store.add_many(KIND, [("aa/1.jpg", b"a" * 1000), ("bb/2.jpg", b"b" * 1000),
                          ("cc/3.jpg", b"c" * 1000)])
    store.drop(KIND, "aa/1.jpg")
    store.drop(KIND, "bb/2.jpg")
    with open(store.pack_path(KIND, 1), "r+b") as handle:
        handle.truncate(2500)          # живой объект дочитать больше нельзя

    packs_before = {row.packs for row in store.stats(KIND)}
    for _ in range(3):
        with pytest.raises(packstore.PackError):
            store.compact(KIND)
    assert {row.packs for row in store.stats(KIND)} == packs_before
    assert not store.pack_path(KIND, 2).exists()


# --- проверка согласованности ---------------------------------------------------

def test_fsck_of_a_healthy_cache_finds_nothing(store, loose):
    store.pack_loose(KIND, loose)
    found = store.fsck()
    assert found["ok"] and not found["problems"]
    assert found["objects"] == 5
    assert found["reclaim"] == 0


def test_fsck_names_a_range_beyond_the_container(store, loose):
    """Диапазон за концом файла — это серый прямоугольник вместо миниатюры."""
    store.pack_loose(KIND, loose)
    with open(store.pack_path(KIND, 1), "r+b") as handle:
        handle.truncate(10)

    found = store.fsck()
    assert not found["ok"]
    assert any("выходит за конец" in problem for problem in found["problems"])
    assert any("длина 10" in problem for problem in found["problems"])


def test_fsck_names_a_container_without_an_index_row(store, loose, tmp_path):
    store.pack_loose(KIND, loose)
    (store.packs_root() / f"{KIND}-0099.pack").write_bytes(b"foreign" * 10)
    found = store.fsck()
    assert any("строки в индексе нет" in problem for problem in found["problems"])


def test_fsck_names_an_index_row_without_a_container(store, loose):
    store.pack_loose(KIND, loose)
    store.pack_path(KIND, 1).unlink()
    found = store.fsck()
    assert any("файла нет" in problem for problem in found["problems"])


def test_fsck_counts_what_compaction_would_return(store):
    fill(store)
    found = store.fsck()
    assert found["reclaim"] == 3000
    assert found["kinds"][0]["compactable"] == 1


def test_the_fsck_command_reports_and_changes_nothing(tmp_path, archive_dir,
                                                      make_config, capsys):
    from photoorg import cli, db                                 # noqa: PLC0415
    from photoorg.config import load, writable_dirs              # noqa: PLC0415
    from photoorg.media import packstore as packstore_mod        # noqa: PLC0415

    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n",
                                         encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root)
    config = load(root / "config.toml", project_root=root)
    for path in writable_dirs(config):
        path.mkdir(parents=True, exist_ok=True)
    conn = db.connect(config.storage.database)
    db.apply_migrations(conn)
    conn.close()

    handle = packstore_mod.attach(config, writable=True)
    handle.add_many(KIND, [("aa/1.jpg", b"a" * 1000)])
    handle.close()
    cache_mod.set_store(None)

    code = cli.main(["--config", str(root / "config.toml"), "--quiet",
                     "cache", "fsck"])
    assert code == cli.EXIT_OK
    assert "Расхождений нет" in capsys.readouterr().out


def test_freed_counts_only_what_was_actually_removed(store, monkeypatch):
    """Неудалённый контейнер места не вернул — в отчёте его быть не должно."""
    store.add_many(KIND, [("aa/1.jpg", b"a" * 1000), ("bb/2.jpg", b"b" * 1000),
                          ("cc/3.jpg", b"c" * 1000)])
    store.drop(KIND, "aa/1.jpg")
    store.drop(KIND, "bb/2.jpg")

    def refuse(path):
        raise OSError("файл занят другим процессом")

    monkeypatch.setattr(packstore.os, "remove", refuse)
    result = store.compact(KIND)
    assert result["freed"] == 0
    assert result["failed"] and "занят" in result["failed"][0]


def test_an_undeleted_container_keeps_its_index_row(store, monkeypatch):
    """Воспроизведение находки: строка убиралась раньше `os.remove`.

    Отказ удаления оставлял файл на шаре, о котором в индексе не помнил никто:
    повторный compact его не видел, а `fsck` — тем более, если это был
    последний контейнер своего вида.
    """
    store.add_many(KIND, [("aa/1.jpg", b"a" * 1000), ("bb/2.jpg", b"b" * 1000),
                          ("cc/3.jpg", b"c" * 1000)])
    store.drop(KIND, "aa/1.jpg")
    store.drop(KIND, "bb/2.jpg")

    real_remove = packstore.os.remove
    monkeypatch.setattr(packstore.os, "remove",
                        lambda path: (_ for _ in ()).throw(OSError("занят")))
    result = store.compact(KIND)
    assert result["failed"] and result["packs"] == 0
    assert store.pack_path(KIND, 1).is_file()
    assert store.compactable(KIND) == [1], "неудалённый контейнер снова в очереди"
    assert store.fsck()["ok"], "оставленная строка честно описывает контейнер"

    # Повторная попытка доводит удаление до конца.
    monkeypatch.setattr(packstore.os, "remove", real_remove)
    again = store.compact(KIND)
    assert again["failed"] == [] and again["packs"] == 1
    assert not store.pack_path(KIND, 1).exists()
    assert store.read(KIND, "cc/3.jpg") == b"c" * 1000


def test_fsck_sees_a_container_of_a_kind_the_index_forgot(store, tmp_path):
    """Единственный физический orphan был невидим: вида не осталось в базе."""
    root = store.packs_root()
    root.mkdir(parents=True, exist_ok=True)
    (root / "face-crops-0001.pack").write_bytes(
        "остаток прерванной сборки".encode())
    found = store.fsck()
    assert any("face-crops-0001.pack" in problem
               for problem in found["problems"]), found["problems"]


def test_fsck_compares_the_counters_with_the_object_rows(store):
    """Счётчики, разошедшиеся со строками, не возвращает ни одна команда."""
    store.add_many(KIND, [("aa/1.jpg", b"a" * 1000)])
    assert store.fsck()["ok"]
    store._conn.execute(  # noqa: SLF001 — подделываем ровно то расхождение
        "UPDATE pack_files SET live = live + 500 WHERE kind = ?", (KIND,))
    store._conn.commit()  # noqa: SLF001
    found = store.fsck()
    assert any("счётчики индекса" in problem for problem in found["problems"])


def test_a_drop_after_compaction_moved_the_object_updates_the_right_pack(store):
    """Воспроизведение находки: `locate` и уменьшение счётчиков разъезжались.

    Между ними компактирование успевало перенести объект, и уменьшались
    счётчики прежнего пакета — новый оставался с недостижимыми байтами и
    завышенными `live`/`objects`.
    """
    store.add_many(KIND, [("aa/1.jpg", b"a" * 1000), ("bb/2.jpg", b"b" * 1000),
                          ("cc/3.jpg", b"c" * 1000)])
    store.drop(KIND, "aa/1.jpg")
    store.drop(KIND, "bb/2.jpg")
    # Расположение получено до компактирования — ровно как это делал `drop`.
    stale = store.locate(KIND, "cc/3.jpg")
    store.compact(KIND)
    assert store.locate(KIND, "cc/3.jpg")[0] != stale[0]

    assert store.drop(KIND, "cc/3.jpg") is True
    assert store.fsck()["ok"], store.fsck()["problems"]
    assert store.locate(KIND, "cc/3.jpg") is None


def test_compaction_keeps_a_container_whose_live_object_is_unreadable(store):
    """Ровно то состояние, которого docstring обещает не создавать.

    Прежде непрочитанный объект генератор молча пропускал (`continue`), после
    чего старые контейнеры удалялись без сверки перенесённого: команда
    отчитывалась `moved=0, freed=500`, строка объекта указывала на удалённый
    пакет, а чтение возвращало `None`.
    """
    store.add_many(KIND, [("aa/1.jpg", b"a" * 1000), ("bb/2.jpg", b"b" * 1000),
                          ("cc/3.jpg", b"c" * 1000)])
    store.drop(KIND, "aa/1.jpg")
    store.drop(KIND, "bb/2.jpg")
    assert store.compactable(KIND) == [1]

    container = store.pack_path(KIND, 1)
    with open(container, "r+b") as handle:
        handle.truncate(2500)      # живой объект дочитать больше нельзя

    with pytest.raises(packstore.PackError, match="прочитать"):
        store.compact(KIND)
    assert container.is_file(), "контейнер с непрочитанным объектом удалён"
    assert store.locate(KIND, "cc/3.jpg") is not None


def test_compaction_refuses_when_the_new_container_diverges_from_the_index(store):
    """Перенесённое сверяется с индексом до удаления прежних контейнеров."""
    store.add_many(KIND, [("aa/1.jpg", b"a" * 1000), ("bb/2.jpg", b"b" * 1000),
                          ("cc/3.jpg", b"c" * 1000)])
    store.drop(KIND, "aa/1.jpg")
    store.drop(KIND, "bb/2.jpg")
    result = store.compact(KIND)
    assert result["packs"] == 1 and result["moved"] == 1
    assert store.read(KIND, "cc/3.jpg") == b"c" * 1000
    assert not store.pack_path(KIND, 1).exists()


# --- согласованность ----------------------------------------------------------

def test_container_longer_than_the_index_refuses_further_writes(store, loose):
    """Дописывание в разошедшийся контейнер обесценило бы прежние смещения."""
    store.pack_loose(KIND, loose)
    with open(store.pack_path(KIND, 1), "ab") as handle:
        handle.write("лишнее".encode())

    with pytest.raises(packstore.PackError, match="индекс помнит"):
        store.add_many(KIND, [("zz/9.jpg", "ещё".encode())])


def test_read_only_store_refuses_to_write_containers(tmp_path, store, loose):
    """Запрет — на контейнеры: дописывать и компактировать имеет право один."""
    store.pack_loose(KIND, loose)
    store.close()

    reader = packstore.PackStore(tmp_path / "cache", tmp_path / "index.sqlite3",
                                 read_only=True)
    try:
        assert reader.read(KIND, key_of(0)) is not None
        with pytest.raises(packstore.PackError, match="только на чтение"):
            reader.add_many(KIND, [("zz/9.jpg", "ещё".encode())])
        with pytest.raises(packstore.PackError, match="только на чтение"):
            reader.compact(KIND)
    finally:
        reader.close()


def test_read_only_store_still_drops_from_the_index(tmp_path, store, loose):
    """Удаление строки индекса читателю разрешено, и контейнер при этом цел.

    Это не послабление, а разделение двух разных запретов. Подтверждение лица в
    интерфейсе убирает вырезку — обещание приватности, и веб единственный, кто
    может его выполнить: `catalog.lock` он не держит и держать не должен.
    """
    store.pack_loose(KIND, loose)
    before = store.pack_path(KIND, 1).stat().st_size
    store.close()

    reader = packstore.PackStore(tmp_path / "cache", tmp_path / "index.sqlite3",
                                 read_only=True)
    try:
        assert reader.drop(KIND, key_of(0)) is True
        assert reader.read(KIND, key_of(0)) is None
        assert reader.drop(KIND, key_of(0)) is False
        # Контейнер не переписан: место возвращает компактирование, а его
        # читателю по-прежнему нельзя.
        assert reader.pack_path(KIND, 1).stat().st_size == before
    finally:
        reader.close()


def test_missing_index_for_a_reader_is_named(tmp_path):
    with pytest.raises(packstore.PackError, match="индекса кэша нет"):
        packstore.PackStore(tmp_path / "cache", tmp_path / "нет.sqlite3",
                            read_only=True)


# --- какие виды кэша упаковываются --------------------------------------------

def test_previews_tree_is_not_packed(store, tmp_path):
    """Превью — внешнее дерево крупных файлов: проблема контейнеров не про них."""
    previews = tmp_path / "PhotoPreview"
    previews.mkdir()
    assert cache_mod.kind_of(previews) is None
    assert cache_mod.kind_of(tmp_path / "cache" / KIND) == KIND
    assert cache_mod.kind_of(tmp_path / "cache" / "face-crops") == "face-crops"


def test_without_a_store_everything_works_as_before(tmp_path, loose):
    cache_mod.set_store(None)
    assert cache_mod.kind_of(loose) is None
    assert cache_mod.exists(loose, key_of(0))
    assert cache_mod.read(loose, key_of(0)) is not None
    assert cache_mod.remove(loose, key_of(0)) is True


# --- гонки, найденные разбором 2026-08-30 -------------------------------------

def test_untomb_without_a_tombstone_leaves_no_open_transaction(store):
    """`untomb`, не нашедший надгробия, обязан закрыть за собой транзакцию.

    Соединение с индексом обычного режима: `DELETE` открывает неявную
    транзакцию даже без единой строки. Пока коммит стоял под `rowcount`,
    типичный случай — надгробия нет — оставлял её открытой навсегда, и
    следующий `drop` падал на `BEGIN IMMEDIATE` внутри чужой транзакции. Путь
    детерминированный: `faces detect` по упакованному архиву делает ровно
    `write` (то есть `untomb`) → свод очереди (`drop`).
    """
    store.add_many(KIND, [("aa/1.jpg", b"a" * 10)])
    store.untomb(KIND, "нет/такого.jpg")
    assert store._conn.in_transaction is False
    # Это и есть тот самый следующий шаг, который падал.
    assert store.drop(KIND, "aa/1.jpg") is True


def test_pack_numbers_are_never_reused(store):
    """Номер удалённого контейнера новому не достаётся.

    Веб держит дескриптор старого файла открытым, и файл с тем же именем
    означал бы чужие байты по правильному ключу: при совпадении длины —
    молча, включая вырезки лиц.
    """
    store.add_many(KIND, [("aa/1.jpg", b"a" * 100)])
    assert store.pack_path(KIND, 1).is_file()
    store.drop(KIND, "aa/1.jpg")
    store.compact(KIND)
    assert not store.pack_path(KIND, 1).exists()

    store.add_many(KIND, [("bb/2.jpg", b"b" * 100)])
    assert not store.pack_path(KIND, 1).exists()
    assert store.read(KIND, "bb/2.jpg") == b"b" * 100


def test_compaction_splits_the_move_across_containers(store, monkeypatch):
    """Перенос режется по `PACK_MAX_BYTES`, а не складывается в один файл.

    Пока весь перенос шёл одним `add_many`, живое из N полуторагигабайтных
    пакетов складывалось в один файл произвольного размера, и следующее
    компактирование читало и писало весь объём разом.
    """
    monkeypatch.setattr(packstore, "PACK_MAX_BYTES", 1000)
    store.add_many(KIND, [(f"aa/{number}.jpg", b"x" * 400)
                          for number in range(10)])
    # Живого должно остаться меньше половины — иначе пакет не разрежённый и
    # компактировать его незачем.
    for number in range(6):
        store.drop(KIND, f"aa/{number}.jpg")

    store.compact(KIND)
    sizes = [int(row["bytes"]) for row in store._conn.execute(
        "SELECT bytes FROM pack_files WHERE kind = ?", (KIND,))]
    assert sizes, "после компактирования не осталось ни одного контейнера"
    assert len(sizes) > 1, "перенос уехал в один контейнер"
    assert max(sizes) <= 1000
    for number in range(6, 10):
        assert store.read(KIND, f"aa/{number}.jpg") == b"x" * 400


def test_packing_skips_a_file_rewritten_while_the_batch_was_read(store, loose,
                                                                 monkeypatch):
    """Файл, переписанный после чтения, в контейнер не уезжает и не удаляется.

    Иначе под ключом оказались бы прежние байты, а источник новых был бы
    удалён — подмена содержимого ключа на устаревшее. Порция читается целиком
    и только потом пишется, так что окно здесь измеряется минутами.
    """
    target = loose / "00" / "00000000.jpg"
    original_read = Path.read_bytes

    def read_and_rewrite(self):
        data = original_read(self)
        # Сравнение по имени: обход идёт по путям в префиксной форме
        # (`paths.extended`), и объект `Path` там не равен нашему.
        if self.name == target.name:
            target.write_bytes("новая вырезка".encode() * 5)
            later = time.time() + 5
            os.utime(target, (later, later))
        return data

    monkeypatch.setattr(Path, "read_bytes", read_and_rewrite)
    result = store.pack_loose(KIND, loose)

    assert result["packed"] == 4
    assert target.is_file(), "переписанный файл удалён вместе с упакованными"
    assert store.read(KIND, key_of(0)) is None


def test_packed_bytes_count_only_what_reached_the_container(store, loose,
                                                            monkeypatch):
    """Объём в отчёте — упакованное, а не прочитанное.

    Счёт шёл при чтении, до того как порция отбросит исчезнувшие за это время
    файлы: отчёт `cache pack` называл байты, которых в контейнере нет.
    """
    target = loose / "00" / "00000000.jpg"
    original_read = Path.read_bytes

    def read_and_delete(self):
        data = original_read(self)
        if self.name == target.name:
            target.unlink()             # удалён, пока порция ещё читается
        return data

    monkeypatch.setattr(Path, "read_bytes", read_and_delete)
    result = store.pack_loose(KIND, loose)

    assert result["packed"] == 4 and result["skipped"] == 1
    expected = sum(len(f"кадр {index}".encode() * 20) for index in range(1, 5))
    assert result["bytes"] == expected
    assert result["bytes"] == store.stats(KIND)[0].bytes
