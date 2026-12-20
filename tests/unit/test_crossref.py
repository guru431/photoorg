"""Копии между архивами: недоступный чужой архив не роняет ответ.

Архивы здесь — настоящие базы со схемой, а записи рабочего пространства
подставные: `crossref` берёт у них только идентификатор, заголовок и `load()`,
и поднимать ради этого два настоящих архива со сканированием незачем.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from photoorg import crossref, db

NOW = "2026-10-10T00:00:00+00:00"


def test_deleted_copies_do_not_count_towards_wasted_space():
    group = crossref.CopyGroup("a" * 64, 100)
    for state in ("indexed", "deleted", "indexed", "deleted"):
        group.places.append(crossref.Occurrence("main", "main", 1, "a.jpg", state, 100))
    assert group.wasted == 100


@pytest.mark.parametrize("missing_in", ["main", "other"])
def test_overlap_refuses_unhashed_rows_in_either_archive(tmp_path, missing_in):
    main = _archive(tmp_path, "main", [("a.jpg", "a" * 64, 100)])
    other = _archive(tmp_path, "other", [("b.jpg", "a" * 64, 100)])
    space = SimpleNamespace(archives=[main, other], root=tmp_path)
    path = (main if missing_in == "main" else other).load(tmp_path).storage.database
    with closing(db.connect(path)) as writer, writer:
        writer.execute("UPDATE media_files SET content_hash=NULL")
    conn = db.connect(main.load(tmp_path).storage.database)
    try:
        with pytest.raises(crossref.ArchiveUnreadable, match=missing_in):
            crossref.shared_with_others(conn, space, "main")
    finally:
        conn.close()


def _archive(root: Path, archive_id: str, files: list[tuple[str, str, int]]):
    """Запись рабочего пространства над базой с тремя нужными столбцами кадра."""
    database = root / archive_id / "catalog.sqlite3"
    conn = db.connect(database)
    try:
        db.apply_migrations(conn)
        conn.execute(
            "INSERT INTO archive_roots (unc_path, read_only, created_at) "
            "VALUES (?, 1, ?)", (f"\\\\host\\{archive_id}", NOW))
        for rel_path, digest, size in files:
            conn.execute(
                "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, "
                "size, state, format, content_hash, content_hash_algo, "
                "first_seen_at) VALUES (1, ?, ?, ?, 'indexed', 'jpeg', ?, 'sha256', ?)",
                (rel_path, rel_path.lower(), size, digest, NOW))
        conn.commit()
    finally:
        conn.close()
    config = SimpleNamespace(storage=SimpleNamespace(database=database))
    return SimpleNamespace(id=archive_id, title=archive_id,
                           load=lambda project_root: config)


def test_an_archive_whose_database_does_not_open_is_skipped(tmp_path, monkeypatch):
    """Файл базы есть, а открыть его нельзя — архив пропускается, как обещано.

    Под `try` стояли загрузка конфигурации и сам запрос, но не подключение.
    Испорченный файл это не задевало: SQLite открывает его лениво, и отказ
    приходит на запросе. А отказ доступа и файл, монопольно занятый другим
    процессом, дают `unable to open database file` уже при подключении — и
    страница копий падала из-за чужого архива (FINDINGS, 2026-10-10).
    """
    main = _archive(tmp_path, "main", [("2020\\a.jpg", "aa" * 32, 100)])
    other = _archive(tmp_path, "other", [("b.jpg", "aa" * 32, 100)])
    space = SimpleNamespace(archives=[main, other], root=tmp_path)
    assert len(crossref.groups(space)) == 1, "обе базы читаются — копия найдена"

    foreign = other.load(tmp_path).storage.database
    connect = db.connect

    def refusing(database, **options):
        if Path(database) == foreign:
            raise sqlite3.OperationalError("unable to open database file")
        return connect(database, **options)

    monkeypatch.setattr(crossref.db, "connect", refusing)

    assert crossref.groups(space) == []


def test_overlap_check_refuses_when_another_archive_cannot_be_read(tmp_path,
                                                                   monkeypatch):
    """Предохранитель заморозки не принимает «не прочитали» за «общего нет».

    `shared_with_others` брал соседей тем же пропускающим чтением, что страница
    копий: недоступный архив выпадал из сравнения, и необратимая заморозка
    проверочной выборки проходила с утечкой через общий кадр (ревью 2026-10-26).
    """
    main = _archive(tmp_path, "main", [("2020\\a.jpg", "aa" * 32, 100)])
    other = _archive(tmp_path, "other", [("b.jpg", "aa" * 32, 100)])
    space = SimpleNamespace(archives=[main, other], root=tmp_path)
    connect = db.connect
    conn = connect(main.load(tmp_path).storage.database, read_only=True)
    try:
        assert crossref.shared_with_others(conn, space, "main") == [1]

        foreign = other.load(tmp_path).storage.database

        def refusing(database, **options):
            if Path(database) == foreign:
                raise sqlite3.OperationalError("unable to open database file")
            return connect(database, **options)

        monkeypatch.setattr(crossref.db, "connect", refusing)
        with pytest.raises(crossref.ArchiveUnreadable, match="other"):
            crossref.shared_with_others(conn, space, "main")
    finally:
        conn.close()


def test_comparison_refuses_when_the_target_archive_cannot_be_read(tmp_path,
                                                                 monkeypatch):
    """«Не смогли прочитать» — не «в архиве этого нет».

    `compare` брал целевой архив той же функцией, что и страница копий, а та
    недоступный архив пропускает. Пустое множество известного превращало каждый
    файл источника в «новое», и `scratch check` советовал забрать с флешки то,
    что в архиве уже лежит. Для списка копий пропуск уместен, здесь ответ —
    основание решения о чужой папке, и архив обязан быть назван.
    """
    main = _archive(tmp_path, "main", [("2020\\a.jpg", "aa" * 32, 100)])
    flash = _archive(tmp_path, "flash", [("a.jpg", "aa" * 32, 100)])
    entries = {"main": main, "flash": flash}
    space = SimpleNamespace(archives=[main, flash], root=tmp_path,
                            entry=entries.__getitem__)

    result = crossref.compare(space, "flash", "main")
    assert (result.known, result.unknown) == (1, 0), "обе базы читаются"

    target = main.load(tmp_path).storage.database
    connect = db.connect

    def refusing(database, **options):
        if Path(database) == target:
            raise sqlite3.OperationalError("unable to open database file")
        return connect(database, **options)

    monkeypatch.setattr(crossref.db, "connect", refusing)
    with pytest.raises(crossref.ArchiveUnreadable, match="main"):
        crossref.compare(space, "flash", "main")

    # Индекса нет вовсе — тот же отказ: сравнивать не с чем.
    monkeypatch.setattr(crossref.db, "connect", connect)
    target.unlink()
    with pytest.raises(crossref.ArchiveUnreadable, match="main"):
        crossref.compare(space, "flash", "main")


def test_comparison_refuses_when_the_source_archive_cannot_be_read(tmp_path):
    """Источник без индекса — тот же отказ с именем архива, а не трассировка.

    Подключение к базе источника шло без обёртки: `scratch check` по временному
    архиву, чей индекс удалён или не открывается, завершался сырым
    `OperationalError: unable to open database file`.
    """
    main = _archive(tmp_path, "main", [("2020\\a.jpg", "aa" * 32, 100)])
    flash = _archive(tmp_path, "flash", [("a.jpg", "aa" * 32, 100)])
    entries = {"main": main, "flash": flash}
    space = SimpleNamespace(archives=[main, flash], root=tmp_path,
                            entry=entries.__getitem__)

    flash.load(tmp_path).storage.database.unlink()
    with pytest.raises(crossref.ArchiveUnreadable, match="flash"):
        crossref.compare(space, "flash", "main")
