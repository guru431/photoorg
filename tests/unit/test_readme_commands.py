"""README перечисляет опасные команды — и они обязаны существовать.

Прежний README держал полный список CLI и трижды от него отставал: там не было
`trash`, новых `exif`, `scratch`, `archives`, `significance`, `privacy`,
`faces attrs`, историй и зависимостей, зато `geo export-write-job` описывался как
«приложение само не пишет». Теперь сверяем с кодом команды первого запуска
и работы с оригиналами в обеих языковых версиях.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from photoorg.cli import COMMANDS

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(params=["README.md", "README.ru.md"])
def readme(request) -> str:
    return (ROOT / request.param).read_text(encoding="utf-8")


#: Ключ `(команда, подкоманда)` вида, в котором его хранит `COMMANDS`.
#: `None` означает «любая остальная подкоманда этой команды».
def known(command: str, sub: str | None) -> bool:
    return (command, sub) in COMMANDS or (command, None) in COMMANDS


def mentioned(text: str) -> set[tuple[str, str | None]]:
    """Команды, названные в README строками `photoorg …`."""
    found: set[tuple[str, str | None]] = set()
    for line in text.splitlines():
        for match in re.finditer(r"photoorg (?!--)([a-z-]+)(?: ([a-z-]+))?", line):
            command, sub = match.group(1), match.group(2)
            if sub is not None and sub.startswith("-"):
                sub = None
            found.add((command, sub))
    return found


def test_every_command_named_in_the_readme_exists(readme):
    unknown = sorted(pair for pair in mentioned(readme) if not known(*pair))
    assert unknown == [], f"README называет несуществующие команды: {unknown}"


def test_the_readme_names_the_safety_catch_of_the_destructive_commands(readme):
    assert "photoorg accept" in readme
    assert "photoorg backup create" in readme
    assert ("trash", None) in COMMANDS and ("exif", "write") in COMMANDS


def test_the_readme_no_longer_claims_the_archive_is_read_only(readme):
    """«Оригиналы открываются только на чтение» отменено `PLAN-dashboard.md`."""
    assert "только на чтение" not in readme
    assert "Приложение ничего не перемещает" not in readme
    assert "the archive is read-only" not in readme.lower()
