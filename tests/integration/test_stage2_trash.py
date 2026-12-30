"""Приёмка этапа 2 дашборда: корзина, удаление и возврат.

Проверяется то, из-за чего этап устроен именно так, а не «что код работает»:

* удаление обратимо и возвращает **побайтно тот же файл** — иначе «обратимо»
  остаётся обещанием, которого никто не проверял;
* манифест на диске позволяет восстановить пакет **без базы**: база теряется,
  повреждается и уничтожается `privacy wipe`, а файлы в корзине остаются;
* файл, изменившийся между решением человека и переносом, не удаляется вовсе:
  архив синхронизируется, и удалить не тот файл хуже, чем не удалить ничего;
* перенос на другой том — **отказ**, а не тихое копирование по сети;
* три защиты (пустая группа копий, предпочтительная копия, большой пакет)
  и то, какие из них снимаются отметкой человека, а какая не снимается ничем;
* производные удалённого файла живут, пока живёт сам файл: возврат из корзины,
  оставляющий кадр без миниатюры, обратим лишь наполовину;
* удаление из интерфейса требует подтверждения — одного нажатия не бывает.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from photoorg import cli, config as config_mod, db, fileops, locking, paths, purge
from photoorg import trash
from photoorg.config import load
from photoorg.web.routes import actions

from ..conftest import Client, link_dir, open_destructive, run_crash_child, serve

FOLDER = Path("2020") / "Поездка (лето) & дача"


def run_cli(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


def digest_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root,
                trash_path=tmp_path / "trash")
    return root


@pytest.fixture
def indexed(archive_dir: Path, project_dir: Path, jpeg_factory):
    """Пять кадров: два одинаковых (группа копий) и три разных.

    `dups scan --near` читает каждый файл целиком, поэтому у всех появляется
    полная контрольная сумма — та самая, по которой корзина потом проверяет,
    что переносит именно тот файл, о котором принято решение.
    """
    folder = archive_dir / FOLDER
    jpeg_factory(folder / "same-1.jpg", color=(10, 20, 30),
                 datetime_original="2020:07:04 12:01:00")
    (folder / "same-2.jpg").write_bytes((folder / "same-1.jpg").read_bytes())
    for number, color in enumerate([(200, 10, 10), (10, 200, 10), (10, 10, 200)],
                                   start=1):
        jpeg_factory(folder / f"solo-{number}.jpg", color=color,
                     datetime_original=f"2020:07:05 12:0{number}:00")
    # Единственный кадр своей папки: на нём видно, что удаление не оставляет
    # внутри синхронизируемого архива пустой каталог.
    jpeg_factory(archive_dir / "2021" / "Один кадр" / "lonely.jpg",
                 color=(90, 90, 90), datetime_original="2021:03:01 08:00:00")

    assert run_cli(project_dir, "init") == cli.EXIT_OK
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    assert run_cli(project_dir, "dups", "scan", "--near") == cli.EXIT_OK
    settings = load(project_dir / "config.toml", project_root=project_dir)
    open_destructive(settings)
    return settings


@pytest.fixture
def conn(indexed):
    handle = db.connect(indexed.storage.database)
    try:
        yield handle
    finally:
        handle.close()


def media_id_of(conn, name: str) -> int:
    row = conn.execute(
        "SELECT id FROM media_files WHERE rel_path_key LIKE ?",
        (f"%{name.lower()}",)).fetchone()
    assert row is not None, name
    return row["id"]


def state_of(conn, media_id: int) -> str:
    return conn.execute("SELECT state FROM media_files WHERE id = ?",
                        (media_id,)).fetchone()["state"]


# --- предохранитель необратимых операций ------------------------------------
#
# Документ, называющий ограничение, ограничением не является: экран предлагает
# кнопку, а «приёмка ни разу не выполнялась» написано в другом файле. Здесь
# зафиксировано, что предохранитель — технический отказ, а не предупреждение.

def test_the_trash_is_closed_until_the_database_has_a_checked_copy(
        tmp_path, archive_dir, make_config, jpeg_factory):
    from photoorg import preflight  # noqa: PLC0415

    root = tmp_path / "unaccepted"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root,
                trash_path=tmp_path / "trash-unaccepted")
    jpeg_factory(archive_dir / FOLDER / "one.jpg", color=(7, 7, 7),
                 datetime_original="2022:02:02 10:00:00")
    assert run_cli(root, "init") == cli.EXIT_OK
    assert run_cli(root, "scan") == cli.EXIT_OK
    config = load(root / "config.toml", project_root=root)

    handle = db.connect(config.storage.database)
    try:
        ids = [row["id"] for row in handle.execute("SELECT id FROM media_files")]
        with pytest.raises(preflight.NotReady) as error:
            trash.send(config, handle, ids[:1])
        assert "копии базы нет" in str(error.value)

        # Только копия — всё ещё отказ: приёмка не отмечена.
        from photoorg import backup as backup_mod  # noqa: PLC0415

        backup_mod.create(config.storage.database, config.backup.path,
                          keep=config.backup.keep)
        with pytest.raises(preflight.NotReady) as error:
            trash.send(config, handle, ids[:1])
        assert "приёмка" in str(error.value)

        handle.execute("BEGIN IMMEDIATE")
        preflight.accept(handle, "проверено на копиях")
        handle.commit()
        assert len(trash.send(config, handle, ids[:1]).moved) == 1
    finally:
        handle.close()


def test_a_stale_copy_of_the_database_does_not_count(indexed, conn, tmp_path):
    """Копия полугодовой давности не вернёт того, что размечено вчера."""
    from datetime import datetime, timedelta  # noqa: PLC0415

    from photoorg import preflight  # noqa: PLC0415

    assert preflight.backup_problem(indexed.backup.path) is None
    later = datetime.now() + preflight.MAX_BACKUP_AGE + timedelta(days=1)
    assert "старше" in preflight.backup_problem(indexed.backup.path, now=later)


def test_the_marker_can_be_revoked(indexed, conn):
    from photoorg import preflight  # noqa: PLC0415

    conn.execute("BEGIN IMMEDIATE")
    preflight.revoke(conn)
    conn.commit()
    assert preflight.accepted(conn) is None
    with pytest.raises(preflight.NotReady):
        trash.send(indexed, conn, [media_id_of(conn, "solo-1.jpg")])


def test_the_cli_records_and_reports_the_acceptance(project_dir, indexed, capsys):
    assert run_cli(project_dir, "accept") == cli.EXIT_OK
    assert "Приёмка:" in capsys.readouterr().out

    assert run_cli(project_dir, "accept", "--revoke") == cli.EXIT_OK
    assert run_cli(project_dir, "accept") == cli.EXIT_ERROR
    assert "не отмечена" in capsys.readouterr().out

    assert run_cli(project_dir, "accept", "--note", "малая приёмка") == cli.EXIT_OK
    assert "малая приёмка" in capsys.readouterr().out


# --- подменённый каталог ----------------------------------------------------
#
# Сканер по reparse point не идёт, но кадр живёт в базе относительным путём, и
# перенос строил абсолютный путь заново. Junction, поставленный **после** scan,
# уводил и сверку SHA-256, и сам перенос: сумма доказывает содержимое, но не
# принадлежность файлу архивного корня — снаружи лежит файл с теми же байтами.

def make_junction(link: Path, target: Path) -> None:
    link_dir(link, target)


@pytest.fixture
def swapped(indexed, conn, archive_dir, tmp_path):
    """Папка архива подменена junction'ом на чужую с теми же именами и байтами."""
    original = archive_dir / FOLDER
    outside = tmp_path / "чужое" / FOLDER.name
    outside.mkdir(parents=True)
    for item in original.iterdir():
        (outside / item.name).write_bytes(item.read_bytes())
        item.unlink()
    original.rmdir()
    make_junction(original, outside)
    return outside


def test_a_folder_replaced_by_a_junction_after_scan_is_not_deleted(
        indexed, conn, swapped):
    media_id = media_id_of(conn, "solo-1.jpg")
    result = trash.send(indexed, conn, [media_id])

    assert result.moved == []
    assert (swapped / "solo-1.jpg").is_file(), "файл вне архива не тронут"
    assert "настоящим каталогом" in result.items[0].detail
    assert state_of(conn, media_id) == "indexed"


def test_restore_does_not_write_through_a_junction(indexed, conn, archive_dir,
                                                   tmp_path):
    media_id = media_id_of(conn, "solo-1.jpg")
    batch = trash.send(indexed, conn, [media_id])
    assert len(batch.moved) == 1

    outside = tmp_path / "чужое-возврат" / FOLDER.name
    outside.mkdir(parents=True)
    folder = archive_dir / FOLDER
    for item in list(folder.iterdir()):
        item.unlink()
    folder.rmdir()
    make_junction(folder, outside)

    result = trash.restore(indexed, conn, batch.batch_id)
    assert result.restored == []
    assert list(outside.iterdir()) == [], "возврат не должен писать за корень"
    assert "настоящим каталогом" in result.failed[0][1]


def test_thumbnails_are_not_built_from_a_file_outside_the_root(
        indexed, project_dir, swapped):
    """Миниатюра — это то, что человек видит вместо кадра."""
    assert run_cli(project_dir, "thumbnails", "build", "--restart") == cli.EXIT_OK
    handle = db.connect(indexed.storage.database, read_only=True)
    try:
        errors = [row["message"] for row in handle.execute(
            "SELECT message FROM file_errors WHERE stage = 'thumbs'")]
    finally:
        handle.close()
    assert errors and any("настоящим каталогом" in (text or "") for text in errors)


# --- перенос и возврат ------------------------------------------------------

def test_send_moves_file_out_of_archive(indexed, conn, archive_dir):
    media_id = media_id_of(conn, "solo-1.jpg")
    source = archive_dir / FOLDER / "solo-1.jpg"
    before = digest_of(source)

    result = trash.send(indexed, conn, [media_id])

    assert len(result.moved) == 1
    assert not source.exists()
    moved = result.moved[0]
    assert Path(moved.trash_path).is_file()
    assert digest_of(Path(moved.trash_path)) == before
    assert state_of(conn, media_id) == "deleted"
    row = conn.execute("SELECT * FROM trash_items WHERE media_id = ?",
                       (media_id,)).fetchone()
    assert row["status"] == "moved"
    assert row["sha256"] == before


def test_row_of_deleted_file_survives(indexed, conn):
    """Строка кадра остаётся: иначе счётчики «было / стало» перестают сходиться."""
    media_id = media_id_of(conn, "solo-1.jpg")
    trash.send(indexed, conn, [media_id])
    assert conn.execute("SELECT COUNT(*) AS n FROM media_files "
                        "WHERE id = ?", (media_id,)).fetchone()["n"] == 1


def test_restore_returns_identical_bytes(indexed, conn, archive_dir):
    media_id = media_id_of(conn, "solo-1.jpg")
    source = archive_dir / FOLDER / "solo-1.jpg"
    before = digest_of(source)

    batch = trash.send(indexed, conn, [media_id])
    result = trash.restore(indexed, conn, batch.batch_id)

    assert result.ok, result.failed
    assert source.is_file()
    assert digest_of(source) == before
    assert state_of(conn, media_id) == "indexed"
    assert conn.execute(
        "SELECT restored_at FROM trash_batches WHERE batch_id = ?",
        (batch.batch_id,)).fetchone()["restored_at"] is not None


def test_restore_writes_each_file_before_moving_on(indexed, conn, archive_dir,
                                                   monkeypatch):
    """Обрыв посреди возврата не оставляет `moved` о файле, уже лежащем в архиве.

    Пока исход писался одной транзакцией в конце, такой обрыв кончался тем, что
    повторный возврат отказывал «в архиве уже есть файл с этим путём», а
    `trash purge` затем не находил файл в корзине, считал удаление успешным и
    объявлял в журнале уничтоженным кадр, физически целый (FINDINGS,
    2026-08-30).
    """
    first = media_id_of(conn, "solo-1.jpg")
    second = media_id_of(conn, "solo-2.jpg")
    batch = trash.send(indexed, conn, [first, second])

    moved = 0
    original = fileops.move

    def move_once(source, target):
        nonlocal moved
        original(source, target)
        moved += 1
        if moved == 2:
            # Второй файл уже в архиве, а его исход в базу записать не успели.
            raise KeyboardInterrupt("процесс убит между файлами")

    monkeypatch.setattr(fileops, "move", move_once)
    with pytest.raises(KeyboardInterrupt):
        trash.restore(indexed, conn, batch.batch_id)
    monkeypatch.undo()

    done = {row["media_id"]: row["status"] for row in conn.execute(
        "SELECT media_id, status FROM trash_items WHERE batch_id = ?",
        (batch.batch_id,))}
    assert "restored" in done.values(), "исход первого файла в базу не попал"

    # Повторный запуск доводит пакет до конца, а не упирается в «путь занят».
    result = trash.restore(indexed, conn, batch.batch_id)
    assert result.ok, result.failed
    assert conn.execute(
        "SELECT restored_at FROM trash_batches WHERE batch_id = ?",
        (batch.batch_id,)).fetchone()["restored_at"] is not None


@pytest.mark.parametrize("operation", ["restore", "purge"])
def test_restore_recognises_a_file_it_already_returned(indexed, conn, archive_dir, operation):
    """Файл в архиве, совпавший суммой и исчезнувший из карантина, — свой.

    Так выглядит возврат, прерванный после переноса и до записи в базу. Без
    узнавания выйти из этого состояния штатной командой нечем.
    """
    media_id = media_id_of(conn, "solo-1.jpg")
    batch = trash.send(indexed, conn, [media_id])
    row = conn.execute("SELECT * FROM trash_items WHERE media_id = ?",
                       (media_id,)).fetchone()
    # Файл вернули мимо базы: в архиве он есть, в корзине — нет, строка `moved`.
    fileops.move(row["trash_path"], str(archive_dir / FOLDER / "solo-1.jpg"))

    if operation == "purge":
        outcome = trash.purge(indexed, conn, [batch.batch_id])
        assert outcome.ok and outcome.purged == 0
        assert trash.batch_of(conn, batch.batch_id)["purged_at"] is None
    else:
        outcome = trash.restore(indexed, conn, batch.batch_id)
        assert outcome.ok, outcome.failed
    assert state_of(conn, media_id) == "indexed"
    assert conn.execute("SELECT status FROM trash_items WHERE media_id = ?",
                        (media_id,)).fetchone()["status"] == "restored"


def test_restore_refuses_a_different_archive_root(indexed, conn, tmp_path):
    media_id = media_id_of(conn, "solo-1.jpg")
    batch = trash.send(indexed, conn, [media_id])
    alternate = tmp_path / "another-archive"
    alternate.mkdir()
    changed = replace(indexed, archive=replace(indexed.archive, path=str(alternate)))

    with pytest.raises(trash.TrashError, match="манифест не принадлежит"):
        trash.restore(changed, conn, batch.batch_id)
    assert Path(batch.moved[0].trash_path).is_file()
    assert list(alternate.iterdir()) == []
    assert state_of(conn, media_id) == "deleted"


def test_restore_rechecks_the_parent_after_hashing(indexed, conn, archive_dir,
                                                   tmp_path, monkeypatch):
    """Подмена каталога во время подсчёта суммы обязана остановить возврат.

    Проверка пути делалась один раз, до чтения файла в карантине; для пакета в
    гигабайты это минуты, и всё это время подмена родителя junction'ом уводила
    возвращаемый файл за пределы архива.
    """
    media_id = media_id_of(conn, "solo-1.jpg")
    batch = trash.send(indexed, conn, [media_id])
    outside = tmp_path / "чужое-во-время" / FOLDER.name
    outside.mkdir(parents=True)
    folder = archive_dir / FOLDER
    original = fileops.sha256_of

    def swap_then_hash(path, *args, **kwargs):
        if not folder.is_symlink() and folder.is_dir():
            for item in list(folder.iterdir()):
                item.unlink()
            folder.rmdir()
            make_junction(folder, outside)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(fileops, "sha256_of", swap_then_hash)
    result = trash.restore(indexed, conn, batch.batch_id)

    assert result.restored == []
    assert list(outside.iterdir()) == [], "возврат прошёл сквозь подменённый каталог"
    assert "настоящим каталогом" in result.failed[0][1]


def test_an_unreadable_file_after_the_move_returns_to_quarantine(
        indexed, conn, archive_dir, monkeypatch):
    """Ошибка чтения после переноса — состояние, из которого есть выход.

    Прежде она уходила трассировкой наружу: файл оставался в архиве, строка
    базы — `moved` на исчезнувший путь, и повторный запуск отказывал «в архиве
    уже есть файл с этим путём».
    """
    media_id = media_id_of(conn, "solo-1.jpg")
    source = archive_dir / FOLDER / "solo-1.jpg"
    batch = trash.send(indexed, conn, [media_id])
    stored = Path(conn.execute(
        "SELECT trash_path FROM trash_items WHERE batch_id = ?",
        (batch.batch_id,)).fetchone()["trash_path"])

    original = fileops.sha256_of
    seen: list[str] = []

    def fail_after_the_move(path, *args, **kwargs):
        seen.append(str(path))
        if len(seen) > 1:
            raise OSError("сеть отвалилась на чтении вернувшегося файла")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(fileops, "sha256_of", fail_after_the_move)
    result = trash.restore(indexed, conn, batch.batch_id)

    assert not result.ok
    assert "не читается" in result.failed[0][1]
    assert not source.exists(), "файл остался в архиве без проверки"
    assert stored.is_file(), "файл не вернулся в карантин"

    monkeypatch.undo()
    again = trash.restore(indexed, conn, batch.batch_id)
    assert again.ok, again.failed
    assert state_of(conn, media_id) == "indexed"


def test_a_corrupted_file_never_leaves_quarantine(indexed, conn, archive_dir):
    """Сумма считается в корзине, а не после переноса.

    Прежний порядок сначала клал файл в архив и лишь потом сверял SHA-256:
    повреждённые байты оказывались в архиве, единственная копия покидала
    карантин, а пакет получал `restored_at` при нуле успешных возвратов.
    """
    media_id = media_id_of(conn, "solo-1.jpg")
    source = archive_dir / FOLDER / "solo-1.jpg"
    batch = trash.send(indexed, conn, [media_id])

    stored = Path(conn.execute(
        "SELECT trash_path FROM trash_items WHERE batch_id = ?",
        (batch.batch_id,)).fetchone()["trash_path"])
    stored.write_bytes(b"\xff\xd8\xff\x00 " + "испорчено репликой".encode())

    result = trash.restore(indexed, conn, batch.batch_id)

    assert not result.ok
    assert not source.exists(), "повреждённые байты попали в архив"
    assert stored.is_file(), "единственная копия покинула карантин"
    assert conn.execute(
        "SELECT restored_at FROM trash_batches WHERE batch_id = ?",
        (batch.batch_id,)).fetchone()["restored_at"] is None
    assert state_of(conn, media_id) == "deleted"


def test_restored_at_needs_every_expected_file_back(indexed, conn, archive_dir):
    """Пакет не «восстановлен», пока хоть один его файл не вернулся."""
    ids = [media_id_of(conn, "solo-1.jpg"), media_id_of(conn, "solo-2.jpg")]
    batch = trash.send(indexed, conn, ids)
    rows = [dict(row) for row in conn.execute(
        "SELECT trash_path FROM trash_items WHERE batch_id = ? ORDER BY id",
        (batch.batch_id,))]
    Path(rows[0]["trash_path"]).write_bytes(b"\xff\xd8\xff\x00 "
                                            + "испорчено".encode())

    result = trash.restore(indexed, conn, batch.batch_id)

    assert len(result.restored) == 1
    assert not result.ok
    assert conn.execute(
        "SELECT restored_at FROM trash_batches WHERE batch_id = ?",
        (batch.batch_id,)).fetchone()["restored_at"] is None


def test_a_failed_item_keeps_the_batch_open(indexed, conn, archive_dir):
    """Воспроизведение находки: строка `failed` не мешала закрыть пакет.

    Завершённость считалась по выборке `moved` текущего запуска, поэтому
    остаточная `failed` от прошлой попытки в неё не входила: пакет получал
    `restored_at` и уходил из списков вместе с нерешённой проблемой.
    """
    ids = [media_id_of(conn, "solo-1.jpg"), media_id_of(conn, "solo-2.jpg")]
    batch = trash.send(indexed, conn, ids)
    rows = [dict(row) for row in conn.execute(
        "SELECT id FROM trash_items WHERE batch_id = ? ORDER BY id",
        (batch.batch_id,))]
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE trash_items SET status = 'failed', detail = ? "
                 "WHERE id = ?", ("прошлая попытка не довела дело", rows[0]["id"]))
    conn.commit()

    result = trash.restore(indexed, conn, batch.batch_id)

    assert len(result.restored) == 1
    assert [item["status"] for item in result.unresolved] == ["failed"]
    assert conn.execute(
        "SELECT restored_at FROM trash_batches WHERE batch_id = ?",
        (batch.batch_id,)).fetchone()["restored_at"] is None


def test_a_failed_item_keeps_the_batch_from_being_purged(indexed, conn):
    """То же условие у уничтожения: `purged_at` — тоже терминальная отметка."""
    ids = [media_id_of(conn, "solo-1.jpg"), media_id_of(conn, "solo-2.jpg")]
    batch = trash.send(indexed, conn, ids)
    rows = [dict(row) for row in conn.execute(
        "SELECT id FROM trash_items WHERE batch_id = ? ORDER BY id",
        (batch.batch_id,))]
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE trash_items SET status = 'failed' WHERE id = ?",
                 (rows[0]["id"],))
    conn.commit()

    result = trash.purge(indexed, conn, [batch.batch_id])

    assert result.purged == 1
    assert batch.batch_id in result.unresolved
    assert conn.execute(
        "SELECT purged_at FROM trash_batches WHERE batch_id = ?",
        (batch.batch_id,)).fetchone()["purged_at"] is None


def test_restore_refuses_when_path_is_taken(indexed, conn, archive_dir):
    """Файл вернулся сам (синхронизацией) — возврат его не перезаписывает."""
    media_id = media_id_of(conn, "solo-1.jpg")
    source = archive_dir / FOLDER / "solo-1.jpg"
    batch = trash.send(indexed, conn, [media_id])
    source.write_bytes(b"\xff\xd8\xff\x00 posted back by a replica")

    result = trash.restore(indexed, conn, batch.batch_id)

    assert not result.ok
    assert "уже есть файл" in result.failed[0][1]
    assert source.read_bytes().endswith(b"replica")


def test_empty_folder_left_by_deletion_is_removed(indexed, conn, archive_dir):
    """Пустая папка внутри синхронизируемого архива — новый объект для реплик."""
    trash.send(indexed, conn, [media_id_of(conn, "lonely.jpg")])
    assert not (archive_dir / "2021").exists()
    assert archive_dir.is_dir()


# --- манифест ---------------------------------------------------------------

def test_manifest_describes_batch_without_database(indexed, conn):
    ids = [media_id_of(conn, "solo-1.jpg"), media_id_of(conn, "solo-2.jpg")]
    batch = trash.send(indexed, conn, ids)

    manifest = Path(batch.root) / trash.MANIFEST_NAME
    header, items = trash.read_manifest(manifest)

    assert header["batch_id"] == batch.batch_id
    assert header["archive_id"] == indexed.archive_id
    assert len(items) == 2
    for item in items:
        target = Path(item["trash_path"])
        assert target.is_file()
        # Возврат «руками, без базы» — это ровно копирование по этим путям со
        # сверкой суммы. Проверяется, что данных для него достаточно.
        assert digest_of(target) == item["sha256"]
        assert item["rel_path"].startswith("2020")


# --- файл изменился ---------------------------------------------------------

def test_changed_file_is_not_deleted(indexed, conn, archive_dir):
    media_id = media_id_of(conn, "solo-1.jpg")
    source = archive_dir / FOLDER / "solo-1.jpg"
    source.write_bytes(source.read_bytes() + b"replica rewrote this file")

    result = trash.send(indexed, conn, [media_id])

    assert not result.moved
    assert result.skipped[0].status == trash.STATUS_CHANGED
    assert source.is_file()
    assert state_of(conn, media_id) == "indexed"


def test_nothing_to_compare_with_is_a_refusal(indexed, conn, archive_dir):
    """«Сверить нечем» — не основание удалить файл."""
    media_id = media_id_of(conn, "solo-1.jpg")
    conn.execute("UPDATE media_files SET content_hash = NULL, size = NULL "
                 "WHERE id = ?", (media_id,))
    conn.commit()

    result = trash.send(indexed, conn, [media_id])

    assert not result.moved
    assert "сверить" in (result.skipped[0].detail or "")
    assert (archive_dir / FOLDER / "solo-1.jpg").is_file()


def test_missing_file_is_reported_not_invented(indexed, conn, archive_dir):
    media_id = media_id_of(conn, "solo-1.jpg")
    (archive_dir / FOLDER / "solo-1.jpg").unlink()

    result = trash.send(indexed, conn, [media_id])

    assert result.skipped[0].status == trash.STATUS_MISSING
    assert state_of(conn, media_id) == "indexed"


# --- защиты -----------------------------------------------------------------

def test_group_of_copies_cannot_be_emptied(indexed, conn):
    ids = [media_id_of(conn, "same-1.jpg"), media_id_of(conn, "same-2.jpg")]
    found = trash.problems(conn, ids, batch_max=100)
    codes = {item.code for item in found}
    assert "emptied-group" in codes
    # Это препятствие не снимается ничем: оно описывает не выбор человека, а
    # потерю содержимого группы целиком.
    assert next(item for item in found if item.code == "emptied-group").blocking
    with pytest.raises(trash.TrashError):
        trash.send(indexed, conn, ids, force_large=True, allow_preferred=True)


def test_preferred_copy_needs_explicit_override(indexed, conn):
    preferred = conn.execute(
        "SELECT preferred_media_id AS id FROM duplicate_groups "
        "WHERE preferred_media_id IS NOT NULL LIMIT 1").fetchone()
    assert preferred is not None, "группа копий не построена — нечего проверять"

    with pytest.raises(trash.TrashError):
        trash.send(indexed, conn, [preferred["id"]])
    result = trash.send(indexed, conn, [preferred["id"]], allow_preferred=True)
    assert len(result.moved) == 1


def test_large_batch_needs_explicit_agreement(tmp_path, archive_dir, make_config,
                                              jpeg_factory):
    root = tmp_path / "small"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root,
                trash_path=tmp_path / "trash-small", trash_batch_max=2)
    folder = archive_dir / FOLDER
    for number in range(3):
        jpeg_factory(folder / f"many-{number}.jpg", color=(number * 40, 5, 5),
                     datetime_original=f"2021:01:0{number + 1} 09:00:00")
    assert run_cli(root, "init") == cli.EXIT_OK
    assert run_cli(root, "scan") == cli.EXIT_OK
    config = load(root / "config.toml", project_root=root)
    open_destructive(config)

    conn = db.connect(config.storage.database)
    try:
        ids = [row["id"] for row in conn.execute(
            "SELECT id FROM media_files ORDER BY id")]
        assert len(ids) == 3
        with pytest.raises(trash.TrashError, match="предел"):
            trash.send(config, conn, ids)
        result = trash.send(config, conn, ids, force_large=True)
        assert len(result.moved) == 3
    finally:
        conn.close()


def test_deleted_file_cannot_be_deleted_twice(indexed, conn):
    media_id = media_id_of(conn, "solo-1.jpg")
    trash.send(indexed, conn, [media_id])
    with pytest.raises(trash.TrashError, match="уже помечены удалёнными"):
        trash.send(indexed, conn, [media_id])


def test_batch_id_from_a_form_cannot_escape_the_trash(indexed, conn):
    """Идентификатор пакета попадает не только в SQL, но и в путь каталога."""
    assert trash.batch_of(conn, "../../windows") is None
    with pytest.raises(trash.TrashError, match="Неверный идентификатор"):
        trash.batch_root(indexed, "..\\..\\windows")
    with pytest.raises(trash.TrashError):
        trash.restore(indexed, conn, "../../windows")


def test_state_names_match_the_scanner():
    """Состояния кадра здесь строками — они обязаны совпадать с источником."""
    from photoorg.scanner import runner  # noqa: PLC0415

    assert trash.STATE_DELETED == runner.STATE_DELETED
    assert trash.STATE_INDEXED == runner.STATE_INDEXED


# --- том --------------------------------------------------------------------

def test_trash_on_another_volume_is_refused(tmp_path, archive_dir, make_config,
                                            monkeypatch):
    """Отказ, а не откат на копирование: копирование десятков гигабайт по SMB —
    это часы там, где человек ждёт миллисекунд."""
    root = tmp_path / "other-volume"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root,
                trash_path=tmp_path / "elsewhere")

    real = paths.volume_id
    elsewhere = paths.normalize(tmp_path / "elsewhere")

    def fake(path):
        value = dict(real(path))
        if paths.normalize(path).lower().startswith(elsewhere.lower()):
            value["serial"] = (value["serial"] or 0) + 1
        return value

    monkeypatch.setattr(paths, "volume_id", fake)
    with pytest.raises(config_mod.ConfigError, match="другом томе"):
        load(root / "config.toml", project_root=root)


def test_unknown_volume_is_not_permission(tmp_path, archive_dir, make_config,
                                          monkeypatch):
    root = tmp_path / "unknown-volume"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root,
                trash_path=tmp_path / "unknown")
    monkeypatch.setattr(paths, "volume_id",
                        lambda path: {"root": "X:\\", "serial": None,
                                      "label": None, "filesystem": None})
    with pytest.raises(config_mod.ConfigError, match="не удалось определить том|"
                                                     "Не удалось определить том"):
        load(root / "config.toml", project_root=root)


def test_move_across_volumes_is_an_error_not_a_copy(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"data")
    # Приёмник существует — `os.replace` перезаписал бы его молча, и ранее
    # удалённый файл с тем же путём исчез бы навсегда.
    target = tmp_path / "target.bin"
    target.write_bytes(b"older deletion")
    with pytest.raises(fileops.FileOpError, match="уже существует"):
        fileops.move(source, target)
    assert source.is_file()
    assert target.read_bytes() == b"older deletion"


# --- производные ------------------------------------------------------------

def test_derivatives_survive_until_purge(indexed, project_dir, conn):
    """Пока пакет восстановим, миниатюра обязана быть восстановима вместе с ним."""
    assert run_cli(project_dir, "thumbnails", "build") == cli.EXIT_OK
    media_id = media_id_of(conn, "solo-1.jpg")
    key = conn.execute("SELECT cache_key FROM media_derivatives WHERE media_id = ?",
                       (media_id,)).fetchone()["cache_key"]
    from photoorg.media import cache  # noqa: PLC0415

    thumbnail = Path(cache.path_for(cache.thumbnails_root(indexed.storage.cache), key))
    assert thumbnail.is_file()

    batch = trash.send(indexed, conn, [media_id])
    conn.execute("BEGIN IMMEDIATE")
    result = purge.deleted(indexed, conn, dry_run=True)
    conn.rollback()
    assert result.media == 0, "производные файла в корзине не подлежат очистке"
    assert thumbnail.is_file()

    outcome = trash.purge(indexed, conn, [batch.batch_id])
    assert outcome.ok and outcome.purged == 1
    assert not thumbnail.is_file()
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM media_derivatives WHERE media_id = ?",
        (media_id,)).fetchone()["n"] == 0


def test_purge_of_old_batch_keeps_thumbnail_of_new_indexed_version(
        indexed, project_dir, conn, archive_dir, jpeg_factory):
    from photoorg.media import cache

    media_id = media_id_of(conn, "solo-1.jpg")
    batch = trash.send(indexed, conn, [media_id])
    source = archive_dir / FOLDER / "solo-1.jpg"
    jpeg_factory(source, color=(1, 25, 221))
    assert run_cli(project_dir, "scan", "--restart") == cli.EXIT_OK
    assert run_cli(project_dir, "thumbnails", "build") == cli.EXIT_OK
    assert media_id_of(conn, "solo-1.jpg") == media_id
    key = conn.execute("SELECT cache_key FROM media_derivatives WHERE media_id = ?",
                       (media_id,)).fetchone()["cache_key"]
    thumbnail = Path(cache.path_for(cache.thumbnails_root(indexed.storage.cache), key))
    before = thumbnail.read_bytes()

    outcome = trash.purge(indexed, conn, [batch.batch_id])

    assert outcome.ok and outcome.purged == 1
    assert state_of(conn, media_id) == "indexed"
    assert thumbnail.read_bytes() == before


def test_purge_retries_derivative_cleanup_after_a_refusal(indexed, project_dir, conn,
                                                       monkeypatch):
    assert run_cli(project_dir, "thumbnails", "build") == cli.EXIT_OK
    media_id = media_id_of(conn, "solo-1.jpg")
    batch = trash.send(indexed, conn, [media_id])

    def refuse(*args, **kwargs):
        raise purge.PurgeError("кэш недоступен")

    with monkeypatch.context() as failure:
        failure.setattr(purge, "deleted", refuse)
        failed = trash.purge(indexed, conn, [batch.batch_id])
    assert failed.purged == 1 and not failed.ok
    assert trash.batch_of(conn, batch.batch_id)["purged_at"] is None
    assert conn.execute("SELECT COUNT(*) FROM cache_deletions").fetchone()[0] > 0

    retried = trash.purge(indexed, conn, [batch.batch_id])
    assert retried.ok and retried.purged == 0 and retried.batches == [batch.batch_id]
    assert conn.execute("SELECT 1 FROM media_derivatives WHERE media_id = ?",
                        (media_id,)).fetchone() is None


def test_purge_reports_failed_matrix_after_committing_its_intention(indexed, conn,
                                                                  monkeypatch):
    from photoorg.media import cache

    media_id = media_id_of(conn, "solo-1.jpg")
    run_id = conn.execute("INSERT INTO analysis_runs (stage, app_version, started_at, "
                          "status) VALUES ('faces', 'test', 'fixed', 'completed')").lastrowid
    face_id = conn.execute(
        "INSERT INTO face_detections (media_id, analysis_run_id, ordinal, bbox_x, "
        "bbox_y, bbox_w, bbox_h, landmarks, det_score, quality_bin, created_at) "
        "VALUES (?, ?, 0, 0, 0, 1, 1, '[]', 0.9, 'high', 'fixed')",
        (media_id, run_id)).lastrowid
    conn.execute("INSERT INTO face_embeddings (face_id, vector, dim, model_name, "
                 "model_sha256, preprocessing_id) VALUES (?, x'00000000', 1, 'm', 's', 'p')",
                 (face_id,))
    conn.commit()
    matrix = cache.embeddings_root(indexed.storage.cache) / "vectors-test.npy"
    matrix.parent.mkdir(parents=True, exist_ok=True)
    matrix.write_bytes(b"biometrics")
    batch = trash.send(indexed, conn, [media_id])
    remove = purge.os.remove

    def denied(target):
        if Path(target).name == matrix.name:
            assert not conn.in_transaction, "файл тронут до коммита"
            other = db.connect(indexed.storage.database, read_only=True)
            try:
                assert other.execute("SELECT COUNT(*) FROM face_embeddings").fetchone()[0] == 0
                assert other.execute("SELECT COUNT(*) FROM cache_deletions WHERE kind = ?",
                                     (cache.KIND_EMBEDDINGS,)).fetchone()[0] == 1
            finally:
                other.close()
            raise PermissionError("матрица занята")
        return remove(target)

    monkeypatch.setattr(purge.os, "remove", denied)
    outcome = trash.purge(indexed, conn, [batch.batch_id])
    assert not outcome.ok and len(outcome.failed) == 1
    assert matrix.exists() and cache.pending_deletions(conn) == 1

    monkeypatch.setattr(purge.os, "remove", remove)
    cleanup = purge.deleted(indexed, conn)
    conn.commit()
    purge.finalize(indexed, conn, cleanup)
    assert cleanup.media == 0 and cleanup.embedding_cache == 1
    assert not matrix.exists() and cache.pending_deletions(conn) == 0


def test_purge_removes_file_and_closes_batch(indexed, conn):
    media_id = media_id_of(conn, "solo-1.jpg")
    batch = trash.send(indexed, conn, [media_id])
    stored = Path(batch.moved[0].trash_path)
    assert stored.is_file()

    trash.purge(indexed, conn, [batch.batch_id])

    assert not stored.is_file()
    row = conn.execute("SELECT purged_at FROM trash_batches WHERE batch_id = ?",
                       (batch.batch_id,)).fetchone()
    assert row["purged_at"] is not None
    with pytest.raises(trash.TrashError, match="уничтожен"):
        trash.restore(indexed, conn, batch.batch_id)


def test_a_file_moved_without_its_row_is_still_restorable(indexed, conn):
    """Гибель процесса между `os.replace` и записью в базу не теряет файл.

    Обработчик исключений при SIGKILL не исполняется вовсе: оригинал оказывался
    в `<batch>/files/…` и отсутствовал и в `trash_items`, и в item-части
    манифеста, а `trash restore` отвечал, что возвращать нечего
    (FINDINGS, 2026-08-12).
    """
    media_id = media_id_of(conn, "solo-1.jpg")
    batch = trash.send(indexed, conn, [media_id])
    stored = Path(batch.moved[0].trash_path)
    assert stored.is_file()

    # Состояние после обрыва: файл перенесён, строки в базе нет, в манифесте
    # осталась только запись намерения.
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM trash_items WHERE batch_id = ?", (batch.batch_id,))
    conn.execute("UPDATE trash_batches SET moved = 0 WHERE batch_id = ?",
                 (batch.batch_id,))
    conn.commit()
    manifest = Path(batch.root) / trash.MANIFEST_NAME
    kept = [line for line in manifest.read_text(encoding="utf-8").splitlines()
            if '"kind": "item"' not in line]
    manifest.write_text("\n".join(kept) + "\n", encoding="utf-8", newline="\n")
    assert any('"kind": "planned"' in line for line in kept)

    assert trash.reconcile(indexed, conn, batch.batch_id) == 1
    row = conn.execute("SELECT rel_path, status, sha256, detail FROM trash_items "
                       "WHERE batch_id = ?", (batch.batch_id,)).fetchone()
    assert row["status"] == "moved" and row["sha256"]
    assert "прервался" in row["detail"]

    result = trash.restore(indexed, conn, batch.batch_id)
    assert result.restored and not stored.is_file()


@pytest.mark.chaos
@pytest.mark.parametrize("operation", ["send", "restore", "purge"])
def test_trash_recovers_after_a_process_dies_at_the_filesystem_boundary(
        indexed, conn, archive_dir, project_dir, operation):
    source = archive_dir / FOLDER / "solo-1.jpg"
    expected = digest_of(source)
    media_id = media_id_of(conn, source.name)
    batch = None if operation == "send" else trash.send(indexed, conn, [media_id])
    script = """
import os
import sys
from pathlib import Path
from photoorg import db, fileops, locking, purge, trash
from photoorg.config import load
root, step, media_id, batch_id = sys.argv[1:]
config = load(Path(root) / 'config.toml', project_root=Path(root))
def after(effect):
    def die(*args, **kwargs):
        assert effect(*args, **kwargs) is None
        os._exit(79)
    return die
fileops.move = after(fileops.move)
purge.remove_file = after(purge.remove_file)
with locking.WriterLock(config.storage.lock_file):
    handle = db.connect(config.storage.database)
    if step == 'send':
        trash.send(config, handle, [int(media_id)])
    elif step == 'restore':
        trash.restore(config, handle, batch_id)
    else:
        trash.purge(config, handle, [batch_id])
"""
    run_crash_child(script, str(project_dir), operation, str(media_id),
                    batch.batch_id if batch else "")
    batch_id = batch.batch_id if batch else trash.batches(conn)[0]["batch_id"]
    if operation == "purge":
        outcome = trash.purge(indexed, conn, [batch_id])
        assert outcome.ok and outcome.purged == 1
        assert not source.exists()
        assert trash.batch_of(conn, batch_id)["purged_at"]
    else:
        outcome = trash.restore(indexed, conn, batch_id)
        assert len(outcome.restored) == 1 and not outcome.failed
        assert digest_of(source) == expected
        assert state_of(conn, media_id) == "indexed"
    assert db.integrity(conn) == (True, [])


def test_a_record_failure_preserves_the_original_send_interruption(
        indexed, conn, monkeypatch, caplog):
    interruption = KeyboardInterrupt("перенос прерван")

    def interrupt(*args, **kwargs):
        raise interruption

    def cannot_record(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(trash, "_move_one", interrupt)
    monkeypatch.setattr(trash, "_record", cannot_record)

    with pytest.raises(KeyboardInterrupt) as error:
        trash.send(indexed, conn, [media_id_of(conn, "solo-1.jpg")])

    assert error.value is interruption
    assert "database is locked" in caplog.text


def lose_the_rows_of(conn, batch) -> None:
    """Состояние после SIGKILL посреди пакета: файлы перенесены, item-строки
    манифеста на месте, а `_record` — одна транзакция после всего пакета — не
    исполнился, и базы перенос не коснулся вовсе."""
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM trash_items WHERE batch_id = ?", (batch.batch_id,))
    conn.execute("UPDATE trash_batches SET moved = 0 WHERE batch_id = ?",
                 (batch.batch_id,))
    for item in batch.moved:
        conn.execute("UPDATE media_files SET state = 'indexed' WHERE id = ?",
                     (item.media_id,))
    conn.commit()


def test_files_with_manifest_items_but_no_rows_are_restorable(
        indexed, conn, archive_dir):
    """Item-строка манифеста — не повод пропускать файл без строки в базе.

    Сумма берётся из item-строки, то есть сумма оригинала, сверенная до
    переноса, а не пересчитанная по файлу в корзине.
    """
    ids = [media_id_of(conn, "solo-1.jpg"), media_id_of(conn, "solo-2.jpg")]
    changed = media_id_of(conn, "solo-3.jpg")
    changed_path = archive_dir / FOLDER / "solo-3.jpg"
    changed_path.write_bytes(changed_path.read_bytes() + b"replica-version")
    batch = trash.send(indexed, conn, [*ids, changed])
    assert len(batch.moved) == 2 and len(batch.skipped) == 1
    digests = {item.rel_path: item.sha256 for item in batch.moved}
    conn.execute("DELETE FROM trash_items WHERE batch_id = ? AND status = ?",
                 (batch.batch_id, trash.STATUS_MOVED))
    conn.execute("UPDATE trash_batches SET moved = 0 WHERE batch_id = ?",
                 (batch.batch_id,))
    conn.commit()

    assert trash.reconcile(indexed, conn, batch.batch_id) == 2
    rows = {row["rel_path"]: row["sha256"] for row in conn.execute(
        "SELECT rel_path, sha256 FROM trash_items WHERE batch_id = ?",
        (batch.batch_id,)) if row["sha256"]}
    assert rows == digests
    counts = trash.batch_of(conn, batch.batch_id)
    assert (counts["requested"], counts["moved"], counts["skipped"]) == (3, 2, 1)
    assert trash.reconcile(indexed, conn, batch.batch_id) == 0, "идемпотентна"
    assert trash.batch_of(conn, batch.batch_id)["skipped"] == 1

    result = trash.restore(indexed, conn, batch.batch_id)
    assert len(result.restored) == 2


def test_purge_destroys_a_file_moved_without_its_row(indexed, conn):
    """Уничтожение не закрывает пакет, оставив в корзине файл вне учёта."""
    media_id = media_id_of(conn, "solo-1.jpg")
    batch = trash.send(indexed, conn, [media_id])
    stored = Path(batch.moved[0].trash_path)
    lose_the_rows_of(conn, batch)

    outcome = trash.purge(indexed, conn, [batch.batch_id])

    assert outcome.ok and outcome.purged == 1
    assert not stored.is_file()
    assert conn.execute(
        "SELECT status FROM trash_items WHERE batch_id = ?",
        (batch.batch_id,)).fetchone()["status"] == "purged"
    assert conn.execute("SELECT purged_at FROM trash_batches WHERE batch_id = ?",
                        (batch.batch_id,)).fetchone()["purged_at"] is not None
    assert state_of(conn, media_id) == "deleted"


def test_expired_batches_are_listed_not_removed(indexed, conn):
    media_id = media_id_of(conn, "solo-1.jpg")
    batch = trash.send(indexed, conn, [media_id])
    conn.execute("UPDATE trash_batches SET created_at = '2000-01-01T00:00:00+00:00' "
                 "WHERE batch_id = ?", (batch.batch_id,))
    conn.commit()

    just_after = datetime.fromisoformat("2000-01-01T03:00:01+03:00")
    exactly = datetime.fromisoformat("2000-01-01T03:00:00+03:00")
    assert trash.expired(conn, keep_days=0, now=just_after) == [batch.batch_id]
    assert trash.expired(conn, keep_days=0, now=exactly) == []
    # Автоматической очистки нет: просрочка — это повод показать, а не удалить.
    assert Path(batch.moved[0].trash_path).is_file()

    # Возвращённый пакет держать в корзине нечего — он не просрочен (2026-10-26).
    trash.restore(indexed, conn, batch.batch_id)
    conn.commit()
    assert trash.expired(conn, keep_days=0, now=just_after) == []
    assert trash.status(indexed, conn)["expired"] == []


# --- место хранения личных данных -------------------------------------------

def test_trash_is_a_named_storage_location(indexed, conn):
    from photoorg import privacy  # noqa: PLC0415

    trash.send(indexed, conn, [media_id_of(conn, "solo-1.jpg")])
    found = [item for item in privacy.inventory(indexed)
             if item.name == "[trash].path"]
    assert found, "корзина обязана быть в карте мест хранения"
    assert found[0].files >= 1
    # `privacy wipe --machine` её не опустошает: там оригиналы, а не производные.
    assert not found[0].wipeable


def test_dry_run_measures_the_trash_instead_of_calling_it_empty(indexed, conn):
    """Репетиция передачи машины не вправе объявлять корзину пустой.

    Проверка состояния шла только в боевом режиме, поэтому в `--dry-run`
    перечень оставшегося был пуст всегда, а отчёт печатал «корзина … пуста», ни
    разу её не измерив (FINDINGS, 2026-09-19).
    """
    from photoorg import privacy, workspace  # noqa: PLC0415

    trash.send(indexed, conn, [media_id_of(conn, "solo-1.jpg")])
    result = privacy.wipe_machine(workspace.of_config(indexed), dry_run=True)

    assert result.dry_run
    assert any("остались на месте" in line for line in result.checklist), \
        result.checklist
    assert not any("пуста" in line for line in result.checklist), result.checklist


# --- командная строка -------------------------------------------------------

def test_cli_status_and_list(indexed, project_dir, conn, capsys):
    batch = trash.send(indexed, conn, [media_id_of(conn, "solo-1.jpg")])

    assert run_cli(project_dir, "trash", "status") == cli.EXIT_OK
    text = capsys.readouterr().out
    assert "файлов в корзине" in text
    assert "1" in text

    assert run_cli(project_dir, "trash", "list") == cli.EXIT_OK
    assert batch.batch_id in capsys.readouterr().out

    assert run_cli(project_dir, "trash", "list", "--batch", batch.batch_id) \
        == cli.EXIT_OK
    assert "solo-1.jpg" in capsys.readouterr().out


def test_cli_restore_round_trip(indexed, project_dir, conn, archive_dir, capsys):
    source = archive_dir / FOLDER / "solo-1.jpg"
    before = digest_of(source)
    batch = trash.send(indexed, conn, [media_id_of(conn, "solo-1.jpg")])
    assert not source.exists()

    assert run_cli(project_dir, "trash", "restore", "--batch", batch.batch_id) \
        == cli.EXIT_OK
    capsys.readouterr()
    assert digest_of(source) == before


def test_cli_purge_refuses_without_yes(indexed, project_dir, conn, capsys):
    batch = trash.send(indexed, conn, [media_id_of(conn, "solo-1.jpg")])
    stored = Path(batch.moved[0].trash_path)

    assert run_cli(project_dir, "trash", "purge", "--batch", batch.batch_id) \
        == cli.EXIT_ERROR
    assert "необратимо" in capsys.readouterr().err
    assert stored.is_file()

    assert run_cli(project_dir, "trash", "purge", "--all", "--expired", "--yes") \
        == cli.EXIT_ERROR
    assert "ровно одно" in capsys.readouterr().err
    assert stored.is_file()

    assert run_cli(project_dir, "trash", "purge", "--all", "--yes") == cli.EXIT_OK
    capsys.readouterr()
    assert not stored.is_file()


def test_cli_purge_leaves_restored_batch_alone(indexed, project_dir, conn, capsys):
    """`--all` не «закрывает» пакет, который уже вернули в архив."""
    batch = trash.send(indexed, conn, [media_id_of(conn, "solo-1.jpg")])
    trash.restore(indexed, conn, batch.batch_id)

    assert run_cli(project_dir, "trash", "purge", "--all", "--yes") == cli.EXIT_OK
    capsys.readouterr()
    row = conn.execute("SELECT purged_at, restored_at FROM trash_batches "
                       "WHERE batch_id = ?", (batch.batch_id,)).fetchone()
    assert row["purged_at"] is None
    assert row["restored_at"] is not None


def test_cli_purge_all_takes_a_batch_whose_rows_were_lost(indexed, project_dir, conn,
                                                          capsys):
    """`--all` отбирал пакеты по `in_trash` и пакет без строк не видел (2026-10-25).

    Файлы такого пакета лежат в корзине, а строк нет: их достраивает `reconcile`
    внутри `purge`, но только если пакет до `purge` вообще доходит.
    """
    batch = trash.send(indexed, conn, [media_id_of(conn, "solo-1.jpg")])
    stored = Path(batch.moved[0].trash_path)
    lose_the_rows_of(conn, batch)
    conn.executemany(
        "INSERT INTO trash_batches (batch_id, archive_id, reason, root, requested, "
        "author, created_at, purged_at) VALUES (?, ?, 'manual', '', 0, 'test', '9999', '9999')",
        [(f"{index:032x}", indexed.archive_id) for index in range(10_000)])
    conn.commit()

    assert run_cli(project_dir, "trash", "purge", "--all", "--yes") == cli.EXIT_OK
    capsys.readouterr()
    assert not stored.is_file()
    assert conn.execute("SELECT purged_at FROM trash_batches WHERE batch_id = ?",
                        (batch.batch_id,)).fetchone()["purged_at"] is not None


def test_doctor_reports_trash_and_versioning(indexed, project_dir, capsys):
    from photoorg import doctor  # noqa: PLC0415

    checks = {check.name: check for check in
              [doctor.check_trash(indexed), doctor.check_sync_versioning(indexed)]}
    assert checks["Корзина"].status in (doctor.OK, doctor.WARN)
    assert "Версионирование синхронизации" in checks


def test_empty_versions_say_nothing_until_something_leaves_the_archive(indexed,
                                                                      archive_dir):
    """Пустое хранилище версий доказывает что-то только после первого удаления.

    Пока из архива не ушло ничего, версионировать было нечего, и `warn` требовал
    внимания к тому, чего не происходило (2026-08-15).
    """
    from photoorg import doctor  # noqa: PLC0415

    (archive_dir / ".stfolder").mkdir()
    (archive_dir / ".stversions").mkdir()
    check = doctor.check_sync_versioning(indexed)
    assert check.status == doctor.OK
    assert "пуст" in check.message                  # факт назван, а не скрыт
    assert "ещё ничего не уходило" in check.message


def test_doctor_warns_when_versions_are_empty_after_a_deletion(indexed, archive_dir,
                                                               conn):
    """А после `trash send` версии обязаны были появиться — и это уже находка."""
    from photoorg import doctor  # noqa: PLC0415

    (archive_dir / ".stfolder").mkdir()
    (archive_dir / ".stversions").mkdir()
    trash.send(indexed, conn, [media_id_of(conn, "solo-1.jpg")])
    conn.commit()

    check = doctor.check_sync_versioning(indexed)
    assert check.status == doctor.WARN
    assert "пуст" in check.message
    assert "пакетов корзины 1" in check.message


# --- интерфейс --------------------------------------------------------------

@pytest.fixture
def server(indexed):
    yield from serve(indexed)


@pytest.fixture
def client(server):
    session = Client(server)
    session.login()
    return session


def test_send_without_confirmation_deletes_nothing(client, conn, archive_dir):
    media_id = media_id_of(conn, "solo-1.jpg")
    status, _, body = client.post("/trash/send", {"media": [str(media_id)]})

    assert status == 200
    assert "Удалить" in body.decode("utf-8")
    assert "Syncthing" in body.decode("utf-8")
    assert (archive_dir / FOLDER / "solo-1.jpg").is_file()
    assert state_of(conn, media_id) == "indexed"


def test_confirmed_send_moves_the_file(client, conn, archive_dir, indexed, monkeypatch):
    media_id = media_id_of(conn, "solo-2.jpg")
    source = archive_dir / FOLDER / "solo-2.jpg"
    original = source.read_bytes()
    before = source.stat()
    status, _, body = client.post("/trash/send", {"media": [str(media_id)]})
    assert status == 200
    signature = re.search(rb'name="preview_signature" value="([a-f0-9]+)"', body)[1].decode()
    source.write_bytes(original + b"replica")
    render_page = actions.page

    def unlocked_page(*args, **kwargs):
        assert not locking.is_locked(indexed.storage.lock_file)
        return render_page(*args, **kwargs)

    monkeypatch.setattr(actions, "page", unlocked_page)
    status, _, body = client.post("/trash/send", {
        "media": [str(media_id)], "confirm": "1", "preview_signature": signature})
    assert status == 200 and "изменились" in body.decode()
    assert source.read_bytes() == original + b"replica"

    source.write_bytes(original)
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    status, _, body = client.post("/trash/send", {"media": [str(media_id)]})
    assert status == 200
    signature = re.search(rb'name="preview_signature" value="([a-f0-9]+)"', body)[1].decode()
    status, headers, _ = client.post(
        "/trash/send", {"media": [str(media_id)], "confirm": "1",
                        "preview_signature": signature})

    assert status == 303, headers
    assert not source.exists()
    assert state_of(conn, media_id) == "deleted"


def test_trash_page_shows_the_batch(client, indexed, conn):
    batch = trash.send(indexed, conn, [media_id_of(conn, "solo-3.jpg")])
    status, _, body = client.get("/trash")
    assert status == 200
    text = body.decode("utf-8")
    assert batch.batch_id[:8] in text
    assert "manifest.jsonl" in text


def test_trash_journal_offers_recovery_and_details_a_restore_conflict(client, indexed, conn):
    media_id = media_id_of(conn, "solo-3.jpg")
    batch = trash.send(indexed, conn, [media_id])
    conn.execute("DELETE FROM trash_items WHERE batch_id = ?", (batch.batch_id,))
    conn.execute("UPDATE trash_batches SET moved = 0 WHERE batch_id = ?", (batch.batch_id,))
    conn.commit()
    path = f"/trash?batch={batch.batch_id}"
    status, _, page = client.get(path + "&check=1")
    body = page.decode("utf-8")
    assert status == 200 and "Подтверждено для возврата: 1 из 1" in body
    assert "Проверить и вернуть в архив" in body and "Уничтожить пакет" not in body

    original = Path(indexed.archive.path) / FOLDER / "solo-3.jpg"
    original.write_bytes(b"new replica contents")
    status, _, payload = client.post("/trash/restore", {"batch": batch.batch_id})
    assert status == 409 and "solo-3.jpg" in payload.decode("utf-8")
    assert original.read_bytes() == b"new replica contents"
    journal = client.get(path + "&failures=1")[2].decode("utf-8")
    assert "solo-3.jpg" in journal and "возврат не завершён" in journal


def test_trash_journal_item_pagination_reaches_old_boundaries(client, indexed, conn):
    batch = trash.send(indexed, conn, [media_id_of(conn, "solo-3.jpg")])
    conn.executemany(
        "INSERT INTO trash_items (batch_id, rel_path, trash_path, size, sha256, mtime_ns, status, detail, "
        "created_at) VALUES (?,?,?,1,?,1,?,?,'2026-01-01')",
        [(batch.batch_id, f"frame-{i}.jpg", f"store-{i}", "a" * 64,
          "failed" if i == 500 else "purged", "last operation failed" if i == 500 else None)
         for i in range(1, 501)])
    conn.commit()
    path = f"/trash?batch={batch.batch_id}"
    assert "frame-500.jpg" not in client.get(path)[2].decode("utf-8")
    assert "item_offset=" in client.get(path)[2].decode("utf-8")
    assert "frame-500.jpg" in client.get(path + "&item_offset=500")[2].decode("utf-8")
    failed = client.get(path + "&failures=1")[2].decode("utf-8")
    assert "frame-500.jpg" in failed and "last operation failed" in failed


@pytest.mark.parametrize("form", [{}, {"understood": "0"}, {"understood": "нет"}])
def test_purge_from_ui_needs_the_checkbox(client, indexed, conn, form):
    """Согласием считается только `1`, а не любое значение поля.

    Проверка шла голой истинностью строки, поэтому «0» в поле снимало отметку
    согласия на необратимое уничтожение (FINDINGS, 2026-09-19).
    """
    batch = trash.send(indexed, conn, [media_id_of(conn, "solo-3.jpg")])
    status, _, _ = client.post("/trash/purge", {"batch": batch.batch_id, **form})
    assert status == 400
    assert Path(batch.moved[0].trash_path).is_file()


def test_busy_writer_refuses_instead_of_waiting(client, indexed, conn):
    """Два писателя в файловую систему: веб отказывает, а не работает параллельно."""
    media_id = media_id_of(conn, "solo-3.jpg")
    lock = locking.WriterLock(indexed.storage.lock_file, purpose="test")
    lock.acquire()
    try:
        status, _, body = client.post(
            "/trash/send", {"media": [str(media_id)], "confirm": "1"})
    finally:
        lock.release()
    assert status == 503
    assert b"PID" in body


def test_send_by_get_is_impossible(client, conn):
    status, _, _ = client.get("/trash/send")
    assert status in (404, 405)


@pytest.mark.parametrize("path, table", [("/trash", "trash_batches"),
                                         ("/exif", "exif_write_batches")])
def test_batch_lists_page_beyond_the_first_screen(client, indexed, conn, path, table):
    """Пакеты дальше первых шестидесяти достижимы ссылкой (ревью 2026-10-26).

    Маршрут читал `offset` и отдавал его запросу, но не шаблону, и ссылок
    листания на странице не было.
    """
    for number in range(61):
        if table == "trash_batches":
            conn.execute(
                "INSERT INTO trash_batches (batch_id, archive_id, reason, root, "
                "requested, author, created_at) VALUES (?, 'main', 'manual', 'r', 0, "
                "'t', ?)", (f"{number:032x}", f"2026-01-01T00:{number:02d}:00+00:00"))
        else:
            conn.execute(
                "INSERT INTO exif_write_batches (batch_id, archive_id, kind, root, "
                "args_path, requested, status, author, created_at) VALUES (?, 'main', "
                "'tags', 'r', 'a', 0, 'written', 't', ?)",
                (f"{number:032x}", f"2026-01-01T00:{number:02d}:00+00:00"))
    conn.commit()

    _, _, first = client.get(path)
    assert f"{path}?offset=60".encode() in first
    status, _, second = client.get(f"{path}?offset=60")
    assert status == 200
    assert f"{path}?offset=0".encode() in second
    assert f"{path}?offset=120".encode() not in second


def test_a_failed_connection_does_not_keep_the_writer_lock(tmp_path):
    """Замок снимается и тогда, когда база не открылась.

    `item.writable()` стоял между захватом и `try`, и его отказ оставлял
    `catalog.lock` за веб-процессом до сборки мусора: ночной этап получал
    «база занята» от процесса, который уже ничего не делает (FINDINGS,
    2026-09-26). Исключение держится до проверки намеренно — вместе с ним жив
    и кадр функции, то есть ровно то состояние, в котором замок и зависал.
    """
    import sqlite3
    from types import SimpleNamespace

    from photoorg.web.routes import actions

    lock_file = tmp_path / "catalog.lock"

    def refuse():
        raise sqlite3.OperationalError("unable to open database file")

    item = SimpleNamespace(
        config=SimpleNamespace(storage=SimpleNamespace(lock_file=lock_file)),
        writable=refuse)
    with pytest.raises(sqlite3.OperationalError) as caught:
        actions.with_writer_lock(item, lambda conn: None)
    assert not locking.is_locked(lock_file), caught.value


# --- за обратным прокси -------------------------------------------------------
#
# Прокси срезает префикс `/photos`, приложение знает его из `root_path`. Адрес
# возврата приходит формой, и формы присылали его в двух видах: внутренним
# (`/a/main/dups/5`) и внешним (`/photos/a/main/media/7`). Первый уходил в
# ссылку «отмена» без префикса — в корень чужого сайта, второй получал префикс
# архива поверх своего (FINDINGS, 2026-09-26).

@pytest.fixture
def proxied(indexed):
    import threading

    from photoorg import web

    instance = web.create(indexed, host="127.0.0.1", port=0, root_path="/photos")
    thread = threading.Thread(target=web.run, args=(instance,), daemon=True)
    thread.start()
    try:
        session = Client(instance)
        session.login()
        yield session
    finally:
        web.shutdown(instance)
        thread.join(timeout=10)


def group_of_copies(conn) -> int:
    return conn.execute("SELECT id FROM duplicate_groups WHERE kind = 'exact' "
                        "AND group_class = 'copy'").fetchone()["id"]


def test_the_copy_group_form_names_the_outward_address(proxied, conn):
    group_id = group_of_copies(conn)
    status, _, body = proxied.get(f"/dups/{group_id}")
    assert status == 200
    assert (f'name="origin" value="/photos/a/main/dups/{group_id}"'
            in body.decode("utf-8"))


@pytest.mark.parametrize("sent,expected", [
    ("/photos/a/main/dups/5", "/photos/a/main/dups/5"),            # группа, сравнение
    ("/a/main/dups/5", "/photos/a/main/dups/5"),                   # прежняя форма
    ("/photos/a/main/media/7", "/photos/a/main/media/7"),          # карточка кадра
    ("/photos/a/main/significance?verdict=no-circle",
     "/photos/a/main/significance?verdict=no-circle"),
    ("/significance?verdict=no-circle",                            # тело моста
     "/photos/a/main/significance?verdict=no-circle"),
    ("/photos/a/main/../media/7", "/photos/a/main/gallery"),
])
def test_cancel_on_the_confirmation_stays_behind_the_proxy(proxied, conn, sent,
                                                           expected):
    media_id = media_id_of(conn, "solo-1.jpg")
    status, _, body = proxied.post("/trash/send",
                                   {"media": [str(media_id)], "origin": sent})
    assert status == 200
    text = body.decode("utf-8")
    assert f'<a href="{expected}">отмена</a>' in text, text


def test_date_from_file_returns_to_the_card_behind_the_proxy(proxied, conn):
    """Карточка кадра шлёт внешний адрес, и возврат не должен удваивать префикс."""
    media_id = media_id_of(conn, "solo-1.jpg")
    conn.execute("UPDATE media_metadata SET datetime_source = NULL, datetime_original = NULL "
                 "WHERE media_id = ?", (media_id,))
    conn.commit()
    button = {"media": [str(media_id)], "origin": f"/photos/a/main/media/{media_id}"}
    status, _, payload = proxied.post("/dates/from-mtime", button)
    assert status == 200
    fields = {name: re.search(rf'name="{name}" value="([0-9a-f]+)"', payload.decode("utf-8"))[1]
              for name in ("snapshot", "signature")}
    status, headers, _ = proxied.post("/dates/from-mtime", {**button, **fields})
    assert status == 303
    assert headers["Location"] == f"/photos/a/main/media/{media_id}?ok=date-mtime"
