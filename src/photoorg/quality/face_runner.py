r"""Оркестрация этапа 4в: резкость по областям лиц и уточнённая оценка.

Проход дешёвый: рамки уже найдены этапом 6, пиксели берутся из превью 1024 px —
тех же, что читал этап 4a, — и никакого инференса здесь нет. Поэтому этап
считается по всему архиву за минуты, а не за часы.

Кадры без лиц не обрабатываются вовсе: уточнять нечем, и их итоговой оценкой
остаётся оценка 4a. Кадр, у которого все рамки мельче порога замера, строку всё
же получает — с `measured = 0` и пустой оценкой: «мы посмотрели и мерить было
нечего» отличается от «не смотрели», и это различие видно в счётчиках.
"""

from __future__ import annotations

import io
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np

from .. import __version__, db, dependencies
from .. import logging as applog
from ..config import Config
from ..media import cache, decode
from ..scanner import Walker
from ..scanner.content import MAX_IN_MEMORY_BYTES, read_all
from ..scanner.runner import record_error, utcnow
from . import faceaware
from . import features as feat
from .runner import SOURCE_ORIGINAL, SOURCE_PREVIEW

STAGE = "quality-faces"
BLOCK_SIZE = 200

log = applog.get("quality")


@dataclass
class FaceQualityCounters:
    pending: int = 0
    analyzed: int = 0
    faces: int = 0
    measured: int = 0
    without_measurable: int = 0
    from_preview: int = 0
    from_original: int = 0
    skipped_permanent: int = 0
    errors: int = 0
    scored: int = 0
    dropped: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return {key: value for key, value in self.__dict__.items()}


@dataclass
class FaceQualityResult:
    run_id: int
    status: str
    counters: FaceQualityCounters


# Кадры, у которых есть хотя бы одна рамка. `faces_run_id` — прогон детектора, по
# которому рамки посчитаны: новая детекция обесценивает прежний замер, потому что
# рамки сдвинулись.
PENDING_QUERY = """
SELECT f.id, f.rel_path, f.size, md.cache_key, md.preview_state,
       MAX(d.analysis_run_id) AS faces_run_id, COUNT(d.id) AS faces,
       qf.faces_run_id AS done_faces_run, r.model_name AS done_version,
       EXISTS (SELECT 1 FROM file_errors e WHERE e.media_id = f.id
               AND e.stage = 'quality-faces' AND e.transient = 0
               AND e.resolved_at IS NULL) AS permanent_error
FROM media_files f
JOIN face_detections d ON d.media_id = f.id
LEFT JOIN media_derivatives md ON md.media_id = f.id
LEFT JOIN quality_face_results qf ON qf.media_id = f.id
LEFT JOIN analysis_runs r ON r.id = qf.analysis_run_id
WHERE f.state = 'indexed'
GROUP BY f.id
ORDER BY f.id
"""


def open_run(conn, *, params: dict) -> int:
    conn.execute(
        "UPDATE analysis_runs SET status = 'interrupted', finished_at = ? "
        "WHERE stage = ? AND status = 'running'", (utcnow(), STAGE))
    cursor = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, model_name, params_json, "
        "started_at, status) VALUES (?, ?, ?, ?, ?, 'running')",
        (STAGE, __version__, faceaware.FACE_FEATURES_VERSION,
         json.dumps(params, ensure_ascii=False), utcnow()))
    return int(cursor.lastrowid)


def gray_of(data: bytes, *, side: int = feat.ANALYSIS_SIDE) -> np.ndarray:
    """Байты JPEG → полутоновый кадр, ориентированный по EXIF.

    Ориентация здесь обязательна, в отличие от этапа 4a: рамки лиц нормализованы
    к **повёрнутому** кадру, и на неповёрнутом оригинале они указывали бы мимо.
    Превью этапа 3 уже повёрнуто, и для него шаг ничего не меняет.
    """
    from PIL import Image, ImageOps  # noqa: PLC0415

    decode.configure()
    with Image.open(io.BytesIO(data)) as image:
        image.draft("L", (side, side))
        image.load()
        frame = (ImageOps.exif_transpose(image) or image).convert("L")
        if max(frame.size) > side:
            frame.thumbnail((side, side), Image.Resampling.LANCZOS)
        return np.asarray(frame, dtype=np.float32)


class FaceAnalyzer:
    def __init__(self, config: Config, conn, *, progress=None) -> None:
        self.config = config
        self.conn = conn
        self.progress = progress
        self.counters = FaceQualityCounters()
        self.walker = Walker(config.archive.path)
        self.previews = config.storage.previews

    # -- выбор работы --------------------------------------------------------

    def pending(self, *, restart: bool) -> list[dict]:
        items = []
        for row in self.conn.execute(PENDING_QUERY):
            if row["permanent_error"] and not restart:
                self.counters.skipped_permanent += 1
                continue
            current = (row["done_version"] == faceaware.FACE_FEATURES_VERSION
                       and row["done_faces_run"] == row["faces_run_id"])
            if current and not restart:
                continue
            items.append(dict(row))
        return items

    def boxes_of(self, media_id: int) -> list[tuple[float, float, float, float]]:
        return [(row["bbox_x"], row["bbox_y"], row["bbox_w"], row["bbox_h"])
                for row in self.conn.execute(
                    "SELECT bbox_x, bbox_y, bbox_w, bbox_h FROM face_detections "
                    "WHERE media_id = ? ORDER BY ordinal", (media_id,))]

    # -- один кадр -----------------------------------------------------------

    def _analyze_one(self, item: dict) -> dict:
        data = None
        source = SOURCE_PREVIEW
        if item["cache_key"] and item["preview_state"] == "done" and self.previews:
            try:
                with open(cache.path_for(self.previews, item["cache_key"]), "rb") as handle:
                    data = handle.read()
            except OSError:
                data = None

        if data is None:
            if item["size"] and item["size"] > MAX_IN_MEMORY_BYTES:
                raise decode.MemoryBudgetExceeded(
                    f"файл {item['size'] / 1024 / 1024:.0f} МБ — читать в память "
                    "целиком не будем")
            data = read_all(self.walker.absolute(item["rel_path"]))
            source = SOURCE_ORIGINAL

        values = faceaware.compute(gray_of(data), item["boxes"])
        return {"media_id": item["id"], "source": source,
                "faces_run_id": item["faces_run_id"], **values.as_dict()}

    def _block(self, pool: ThreadPoolExecutor, block: list[dict]) -> list:
        def work(item):
            try:
                return self._analyze_one(item)
            except Exception as exc:  # noqa: BLE001 — один кадр не рушит блок
                return item["id"], item["rel_path"], exc

        return list(pool.map(work, block))

    def _store(self, run_id: int, results: list) -> None:
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            for outcome in results:
                if not isinstance(outcome, dict):
                    media_id, rel_path, exc = outcome
                    record_error(conn, media_id=media_id, run_id=None,
                                 rel_path=rel_path, stage=STAGE,
                                 classified=_classify(exc))
                    self.counters.errors += 1
                    continue

                conn.execute(
                    "INSERT INTO quality_face_results (media_id, analysis_run_id, "
                    "faces_run_id, faces, measured_faces, "
                    "main_face_energy, main_face_reblur, main_face_px, faces_energy, "
                    "background_energy, face_bg_ratio, score, analysis_side, source, "
                    "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?) "
                    "ON CONFLICT(media_id) DO UPDATE SET "
                    "analysis_run_id=excluded.analysis_run_id, "
                    "faces_run_id=excluded.faces_run_id, faces=excluded.faces, "
                    "measured_faces=excluded.measured_faces, "
                    "main_face_energy=excluded.main_face_energy, "
                    "main_face_reblur=excluded.main_face_reblur, "
                    "main_face_px=excluded.main_face_px, "
                    "faces_energy=excluded.faces_energy, "
                    "background_energy=excluded.background_energy, "
                    "face_bg_ratio=excluded.face_bg_ratio, score=NULL, "
                    "analysis_side=excluded.analysis_side, source=excluded.source, "
                    "updated_at=excluded.updated_at",
                    (outcome["media_id"], run_id, outcome["faces_run_id"],
                     outcome["faces"], outcome["measured"],
                     outcome["main_face_energy"], outcome["main_face_reblur"],
                     outcome["main_face_px"], outcome["faces_energy"],
                     outcome["background_energy"], outcome["face_bg_ratio"],
                     outcome["analysis_side"], outcome["source"], utcnow()))
                conn.execute("UPDATE file_errors SET resolved_at = ? WHERE media_id = ? "
                             "AND stage = ? AND resolved_at IS NULL",
                             (utcnow(), outcome["media_id"], STAGE))

                self.counters.analyzed += 1
                self.counters.faces += outcome["faces"]
                self.counters.measured += outcome["measured"]
                if not outcome["measured"]:
                    self.counters.without_measurable += 1
                if outcome["source"] == SOURCE_PREVIEW:
                    self.counters.from_preview += 1
                else:
                    self.counters.from_original += 1
            conn.commit()
        except BaseException:
            # Не `Exception`: Ctrl+C шёл мимо отката, и `finally` в `run()`
            # коммитил блок вместе со статусом прогона — в том числе кадр, у
            # которого замер записан, а его ошибка ещё не закрыта. Очередь такой
            # кадр не возвращает (замер актуален), и ошибка оставалась открытой
            # у исправного кадра; постоянная после новой детекции выводила бы
            # его из очереди при устаревшем замере (тот же рисунок, что в
            # quality/runner.py::_store).
            conn.rollback()
            raise

    # -- проход --------------------------------------------------------------

    def run(self, *, restart: bool = False) -> FaceQualityResult:
        started = time.perf_counter()
        conn = self.conn
        run_id = open_run(conn, params={"features": faceaware.FACE_FEATURES_VERSION,
                                        "side": feat.ANALYSIS_SIDE,
                                        "min_face_px": faceaware.MIN_FACE_PX,
                                        "face_share": faceaware.FACE_SHARE})
        conn.commit()

        status = "completed"
        try:
            # Уборка и очередь — под `finally`, как у детекции лиц: отказ здесь
            # оставлял закоммиченную строку прогона `running`
            # (FINDINGS, 2026-09-26).
            self.counters.dropped = drop_orphaned(conn)
            items = self.pending(restart=restart)
            for item in items:
                item["boxes"] = self.boxes_of(item["id"])
            self.counters.pending = len(items)
            applog.event(log, logging.INFO, "quality faces started", run_id=run_id,
                         pending=len(items),
                         features=faceaware.FACE_FEATURES_VERSION)
            total, done = len(items), 0
            if items:
                with ThreadPoolExecutor(
                        max_workers=self.config.processing.io_workers) as pool:
                    for start in range(0, total, BLOCK_SIZE):
                        block = items[start:start + BLOCK_SIZE]
                        self._store(run_id, self._block(pool, block))
                        done += len(block)
                        if self.progress:
                            self.progress(done, total)
            self.counters.scored = rescore(conn)
            if not self.counters.errors:
                dependencies.stamp(conn, STAGE, run_id=run_id)
        except KeyboardInterrupt:
            status = "interrupted"
            raise
        except Exception:
            status = "failed"
            raise
        finally:
            self.counters.seconds = round(time.perf_counter() - started, 1)
            conn.execute("UPDATE analysis_runs SET status = ?, finished_at = ? "
                         "WHERE id = ?", (status, utcnow(), run_id))
            conn.commit()
            db.checkpoint(conn)

        applog.event(log, logging.INFO, "quality faces finished", run_id=run_id,
                     status=status, **self.counters.as_dict())
        return FaceQualityResult(run_id=run_id, status=status, counters=self.counters)


def drop_orphaned(conn) -> int:
    """Снимает уточнение с кадров, у которых не осталось ни одной рамки.

    Строка `quality_face_results` описывает резкость областей лиц конкретного
    прогона детекции. Когда рамок больше нет, описывать нечего — но очередь
    этапа такой кадр не видит (она построена внутренним JOIN с
    `face_detections`), а действующая резкость берётся `COALESCE(qf.score,
    q.score)`. Устаревшее уточнение перекрывало честную оценку 4a навсегда, что
    прямо противоречит шапке этого модуля (FINDINGS, 2026-08-09). Удаление
    симметрично тому, как `faces detect` пересоздаёт детекции целиком.
    """
    removed = conn.execute(
        "DELETE FROM quality_face_results WHERE NOT EXISTS ("
        "  SELECT 1 FROM face_detections d "
        "  WHERE d.media_id = quality_face_results.media_id)").rowcount
    conn.commit()
    return removed


def rescore(conn) -> int:
    """Пересчитывает уточнённую оценку по всем сохранённым face-признакам.

    Вызывается и отсюда, и из `rescore` этапа 4a: уточнение — надстройка над
    оценкой кадра, и после её пересчёта прежние уточнённые числа относятся к
    другому основанию.
    """
    rows = [dict(row) for row in conn.execute(
        "SELECT qf.media_id, qf.main_face_energy, qf.main_face_reblur, q.score "
        "FROM quality_face_results qf "
        "LEFT JOIN quality_results q ON q.media_id = qf.media_id "
        "ORDER BY qf.media_id")]
    if not rows:
        return 0
    values = faceaware.refine(rows)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany("UPDATE quality_face_results SET score = ? WHERE media_id = ?",
                         [(score, row["media_id"])
                          for score, row in zip(values, rows)])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return len(rows)


def _classify(exc: BaseException):
    from ..media.runner import classify  # noqa: PLC0415 — общая таблица категорий

    return classify(exc)


def analyze_faces(config: Config, conn, *, restart: bool = False,
                  progress=None) -> FaceQualityResult:
    return FaceAnalyzer(config, conn, progress=progress).run(restart=restart)


# --- отчёт ------------------------------------------------------------------

def write_report(config: Config, conn, result: FaceQualityResult) -> Path:
    counters = result.counters
    totals = conn.execute(
        "SELECT COUNT(*) AS frames, SUM(measured_faces) AS measured, "
        "AVG(face_bg_ratio) AS ratio, "
        "SUM(face_bg_ratio >= 2.0) AS bokeh_like, "
        "SUM(face_bg_ratio < 0.5) AS soft_face FROM quality_face_results").fetchone()
    moved = list(conn.execute(
        "SELECT f.rel_path, q.score AS frame_score, qf.score AS refined, "
        "qf.face_bg_ratio FROM quality_face_results qf "
        "JOIN media_files f ON f.id = qf.media_id "
        "JOIN quality_results q ON q.media_id = qf.media_id "
        "WHERE qf.score IS NOT NULL AND q.score IS NOT NULL "
        "ORDER BY qf.score - q.score DESC LIMIT 10"))
    dropped = list(conn.execute(
        "SELECT f.rel_path, q.score AS frame_score, qf.score AS refined, "
        "qf.face_bg_ratio FROM quality_face_results qf "
        "JOIN media_files f ON f.id = qf.media_id "
        "JOIN quality_results q ON q.media_id = qf.media_id "
        "WHERE qf.score IS NOT NULL AND q.score IS NOT NULL "
        "ORDER BY qf.score - q.score LIMIT 10"))

    lines = [
        f"# Резкость лиц, прогон #{result.run_id} — "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        f"Версия признаков: **{faceaware.FACE_FEATURES_VERSION}**, сторона анализа "
        f"{feat.ANALYSIS_SIDE} px, минимальная рамка {faceaware.MIN_FACE_PX:.0f} px, "
        f"доля уточнения {faceaware.FACE_SHARE}  ",
        f"Статус: **{result.status}**, длительность {counters.seconds} с",
        "",
        "## Счётчики прогона", "", "| Величина | Значение |", "|---|---|",
    ]
    lines += [f"| {name} | {value} |" for name, value in counters.as_dict().items()]

    lines += ["", "## Кадры с лицами", "", "| Величина | Значение |", "|---|---|",
              f"| кадров с рамками | {totals['frames'] or 0} |",
              f"| лиц измерено | {totals['measured'] or 0} |",
              f"| среднее отношение «лицо / фон» | {(totals['ratio'] or 0):.2f} |",
              f"| отношение ≥ 2 (похоже на боке) | {totals['bokeh_like'] or 0} |",
              f"| отношение < 0.5 (лицо мягче фона) | {totals['soft_face'] or 0} |"]

    lines += ["", "## Больше всего поднялось после уточнения", "",
              "| Файл | 4a | 4в | лицо/фон |", "|---|---|---|---|"]
    lines += [f"| `{row['rel_path']}` | {row['frame_score']:.2f} | "
              f"{row['refined']:.2f} | {(row['face_bg_ratio'] or 0):.2f} |"
              for row in moved]

    lines += ["", "## Больше всего опустилось", "",
              "| Файл | 4a | 4в | лицо/фон |", "|---|---|---|---|"]
    lines += [f"| `{row['rel_path']}` | {row['frame_score']:.2f} | "
              f"{row['refined']:.2f} | {(row['face_bg_ratio'] or 0):.2f} |"
              for row in dropped]

    lines += ["", "---", "",
              "Отношение «лицо / фон» — измеренная величина, а не вывод «боке»: "
              "намеренно размытый фон и промах по фону по нему неразличимы. "
              "Классов резкости этап по-прежнему не выставляет, и ни один файл "
              "не удалён.",
              "", "Отчёт содержит реальные пути и в Git не попадает."]

    config.storage.reports.mkdir(parents=True, exist_ok=True)
    path = Path(config.storage.reports) / f"quality-faces-{result.run_id:04d}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path
