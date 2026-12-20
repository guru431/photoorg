#!/usr/bin/env python3
r"""Загрузка офлайн-справочника GeoNames в data/geodata.

Справочник в репозиторий не входит (раздел 6.5 плана): фиксируются URL, SHA-256
и команда загрузки. Это третье и последнее место, где проект обращается в сеть,
и вызывается оно руками, а не конвейером обработки — код геокодирования читает
только локальные файлы и сетевого fallback не имеет.

    python scripts/fetch_geodata.py --print-only      # скачать и показать хеши
    python scripts/fetch_geodata.py \
        --expect-sha256 <hex cities1000.zip> \
        --expect-admin1-sha256 <hex admin1CodesASCII.txt> \
        --expect-country-sha256 <hex countryInfo.txt>

Проверяются суммы **всех трёх** файлов, а не только архива городов: названия
регионов и стран берутся из двух остальных, и их подмена меняла бы результат
геокодирования, не меняя ни одной проверяемой величины.

Установка меняет комплект целиком: набор собирается и проверяется в соседнем
каталоге на том же томе, а затем подменяется весь каталог справочника. Частично
обновлённый комплект — это смесь версий, в которой город из нового дампа
получает регион из старого; промежуточным состоянием здесь может быть только
«справочника нет», и это честный отказ, а не тихо неверный ответ.

Индекс поиска по названиям производный и вместе с набором не переносится: после
установки его надо пересобрать командой `photoorg geo build-index`.

Дампы GeoNames обновляются ежедневно, поэтому зафиксированные суммы стареют.
Это не повод их не проверять: суммы подтверждают, что установлен ровно тот
комплект, на котором получены результаты прогона. Идентификатор набора — отпечаток
манифеста — записывается в `geo_reverse_cache.dataset` и в отчёт.

Данные GeoNames распространяются по лицензии CC BY 4.0 — атрибуция обязательна
и размещена в `README.md` и `docs/licenses.md`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

BASE = "https://download.geonames.org/export/dump/"

# cities1000 — населённые пункты от тысячи жителей, около 150 тысяч записей и
# 11 МБ. cities500 вчетверо больше и для вопроса «в каком городе снято» не даёт
# ничего, кроме памяти.
CITIES_ARCHIVE = "cities1000.zip"
CITIES_FILE = "cities1000.txt"
PLAIN_FILES = ("admin1CodesASCII.txt", "countryInfo.txt")

# Манифест комплекта. Имя совпадает с `photoorg.geo.reverse.MANIFEST_FILE`:
# скрипт запускается отдельно от приложения и его импортировать не должен.
MANIFEST_FILE = "manifest.json"

USER_AGENT = "photoorg/0.1 (local photo archive indexer)"
ZIP_MAGIC = b"PK\x03\x04"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def install(staging: Path, geodata: Path, names: tuple[str, ...],
            expected: dict[str, str]) -> None:
    r"""Ставит комплект целиком: либо весь новый набор, либо прежний.

    Пофайловый `replace()` в назначение атомарен только внутри одного файла.
    Сбой между четырьмя такими переносами оставлял смесь версий — город из
    нового дампа с регионом из старого, — и `manifest.json`, ставший последним,
    описывал бы не то, что лежит рядом.

    Поэтому набор собирается в соседнем каталоге на том же томе, там же
    проверяется, и подменяется весь каталог: `geodata` → `.old`, `.new` →
    `geodata`. Между двумя переименованиями справочника нет вовсе, и это
    правильное промежуточное состояние: читатель получает отказ «справочник
    неполон», а не молчаливо перемешанный набор. Один `os.replace()` каталога
    поверх непустого каталога Windows не выполняет, а копирование файлов внутрь
    существующего каталога возвращает ту же смесь, от которой уходим.

    Индекс поиска (`geonames-index.sqlite3`) в новый каталог не переносится
    намеренно: он производный от дампа, и после смены набора его всё равно
    надо пересобрать (`photoorg geo build-index`).
    """
    destination = geodata.parent
    destination.mkdir(parents=True, exist_ok=True)
    prepared = destination / f"{geodata.name}.new"
    retired = destination / f"{geodata.name}.old"
    if retired.is_dir() and not geodata.exists():
        # Прошлая установка оборвалась между переименованиями и не смогла
        # вернуть прежний набор: `.old` — его единственная копия. Удалять её
        # до проверки нового набора нельзя (FINDINGS, 2026-10-17).
        retired.rename(geodata)
    shutil.rmtree(prepared, ignore_errors=True)
    shutil.rmtree(retired, ignore_errors=True)

    prepared.mkdir()
    for name in names:
        shutil.copyfile(staging / name, prepared / name)

    # Проверяется тот набор, который будет подставлен, а не тот, из которого
    # копировали: копирование по сети — ещё одно место, где байты теряются.
    for name, value in expected.items():
        actual = sha256_of(prepared / name)
        if actual != value:
            shutil.rmtree(prepared, ignore_errors=True)
            raise RuntimeError(f"после копирования сумма {name} не совпала: "
                               f"ожидалось {value}, получено {actual}")

    existed = geodata.is_dir()
    if existed:
        geodata.rename(retired)
    try:
        prepared.rename(geodata)
    except OSError:
        if existed:
            retired.rename(geodata)
        shutil.rmtree(prepared, ignore_errors=True)
        raise
    shutil.rmtree(retired, ignore_errors=True)


def download(url: str, target: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=600) as response:
        if response.status != 200:
            raise RuntimeError(f"{url} вернул HTTP {response.status}")
        with open(target, "wb") as handle:
            shutil.copyfileobj(response, handle)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Загрузка справочника GeoNames в data/geodata")
    parser.add_argument("--expect-sha256", default=None,
                        help=f"контрольная сумма {CITIES_ARCHIVE} из docs/licenses.md")
    parser.add_argument("--expect-admin1-sha256", default=None,
                        help="контрольная сумма admin1CodesASCII.txt")
    parser.add_argument("--expect-country-sha256", default=None,
                        help="контрольная сумма countryInfo.txt")
    parser.add_argument("--print-only", action="store_true",
                        help="скачать, показать хеши и ничего не устанавливать")
    parser.add_argument("--geodata-dir", default=None,
                        help="каталог назначения (по умолчанию data/geodata)")
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parent.parent
    geodata = Path(args.geodata_dir) if args.geodata_dir else root / "data" / "geodata"

    print(f"Источник: {BASE}")
    print(f"Файлы: {CITIES_ARCHIVE}, " + ", ".join(PLAIN_FILES))
    print("Лицензия данных: CC BY 4.0, атрибуция обязательна")

    with tempfile.TemporaryDirectory(prefix="photoorg-geodata-") as tmp:
        archive = Path(tmp) / CITIES_ARCHIVE
        print("Загрузка…")
        try:
            download(BASE + CITIES_ARCHIVE, archive)
        except Exception as exc:  # noqa: BLE001 — сообщение важнее трассировки
            print(f"Отказ: {exc}", file=sys.stderr)
            return 1

        with open(archive, "rb") as handle:
            if handle.read(4) != ZIP_MAGIC:
                print("Отказ: получен не zip-архив", file=sys.stderr)
                return 1

        digest = sha256_of(archive)
        print(f"Архив: {archive.stat().st_size / 1024 / 1024:.1f} МБ")
        print(f"SHA-256 {CITIES_ARCHIVE}: {digest}")

        # Сборка идёт в отдельный каталог: в назначение попадает либо весь
        # комплект, либо ничего. Частично обновлённый справочник — это смесь
        # версий, в которой город нового дампа получает регион старого.
        staging = Path(tmp) / "staging"
        staging.mkdir()
        with zipfile.ZipFile(archive) as pack:
            names = {Path(item).name: item for item in pack.namelist()}
            if CITIES_FILE not in names:
                print(f"Отказ: в архиве нет {CITIES_FILE}", file=sys.stderr)
                return 4
            with pack.open(names[CITIES_FILE]) as handle, \
                    open(staging / CITIES_FILE, "wb") as out:
                shutil.copyfileobj(handle, out)

        for name in PLAIN_FILES:
            try:
                download(BASE + name, staging / name)
            except Exception as exc:  # noqa: BLE001
                print(f"Отказ на {name}: {exc}", file=sys.stderr)
                return 1

        prepared = {CITIES_ARCHIVE: digest}
        for name in (CITIES_FILE, *PLAIN_FILES):
            prepared[name] = sha256_of(staging / name)
        print("Загружено:")
        for name, value in prepared.items():
            print(f"  {name}  sha256:{value}")

        if args.print_only:
            print("\n--print-only: ничего не установлено. Зафиксируйте суммы в "
                  "docs/licenses.md и повторите с --expect-sha256, "
                  "--expect-admin1-sha256 и --expect-country-sha256.")
            return 0

        expected = {
            CITIES_ARCHIVE: args.expect_sha256,
            PLAIN_FILES[0]: args.expect_admin1_sha256,
            PLAIN_FILES[1]: args.expect_country_sha256,
        }
        missing = [name for name, value in expected.items() if not value]
        if missing:
            print("\nОтказ: не заданы ожидаемые суммы для " + ", ".join(missing)
                  + ". Проверьте значения выше по docs/licenses.md и повторите "
                  "с ними: проверка только архива городов оставляла названия "
                  "регионов и стран без контроля версии.", file=sys.stderr)
            return 2
        for name, value in expected.items():
            if value.strip().lower() != prepared[name]:
                print(f"\nОтказ: сумма {name} не совпала.\n  ожидалось {value}\n"
                      f"  получено  {prepared[name]}", file=sys.stderr)
                return 3

        manifest = {
            "source": "geonames",
            "files": {name: {"size": (staging / name).stat().st_size,
                             "sha256": prepared[name]}
                      for name in (CITIES_FILE, *PLAIN_FILES)},
            "archive_sha256": digest,
        }
        (staging / MANIFEST_FILE).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=1),
            encoding="utf-8", newline="\n")

        checked = {name: prepared[name] for name in (CITIES_FILE, *PLAIN_FILES)}
        try:
            install(staging, geodata, (CITIES_FILE, *PLAIN_FILES, MANIFEST_FILE),
                    checked)
        except (OSError, RuntimeError) as exc:
            print(f"\nОтказ при установке: {exc}\nСправочник остался прежним.",
                  file=sys.stderr)
            return 5
        installed = checked

    print(f"\nУстановлено в {geodata}:")
    for name, value in installed.items():
        print(f"  {name}  sha256:{value}")
    print(f"  {MANIFEST_FILE} — по нему считается идентификатор набора данных")
    print("\nИндекс поиска относится к прежнему набору — пересоберите его: "
          "photoorg geo build-index")
    print("Запишите суммы в docs/licenses.md вместе с датой дампа.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
