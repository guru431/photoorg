#!/usr/bin/env python3
r"""Проверка индекса Git перед коммитом.

Последний рубеж, а не удобство: `.gitignore` не спасает от `git add -f`, а
рабочий каталог `data/` лежит внутри дерева проекта и содержит биометрию,
координаты и реальные пути (раздел 7 плана).

Блокируется:

* любой путь внутри `data/`;
* локальные файлы конфигурации (`config.toml`, `config-*.toml`, `photoorg.toml`);
* изображения, кроме проверенных снимков стенда, `*.sqlite3*`, `*.onnx`, `*.db`;
* строки с координатами вида `\d+\.\d{4,}` в текстовых файлах;
* имена из локального stop-list `data/stoplist.txt` (по строке на имя).

Не проверяется содержимое сторонних файлов, вендоренных целиком (`VENDORED`):
их нельзя править, не сломав сверку SHA-256, а личных данных в них нет.

Запуск вручную: `python scripts/check_staged.py`
"""

from __future__ import annotations

import fnmatch
import hashlib
import re
import subprocess
import sys
from pathlib import Path

BLOCKED_SUFFIXES = {
    ".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".sqlite3-journal", ".db", ".onnx",
    ".npy", ".npz", ".pack", ".pdf", ".rejected", ".staging", ".partial",
    ".part", ".xmp", ".zip", ".7z", ".tar", ".gz",
    ".jpg", ".jpeg", ".jpe", ".png", ".gif", ".bmp", ".tif", ".tiff",
    ".webp", ".heic", ".heif", ".avif", ".cr2", ".cr3", ".nef", ".arw", ".dng",
}
BLOCKED_DIRS = ("data/", "scratch/", ".tmp/")

# Разрешение относится к проверенным байтам по точному пути. Каталог целиком
# открывать нельзя: в него легко сохранить снимок рабочего архива вместо стенда.
DEMO_SCREENSHOTS = {
    "docs/screenshots/compare.png": "299b57a000f1b9248e38e1245d4b3de82761b6a5df8f401debc77b25aed9077f",
    "docs/screenshots/dashboard.png": "6ff26b25ef40419157755150725f24e2c42d59c741c96aedce0e3d261ad03b36",
    "docs/screenshots/day-mobile.png": "4ec45f98ad137ad973734a8e3cb634bb444a9e07fe08bd22e046246dce460655",
    "docs/screenshots/gallery.png": "2913aa0553adedd8c6983da913611757eee7db63ecac7b77b37ce29460d581bf",
    "docs/screenshots/photo-mobile.png": "eea233912ebf73a170357c62c37dfddf8c172d8c4e7d593f2f4b0e6576f9490e",
    "docs/screenshots/sharpness.png": "8ee60997dd771df1d15af73cfea7ac13556649772d185e531278873673bcacfe",
    "docs/screenshots/story.png": "814851a8519ad0a2c925ea9d4b7161725219e3ec395af4d337edd2c6264a2dd0",
}

#: Сам `data` — отдельным правилом, а не префиксом. На debian это символическая
#: ссылка на каталог состояния вне дерева проекта (`deploy/README.md`), и путь
#: `data` не начинается с `data/`: проверка каталога его не видела, а `.gitignore`
#: с `data/` не покрывал. Закоммиченная ссылка — это указатель на биометрию,
#: который к тому же выглядит безобидной строкой в один десяток байтов (2026-08-15).
BLOCKED_PATHS = ("data", "scratch", ".tmp")

#: Локальная конфигурация запрещается по имени, а не по содержимому. Правило
#: проекта называет `config.toml` и `photoorg.toml` некоммитимыми наравне с
#: `data/`, но до 2026-08-12 хук проверял их только эвристиками содержимого:
#: реальные UNC-пути координатами не выглядят, а `password_hash`, из которого
#: код прямо выводит постоянную session-cookie, не выглядит ничем. `git add -f`
#: проводил такой файл насквозь (FINDINGS, 2026-08-12). Имя — единственный
#: надёжный признак: оно то же самое, что перечислено в `.gitignore`.
BLOCKED_NAMES = ("config.toml", "config-*.toml", "photoorg.toml")

#: Примеры конфигурации коммитятся и обязаны проходить: в них нет ни путей, ни
#: секретов, а без них нечего показать человеку при первой установке.
ALLOWED_NAMES = ("*.example.toml",)

#: Сторонние файлы, лежащие в репозитории целиком (Leaflet). Поиск координат по
#: ним не выполняется, и это не послабление барьера, а признание того, что
#: барьер здесь не работает ни в одну сторону: личных координат в них взяться
#: неоткуда — файл скачан с закреплённой версии и его SHA-256 записан в
#: `docs/licenses.md`, — а «исправить файл» невозможно по определению: правка
#: сломала бы ту самую проверку подлинности. Срабатывают там предельная широта
#: проекции Меркатора и корень из двух пополам: математические постоянные,
#: записанные с десятью знаками, потому что этого требует точность проекции.
VENDORED = tuple("src/photoorg/web/static/vendor-leaflet" + suffix
                 for suffix in (".js", ".css", ".LICENSE.txt"))

#: Файл, описывающий саму проверку. Он обязан содержать примеры того, что она
#: ловит, — иначе правило нечем проверить. Координаты в нём заведомо не личные:
#: это центр Москвы, известный всем.
SELF_TEST = ("tests/unit/test_check_staged.py",)

# Координата опознаётся по форме, а не по «числу с четырьмя знаками». Прежняя
# эвристика считала координатой любое `d.dddd`, а проект целиком состоит из
# измерений: сходства лиц, доли пар, пороги, нормы векторов. Она срабатывала на
# каждом отчёте, обходилась округлением измерения ради хука и трижды блокировала
# коммит (FINDINGS, 2026-08-06). Теперь нужен один из трёх признаков:
#
#   * пара чисел рядом — широта и долгота через запятую или пробел;
#   * координатный контекст — `lat`, `lon`, `GPS`, «широта», «долгота» рядом;
#   * градусы, минуты и секунды с полушарием — форма `Г°М'С"N`.
#
# Плюс диапазон: широта не бывает больше 90, долгота — больше 180. Одиночная
# `0.9987` в отчёте о сходстве не проходит ни один из признаков.
NUMBER = r"-?\d{1,3}\.\d{4,}"
PAIR_RE = re.compile(rf"(?<![\d.])({NUMBER})\s*(?:[,;/]\s*|\s+)({NUMBER})(?![\d.])")
CONTEXT_RE = re.compile(
    r"\b(lat|latitude|lon|lng|longitude|gps|coord\w*|"
    r"широт\w*|долгот\w*|координ\w*)\b"
    rf"[^\n]{{0,40}}?({NUMBER})", re.IGNORECASE)
# Секунды обязательны. Минута дуги — это без малого два километра, то есть
# город, а не адрес; такой записью в проекте описан синтаксис поиска по карте
# («55°45'N»), и запрещать её значит запрещать собственную документацию.
# Секунда — тридцать метров, то есть уже дом.
DMS_RE = re.compile(r"\d{1,3}\s*°\s*\d{1,2}\s*['′]\s*[\d.]+\s*[\"″]\s*[NSEWСЮВЗ]",
                    re.IGNORECASE)

MAX_TEXT_BYTES = 2 * 1024 * 1024


def text_head(content: bytes) -> str | None:
    """Начало файла как текст. `None` — двоичный файл.

    Большой файл проверяется первыми `MAX_TEXT_BYTES`, а не пропускается целиком:
    выгрузка треков GPX — самый вероятный носитель утечки координат — как раз и
    выходит за два мегабайта, и прежний `continue` проводил её мимо всех проверок
    (FINDINGS, 2026-08-15). Координаты в таком файле распределены равномерно,
    поэтому начала достаточно, чтобы находка сработала.

    Хвост среза обрезается по границе кодовой точки: разрубленный пополам символ
    не декодируется, и усечённый текстовый файл выглядел бы двоичным. Двоичный
    по-прежнему опознаёт себя сам — отказом декодирования.
    """
    head = content[:MAX_TEXT_BYTES]
    if len(content) > MAX_TEXT_BYTES:
        while head and head[-1] & 0xC0 == 0x80:
            head = head[:-1]
        if head and head[-1] & 0x80:
            head = head[:-1]
    if b"\x00" in head:
        return None
    try:
        return head.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _value(text: str, ceiling: float) -> float | None:
    try:
        value = float(text)
    except ValueError:
        return None
    return value if abs(value) <= ceiling else None


def coordinate_in(text: str) -> str | None:
    """Первое место, похожее на координату, либо None.

    Пара чисел, оба меньше единицы по модулю, координатой не считается: это
    Гвинейский залив, а в отчётах проекта так выглядят два сходства подряд.
    Настоящая утечка — это дом, город или место съёмки, и хотя бы одна из двух
    величин там заведомо больше единицы.
    """
    for match in PAIR_RE.finditer(text):
        first = _value(match.group(1), 90.0)
        second = _value(match.group(2), 180.0)
        if first is None or second is None:
            continue
        if abs(first) >= 1.0 or abs(second) >= 1.0:
            return f"{match.group(1)}, {match.group(2)}"
    for match in CONTEXT_RE.finditer(text):
        if _value(match.group(2), 180.0) is not None:
            return f"{match.group(1)}… {match.group(2)}"
    found = DMS_RE.search(text)
    return found.group() if found else None


def staged_files() -> list[str]:
    r"""Пути индекса, как они записаны в нём, без квотирования.

    `-z` здесь не оптимизация, а условие работоспособности всего файла. Без него
    git при умолчании `core.quotepath=true` отдаёт не-ASCII путь в кавычках и
    C-escape — `"data/\321\204\320\276\321\202\320\276.jpg"`. Такая строка не
    начинается с `data/`, её расширение выглядит как `.jpg"`, и файл проходит
    мимо всех трёх проверок разом: каталога, типа и содержимого. Документы
    проекта пишутся по-русски, так что имя такого вида — вопрос времени, а
    попадание в историю Git необратимо (FINDINGS, 2026-08-09).

    `-c core.quotepath=false` слабее: он снимает экранирование не-ASCII, но пути
    с кавычкой или обратным слэшем внутри имени по-прежнему приходят в кавычках.
    При `-z` git не квотирует ничего вовсе.

    `--no-renames` — тоже условие работоспособности, а не вкус. С распознаванием
    переименований (умолчание с Git 2.9) `git mv data/stoplist.txt docs/names.txt`
    попадает в индекс одной записью со статусом `R`, которую `--diff-filter=ACM`
    отбрасывает: файл с биометрией уезжал в историю мимо всех трёх проверок
    разом (FINDINGS, 2026-09-20). Без распознавания то же переименование видно
    парой `D` + `A`, и новый путь проверяется как обычное добавление. `T`
    (смена типа, файл → симлинк) добавлен в фильтр по той же причине.
    """
    out = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMT",
         "--no-renames", "-z"],
        capture_output=True, check=True,
    )
    # Байты, а не text=True: на Windows text=True декодирует по кодировке
    # локали, а git пишет пути в индекс в UTF-8 на обеих платформах.
    names = out.stdout.decode("utf-8", "surrogateescape").split("\0")
    return [name for name in names if name]


def staged_content(path: str) -> bytes | None:
    """Начало файла из индекса: столько, сколько смотрит `text_head`, и байт сверх.

    Прежний `capture_output` держал в памяти хука файл целиком, хотя проверяются
    первые `MAX_TEXT_BYTES`: выгрузка треков на сотни мегабайт читалась вся ради
    своего начала (FINDINGS, 2026-10-10). Лишний байт — не запас, а признак
    «файл длиннее среза»: по нему `text_head` подрезает хвост по границе символа,
    и результат проверки тот же, что на полном содержимом.

    Недочитанный git снимается, а не дожидается: его вывод больше не нужен, и
    код возврата у оборванного процесса ничего не значит. У файла, уместившегося
    целиком, код возврата отличает пустой файл от отказа чтения.
    """
    with subprocess.Popen(["git", "show", f":{path}"], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        head = proc.stdout.read(MAX_TEXT_BYTES + 1)
        if len(head) > MAX_TEXT_BYTES:
            proc.kill()
            return head
    return head if proc.returncode == 0 else None


def load_stoplist(repo_root: Path) -> list[str]:
    """Имена людей и другие локальные секреты. Файл лежит в data/ и не коммитится.

    Комментарий опознаётся после `strip()`: строка « # Петров» с отступом иначе
    становилась именем «# Петров» (FINDINGS, 2026-09-26). `utf-8-sig`, а не
    `utf-8`: BOM, который оставляет `Out-File -Encoding utf8` в PowerShell 5.1,
    для `strip()` не пробел, и первое имя списка превращалось в «\\ufeffИванов»,
    не совпадающее ни с каким текстом, — барьер молча не проверял его вовсе.
    """
    path = repo_root / "data" / "stoplist.txt"
    if not path.is_file():
        return []
    lines = (line.strip() for line in
             path.read_text(encoding="utf-8-sig").splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def check(repo_root: Path) -> list[str]:
    problems: list[str] = []
    stoplist = load_stoplist(repo_root)

    for path in staged_files():
        lowered = path.lower()

        if (lowered in BLOCKED_PATHS
                or any(lowered.startswith(prefix) for prefix in BLOCKED_DIRS)):
            directory = lowered.split("/", 1)[0]
            problems.append(f"{path}: файл внутри рабочего каталога {directory}/")
            continue

        name = Path(lowered).name
        environment = name == ".env" or name.startswith(".env.")
        if (environment or (
                not any(fnmatch.fnmatch(name, allowed) for allowed in ALLOWED_NAMES)
                and any(fnmatch.fnmatch(name, blocked) for blocked in BLOCKED_NAMES))):
            problems.append(f"{path}: локальная конфигурация не коммитится "
                            "(реальные пути и данные доступа)")
            continue

        if path in DEMO_SCREENSHOTS:
            # В рабочем дереве уже может быть другая версия. Срез большого
            # файла и ошибку чтения нельзя принять за проверенное изображение.
            raw = staged_content(path)
            if (not raw or len(raw) > MAX_TEXT_BYTES
                    or hashlib.sha256(raw).hexdigest() != DEMO_SCREENSHOTS[path]):
                problems.append(f"{path}: снимок стенда не прошёл проверку SHA-256")
            continue

        if Path(lowered).suffix in BLOCKED_SUFFIXES:
            problems.append(f"{path}: тип файла запрещён к коммиту "
                            f"({Path(path).suffix})")
            continue

        if path in VENDORED:
            continue

        # Содержимое проверяется у всего, что декодируется как UTF-8; у большого
        # файла — его начало (`text_head`). Прежний белый список расширений
        # (`.md`, `.py`, `.json`, …) пропускал без единой проверки ровно те
        # форматы, которыми проект и оперирует: `.gpx` (импортируемые треки),
        # `.jsonl` (собственный журнал), `.geojson` (ответ `/map/points`),
        # `.xml`, `.log`, `.env` — и поддерживать этот список в актуальном
        # состоянии нечем (FINDINGS, 2026-08-09). Двоичный файл опознаёт себя
        # сам — отказом декодирования, а изображения и базы отсеяны выше.
        raw = staged_content(path)
        if raw is None:
            problems.append(f"{path}: не удалось проверить содержимое Git-индекса")
            continue
        text = text_head(raw)
        if text is None:
            problems.append(f"{path}: разрешён только проверяемый текст UTF-8 "
                            "или снимок стенда из списка")
            continue

        found = None if lowered in SELF_TEST else coordinate_in(text)
        if found is not None:
            problems.append(
                f"{path}: похоже на координату ({found}). "
                "Координаты не коммитятся; если это не координата — вынесите "
                "значение в data/ или переформулируйте строку"
            )

        lowered_text = text.lower()
        for name in stoplist:
            if name.lower() in lowered_text:
                problems.append(f"{path}: содержит имя из data/stoplist.txt")
                break

    return problems


def main() -> int:
    # Git Bash отдаёт консоль в кодировке локали — русский текст без этого
    # превращается в кракозябры ровно в тот момент, когда его надо прочитать.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    repo_root = Path(__file__).resolve().parent.parent
    problems = check(repo_root)
    if not problems:
        return 0
    print("Коммит отклонён pre-commit проверкой:", file=sys.stderr)
    for problem in problems:
        print(f"  {problem}", file=sys.stderr)
    print("\nЕсли уверены, что находка ложная — исправьте файл, а не hook.",
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
