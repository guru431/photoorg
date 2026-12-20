"""Паспорт сборки не теряет коммит, когда Git не ответил о правках.

Сбой второго вызова (`git status`) уводил в общий отказ, и прогон, чей коммит
уже прочитан, получал голый `0.1.0` — разные коммиты снова сливались под одной
версией (ревью 2026-10-26).
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import photoorg


def _git(answers):
    calls = iter(answers)

    def run(command, **kwargs):
        answer = next(calls)
        if isinstance(answer, BaseException):
            raise answer
        return answer
    return run


def test_status_timeout_keeps_the_commit(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _git([
        SimpleNamespace(returncode=0, stdout="abc1234\n"),
        subprocess.TimeoutExpired("git status", 10),
    ]))

    assert photoorg.build_id.__wrapped__() == "0.1.0+gabc1234.unknown"


def test_status_refusal_is_not_reported_as_clean(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _git([
        SimpleNamespace(returncode=0, stdout="abc1234\n"),
        SimpleNamespace(returncode=128, stdout=""),
    ]))

    assert photoorg.build_id.__wrapped__() == "0.1.0+gabc1234.unknown"


def test_clean_and_dirty_trees_keep_their_suffixes(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _git([
        SimpleNamespace(returncode=0, stdout="abc1234\n"),
        SimpleNamespace(returncode=0, stdout=""),
        SimpleNamespace(returncode=0, stdout="abc1234\n"),
        SimpleNamespace(returncode=0, stdout=" M src/x.py\n"),
    ]))

    assert photoorg.build_id.__wrapped__() == "0.1.0+gabc1234"
    assert photoorg.build_id.__wrapped__() == "0.1.0+gabc1234.dirty"
