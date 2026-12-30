"""Сверка документации с тестовым контрактом."""

from __future__ import annotations

import re
import shlex
import tomllib
from pathlib import Path

import pytest

from photoorg.cli import build_parser
from photoorg.config import CONFIG_KEYS, check_keys
from photoorg.workspace import ENTRY_KEYS, WORKSPACE_KEYS

ROOT = Path(__file__).resolve().parents[2]

#: Что заведомо погашено 2026-08-09 и в нормативных документах существовать не
#: может. Историю это не запрещает: датированные разделы и `docs/decisions.md`
#: сюда не входят намеренно — отменённое решение обязано оставаться записанным.
RETIRED = ("photoorg-serve", "photoorg-web-lan", "192.0.2.7:8768")

NORMATIVE = ("README.md", "README.ru.md", "docs/privacy.md")


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", NORMATIVE)
def test_normative_documents_do_not_call_the_project_windows_only(name):
    assert "Windows-only" not in read(name), name


@pytest.mark.parametrize("name", NORMATIVE)
@pytest.mark.parametrize("retired", RETIRED)
def test_normative_documents_do_not_name_the_retired_windows_contour(name, retired):
    text = read(name)
    if retired not in text:
        return
    # Упоминание допустимо только как явно отменённое: рядом обязана стоять
    # пометка. Иначе документ описывает как действующее то, чего нет.
    assert "Superseded" in text or "удалена" in text or "погашен" in text, \
        f"{name} называет {retired} без пометки об отмене"


def test_documents_do_not_link_to_files_that_no_longer_exist():
    """Шаблон отчёта ссылался на `scripts/inventory.py`, удалённый этапом 0."""
    missing = []
    for path in sorted(ROOT.joinpath("docs").rglob("*.md")):
        if "superpowers" in path.parts or "templates" not in path.parts:
            continue
        for match in re.finditer(r"`(scripts/[\w./-]+)`", path.read_text(
                encoding="utf-8")):
            if not (ROOT / match.group(1)).exists():
                missing.append(f"{path.relative_to(ROOT)} → {match.group(1)}")
    assert missing == [], missing


def test_example_toml_follows_the_config_schema():
    check_keys(tomllib.loads(read("config.example.toml")), CONFIG_KEYS, "config.example.toml")
    workspace = tomllib.loads(read("photoorg.example.toml"))
    check_keys(workspace, WORKSPACE_KEYS, "photoorg.example.toml")
    for entry in workspace["archive"]:
        check_keys(entry, ENTRY_KEYS, "photoorg.example.toml [[archive]]")


def test_every_declared_dependency_has_a_license_entry():
    project = tomllib.loads(read("pyproject.toml"))["project"]
    requirements = [*project["dependencies"], *(
        entry for group in project["optional-dependencies"].values() for entry in group)]
    documented = set(re.findall(r"^\|\s*([a-z0-9-]+)\b", read("docs/licenses.md").lower(), re.M))
    expected = {re.match(r"[\w-]+", item).group().lower() for item in requirements}
    assert expected <= documented


@pytest.mark.parametrize("name", ["docs/operations.md", "deploy/README.md",
                                  "scripts/acceptance_drill.py"])
def test_operational_cli_examples_are_accepted_by_the_parser(name):
    parser = build_parser()
    text = read(name).replace("\\\n", " ")
    # Whole executable examples, including argument values and required flags.
    commands = re.findall(r"^\s*(?:\S+/)?photoorg ([^\n`]+)\s*$", text, re.M)
    assert commands
    for line in commands:
        body = re.split(r"\s{2,}(?=[А-Яа-яЁё→])", line, maxsplit=1)[0]
        for command in body.split(" && photoorg "):
            example = re.sub(r"\[(--[^\]]+)\]", r"\1", command)
            example = re.sub(r"<[^>]+>|(?<!\S)N(?!\S)", "3", example)
            parts = shlex.split(example, comments=True)
            if not parts or parts[0] == "acceptance" or "..." in parts:
                continue
            try:
                parser.parse_args(parts)
            except SystemExit as exc:
                pytest.fail(f"{name}: photoorg {command.strip()} (код {exc.code})")


#: Документы, в которых названы команды запуска тестов. Каждая такая команда —
#: обещание о наборе, и оно живёт ровно до следующей правки `addopts`.
TEST_COMMAND_DOCS = ("README.md", "README.ru.md", "deploy/README.md")

MARKER_LINE = re.compile(r'^markers\s*=', re.MULTILINE)


def declared_markers() -> set[str]:
    """Маркеры из `[tool.pytest.ini_options]`. Читается текстом, а не tomllib:
    важна не структура файла, а перечень имён, которым обязаны соответствовать
    документы."""
    text = read("pyproject.toml")
    start = MARKER_LINE.search(text)
    assert start, "pyproject.toml больше не объявляет маркеры"
    block = text[start.end():text.index("]", start.end())]
    return set(re.findall(r'"(\w+):', block))


def test_addopts_excludes_exactly_the_declared_markers():
    """Голый `pytest` обязан исключать все объявленные маркеры, и только их.

    Ревизия 2026-08-30 нашла шесть мест, где описание команды отстало от
    `addopts`: барьер выката `-m "not archive and not models"` после
    2026-08-17 стал тянуть `manual`, а документы называли два маркера из
    четырёх. Расхождение видно только тем, кто сверил два файла глазами.
    """
    text = read("pyproject.toml")
    match = re.search(r'addopts\s*=\s*"([^"]+)"', text)
    assert match, "pyproject.toml больше не задаёт addopts"
    assert set(re.findall(r"not (\w+)", match.group(1))) == declared_markers()


@pytest.mark.parametrize("name", TEST_COMMAND_DOCS)
def test_documented_pytest_selectors_exclude_the_manual_marker(name):
    """Явный отбор `-m "not …"` обязан называть маркеры несамостоятельных тестов.

    Ключ `-m` перебивает `addopts` целиком: неполный список не сужает набор, а
    расширяет его — ровно наоборот тому, ради чего его пишут. Барьер выката
    `-m "not archive and not models"` после появления маркера `manual`
    (2026-08-17) стал тянуть тесты, которые запускаются только руками, и команда
    перестала означать то, что означала при её записи (FINDINGS, 2026-08-30).

    `integration` в список не входит намеренно: он лишь медленный, и барьер
    выката гоняет его сознательно. Проверяется то, что автоматический прогон
    выполнить не может в принципе.
    """
    markers = declared_markers()
    unattended = {"manual"} & markers
    for selector in re.findall(r'pytest -m "(not [^"]+)"', read(name)):
        named = set(re.findall(r"not (\w+)", selector))
        assert named <= markers, f"{name}: неизвестный маркер в {selector!r}"
        assert unattended <= named, (
            f"{name}: отбор {selector!r} не называет "
            f"{sorted(unattended - named)} — набор шире, чем кажется")
