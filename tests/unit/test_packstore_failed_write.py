"""Отказ записи в контейнер: что остаётся в индексе и что советует сообщение.

Все дефекты найдены разбором 2026-10-12 и все про состояние **после** отказа, а
не про сам отказ.

Первый: строка только что заведённого контейнера жила в открытой транзакции до
конца дописки, и отказ записи в файл оставлял соединение в ней навсегда —
следующий `drop` того же процесса падал на `BEGIN IMMEDIATE`. То же оставлял
отказ SQLite посреди заведения контейнера.

Второй: сообщение о разошедшемся контейнере советовало `photoorg cache pack
rebuild`, которой в CLI нет. Поэтому здесь проверяется не текст, а обещание:
каждая названная команда существует, а названная как выход — действительно
выводит из этого состояния.

Третий: отказанное компактирование успевало перенести читаемые объекты, а
счётчики прежнего контейнера оставляло прежними.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from photoorg import cli
from photoorg.media import packstore

KIND = packstore.KIND_THUMBNAILS


@pytest.fixture
def store(tmp_path: Path):
    handle = packstore.PackStore(tmp_path / "cache", tmp_path / "index.sqlite3")
    yield handle
    handle.close()


def refuse_fsync(descriptor):
    raise OSError(28, "No space left on device")


def tear_the_next_write(store, monkeypatch) -> None:
    """Обрывает следующую дописку: байты в файл ушли, `fsync` отказал."""
    with monkeypatch.context() as patch:
        patch.setattr(packstore.os, "fsync", refuse_fsync)
        with pytest.raises(OSError):
            store.add_many(KIND, [("zz/9.jpg", b"z" * 700)])


def assert_named_commands_exist(message: str) -> None:
    """Каждая `photoorg …` из текста обязана разбираться настоящим парсером."""
    named = re.findall(r"photoorg((?: [a-z-]+)+)", message)
    assert named, f"сообщение не называет ни одной команды: {message}"
    parser = cli.build_parser()
    for words in named:
        try:
            parser.parse_args(words.split())
        except SystemExit:
            pytest.fail(f"сообщение советует несуществующую команду: "
                        f"photoorg{words}")


# --- транзакция индекса после отказа --------------------------------------------

def test_a_failed_write_into_a_fresh_container_leaves_no_open_transaction(
        store, monkeypatch):
    tear_the_next_write(store, monkeypatch)

    assert store._conn.in_transaction is False
    # Тот самый следующий шаг, который падал: «cannot start a transaction
    # within a transaction».
    assert store.drop(KIND, "aa/1.jpg") is False


def test_a_failed_write_keeps_the_row_of_the_container_it_created(
        tmp_path, store, monkeypatch):
    """Файл на шаре уже есть — значит, индекс обязан о нём помнить.

    Откат строки вместе с транзакцией оставил бы контейнер, которого не видит
    ни одна команда, а счётчик номеров выдал бы его имя заново.
    """
    tear_the_next_write(store, monkeypatch)

    # Вторым соединением: строка зафиксирована, а не видна лишь своему.
    reader = packstore.PackStore(tmp_path / "cache", tmp_path / "index.sqlite3",
                                 read_only=True)
    try:
        rows = [tuple(row) for row in reader._conn.execute(
            "SELECT number, bytes, objects FROM pack_files WHERE kind = ?",
            (KIND,))]
    finally:
        reader.close()
    assert rows == [(1, 0, 0)]
    # Сам файл не усечён и не удалён: что с ним делать, решает человек.
    assert store.pack_path(KIND, 1).stat().st_size == 700


# --- что советует сообщение о разошедшемся контейнере ---------------------------

def test_a_diverged_dense_container_is_sent_to_the_flag_and_the_flag_helps(
        store, monkeypatch):
    store.add_many(KIND, [(f"aa/{number}.jpg", b"a" * 1000)
                          for number in range(4)])
    tear_the_next_write(store, monkeypatch)

    with pytest.raises(packstore.PackError, match="индекс помнит") as refusal:
        store.add_many(KIND, [("bb/1.jpg", b"b" * 10)])
    message = str(refusal.value)
    assert_named_commands_exist(message)
    # Живого больше половины: обычный compact этот контейнер не возьмёт, и
    # обещать его выходом нельзя — только флаг.
    assert store.compactable(KIND) == []
    assert "photoorg cache pack compact --diverged" in message

    # Совет проверяется делом: после него упаковка снова идёт.
    store.compact(KIND, diverged=True)
    assert store.add_many(KIND, [("bb/1.jpg", b"b" * 10)]) == 1


def test_a_diverged_sparse_container_is_sent_to_compact_and_compact_helps(
        store, monkeypatch):
    store.add_many(KIND, [(f"aa/{number}.jpg", b"a" * 1000)
                          for number in range(4)])
    for number in range(3):
        store.drop(KIND, f"aa/{number}.jpg")
    tear_the_next_write(store, monkeypatch)

    with pytest.raises(packstore.PackError, match="индекс помнит") as refusal:
        store.add_many(KIND, [("bb/1.jpg", b"b" * 10)])
    message = str(refusal.value)
    assert_named_commands_exist(message)
    # Разрежённому хватает обычного компактирования: флаг ему не нужен.
    assert "photoorg cache pack compact:" in message
    assert "--diverged" not in message

    # Совет проверяется делом: после него упаковка снова идёт.
    store.compact(KIND)
    assert store.add_many(KIND, [("bb/1.jpg", b"b" * 10)]) == 1
    assert store.read(KIND, "aa/3.jpg") == b"a" * 1000
    assert store.fsck()["ok"], store.fsck()["problems"]


def test_an_interrupted_compaction_names_only_existing_commands(store):
    store.add_many(KIND, [("aa/1.jpg", b"a" * 1000), ("bb/2.jpg", b"b" * 1000),
                          ("cc/3.jpg", b"c" * 1000)])
    store.drop(KIND, "aa/1.jpg")
    store.drop(KIND, "bb/2.jpg")
    with open(store.pack_path(KIND, 1), "r+b") as handle:
        handle.truncate(2500)          # живой объект дочитать больше нельзя

    with pytest.raises(packstore.PackError, match="прочитать") as refusal:
        store.compact(KIND)
    assert_named_commands_exist(str(refusal.value))


# --- отказ SQLite посреди заведения контейнера ----------------------------------

class RefusingPackRow:
    """Соединение, у которого не проходит строка нового контейнера.

    Подмена, а не настоящая занятость индекса: занятый индекс отказывает на
    первом же выражении, до всякой транзакции, и следа не оставляет. Открытая
    транзакция получается только отказом **после** строки счётчика — так ведут
    себя ошибка ввода-вывода и кончившееся место на диске индекса.
    """

    def __init__(self, conn) -> None:
        self._conn = conn

    def execute(self, sql, *args):
        if sql.startswith("INSERT INTO pack_files"):
            raise sqlite3.OperationalError("disk I/O error")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_a_failed_container_row_leaves_no_open_transaction(store):
    real = store._conn
    store._conn = RefusingPackRow(real)
    try:
        with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
            store.add_many(KIND, [("aa/1.jpg", b"a" * 10)])
    finally:
        store._conn = real

    assert real.in_transaction is False
    assert store.drop(KIND, "aa/1.jpg") is False
    # На диске к этому моменту ничего нет, поэтому и в индексе не осталось
    # ничего: ни строки контейнера, ни выданного под неё номера.
    assert store.stats(KIND) == []
    assert store.add_many(KIND, [("bb/2.jpg", b"b" * 10)]) == 1
    assert store.pack_path(KIND, 1).is_file()


# --- счётчики после отказанного компактирования ---------------------------------

def test_a_refused_compaction_leaves_counters_equal_to_the_object_rows(store):
    """Перенос объекта и счётчики обоих контейнеров — одна транзакция.

    Пока счётчики прежнего контейнера обнулялись разом после сверки, отказ
    сверки оставлял их завышенными: объект уже значился в новом контейнере, а
    прежний по-прежнему считал его своим, и `fsck` находил расхождение, которое
    создала сама команда.
    """
    store.add_many(KIND, [(f"aa/{number}.jpg", bytes([65 + number]) * 1000)
                          for number in range(5)])
    for number in range(3):
        store.drop(KIND, f"aa/{number}.jpg")
    container = store.pack_path(KIND, 1)
    with open(container, "r+b") as handle:
        handle.truncate(4500)          # aa/3 читается, aa/4 — уже нет

    with pytest.raises(packstore.PackError, match="прочитать"):
        store.compact(KIND)

    # Читаемый объект переехал, нечитаемый остался за прежним контейнером.
    assert store.locate(KIND, "aa/3.jpg")[0] != 1
    assert store.locate(KIND, "aa/4.jpg")[0] == 1
    assert [problem for problem in store.fsck()["problems"]
            if "счётчики индекса" in problem] == []
    assert container.stat().st_size == 4500, "прежний контейнер тронут отказом"
