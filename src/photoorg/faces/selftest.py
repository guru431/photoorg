r"""Приёмка конвейера лиц: запуск, скорость, систематические пропуски (этап 5).

Этап 5 не размечает данные и не пишет лица в базу — он отвечает на три вопроса:
конвейер вообще запускается на этой машине; какова скорость на реальных кадрах;
нет ли видимых систематических пропусков. Ответы идут в
`reports/model-evaluation-<date>.md`, потому что содержат реальные пути.

Выборка **стратифицирована по десятилетиям**: кадры 2004 года и 2024-го — это
разные камеры, разрешения и способы съёмки, и средняя скорость по одному только
телефонному потоку ничего не сказала бы о плёночных сканах.
"""

from __future__ import annotations

import random
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import numpy as np

from .. import db
from ..config import Config
from ..scanner import Walker
from ..scanner.content import read_all
from .pipeline import Pipeline

# Бины размера лица из раздела «Этап 5» плана: меньше 32 px, 32–64, больше 64.
SIZE_BINS = ((0, 32), (32, 64), (64, 10 ** 6))

SAMPLE_QUERY = """
SELECT f.id, f.rel_path, f.size, mm.camera_model,
       substr(ed.effective_at, 1, 4) AS year,
       mm.width, mm.height
FROM media_files f
LEFT JOIN media_metadata mm ON mm.media_id = f.id
JOIN media_effective_dates ed ON ed.media_id = f.id
WHERE f.state = 'indexed'
"""


def _decade(year: str | None) -> str:
    """Метка группы. Одна на оба прохода выборки: основной и добор остатка.

    Добор строил метку сам и давал кадру без года «???0» вместо «без даты» —
    одна группа отчёта делилась на две (FINDINGS, 2026-09-26).
    """
    year = year or "????"
    return f"{year[:3]}0" if year.isdigit() else "без даты"


def sample(conn, *, frames: int, seed: int) -> list[dict]:
    """Кадры, распределённые по десятилетиям поровну, насколько хватает архива."""
    rows = [dict(row) for row in conn.execute(SAMPLE_QUERY)]
    by_decade: dict[str, list[dict]] = {}
    for row in rows:
        by_decade.setdefault(_decade(row["year"]), []).append(row)

    rng = random.Random(seed)
    chosen: list[dict] = []
    decades = sorted(by_decade)
    per_decade = max(1, frames // max(1, len(decades)))
    for decade in decades:
        group = by_decade[decade]
        rng.shuffle(group)
        for row in group[:per_decade]:
            chosen.append({**row, "decade": decade})

    # Остаток добираем из самых больших десятилетий, чтобы получить ровно frames.
    if len(chosen) < frames:
        rest = [row for decade in decades for row in by_decade[decade][per_decade:]]
        rng.shuffle(rest)
        for row in rest[:frames - len(chosen)]:
            chosen.append({**row, "decade": _decade(row["year"])})
    return chosen[:frames]


def measure(config: Config, conn, *, frames: int = 500, seed: int = 20260803,
            progress=None) -> dict:
    """Прогон выборки. Ничего не пишет в базу — только считает."""
    import cv2  # noqa: PLC0415

    pipeline = Pipeline(config.storage.models)
    walker = Walker(config.archive.path)
    items = sample(conn, frames=frames, seed=seed)

    sizes: Counter = Counter()
    per_decade: dict[str, dict] = {}
    empty: list[dict] = []
    read_seconds = decode_seconds = detect_seconds = embed_seconds = 0.0
    faces_total = 0
    errors: list[tuple[str, str]] = []
    pixels_total = 0

    started = time.perf_counter()
    for index, item in enumerate(items, start=1):
        try:
            began = time.perf_counter()
            data = read_all(walker.absolute(item["rel_path"]))
            read_seconds += time.perf_counter() - began

            began = time.perf_counter()
            image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
            decode_seconds += time.perf_counter() - began
            if image is None:
                errors.append((item["rel_path"], "кадр не декодировался"))
                continue
            pixels_total += image.shape[0] * image.shape[1]

            began = time.perf_counter()
            found = pipeline.detector.detect(image)
            detect_seconds += time.perf_counter() - began

            began = time.perf_counter()
            if found:
                from .embed import align  # noqa: PLC0415

                pipeline.embedder.embed([align(image, face.landmarks) for face in found])
            embed_seconds += time.perf_counter() - began
        except Exception as exc:  # noqa: BLE001 — один кадр не рушит замер
            errors.append((item["rel_path"], f"{type(exc).__name__}: {exc}"))
            continue

        faces_total += len(found)
        stats = per_decade.setdefault(item["decade"], {"frames": 0, "faces": 0})
        stats["frames"] += 1
        stats["faces"] += len(found)
        for face in found:
            for low, high in SIZE_BINS:
                if low <= face.size < high:
                    sizes[f"{low}–{high if high < 10 ** 6 else '∞'} px"] += 1
                    break
        if not found:
            empty.append(item)
        if progress:
            progress(index, len(items))

    elapsed = time.perf_counter() - started
    processed = len(items) - len(errors)
    return {
        "passport": pipeline.describe(),
        "frames": len(items),
        "processed": processed,
        "faces": faces_total,
        "seconds": round(elapsed, 1),
        "per_frame": round(elapsed / processed, 3) if processed else 0.0,
        "read_seconds": round(read_seconds, 1),
        "decode_seconds": round(decode_seconds, 1),
        "detect_seconds": round(detect_seconds, 1),
        "embed_seconds": round(embed_seconds, 1),
        "megapixels": round(pixels_total / 1e6 / processed, 1) if processed else 0.0,
        "sizes": dict(sizes),
        "per_decade": per_decade,
        "empty": empty,
        "errors": errors,
    }


def write_report(config: Config, result: dict) -> Path:
    passport = result["passport"]
    lines = [
        f"# Конвейер лиц — {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        "## Паспорт прогона",
        "",
        "| Параметр | Значение |",
        "|---|---|",
    ]
    lines += [f"| {name} | `{value}` |" for name, value in passport.items()]

    lines += ["", "## Скорость", "", "| Величина | Значение |", "|---|---|",
              f"| кадров в выборке | {result['frames']} |",
              f"| обработано | {result['processed']} |",
              f"| найдено лиц | {result['faces']} |",
              f"| среднее время на кадр | {result['per_frame']} с |",
              f"| средний размер кадра | {result['megapixels']} Мпикс |",
              f"| чтение по сети | {result['read_seconds']} с |",
              f"| декодирование | {result['decode_seconds']} с |",
              f"| детекция | {result['detect_seconds']} с |",
              f"| эмбеддинги | {result['embed_seconds']} с |",
              f"| всего | {result['seconds']} с |"]

    if result["sizes"]:
        lines += ["", "## Размеры найденных лиц", "", "| Бин | Лиц |", "|---|---|"]
        lines += [f"| {name} | {count} |" for name, count in sorted(result["sizes"].items())]

    lines += ["", "## По десятилетиям", "",
              "| Десятилетие | Кадров | Лиц | Лиц на кадр |", "|---|---|---|---|"]
    for decade in sorted(result["per_decade"]):
        stats = result["per_decade"][decade]
        share = stats["faces"] / stats["frames"] if stats["frames"] else 0
        lines.append(f"| {decade} | {stats['frames']} | {stats['faces']} | {share:.1f} |")

    lines += ["", "## Кадры без единого лица", "",
              f"Всего: **{len(result['empty'])}**. Список для просмотра глазами — "
              "систематические пропуски видны именно здесь (пейзажи и натюрморты "
              "в этом списке нормальны, групповые портреты — нет).", ""]
    lines += [f"- `{item['rel_path']}` ({item['decade']}, {item['camera_model'] or '—'})"
              for item in result["empty"][:60]]

    if result["errors"]:
        lines += ["", "## Ошибки", ""]
        lines += [f"- `{path}` — {message}" for path, message in result["errors"][:30]]

    lines += ["", "---", "",
              "Этап 5 ничего не пишет в базу: он фиксирует конвейер и измеряет "
              "скорость. Отчёт содержит реальные пути и в Git не попадает."]

    config.storage.reports.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    path = Path(config.storage.reports) / f"model-evaluation-{stamp}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path


def run(config: Config, *, frames: int = 500, seed: int = 20260803,
        progress=None) -> tuple[dict, Path]:
    conn = db.connect(config.storage.database, read_only=True)
    try:
        result = measure(config, conn, frames=frames, seed=seed, progress=progress)
    finally:
        conn.close()
    return result, write_report(config, result)
