"""Хук обязан приезжать из репозитория исполняемым.

Git пропускает неисполняемый хук молча. На Windows это незаметно —
`core.filemode=false`, и бит доступа там не значит ничего, — а на любом клоне
POSIX барьер приватности оказывается мёртвым: `core.hooksPath` настроен,
`doctor` доволен, проверка индекса не выполняется. Именно так и вышло на debian
2026-08-10: файл лежал в индексе режимом 100644.

Проверяется режим **в индексе Git**, а не на диске: на диске у рабочей копии
Windows он всё равно другой, а в историю уезжает индекс.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

EXECUTABLE = "100755"

#: Файлы, которые обязаны быть исполняемыми у любого, кто клонировал репозиторий.
#: Список явный: «всё, что похоже на скрипт» включило бы `scripts/*.py`, которые
#: запускаются интерпретатором по имени и бита не требуют.
HOOKS = (".githooks/pre-commit",)


def mode_of(path: str) -> str | None:
    out = subprocess.run(["git", "ls-files", "-s", "--", path],
                         cwd=ROOT, capture_output=True, text=True, check=False)
    line = out.stdout.strip()
    return line.split(" ", 1)[0] if line else None


@pytest.mark.parametrize("path", HOOKS)
def test_the_hook_is_tracked_as_executable(path):
    mode = mode_of(path)
    if mode is None:
        pytest.skip("вне рабочего дерева Git")
    assert mode == EXECUTABLE, (
        f"{path} лежит в индексе режимом {mode}: git пропустит такой хук молча. "
        f"Починить: git update-index --chmod=+x {path}")
