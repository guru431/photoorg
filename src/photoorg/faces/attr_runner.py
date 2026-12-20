r"""Оркестрация этапа 6в: возраст и пол по всем найденным лицам.

Пиксели берутся из **оригинала**, а не из превью, по той же причине, по которой
их берёт этап 6: превью с длинной стороной 1024 даёт медианному лицу архива
около 49 px, а вход модели — 96×96. Половина архива приезжала бы к модели
достроенной, и число на выходе описывало бы работу ресемплера, а не лицо.
Цена — повторное чтение 51.7 ГБ; инференса здесь почти нет (сеть 1.3 МБ), и
проход упирается в сеть, а не в процессор.

Строку получает каждое рассмотренное лицо, включая слишком мелкое: у него
`gender IS NULL` и записан измеренный размер рамки. «Посмотрели и мерить было
нечего» отличается от «не смотрели», и без этого различия каждый следующий
прогон заново читал бы те же кадры ради тех же отказов.
"""

from __future__ import annotations

import json
import logging
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np

from .. import __version__, db
from .. import logging as applog
from ..config import Config
from ..media import decode
from ..scanner import Walker
from ..scanner.content import MAX_IN_MEMORY_BYTES, read_all
from ..scanner.runner import record_error, utcnow
from . import attrs, models
from .runner import ANALYSIS_MAX_SIDE, frame_of

STAGE = "faces-attrs"

# Кадров в блоке. Как и в этапе 6: чтение и декодирование идут пулом, инференс —
# в главном потоке, потому что сессия ONNX Runtime одна.
BLOCK_SIZE = 16

log = applog.get("faces")


@dataclass
class AttrCounters:
    pending: int = 0
    analyzed: int = 0
    faces: int = 0
    estimated: int = 0
    too_small: int = 0
    skipped_permanent: int = 0
    errors: int = 0
    seconds: float = 0.0
    by_gender: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {key: value for key, value in self.__dict__.items()}


@dataclass
class AttrResult:
    run_id: int
    status: str
    counters: AttrCounters
    passport: dict


PENDING_QUERY = """
SELECT f.id, f.rel_path, f.size,
       COUNT(d.id) AS faces,
       SUM(CASE WHEN a.face_id IS NULL THEN 1 ELSE 0 END) AS missing,
       MIN(COALESCE(r.model_name, '')) AS oldest_version,
       MAX(COALESCE(r.model_name, '')) AS newest_version,
       EXISTS (SELECT 1 FROM file_errors e WHERE e.media_id = f.id
               AND e.stage = 'faces-attrs' AND e.transient = 0
               AND e.resolved_at IS NULL) AS permanent_error
FROM media_files f
JOIN face_detections d ON d.media_id = f.id
LEFT JOIN face_attributes a ON a.face_id = d.id
LEFT JOIN analysis_runs r ON r.id = a.analysis_run_id
WHERE f.state = 'indexed'
GROUP BY f.id
ORDER BY f.id
"""


def open_run(conn, *, passport: dict) -> int:
    conn.execute(
        "UPDATE analysis_runs SET status = 'interrupted', finished_at = ? "
        "WHERE stage = ? AND status = 'running'", (utcnow(), STAGE))
    cursor = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, model_name, model_sha256, "
        "execution_provider, params_json, started_at, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'running')",
        (STAGE, __version__, attrs.ATTRS_VERSION, passport.get("attrs_sha256"),
         passport.get("provider"), json.dumps(passport, ensure_ascii=False),
         utcnow()))
    return int(cursor.lastrowid)


class AttrAnalyzer:
    def __init__(self, config: Config, conn, *, progress=None,
                 verify_models: bool = True) -> None:
        self.config = config
        self.conn = conn
        self.progress = progress
        self.counters = AttrCounters()
        self.walker = Walker(config.archive.path)
        self.estimator = attrs.Estimator(models.load(
            config.storage.models, models.GENDERAGE_FILE, verify=verify_models))

    # -- выбор работы --------------------------------------------------------

    def pending(self, *, restart: bool, limit: int | None = None) -> list[dict]:
        current = attrs.ATTRS_VERSION
        items = []
        for row in self.conn.execute(PENDING_QUERY):
            if row["permanent_error"] and not restart:
                self.counters.skipped_permanent += 1
                continue
            done = (not row["missing"] and row["oldest_version"] == current
                    and row["newest_version"] == current)
            if done and not restart:
                continue
            items.append(dict(row))
            if limit and len(items) >= limit:
                break
        return items

    def faces_of(self, media_id: int) -> list[dict]:
        return [dict(row) for row in self.conn.execute(
            "SELECT id, landmarks, face_px FROM face_detections "
            "WHERE media_id = ? ORDER BY ordinal", (media_id,))]

    # -- один кадр -----------------------------------------------------------

    def _load(self, item: dict) -> dict:
        if item["size"] and item["size"] > MAX_IN_MEMORY_BYTES:
            raise decode.MemoryBudgetExceeded(
                f"файл {item['size'] / 1024 / 1024:.0f} МБ — читать в память "
                "целиком не будем")
        data = read_all(self.walker.absolute(item["rel_path"]))
        return {"item": item, "frame": frame_of(data)}

    def _estimate(self, media_id: int, frame) -> list[dict]:
        height, width = frame.shape[:2]
        found = []
        for face in self.faces_of(media_id):
            # Точки хранятся нормализованными к кадру анализа — так они переживают
            # смену его стороны. Модели нужны пиксели, поэтому здесь они обратно
            # умножаются на размер текущего кадра.
            points = np.asarray(json.loads(face["landmarks"]), dtype=np.float32)
            points[:, 0] *= width
            points[:, 1] *= height
            # Размер берётся из детекции, а не пересчитывается: рамка
            # нормализована, и при другой стороне кадра порог означал бы разное.
            estimate = self.estimator.estimate(
                frame, points, face_px=float(face["face_px"] or 0.0))
            found.append({"face_id": face["id"], "estimate": estimate,
                          "side": int(max(frame.shape[:2]))})
        return found

    # -- запись --------------------------------------------------------------

    def _store(self, run_id: int, outcomes: list) -> None:
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            for outcome in outcomes:
                if isinstance(outcome, tuple):
                    item, exc = outcome
                    record_error(conn, media_id=item["id"], run_id=None,
                                 rel_path=item["rel_path"], stage=STAGE,
                                 classified=_classify(exc))
                    self.counters.errors += 1
                    continue

                now = utcnow()
                for row in outcome["faces"]:
                    value = row["estimate"]
                    conn.execute(
                        "INSERT INTO face_attributes (face_id, analysis_run_id, "
                        "gender, gender_score, age, face_px, analysis_side, "
                        "updated_at) VALUES (?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(face_id) DO UPDATE SET "
                        "analysis_run_id=excluded.analysis_run_id, "
                        "gender=excluded.gender, "
                        "gender_score=excluded.gender_score, age=excluded.age, "
                        "face_px=excluded.face_px, "
                        "analysis_side=excluded.analysis_side, "
                        "updated_at=excluded.updated_at",
                        (row["face_id"], run_id, value.gender, value.gender_score,
                         value.age, value.face_px, row["side"], now))
                    self.counters.faces += 1
                    if value.gender is None:
                        self.counters.too_small += 1
                        continue
                    self.counters.estimated += 1
                    self.counters.by_gender[value.gender] = (
                        self.counters.by_gender.get(value.gender, 0) + 1)
                conn.execute("UPDATE file_errors SET resolved_at = ? WHERE media_id = ? "
                             "AND stage = ? AND resolved_at IS NULL",
                             (now, outcome["item"]["id"], STAGE))
                self.counters.analyzed += 1
            conn.commit()
        except BaseException:
            # Не `Exception`: Ctrl+C шёл мимо отката, и `finally` в `run()`
            # коммитил блок вместе со статусом прогона. Кадр с частью лиц
            # очередь возьмёт снова, а кадр, у которого лица записаны, но ошибка
            # ещё не закрыта, — нет: он выполнен, и строка ошибки оставалась
            # открытой у исправного кадра; постоянная при смене версии оценки
            # выводила бы его из очереди (тот же рисунок, что в
            # quality/runner.py::_store).
            conn.rollback()
            raise

    # -- цикл ----------------------------------------------------------------

    def run(self, *, restart: bool = False, limit: int | None = None) -> AttrResult:
        started = time.perf_counter()
        conn = self.conn
        passport = {**self.estimator.describe(),
                    "analysis_max_side": ANALYSIS_MAX_SIDE}
        run_id = open_run(conn, passport=passport)
        conn.commit()

        status = "completed"
        try:
            # Очередь — под `finally`, как у детекции: отказ выбора оставлял
            # закоммиченную строку прогона `running` (FINDINGS, 2026-09-26).
            items = self.pending(restart=restart, limit=limit)
            self.counters.pending = len(items)
            applog.event(log, logging.INFO, "face attrs started", run_id=run_id,
                         pending=len(items), version=attrs.ATTRS_VERSION)
            total, done = len(items), 0
            if items:
                with ThreadPoolExecutor(
                        max_workers=self.config.processing.io_workers) as pool:
                    for start in range(0, total, BLOCK_SIZE):
                        block = items[start:start + BLOCK_SIZE]
                        self._store(run_id, self._process(pool, block))
                        done += len(block)
                        if self.progress:
                            self.progress(done, total)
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

        applog.event(log, logging.INFO, "face attrs finished", run_id=run_id,
                     status=status, **self.counters.as_dict())
        return AttrResult(run_id=run_id, status=status, counters=self.counters,
                          passport=passport)

    def _process(self, pool: ThreadPoolExecutor, block: list[dict]) -> list:
        def load(item):
            try:
                return self._load(item)
            except Exception as exc:  # noqa: BLE001 — один кадр не рушит блок
                return (item, exc)

        outcomes = []
        for loaded in pool.map(load, block):
            if isinstance(loaded, tuple):
                outcomes.append(loaded)
                continue
            try:
                found = self._estimate(loaded["item"]["id"], loaded["frame"])
            except Exception as exc:  # noqa: BLE001
                outcomes.append((loaded["item"], exc))
                continue
            outcomes.append({"item": loaded["item"], "faces": found})
        return outcomes


def _classify(exc: BaseException):
    from ..media.runner import classify  # noqa: PLC0415 — общая таблица категорий

    return classify(exc)


def estimate_attributes(config: Config, conn, *, restart: bool = False,
                        limit: int | None = None, progress=None,
                        verify_models: bool = True) -> AttrResult:
    return AttrAnalyzer(config, conn, progress=progress,
                        verify_models=verify_models).run(restart=restart, limit=limit)


# --- проверка по известным годам рождения ------------------------------------

def accuracy(conn) -> dict:
    """Насколько оценка совпадает с известным возрастом подтверждённых лиц.

    Единственная возможная здесь проверка: у подтверждённых лиц человек известен,
    у части людей известен год рождения, а у кадра — год съёмки. Разность
    «оценка − настоящий возраст» на этом множестве и есть измеренная ошибка на
    **этом** архиве, а не на наборе, на котором модель обучали.

    Множество маленькое и смещённое — это его свойство, а не дефект замера, и
    отчёт обязан называть его размер рядом с числом.
    """
    rows = [dict(row) for row in conn.execute(
        "SELECT a.age, a.gender, a.face_px, p.birth_year, "
        "CAST(substr(ed.effective_at, 1, 4) AS INTEGER) AS year "
        "FROM face_attributes a "
        "JOIN face_detections d ON d.id = a.face_id "
        "JOIN face_assignments fa ON fa.face_id = a.face_id "
        "     AND fa.status = 'confirmed' "
        "JOIN people p ON p.id = fa.person_id "
        "JOIN media_effective_dates ed ON ed.media_id = d.media_id "
        "WHERE a.age IS NOT NULL AND p.birth_year IS NOT NULL")]
    usable = [row for row in rows
              if row["year"] and row["year"] >= row["birth_year"]]
    if not usable:
        return {"samples": 0}

    errors = sorted(row["age"] - (row["year"] - row["birth_year"]) for row in usable)
    absolute = sorted(abs(value) for value in errors)
    return {
        "samples": len(usable),
        # `statistics.median`, а не `errors[len // 2]`: на чётной выборке тот
        # брал верхний из двух центральных, и на двух лицах с ошибками −2 и +4
        # «медианным сдвигом» печаталось +4 (FINDINGS, 2026-09-26). Выборка
        # здесь маленькая по устройству, и чётная длина — обычный случай.
        "bias": statistics.median(errors),
        "mae": sum(absolute) / len(absolute),
        "within_5": sum(1 for value in absolute if value <= 5) / len(absolute),
        "within_10": sum(1 for value in absolute if value <= 10) / len(absolute),
    }


# --- отчёт ------------------------------------------------------------------

def write_report(config: Config, conn, result: AttrResult) -> Path:
    counters = result.counters
    totals = conn.execute(
        "SELECT COUNT(*) AS rows_total, "
        "SUM(gender IS NOT NULL) AS estimated, "
        "SUM(gender = 'male') AS male, SUM(gender = 'female') AS female, "
        "AVG(gender_score) AS confidence FROM face_attributes").fetchone()
    buckets = list(conn.execute(
        "SELECT CASE WHEN age < 3 THEN '0–2' WHEN age < 7 THEN '3–6' "
        "WHEN age < 13 THEN '7–12' WHEN age < 18 THEN '13–17' "
        "WHEN age < 30 THEN '18–29' WHEN age < 45 THEN '30–44' "
        "WHEN age < 60 THEN '45–59' ELSE '60+' END AS bucket, COUNT(*) AS n "
        "FROM face_attributes WHERE age IS NOT NULL GROUP BY bucket "
        "ORDER BY MIN(age)"))
    measured = accuracy(conn)

    lines = [
        f"# Возраст и пол, прогон #{result.run_id} — "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        f"Версия оценки: **{attrs.ATTRS_VERSION}**  ",
        f"Статус: **{result.status}**, длительность {counters.seconds} с",
        "",
        "## Паспорт прогона", "", "| Параметр | Значение |", "|---|---|",
    ]
    lines += [f"| {name} | `{value}` |" for name, value in result.passport.items()]

    lines += ["", "## Счётчики прогона", "", "| Величина | Значение |", "|---|---|"]
    lines += [f"| {name} | {value} |" for name, value in counters.as_dict().items()
              if name != "by_gender"]

    lines += ["", "## Оценки по архиву", "", "| Величина | Значение |", "|---|---|",
              f"| лиц рассмотрено | {totals['rows_total'] or 0} |",
              f"| из них с оценкой | {totals['estimated'] or 0} |",
              f"| мужчин | {totals['male'] or 0} |",
              f"| женщин | {totals['female'] or 0} |",
              f"| средняя уверенность пола | {(totals['confidence'] or 0):.3f} |"]

    lines += ["", "## Возрастные группы", "", "| Группа | Лиц |", "|---|---|"]
    lines += [f"| {row['bucket']} | {row['n']} |" for row in buckets]

    lines += ["", "## Проверка по известным годам рождения", ""]
    if not measured["samples"]:
        lines += ["Проверять не на чем: нет подтверждённых лиц, у человека которых "
                  "известен год рождения, а у кадра — год съёмки."]
    else:
        lines += [
            f"Выборка: **{measured['samples']}** подтверждённых лиц.", "",
            "| Величина | Значение |", "|---|---|",
            f"| медианный сдвиг, лет | {measured['bias']:+.1f} |",
            f"| средняя абсолютная ошибка, лет | {measured['mae']:.1f} |",
            f"| ошибка ≤ 5 лет | {measured['within_5'] * 100:.0f}% |",
            f"| ошибка ≤ 10 лет | {measured['within_10'] * 100:.0f}% |", "",
            "Выборка смещена: это лица, которые человек уже разметил, то есть "
            "крупные и хорошо видимые. На мелких лицах ошибка больше, и по этим "
            "числам её оценивать нельзя.",
        ]

    lines += ["", "---", "",
              "Возраст и пол здесь — **оценка модели**, а не факт о человеке. В "
              "интерфейсе они сортируют список кандидатов и никого из него не "
              "удаляют: ошибка на два десятилетия стоит одного лишнего просмотра, "
              "а исчезнувший из списка человек — потерянного лица.",
              "", "Отчёт содержит реальные пути и в Git не попадает."]

    config.storage.reports.mkdir(parents=True, exist_ok=True)
    path = Path(config.storage.reports) / f"faces-attrs-{result.run_id:04d}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path
