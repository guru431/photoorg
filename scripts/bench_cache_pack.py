r"""Замер: пофайловый кэш против упакованного, на реальной шаре.

Идея упаковки производных (`IDEAS.md`) держится на одном предположении:
создание и обход десятков тысяч мелких файлов на SMB стоит несопоставимо
дороже последовательного чтения, и потому 160 тысяч объектов кэша выгоднее
хранить в контейнерах по одному-два гигабайта. Предположение правдоподобное, но
переход на контейнеры — это новый формат хранения биометрии, обратная
совместимость и своя очистка. Делать его «потому что должно быть быстрее»
нельзя: в записи идеи прямо сказано — только при измеримом выигрыше.

Скрипт этот выигрыш и измеряет, на том самом носителе и на тех самых объектах:

* **сборка** — записать N объектов пофайлово и одним контейнером;
* **случайная выдача** — прочитать сотню объектов в случайном порядке, как это
  делает страница с сеткой лиц;
* **очистка** — удалить всё, что записано.

Оригинальный кэш только читается. Всё, что скрипт пишет, лежит в отдельном
временном каталоге и удаляется им же — в том числе потому, что удаление и есть
одна из измеряемых операций.

    .venv\Scripts\python scripts\bench_cache_pack.py --count 10000

Без `--root` берётся кэш миниатюр из `config.toml`. `--work` задаёт, где
проводить замер: по умолчанию рядом с кэшем, то есть на том же томе — мерить
запись на локальном диске и переносить вывод на шару бессмысленно.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from photoorg import db, paths  # noqa: E402
from photoorg.config import load  # noqa: E402
from photoorg.media import cache as cache_mod  # noqa: E402

#: Сколько объектов читается в случайном порядке. Сотня — это сетка лиц одной
#: страницы; именно она и есть та операция, ради которой упаковка затевается.
RANDOM_READS = 100


def collect(root: Path, limit: int) -> tuple[list[Path], float]:
    """Реальные объекты кэша. Обход тоже замеряется: он часть сравнения."""
    found: list[Path] = []
    started = time.perf_counter()
    for path in Path(paths.extended(str(root))).rglob("*.jpg"):
        found.append(path)
        if len(found) >= limit:
            break
    return found, round(time.perf_counter() - started, 2)


def build_loose(sources: list[Path], target: Path) -> tuple[float, int]:
    """Пофайловая раскладка: тот же приём, что и в рабочем кэше."""
    target.mkdir(parents=True, exist_ok=True)
    total = 0
    started = time.perf_counter()
    for number, path in enumerate(sources):
        data = path.read_bytes()
        key = f"{number % 256:02x}/{number:08d}.jpg"
        cache_mod.write(target, key, data)
        total += len(data)
    return round(time.perf_counter() - started, 2), total


def build_pack(sources: list[Path], container: Path,
               index: Path) -> tuple[float, int]:
    """Контейнер плюс локальный индекс `ключ → смещение, длина`."""
    container.parent.mkdir(parents=True, exist_ok=True)
    index.parent.mkdir(parents=True, exist_ok=True)
    index.unlink(missing_ok=True)
    entries = []
    offset = 0
    started = time.perf_counter()
    with open(paths.extended(str(container)), "wb") as out:
        for number, path in enumerate(sources):
            data = path.read_bytes()
            out.write(data)
            entries.append((f"{number:08d}", offset, len(data)))
            offset += len(data)
    conn = sqlite3.connect(index)
    try:
        conn.execute("CREATE TABLE objects (key TEXT PRIMARY KEY, "
                     "offset INTEGER NOT NULL, length INTEGER NOT NULL)")
        conn.executemany("INSERT INTO objects VALUES (?,?,?)", entries)
        conn.commit()
    finally:
        conn.close()
    return round(time.perf_counter() - started, 2), offset


def read_loose(target: Path, numbers: list[int]) -> float:
    started = time.perf_counter()
    for number in numbers:
        key = f"{number % 256:02x}/{number:08d}.jpg"
        with open(cache_mod.path_for(target, key), "rb") as handle:
            handle.read()
    return round(time.perf_counter() - started, 3)


def read_pack(container: Path, index: Path, numbers: list[int]) -> float:
    conn = sqlite3.connect(db.file_uri(index, "mode=ro"), uri=True)
    started = time.perf_counter()
    with open(paths.extended(str(container)), "rb") as handle:
        for number in numbers:
            row = conn.execute(
                "SELECT offset, length FROM objects WHERE key = ?",
                (f"{number:08d}",)).fetchone()
            handle.seek(row[0])
            handle.read(row[1])
    elapsed = round(time.perf_counter() - started, 3)
    conn.close()
    return elapsed


def drop(path: Path) -> float:
    started = time.perf_counter()
    if path.is_dir():
        shutil.rmtree(paths.extended(str(path)), ignore_errors=True)
    else:
        try:
            os.remove(paths.extended(str(path)))
        except OSError:
            pass
    return round(time.perf_counter() - started, 2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("--root", default=None,
                        help="каталог кэша (по умолчанию миниатюры из config.toml)")
    parser.add_argument("--work", default=None,
                        help="где проводить замер (по умолчанию рядом с кэшем)")
    parser.add_argument("--count", type=int, default=10000)
    parser.add_argument("--seed", type=int, default=20260807)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    config = load(Path(args.config))
    root = Path(args.root) if args.root else cache_mod.thumbnails_root(
        config.storage.cache)
    work = Path(args.work) if args.work else Path(root).parent / "bench-pack"
    # Индекс всегда локальный: SQLite на CIFS теряет блокировки и повреждается,
    # и замер, сделанный на повреждаемой базе, не измерил бы ничего.
    index = config.storage.root / "bench-pack-index.sqlite3"

    sources, walk_s = collect(root, args.count)
    if not sources:
        print(f"В {root} нет объектов кэша", file=sys.stderr)
        return 1
    print(f"Объектов: {len(sources)}, обход занял {walk_s} с")
    print(f"Замер идёт в {work}")

    loose = work / "loose"
    container = work / "pack.bin"

    loose_build, total_bytes = build_loose(sources, loose)
    pack_build, packed_bytes = build_pack(sources, container, index)

    random.seed(args.seed)
    numbers = [random.randrange(len(sources)) for _ in range(RANDOM_READS)]
    loose_read = read_loose(loose, numbers)
    pack_read = read_pack(container, index, numbers)

    loose_drop = drop(loose)
    pack_drop = drop(container)
    index.unlink(missing_ok=True)
    drop(work)

    result = {
        "objects": len(sources),
        "bytes": total_bytes,
        "packed_bytes": packed_bytes,
        "walk_s": walk_s,
        "build_loose_s": loose_build,
        "build_pack_s": pack_build,
        "read_loose_s": loose_read,
        "read_pack_s": pack_read,
        "drop_loose_s": loose_drop,
        "drop_pack_s": pack_drop,
        "random_reads": RANDOM_READS,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    def line(name: str, loose_value: float, pack_value: float, unit: str) -> None:
        # Отношение печатается рядом: «12.4 против 3.1» без него читается как
        # «примерно вдвое», а это вчетверо.
        ratio = (loose_value / pack_value) if pack_value else float("inf")
        print(f"  {name:<24} loose {loose_value:>9.2f} {unit}   "
              f"pack {pack_value:>9.2f} {unit}   выигрыш ×{ratio:.1f}")

    print(f"\nОбъём: {total_bytes / 1048576:.1f} МБ")
    line("сборка", loose_build, pack_build, "с")
    line(f"случайное чтение ({RANDOM_READS})", loose_read, pack_read, "с")
    line("очистка", loose_drop, pack_drop, "с")
    print("\nОдин объект при сборке: "
          f"loose {loose_build / len(sources) * 1000:.1f} мс, "
          f"pack {pack_build / len(sources) * 1000:.1f} мс")
    return 0


if __name__ == "__main__":
    sys.exit(main())
