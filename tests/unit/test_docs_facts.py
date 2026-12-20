"""Сверка документации с тестовым контрактом."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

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
