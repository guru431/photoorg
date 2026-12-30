#!/usr/bin/env python3
"""Загрузка ExifTool для Windows в data/tools/exiftool.

ExifTool не входит в репозиторий и в дистрибутив (раздел 6.5 плана): версия,
URL и SHA-256 фиксируются в README.md, рядом кладётся текст лицензии.
Это единственное место, где приложение обращается в сеть, и оно вызывается
руками, а не конвейером обработки.

    python scripts/fetch_exiftool.py              # версия из README.md
    python scripts/fetch_exiftool.py --version 13.40 --expect-sha256 <hex>
    python scripts/fetch_exiftool.py --print-only # только показать хеш

Проверка SHA-256 обязательна: без --expect-sha256 скрипт скачивает, печатает
хеш и отказывается устанавливать — чтобы зафиксированная сумма попала в
README.md осознанно, а не появилась из того же скачанного файла.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

BASE_URL = "https://exiftool.org"
USER_AGENT = "photoorg/0.1 (local photo archive indexer)"

ZIP_MAGIC = b"PK\x03\x04"
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024
VERSION = re.compile(r"[0-9]{1,3}\.[0-9]{1,3}")


class HTTPSRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise RuntimeError("Источник ExifTool перенаправил запрос за пределы HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def https_open(url: str, *, timeout: int):
    if urllib.parse.urlsplit(url).scheme != "https":
        raise RuntimeError("Загрузка ExifTool разрешена только по HTTPS")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.build_opener(HTTPSRedirectHandler()).open(request, timeout=timeout)


def valid_version(value: str) -> str:
    if VERSION.fullmatch(value) is None:
        raise ValueError("Ожидается номер версии ExifTool вида 13.59")
    return value


def sources(version: str) -> list[str]:
    """Официальные зеркала. exiftool.org отдаёт Windows-сборку через SourceForge,
    прямая ссылка в корне сайта существует не для каждой версии."""
    version = valid_version(version)
    return [
        f"https://sourceforge.net/projects/exiftool/files/exiftool-{version}_64.zip/download",
        f"{BASE_URL}/exiftool-{version}_64.zip",
    ]


def download(url: str, target: Path) -> None:
    with https_open(url, timeout=180) as response:
        if response.status != 200:
            raise RuntimeError(f"{url} вернул HTTP {response.status}")
        remaining = MAX_DOWNLOAD_BYTES
        with open(target, "wb") as handle:
            while chunk := response.read(min(1 << 20, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise RuntimeError("Архив ExifTool превышает допустимый размер")
                handle.write(chunk)
    with open(target, "rb") as handle:
        if handle.read(4) != ZIP_MAGIC:
            raise RuntimeError(
                f"{url} вернул не zip-архив (вероятно, страницу-заглушку зеркала)"
            )


def download_any(urls: list[str], target: Path) -> str:
    errors: list[str] = []
    for url in urls:
        try:
            download(url, target)
        except Exception as exc:  # noqa: BLE001 — перебираем зеркала
            errors.append(f"{url}: {exc}")
            continue
        return url
    raise RuntimeError("Ни одно зеркало не отдало архив:\n  " + "\n  ".join(errors))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def latest_version() -> str:
    with https_open(f"{BASE_URL}/ver.txt", timeout=60) as response:
        value = response.read(33)
        if len(value) > 32:
            raise RuntimeError("Ответ с версией ExifTool превышает допустимый размер")
        return valid_version(value.decode("ascii").strip())


#: Имена, по которым каталог узнаётся как прежняя установка: исполняемый файл
#: Windows-сборки и каталог библиотек рядом с ним. Голое `exiftool` сюда не
#: входит — так называется и каталог-родитель установки (`data/tools`).
INSTALL_MARKERS = ("exiftool.exe", "exiftool_files")


def is_replaceable(destination: Path) -> bool:
    """Каталог можно стереть целиком: он пуст или в нём прежний ExifTool."""
    if not destination.is_dir():
        return False
    names = {item.name.lower() for item in destination.iterdir()}
    return not names or any(marker in names for marker in INSTALL_MARKERS)


def install(archive: Path, destination: Path) -> Path:
    """Распаковывает архив и приводит `exiftool(-k).exe` к `exiftool.exe`.

    В официальной сборке исполняемый файл называется `exiftool(-k).exe`: суффикс
    `-k` заставляет окно ждать нажатия клавиши, что для пакетного режима
    неприемлемо. Переименование — штатная процедура из документации ExifTool.

    Прежний каталог удаляется, только если это прежняя установка ExifTool или
    пустой каталог. `--dest` приходит из командной строки, и `rmtree` по нему
    без проверки превращал опечатку (`--dest ~`, корень проекта) в рекурсивное
    удаление чужого дерева (ревью 2026-10-26).
    """
    if destination.exists():
        if not is_replaceable(destination):
            raise RuntimeError(
                f"{destination} существует и не похож на установку ExifTool "
                "(нет exiftool.exe и exiftool_files). Удалять его "
                "скрипт не будет: укажите пустой каталог или удалите этот сами.")
        shutil.rmtree(destination)
    destination.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as workdir:
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(workdir)
        roots = [p for p in Path(workdir).iterdir() if p.is_dir()]
        source = roots[0] if len(roots) == 1 else Path(workdir)
        for item in source.iterdir():
            target = destination / item.name
            if item.is_dir():
                shutil.copytree(item, target)
            else:
                shutil.copy2(item, target)

    exe = destination / "exiftool.exe"
    if not exe.is_file():
        candidates = sorted(destination.glob("exiftool*.exe"))
        if not candidates:
            raise RuntimeError(f"В архиве нет exiftool*.exe: {destination}")
        candidates[0].rename(exe)
    return exe


def main() -> int:
    parser = argparse.ArgumentParser(description="Загрузка ExifTool для Windows")
    parser.add_argument("--version", default=None,
                        help="версия; по умолчанию — текущая с exiftool.org")
    parser.add_argument("--expect-sha256", default=None,
                        help="ожидаемая контрольная сумма zip-архива")
    parser.add_argument("--dest", default=None,
                        help="каталог установки (по умолчанию data/tools/exiftool)")
    parser.add_argument("--print-only", action="store_true",
                        help="скачать, показать версию и хеш, не устанавливать")
    args = parser.parse_args()

    project_root = Path(__file__).resolve().parent.parent
    destination = Path(args.dest) if args.dest else project_root / "data" / "tools" / "exiftool"

    if destination.exists() and not args.print_only and not is_replaceable(destination):
        # До скачивания, а не после: отказ ниже, в `install`, стоил бы загрузки.
        print(f"Отказ: {destination} существует и не похож на установку ExifTool. "
              "Укажите пустой каталог в --dest или удалите этот сами.",
              file=sys.stderr)
        return 4

    version = valid_version(args.version) if args.version is not None else latest_version()
    print(f"Версия: {version}")

    with tempfile.TemporaryDirectory() as workdir:
        archive = Path(workdir) / f"exiftool-{version}_64.zip"
        used = download_any(sources(version), archive)
        print(f"Источник: {used}")
        digest = sha256(archive)
        print(f"SHA-256: {digest}")
        print(f"Размер: {archive.stat().st_size / 1024 / 1024:.1f} МБ")

        if args.print_only:
            print("\nЗапись в README.md и повторный запуск с "
                  f"--version {version} --expect-sha256 {digest}")
            return 0

        if not args.expect_sha256:
            print("\nОтказ: не задан --expect-sha256. Зафиксируйте версию и сумму "
                  "в README.md и повторите:\n"
                  f"    python scripts/fetch_exiftool.py --version {version} "
                  f"--expect-sha256 {digest}", file=sys.stderr)
            return 2

        if digest.lower() != args.expect_sha256.lower():
            print(f"\nОтказ: контрольная сумма не совпала.\n"
                  f"  ожидалась: {args.expect_sha256}\n"
                  f"  получена:  {digest}", file=sys.stderr)
            return 3

        exe = install(archive, destination)

    print(f"Установлено: {exe}")
    print("Проверка: photoorg doctor")
    return 0


if __name__ == "__main__":
    sys.exit(main())
