"""Барьер приватности перед коммитом: что он обязан ловить и что пропускать.

Эвристика «число с четырьмя знаками после запятой» ловила координаты вместе со
всем остальным, из чего состоит проект: сходствами лиц, долями пар, порогами и
нормами векторов. Она трижды блокировала коммит на собственных отчётах и
подталкивала округлить измерение ради хука — то есть испортить данные, чтобы
пройти проверку. Здесь зафиксировано новое правило: координата опознаётся по
форме, а не по числу знаков.
"""

from __future__ import annotations

import importlib.util
import shutil
import stat
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check_staged.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_staged", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_staged = _load()


@pytest.mark.parametrize("text", [
    "точка съёмки 55.7558, 37.6173",
    "coords = (55.7558; 37.6173)",
    "55.7558 37.6173",
    "latitude: 55.7558",
    'GPS 55°45\'21"N',
    "долгота 37.6173",
])
def test_real_coordinates_are_caught(text):
    assert check_staged.coordinate_in(text) is not None


@pytest.mark.parametrize("text", [
    # Измерения проекта: ровно то, на чём хук срабатывал ложно.
    "медиана внутренней пары 0.5580, ниже 0.3 — 0.4% пар",
    "precision 0.9987 при recall 0.9412",
    "| eps | 0.7500 | 0.6000 |",
    "длина вектора 1.0000",
    "порог similarity=0.4210 и margin=0.0500",
    "корень из двух пополам 0.7071067812",
    "latency 0.0123 с",
    "версия 1.2345",
    # Синтаксис поиска по карте, описанный в плане и в docs/: минута дуги — это
    # без малого два километра, то есть город, а не адрес.
    "поиск «55°45'N» находит одно место",
])
def test_project_measurements_are_not_coordinates(text):
    assert check_staged.coordinate_in(text) is None


def test_a_pair_below_one_is_not_a_coordinate():
    """(0.5, 0.3) — Гвинейский залив, а в отчётах это два сходства подряд."""
    assert check_staged.coordinate_in("0.5580 0.3120") is None
    # Но пара, где хотя бы одно число больше единицы, — уже место.
    assert check_staged.coordinate_in("0.5580 37.6173") is not None


def test_out_of_range_numbers_are_not_coordinates():
    """Широты больше 90 не бывает, долготы больше 180 — тоже."""
    assert check_staged.coordinate_in("199.1234, 512.9876") is None


def test_the_stoplist_reads_indented_comments_and_a_bom_as_intended(tmp_path: Path):
    """Каждая строка stop-list значит ровно то, что видит человек.

    Комментарий с отступом проверялся до `strip()` и попадал в список как имя
    «# Петров» (FINDINGS, 2026-09-26). BOM, который оставляет `Out-File -Encoding
    utf8` в PowerShell 5.1, пробелом для `strip()` не считается: первое имя
    файла превращалось в «\\ufeffИванов» и не совпадало ни с каким текстом —
    барьер молча не проверял его вовсе.
    """
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "stoplist.txt").write_bytes(
        "﻿Иванов\n  # Петров\nСидоров\n".encode("utf-8"))
    assert check_staged.load_stoplist(tmp_path) == ["Иванов", "Сидоров"]


# --- проверка индекса целиком -----------------------------------------------
#
# Здесь запускается настоящая `check()` на настоящем индексе Git: обе находки
# 2026-08-09 были не в распознавании координаты, а в том, до какого файла эта
# проверка вообще доходит. Проверять её на строках бессмысленно — обход шёл по
# имени пути и по расширению.

def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Пустой репозиторий с умолчаниями git, включая `core.quotepath=true`.

    Один процесс git, а не три. Каждый запуск git на Windows стоит десятые доли
    секунды, и модуль стоял первым в `--durations` быстрого набора (FINDINGS,
    2026-10-21): `init` и два `config` на каждый из двадцати шести тестов.
    Автор коммита — из окружения, а не из `config`: коммитит здесь один тест.
    Пустой `--template=` не копирует четырнадцать образцов хуков, `description`
    и `info/exclude`: проверке они не нужны, а каждую запись файла смотрит антивирус.
    """
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "--template=")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.invalid")
    def retry_read_only(operation, path, exc):
        if not isinstance(exc, PermissionError) or Path(path).stat().st_mode & stat.S_IWRITE:
            raise exc
        Path(path).chmod(stat.S_IREAD | stat.S_IWRITE)
        operation(path)

    try:
        with monkeypatch.context() as context:
            context.chdir(root)
            yield root
    finally:
        shutil.rmtree(root, onexc=retry_read_only)


def test_non_ascii_path_inside_data_is_seen(repo: Path):
    """`git add -f data/фото.jpg` обязан отклоняться так же, как data/plain.jpg.

    При `core.quotepath=true` git отдавал такой путь в кавычках и C-escape, и он
    не начинался с `data/` — файл проходил хук молча.
    """
    (repo / "data").mkdir()
    (repo / "data" / "фото.jpg").write_bytes(b"\xff\xd8\xff\xe0")
    (repo / "data" / "plain.jpg").write_bytes(b"\xff\xd8\xff\xe0")
    _git(repo, "add", "-f", "data/фото.jpg", "data/plain.jpg")

    problems = check_staged.check(repo)
    assert len(problems) == 2
    assert any("фото.jpg" in problem for problem in problems)


def test_data_itself_is_blocked_not_only_its_contents(repo: Path):
    """На сервере `data` — символическая ссылка на состояние вне дерева проекта.

    Путь `data` не начинается с `data/`, поэтому проверка каталога его не видела,
    а `.gitignore` с `data/` не покрывал: закоммиченная ссылка — это указатель на
    биометрию размером в десяток байтов (2026-08-15).
    """
    (repo / "data").write_text("/var/lib/photoorg\n", encoding="utf-8")
    _git(repo, "add", "-f", "data")

    problems = check_staged.check(repo)
    assert len(problems) == 1
    assert "рабочего каталога data/" in problems[0]


def test_coordinates_in_a_non_ascii_named_file_are_caught(repo: Path):
    """Обычный `git add` документа с русским именем — самый достижимый обход."""
    (repo / "отчёт-о-поездке.md").write_text(
        "точка съёмки 55.751244, 37.618423\n", encoding="utf-8")
    _git(repo, "add", "отчёт-о-поездке.md")

    problems = check_staged.check(repo)
    assert len(problems) == 1
    assert "похоже на координату" in problems[0]


@pytest.mark.parametrize("name", ["track.gpx", "journal.jsonl", "points.geojson",
                                  "feed.xml", "run.log", "app.env"])
def test_coordinates_are_checked_outside_the_former_whitelist(repo: Path, name: str):
    """Форматы, которыми оперирует сам проект, раньше не проверялись вовсе."""
    (repo / name).write_text("55.751244 37.618423\n", encoding="utf-8")
    _git(repo, "add", name)

    problems = check_staged.check(repo)
    assert len(problems) == 1
    assert "похоже на координату" in problems[0]


@pytest.mark.parametrize("name", ["config.toml", "config-archive.toml",
                                  "photoorg.toml", "deploy/config.toml"])
def test_forced_local_config_is_blocked(repo: Path, name: str):
    """`git add -f config.toml` — самый прямой путь для UNC-путей и password_hash.

    Хук ловил такой файл только эвристиками содержимого, а ни путь `//fileserver/dd$`,
    ни scrypt-запись пароля не выглядят координатой (FINDINGS, 2026-08-12).
    """
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('[web]\npassword_hash = "scrypt$1$2$3"\n', encoding="utf-8")
    _git(repo, "add", "-f", name)

    problems = check_staged.check(repo)
    assert len(problems) == 1
    assert "локальная конфигурация" in problems[0]


def test_rename_out_of_data_is_not_a_free_pass(repo: Path):
    """`git mv data/stoplist.txt docs/names.txt` обязан отклоняться.

    С распознаванием переименований (умолчание git) такая правка попадала в
    индекс одной записью со статусом `R`, которую фильтр `ACM` отбрасывал: файл
    с координатами уезжал в историю мимо проверок пути и содержимого
    (FINDINGS, 2026-09-20).
    """
    (repo / "data").mkdir()
    (repo / "data" / "stoplist.txt").write_text(
        "точка съёмки 55.751244, 37.618423\n", encoding="utf-8")
    _git(repo, "add", "-f", "data/stoplist.txt")
    _git(repo, "commit", "-q", "-m", "seed", "--no-verify")

    (repo / "docs").mkdir()
    _git(repo, "mv", "data/stoplist.txt", "docs/names.txt")

    problems = check_staged.check(repo)
    assert any("похоже на координату" in problem for problem in problems), problems


def test_example_config_is_allowed(repo: Path):
    """Примеры — единственное, что человек видит при первой установке."""
    (repo / "config.example.toml").write_text("[archive]\n", encoding="utf-8")
    (repo / "photoorg.example.toml").write_text("[[archives]]\n", encoding="utf-8")
    _git(repo, "add", "config.example.toml", "photoorg.example.toml")

    assert check_staged.check(repo) == []


def test_demo_screenshot_requires_exact_staged_bytes_and_path(monkeypatch, tmp_path: Path):
    """В индексе могут быть другие байты, хотя на диске все снимки проверены."""
    root = MODULE_PATH.parents[1]
    staged = {path: (root / path).read_bytes() for path in check_staged.DEMO_SCREENSHOTS}
    monkeypatch.setattr(check_staged, "staged_files", lambda: list(staged))
    monkeypatch.setattr(check_staged, "staged_content", staged.__getitem__)
    assert check_staged.check(tmp_path) == []

    name = "docs/screenshots/gallery.png"
    staged["docs/screenshots/other.png"] = staged[name]
    staged[name] += b"extra"
    problems = check_staged.check(tmp_path)
    assert len(problems) == 2
    assert any(name in problem and "SHA-256" in problem for problem in problems)
    assert any("other.png" in problem and "запрещён" in problem for problem in problems)


def test_unknown_binary_and_utf16_are_refused(repo: Path):
    (repo / "blob.bin").write_bytes(b"\x00\xff\xfe\x80binary")
    (repo / "report.txt").write_bytes("personal export".encode("utf-16-le"))
    _git(repo, "add", "blob.bin", "report.txt")

    assert {problem.split(":", 1)[0] for problem in check_staged.check(repo)} == {
        "blob.bin", "report.txt",
    }


def test_a_large_track_is_still_checked(repo: Path):
    """Выгрузка треков больше двух мегабайт — самый вероятный носитель утечки.

    Прежний порог пропускал такой файл целиком, то есть отдавал ему свободный
    проход мимо всех проверок (FINDINGS, 2026-08-15).
    """
    filler = "<trkpt/>\n" * 300_000          # заведомо больше MAX_TEXT_BYTES
    (repo / "track.gpx").write_text(
        f"55.751244 37.618423\n{filler}", encoding="utf-8")
    _git(repo, "add", "track.gpx")

    problems = check_staged.check(repo)
    assert len(problems) == 1
    assert "похоже на координату" in problems[0]


def test_a_large_text_file_is_not_taken_for_binary(repo: Path):
    """Срез по границе мегабайта может разрубить символ — файл всё равно текст."""
    # Двухбайтные символы гарантируют, что граница среза придётся на середину.
    (repo / "big.md").write_text("ы" * 2_000_000, encoding="utf-8")
    _git(repo, "add", "big.md")

    assert check_staged.check(repo) == []


def test_a_large_file_is_not_read_into_memory_whole(repo: Path, monkeypatch):
    """Из индекса берётся срез, который проверяется, а не весь файл.

    `capture_output` буферизовал вывод `git show` целиком, и выгрузка треков на
    сотни мегабайт читалась в память хука ради первых двух (FINDINGS,
    2026-10-10). Проверка при этом видит то же самое, что видела на полном
    содержимом: один байт сверх среза сообщает `text_head`, что хвост обрезан.
    """
    # Один байт ASCII впереди сдвигает двухбайтные символы: срез рубит символ.
    content = ("a" + "я" * check_staged.MAX_TEXT_BYTES).encode()
    (repo / "big.txt").write_bytes(content)
    _git(repo, "add", "big.txt")
    processes = []
    original_popen = subprocess.Popen

    def tracked_popen(*args, **kwargs):
        proc = original_popen(*args, **kwargs)
        processes.append(proc)
        return proc

    monkeypatch.setattr(check_staged.subprocess, "Popen", tracked_popen)

    taken = check_staged.staged_content("big.txt")
    assert len(taken) == check_staged.MAX_TEXT_BYTES + 1
    assert check_staged.text_head(taken) == check_staged.text_head(content)
    assert len(processes) == 1
    assert processes[0].returncode is not None
    assert processes[0].stdout.closed


def test_a_path_missing_from_the_index_reads_as_empty(repo: Path):
    """Отказ `git show` — пустое содержимое, как и до потокового чтения."""
    (repo / "small.txt").write_bytes("строка".encode())
    _git(repo, "add", "small.txt")

    assert check_staged.staged_content("small.txt") == "строка".encode()
    assert check_staged.staged_content("нет-такого.txt") is None
