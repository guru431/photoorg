"""Единственный писатель: право записи принадлежит держателю lock-файла.

Тестов на этот инвариант не было вовсе, а он механический: если блокировка
перестанет работать, два процесса начнут писать в одну базу молча.
"""

from __future__ import annotations

import json
import os

import pytest

from photoorg import locking


def test_acquire_and_release(tmp_path):
    lock = locking.WriterLock(tmp_path / "catalog.lock", purpose="тест")
    lock.acquire()
    try:
        assert locking.read_owner(tmp_path / "catalog.lock")["pid"] == os.getpid()
    finally:
        lock.release()


def test_second_acquire_is_refused(tmp_path):
    """Занятость — отказ с именем владельца, а не ожидание."""
    first = locking.WriterLock(tmp_path / "catalog.lock", purpose="первый")
    first.acquire()
    second = locking.WriterLock(tmp_path / "catalog.lock", purpose="второй")
    try:
        with pytest.raises(locking.LockBusy) as info:
            second.acquire()
        assert info.value.owner["purpose"] == "первый"
        assert info.value.owner["pid"] == os.getpid()
    finally:
        first.release()


def test_lock_is_reusable_after_release(tmp_path):
    path = tmp_path / "catalog.lock"
    locking.WriterLock(path, purpose="первый").acquire().release()
    second = locking.WriterLock(path, purpose="второй")
    second.acquire()
    second.release()


def test_owner_is_readable_while_locked(tmp_path):
    """Читатель обязан видеть владельца, не упираясь в блокировку."""
    path = tmp_path / "catalog.lock"
    lock = locking.WriterLock(path, purpose="занято")
    lock.acquire()
    try:
        with open(path, "rb") as handle:
            raw = handle.read(4096).split(b"\x00")[0].strip()
        assert json.loads(raw.decode("utf-8"))["purpose"] == "занято"
    finally:
        lock.release()


def test_is_locked_does_not_release_the_real_lock(tmp_path):
    """Проба не должна снимать чужую — и тем более свою — блокировку.

    На POSIX это не теория: `fcntl.lockf` снялся бы при закрытии пробного
    дескриптора, и следующий писатель получил бы базу, которую уже пишут.
    """
    path = tmp_path / "catalog.lock"
    lock = locking.WriterLock(path, purpose="держим")
    lock.acquire()
    try:
        assert locking.is_locked(path) is True
        assert locking.is_locked(path) is True
        other = locking.WriterLock(path, purpose="чужой")
        with pytest.raises(locking.LockBusy):
            other.acquire()
    finally:
        lock.release()
    assert locking.is_locked(path) is False


def test_context_manager_releases(tmp_path):
    path = tmp_path / "catalog.lock"
    with locking.WriterLock(path, purpose="блок"):
        assert locking.is_locked(path) is True
    assert locking.is_locked(path) is False


def test_read_owner_of_missing_file(tmp_path):
    assert locking.read_owner(tmp_path / "нет.lock") is None


def test_probe_preserves_the_last_owners_diagnostics(tmp_path):
    path = tmp_path / "catalog.lock"
    with locking.WriterLock(path, purpose="последний этап"):
        pass
    payload = path.read_bytes()
    assert locking.is_locked(path) is False
    assert path.read_bytes() == payload
