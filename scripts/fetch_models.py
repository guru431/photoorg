#!/usr/bin/env python3
r"""Загрузка моделей лиц в data/models.

Веса моделей не входят в репозиторий (раздел 6.5 плана): фиксируются только URL,
SHA-256 и команда загрузки. Это второе и последнее место, где проект обращается
в сеть, и вызывается оно руками, а не конвейером обработки.

    python scripts/fetch_models.py --print-only     # скачать и показать хеши
    python scripts/fetch_models.py --expect-sha256 <hex архива>

Проверка SHA-256 обязательна: без `--expect-sha256` скрипт скачивает, печатает
хеш и отказывается устанавливать — чтобы зафиксированная сумма попала в
`docs/licenses.md` осознанно, а не появилась из того же скачанного файла.

**Из пакета берутся три файла из пяти.** Двумерная и трёхмерная разметка не
распаковываются вовсе: отсутствующая на диске модель не может быть случайно
вызвана. `genderage.onnx` добавлен 2026-08-07 — решение исключить возраст и пол
отменено явно (см. `docs/licenses.md`), а не обойдено.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

PACK = "buffalo_l"
PACK_URL = ("https://github.com/deepinsight/insightface/releases/download/v0.7/"
            f"{PACK}.zip")

# Детектор SCRFD-10GF и эмбеддер ArcFace ResNet50 @ WebFace600K — конвейер по
# умолчанию из раздела 6.2 плана.
WANTED = {
    "det_10g.onnx": "детектор лиц SCRFD-10GF",
    "w600k_r50.onnx": "эмбеддер ArcFace ResNet50 @ WebFace600K",
    # Добавлена 2026-08-07 по прямому решению владельца архива: очередь лиц из
    # ста тысяч карточек без единой подсказки неразбираема, и оценка возраста с
    # полом сужает список кандидатов. Оценка остаётся оценкой — она сортирует
    # варианты, а не удаляет их.
    "genderage.onnx": "оценка возраста и пола (этап 6в)",
}

# Файлы пакета, которые сознательно не устанавливаются.
REFUSED = {
    "2d106det.onnx": "разметка 106 точек — не нужна: выравнивание идёт по 5 точкам",
    "1k3d68.onnx": "трёхмерная разметка — не нужна первой версии",
}

USER_AGENT = "photoorg/0.1 (local photo archive indexer)"
ZIP_MAGIC = b"PK\x03\x04"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(url: str, target: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=600) as response:
        if response.status != 200:
            raise RuntimeError(f"{url} вернул HTTP {response.status}")
        with open(target, "wb") as handle:
            shutil.copyfileobj(response, handle)
    with open(target, "rb") as handle:
        if handle.read(4) != ZIP_MAGIC:
            raise RuntimeError(f"{url} вернул не zip-архив")


def extract(archive: Path, models_dir: Path) -> dict[str, str]:
    """Распаковывает только нужные модели. Возвращает их SHA-256."""
    models_dir.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    with zipfile.ZipFile(archive) as pack:
        names = {Path(item).name: item for item in pack.namelist()
                 if not item.endswith("/")}
        missing = set(WANTED) - set(names)
        if missing:
            raise RuntimeError(f"в пакете нет файлов: {', '.join(sorted(missing))}")

        for name in WANTED:
            source = names[name]
            target = models_dir / name
            temporary = target.with_suffix(target.suffix + ".tmp")
            with pack.open(source) as handle, open(temporary, "wb") as out:
                shutil.copyfileobj(handle, out)
            temporary.replace(target)
            hashes[name] = sha256_of(target)
    return hashes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Загрузка моделей лиц в data/models")
    parser.add_argument("--expect-sha256", default=None,
                        help="контрольная сумма архива из docs/licenses.md")
    parser.add_argument("--print-only", action="store_true",
                        help="скачать, показать хеш и ничего не устанавливать")
    parser.add_argument("--models-dir", default=None,
                        help="каталог назначения (по умолчанию data/models)")
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parent.parent
    models_dir = Path(args.models_dir) if args.models_dir else root / "data" / "models"

    print(f"Источник: {PACK_URL}")
    print("Ставятся только: " + ", ".join(f"{name} ({what})"
                                          for name, what in WANTED.items()))
    print("Не ставятся: " + "; ".join(f"{name} — {why}"
                                      for name, why in REFUSED.items()))

    with tempfile.TemporaryDirectory(prefix="photoorg-models-") as tmp:
        archive = Path(tmp) / f"{PACK}.zip"
        print("Загрузка…")
        try:
            download(PACK_URL, archive)
        except Exception as exc:  # noqa: BLE001 — сообщение важнее трассировки
            print(f"Отказ: {exc}", file=sys.stderr)
            return 1

        digest = sha256_of(archive)
        size = archive.stat().st_size
        print(f"Архив: {size / 1024 / 1024:.1f} МБ")
        print(f"SHA-256 архива: {digest}")

        if args.print_only:
            print("\n--print-only: ничего не установлено. Зафиксируйте сумму в "
                  "docs/licenses.md и повторите с --expect-sha256.")
            return 0

        if not args.expect_sha256:
            print("\nОтказ: не задан --expect-sha256. Проверьте сумму выше по "
                  "docs/licenses.md и повторите с ней.", file=sys.stderr)
            return 2

        if args.expect_sha256.strip().lower() != digest:
            print(f"\nОтказ: сумма не совпала.\n  ожидалось {args.expect_sha256}\n"
                  f"  получено  {digest}", file=sys.stderr)
            return 3

        hashes = extract(archive, models_dir)

    print(f"\nУстановлено в {models_dir}:")
    for name, value in hashes.items():
        print(f"  {name}  sha256:{value}")
    print("\nЗапишите эти суммы в docs/licenses.md — doctor сверяет по ним.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
