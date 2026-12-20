"""Порядок «сперва справочник, потом архивы» при заведении человека.

Справочник — владелец записи о человеке, архивная `people` — её проекция.
Обработчик веба коммитил справочник последним, после проекции во все архивы, а
каждая проекция коммитит свою архивную транзакцию сразу. Отказ на втором архиве
откатывал справочник, оставляя человека в первом; `directory_people.id` —
`INTEGER PRIMARY KEY` без AUTOINCREMENT, поэтому следующий человек получал тот
же rowid, и `project()` через `ON CONFLICT(id) DO UPDATE` молча переименовывал
осиротевшую строку вместе со всеми привязанными подтверждениями
(FINDINGS, 2026-08-09).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from photoorg import db, directory
from photoorg.web.routes import actions


def _archive(path: Path) -> None:
    conn = db.connect(path)
    db.apply_migrations(conn)
    conn.close()


class _Item:
    """Архив рабочего пространства в том виде, в каком его знает `write()`."""

    exists = True

    def __init__(self, path: Path) -> None:
        self.path = path

    def writable(self):
        return db.connect(self.path)


@pytest.fixture
def handle(tmp_path: Path):
    conn = directory.connect(tmp_path / "people.sqlite3")
    yield conn
    conn.close()


def test_directory_survives_a_failing_projection(tmp_path: Path, handle):
    """Отказ второго архива не имеет права уносить запись справочника."""
    good = tmp_path / "one.sqlite3"
    _archive(good)
    # Второй архив: файл базы есть, а схемы в нём нет — `no such table: people`.
    # Занятостью это не считается, `write()` отдаёт ошибку наверх.
    stale = tmp_path / "two.sqlite3"
    sqlite3.connect(stale).close()

    person_id = directory.add_person(handle, "Анна")
    app = SimpleNamespace(ordered=[_Item(good), _Item(stale)])

    with pytest.raises(sqlite3.OperationalError):
        actions.commit_and_project(app, handle)

    fresh = directory.connect(tmp_path / "people.sqlite3", read_only=True)
    try:
        assert directory.person(fresh, person_id)["name"] == "Анна"
    finally:
        fresh.close()

    conn = db.connect(good)
    try:
        assert conn.execute("SELECT name FROM people WHERE id = ?",
                            (person_id,)).fetchone()["name"] == "Анна"
    finally:
        conn.close()


def test_projection_reaches_every_archive(tmp_path: Path, handle):
    one, two = tmp_path / "one.sqlite3", tmp_path / "two.sqlite3"
    _archive(one)
    _archive(two)

    person_id = directory.add_person(handle, "Борис")
    actions.commit_and_project(SimpleNamespace(ordered=[_Item(one), _Item(two)]),
                               handle)

    for path in (one, two):
        conn = db.connect(path)
        try:
            assert conn.execute("SELECT name FROM people WHERE id = ?",
                                (person_id,)).fetchone()["name"] == "Борис"
        finally:
            conn.close()
