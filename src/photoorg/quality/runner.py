r"""Оркестрация этапа 4a: признаки резкости, сводный порядок и серии кадров.

Пиксели берутся из **превью этапа 3**, а не из оригинала: превью — это тот самый
«кадр, приведённый к фиксированной длинной стороне», который требует план, и
читать ради него 59 ГБ по сети во второй раз незачем. Там, где превью нет,
читается оригинал и уменьшается при декодировании.

Сводная оценка считается **после** прохода, по всем сохранённым признакам сразу:
нормировка по медиане и MAD невозможна, пока набор не собран целиком. Поэтому
проход и подсчёт score разделены, и повторный подсчёт ничего не читает.

Ничего не удаляется. Худшие кадры серий попадают в `candidates-to-drop.csv`, и
это список для человека, а не команда.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from .. import __version__, db, dependencies, fileops
from .. import logging as applog
from ..config import Config
from ..dedup import phash
from ..media import cache, decode
from ..scanner import Walker
from ..scanner.content import MAX_IN_MEMORY_BYTES, read_all
from ..scanner.runner import record_error, utcnow
from . import features as feat

STAGE = "quality"
SERIES_STAGE = "series"
BLOCK_SIZE = 200

# Окно серии: кадры, снятые подряд одной камерой. Значение по умолчанию из плана.
SERIES_WINDOW_SECONDS = 10

# Порог визуальной близости для серии заметно мягче, чем для копий (6 бит):
# соседние кадры съёмки отличаются сильнее пересохранения, но разные сюжеты —
# ещё сильнее.
SERIES_MAX_DISTANCE = 20

SOURCE_PREVIEW = "preview"
SOURCE_ORIGINAL = "original"

log = applog.get("quality")


@dataclass
class QualityCounters:
    pending: int = 0
    analyzed: int = 0
    from_preview: int = 0
    from_original: int = 0
    skipped_permanent: int = 0
    errors: int = 0
    scored: int = 0
    series: int = 0
    series_frames: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return {key: value for key, value in self.__dict__.items()}


@dataclass
class QualityResult:
    run_id: int
    status: str
    counters: QualityCounters


PENDING_QUERY = """
SELECT f.id, f.rel_path, f.size, mm.iso, mm.camera_model, mm.camera_make,
       COALESCE(mm.width, 0) * COALESCE(mm.height, 0) AS source_pixels,
       md.cache_key, md.preview_state, md.source_width, md.source_height,
       q.media_id AS analyzed, r.model_name AS analyzed_version,
       EXISTS (SELECT 1 FROM file_errors e WHERE e.media_id = f.id
               AND e.stage = 'quality' AND e.transient = 0
               AND e.resolved_at IS NULL) AS permanent_error
FROM media_files f
LEFT JOIN media_metadata mm ON mm.media_id = f.id
LEFT JOIN media_derivatives md ON md.media_id = f.id
LEFT JOIN quality_results q ON q.media_id = f.id
LEFT JOIN analysis_runs r ON r.id = q.analysis_run_id
WHERE f.state = 'indexed'
ORDER BY f.id
"""


def open_run(conn, *, params: dict, stage: str = STAGE) -> int:
    """Строка прогона. `stage` — свой у серий: они не проход резкости.

    Серии открывались под `quality`: журнал прогонов называл их проходом
    резкости, а старт одного этапа закрывал «идущий» прогон другого
    (FINDINGS, 2026-09-26). Прежние строки серий остаются под `quality` — их
    отличает `params_json.stage`, и по этапу их никто не выбирает.
    """
    conn.execute(
        "UPDATE analysis_runs SET status = 'interrupted', finished_at = ? "
        "WHERE stage = ? AND status = 'running'", (utcnow(), stage))
    cursor = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, model_name, params_json, "
        "started_at, status) VALUES (?, ?, ?, ?, ?, 'running')",
        (stage, __version__, feat.FEATURES_VERSION,
         json.dumps(params, ensure_ascii=False), utcnow()))
    return int(cursor.lastrowid)


# --- пиксели ----------------------------------------------------------------

def gray_of(data: bytes, *, side: int = feat.ANALYSIS_SIDE) -> np.ndarray:
    """Байты JPEG → полутоновая матрица с длинной стороной не больше `side`."""
    from PIL import Image  # noqa: PLC0415

    decode.configure()
    with Image.open(io.BytesIO(data)) as image:
        image.draft("L", (side, side))
        image.load()
        frame = image.convert("L")
        if max(frame.size) > side:
            frame.thumbnail((side, side), Image.Resampling.LANCZOS)
        return np.asarray(frame, dtype=np.float64)


def jpeg_quality(data: bytes) -> int | None:
    """Оценка качества JPEG по таблицам квантования.

    Ковариата, а не украшение: сильно сжатый файл теряет высокие частоты, и его
    признаки резкости занижены безотносительно к тому, резкий он или нет.
    Оценка — сумма коэффициентов первой таблицы, переведённая в привычную шкалу.
    """
    from PIL import Image  # noqa: PLC0415

    try:
        with Image.open(io.BytesIO(data)) as image:
            tables = getattr(image, "quantization", None)
    except Exception:  # noqa: BLE001 — ковариата не обязана существовать
        return None
    if not tables:
        return None
    values = np.array(list(tables[0]), dtype=np.float64)
    # Эмпирическая шкала: у таблицы качества 100 сумма минимальна, у качества 20
    # — на порядок больше. Логарифм переводит её в 0..100 монотонно.
    total = float(values.sum())
    if total <= 0:
        return None
    return int(max(1, min(100, round(120 - 22 * np.log(total / 64 + 1)))))


class Analyzer:
    def __init__(self, config: Config, conn, *, progress=None) -> None:
        self.config = config
        self.conn = conn
        self.progress = progress
        self.counters = QualityCounters()
        self.walker = Walker(config.archive.path)
        self.thumbnails = cache.thumbnails_root(config.storage.cache)
        self.previews = config.storage.previews

    # -- выбор работы --------------------------------------------------------

    def pending(self, *, restart: bool) -> list[dict]:
        items = []
        for row in self.conn.execute(PENDING_QUERY):
            if row["permanent_error"] and not restart:
                self.counters.skipped_permanent += 1
                continue
            # Результат прежней версии признаков — это не результат: смена
            # алгоритма делает прежние числа несравнимыми с новыми, а сводная
            # оценка нормируется по всему набору сразу.
            current = (row["analyzed"] is not None
                       and row["analyzed_version"] == feat.FEATURES_VERSION)
            if current and not restart:
                continue
            items.append(dict(row))
        return items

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

        values = feat.compute(gray_of(data))
        return {"media_id": item["id"], "source": source,
                "jpeg_quality": jpeg_quality(data) if source == SOURCE_ORIGINAL else None,
                **values.as_dict()}

    def _block(self, pool: ThreadPoolExecutor, block: list[dict]) -> list:
        def work(item):
            try:
                return self._analyze_one(item)
            except Exception as exc:  # noqa: BLE001 — один кадр не рушит блок
                return item["id"], item["rel_path"], exc

        return list(pool.map(work, block))

    def _store(self, run_id: int, items: dict[int, dict], results: list) -> None:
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

                item = items[outcome["media_id"]]
                conn.execute(
                    "INSERT INTO quality_results (media_id, analysis_run_id, "
                    "laplacian_var, laplacian_half, tenengrad, reblur_ratio, "
                    "hf_mf_ratio, sharp_blocks, informative, score, iso, camera_model, "
                    "source_pixels, analysis_side, jpeg_quality, is_scan, "
                    "detail_ratio, source, updated_at, clipped_fraction, gradient_anisotropy) "
                    "VALUES (?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(media_id) DO UPDATE SET "
                    "analysis_run_id=excluded.analysis_run_id, "
                    "laplacian_var=excluded.laplacian_var, "
                    "laplacian_half=excluded.laplacian_half, "
                    "tenengrad=excluded.tenengrad, reblur_ratio=excluded.reblur_ratio, "
                    "hf_mf_ratio=excluded.hf_mf_ratio, "
                    "sharp_blocks=excluded.sharp_blocks, "
                    "informative=excluded.informative, score=NULL, iso=excluded.iso, "
                    "camera_model=excluded.camera_model, "
                    "source_pixels=excluded.source_pixels, "
                    "analysis_side=excluded.analysis_side, "
                    "jpeg_quality=excluded.jpeg_quality, is_scan=excluded.is_scan, "
                    "detail_ratio=excluded.detail_ratio, source=excluded.source, "
                    "updated_at=excluded.updated_at, peer_score=NULL, "
                    "clipped_fraction=excluded.clipped_fraction, "
                    "gradient_anisotropy=excluded.gradient_anisotropy",
                    (outcome["media_id"], run_id, outcome["laplacian_var"],
                     outcome["laplacian_half"], outcome["tenengrad"],
                     outcome["reblur_ratio"], outcome["hf_mf_ratio"],
                     outcome["sharp_blocks"], outcome["informative"], item["iso"],
                     item["camera_model"], item["source_pixels"],
                     outcome["analysis_side"], outcome["jpeg_quality"],
                     int(_is_scan(item)), _detail_ratio(outcome), outcome["source"],
                     utcnow(), outcome["clipped_fraction"], outcome["gradient_anisotropy"]))
                self.counters.analyzed += 1
                if outcome["source"] == SOURCE_PREVIEW:
                    self.counters.from_preview += 1
                else:
                    self.counters.from_original += 1
                conn.execute("UPDATE file_errors SET resolved_at = ? WHERE media_id = ? "
                             "AND stage = ? AND resolved_at IS NULL",
                             (utcnow(), outcome["media_id"], STAGE))
            conn.commit()
        except BaseException:
            # Не `Exception`: Ctrl+C проходил мимо отката, а `finally` в `run()`
            # следом коммитил соединение — наполовину записанный блок попадал в
            # базу вопреки `BEGIN IMMEDIATE`, ради которого он тут и открыт
            # (FINDINGS, 2026-09-19).
            conn.rollback()
            raise

    # -- сводная оценка ------------------------------------------------------

    def rescore(self) -> int:
        """Пересчитывает score по всем сохранённым признакам сразу."""
        conn = self.conn
        rows = [dict(row) for row in conn.execute(
            "SELECT q.media_id, laplacian_var, tenengrad, reblur_ratio, hf_mf_ratio, "
            "sharp_blocks, is_scan, q.camera_model, substr(ed.effective_at, 1, 4) AS year "
            "FROM quality_results q LEFT JOIN media_effective_dates ed ON ed.media_id=q.media_id "
            "ORDER BY q.media_id")]
        if not rows:
            return 0
        values = feat.scores(rows)
        peers = feat.peer_scores(rows, values)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(
                "UPDATE quality_results SET score = ?, peer_score = ? WHERE media_id = ?",
                [(score, peer, row["media_id"]) for score, peer, row in zip(values, peers, rows)])
            conn.commit()
        except BaseException:  # прерывание — тоже откат, см. `_store`
            conn.rollback()
            raise
        # Уточнение этапа 4в — надстройка над этой оценкой: пересчитав основание,
        # надо пересчитать и надстройку, иначе в базе окажутся два числа от
        # разных прогонов.
        from .face_runner import rescore as refine_faces  # noqa: PLC0415

        refine_faces(conn)
        self.counters.scored = len(rows)
        return len(rows)

    # -- проход --------------------------------------------------------------

    def run(self, *, restart: bool = False) -> QualityResult:
        started = time.perf_counter()
        conn = self.conn
        run_id = open_run(conn, params={"features": feat.FEATURES_VERSION,
                                        "side": feat.ANALYSIS_SIDE,
                                        "block": feat.BLOCK})
        conn.commit()

        status = "completed"
        try:
            # Очередь — под `finally`, как у детекции лиц: отказ выбора оставлял
            # закоммиченную строку прогона `running` (FINDINGS, 2026-09-26).
            items = self.pending(restart=restart)
            self.counters.pending = len(items)
            by_id = {item["id"]: item for item in items}
            applog.event(log, logging.INFO, "quality started", run_id=run_id,
                         pending=len(items), features=feat.FEATURES_VERSION)
            total = len(items)
            done = 0
            if items:
                with ThreadPoolExecutor(
                        max_workers=self.config.processing.io_workers) as pool:
                    for start in range(0, total, BLOCK_SIZE):
                        block = items[start:start + BLOCK_SIZE]
                        self._store(run_id, by_id, self._block(pool, block))
                        done += len(block)
                        if self.progress:
                            self.progress(done, total)
            self.rescore()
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

        applog.event(log, logging.INFO, "quality finished", run_id=run_id,
                     status=status, **self.counters.as_dict())
        return QualityResult(run_id=run_id, status=status, counters=self.counters)


def _classify(exc: BaseException):
    from ..media.runner import classify  # noqa: PLC0415 — общая таблица категорий

    return classify(exc)


def _is_scan(item: dict) -> bool:
    """Скан плёнки: у файла нет камеры. Зерно плёнки поднимает высокие частоты."""
    return not (item.get("camera_make") or item.get("camera_model"))


def _detail_ratio(values: dict) -> float | None:
    """Во сколько раз мелкий масштаб беднее крупного.

    Косвенный признак апскейла и «мыла»: у кадра, увеличенного после съёмки, на
    самом мелком масштабе информации нет, и половинный масштаб оказывается
    богаче полного в разы. Прямого признака апскейла не существует —
    увеличенный кадр и размытый по частотам неразличимы, поэтому здесь хранится
    измеренное отношение, а не вывод «увеличен».
    """
    full = values.get("laplacian_var") or 0.0
    half = values.get("laplacian_half") or 0.0
    if full <= 1e-9:
        return None
    return float(half / full)


def analyze(config: Config, conn, *, restart: bool = False,
            progress=None) -> QualityResult:
    return Analyzer(config, conn, progress=progress).run(restart=restart)


# --- серии ------------------------------------------------------------------

# Действующая оценка — та же, что в интерфейсе (`web.queries.SHARPNESS`):
# уточнение этапа 4в, а где его нет — оценка кадра целиком.
# Отбор идёт по действующей дате и её уверенности, а не по сырой из метаданных.
# Прежний вариант исключал исправленные вручную кадры: у кадра без исходной даты
# (или с низкой уверенностью) ручная коррекция ничего не меняла, и в серию он не
# попадал, хотя момент съёмки для него как раз известен точно.
SERIES_QUERY = """
SELECT f.id, f.rel_path, f.phash, mm.camera_model,
       ed.effective_at AS taken_at,
       ed.confidence AS datetime_confidence, COALESCE(qf.score, q.score) AS score
FROM media_files f
LEFT JOIN media_metadata mm ON mm.media_id = f.id
JOIN media_effective_dates ed ON ed.media_id = f.id
LEFT JOIN quality_results q ON q.media_id = f.id
LEFT JOIN quality_face_results qf ON qf.media_id = f.id
WHERE f.state = 'indexed' AND ed.effective_at IS NOT NULL
  AND ed.confidence IN ('high', 'medium', 'override')
ORDER BY mm.camera_model, taken_at, f.id
"""


def _seconds(value: str | None) -> float | None:
    """Действующая дата как эпоха. Наивное значение трактуется как UTC.

    Так же, как в `geo.candidates.local_epoch`. Пояс процесса здесь не описывает
    ничего: `effective_at` хранится без него, а `timestamp()` переводил такое
    значение через действующие правила перехода на летнее время — разрыв в час
    рвал серию по `gap > window` или склеивал кадры, снятые с часовой разницей
    (FINDINGS, 2026-08-15).
    """
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def find_series(conn, *, window: int = SERIES_WINDOW_SECONDS,
                max_distance: int = SERIES_MAX_DISTANCE) -> list[list[dict]]:
    """Кадры одной съёмки: одна камера, малый интервал, визуальная близость.

    Перцептивный хеш здесь обязателен: без него в серию попадают снимки, снятые
    подряд, но с разными сюжетами — например, конец одной съёмки и начало другой.
    """
    rows = [dict(row) for row in conn.execute(SERIES_QUERY)]
    groups: list[list[dict]] = []
    current: list[dict] = []

    for row in rows:
        row["_ts"] = _seconds(row["taken_at"])
        if not current:
            current = [row]
            continue

        previous = current[-1]
        # Неизвестная камера с неизвестной — не «одна камера»: `None == None`
        # склеивал сканы и кадры без метаданных разных источников, а свёрнутая
        # серия прячет из ленты всё, кроме лучшего (FINDINGS, 2026-10-17).
        same_camera = (bool(row["camera_model"])
                       and previous["camera_model"] == row["camera_model"])
        gap = (row["_ts"] - previous["_ts"]
               if row["_ts"] is not None and previous["_ts"] is not None else None)
        close_in_time = gap is not None and 0 <= gap <= window
        close_in_look = _looks_alike(previous["phash"], row["phash"], max_distance)

        if same_camera and close_in_time and close_in_look:
            current.append(row)
            continue
        if len(current) > 1:
            groups.append(current)
        current = [row]

    if len(current) > 1:
        groups.append(current)
    return groups


def _looks_alike(first: str | None, second: str | None, max_distance: int) -> bool:
    if not first or not second:
        # Однотонный кадр хеша не получает. Считать его продолжением серии
        # нельзя: доказательства близости нет.
        return False
    return phash.hamming(first, second) <= max_distance


def build_series(config: Config, conn, *, window: int = SERIES_WINDOW_SECONDS,
                 progress=None) -> QualityResult:
    """Строит серии и выбирает лучший кадр по score. Ручной выбор не затирается."""
    started = time.perf_counter()
    counters = QualityCounters()
    run_id = open_run(conn, params={"window": window, "stage": SERIES_STAGE},
                      stage=SERIES_STAGE)
    conn.commit()

    status = "completed"
    try:
        # Чтение — под `finally`, как у прохода резкости: отказ здесь оставлял
        # закоммиченную строку прогона `running` (FINDINGS, 2026-09-26).
        prepared = dependencies.prepare(conn, "series")
        groups = find_series(conn, window=window)
        conn.execute("BEGIN IMMEDIATE")
        manual_by_best: dict[int, list[tuple[int, set[int]]]] = {}
        previous_members: dict[int, set[int]] = {}
        for row in conn.execute(
                "SELECT s.id, s.best_media_id, m.media_id FROM series s "
                "JOIN series_members m ON m.series_id = s.id "
                "JOIN media_files f ON f.id = m.media_id "
                "WHERE s.best_source = 'manual' AND f.state = 'indexed' ORDER BY s.id"):
            series_id = row["id"]
            if series_id not in previous_members:
                members_of_series: set[int] = set()
                previous_members[series_id] = members_of_series
                manual_by_best.setdefault(row["best_media_id"], []).append(
                    (series_id, members_of_series))
            previous_members[series_id].add(row["media_id"])
        conn.execute("DELETE FROM series_members")
        conn.execute("DELETE FROM series")

        for members in groups:
            ordered = sorted(members,
                             key=lambda row: (_order_key(row["score"]), row["id"]))
            best, source = ordered[0]["id"], "score"
            # При объединении серий выигрывает решение с наибольшим
            # пересечением прежнего состава с новой группой.
            member_ids = {row["id"] for row in members}
            manual = [(len(old_members & member_ids), -series_id, previous)
                      for previous in member_ids
                      for series_id, old_members in manual_by_best.get(previous, ())]
            if manual:
                _, _, best = max(manual)
                source = "manual"

            cursor = conn.execute(
                "INSERT INTO series (analysis_run_id, camera_model, started_at, "
                "finished_at, member_count, best_media_id, best_source, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (run_id, members[0]["camera_model"], members[0]["taken_at"],
                 members[-1]["taken_at"], len(members), best, source, utcnow()))
            series_id = int(cursor.lastrowid)
            ranked = _ranked(members, best, lambda row: row["id"])
            conn.executemany(
                "INSERT INTO series_members (series_id, media_id, rank) VALUES (?,?,?)",
                [(series_id, row["id"], index + 1) for index, row in enumerate(ranked)])
            counters.series += 1
            counters.series_frames += len(members)
        # Реестр зависимостей (раздел 12.2): серии посчитаны при этом состоянии
        # дат и перцептивных хешей — по нему видно, устарели ли они потом.
        dependencies.stamp(conn, "series", run_id=run_id, prepared=prepared)
        conn.commit()
    except KeyboardInterrupt:
        # Прерывание тоже откатывается: `finally` ниже коммитит соединение, и
        # без отката в базу попадали бы удалённые серии без новых (см. `_store`).
        conn.rollback()
        status = "interrupted"
        raise
    except Exception:
        conn.rollback()
        status = "failed"
        raise
    finally:
        counters.seconds = round(time.perf_counter() - started, 1)
        conn.execute("UPDATE analysis_runs SET status = ?, finished_at = ? WHERE id = ?",
                     (status, utcnow(), run_id))
        conn.commit()
        db.checkpoint(conn)

    applog.event(log, logging.INFO, "series finished", run_id=run_id,
                 **counters.as_dict())
    return QualityResult(run_id=run_id, status=status, counters=counters)


def _order_key(score) -> float:
    """Оценка для сортировки: отсутствующая уходит в конец, но не нулевая.

    Прежнее `row["score"] or -99.0` считало пустым и законный ноль, а он тут
    обычное значение: оценка нормирована по медиане набора, и у самого
    медианного кадра она равна нулю ровно. Такой кадр оказывался хуже кадров с
    отрицательной оценкой — и в порядке серии, и при выборе лучшего
    (FINDINGS, 2026-09-19).
    """
    return -(score if score is not None else -99.0)


def _ranked(members: list, best_id: int, id_of) -> list:
    """Порядок членов серии: лучший первым, дальше по оценке, при равенстве — по id.

    Одна функция на оба места, где этот порядок нужен: построение серии и ручная
    смена лучшего кадра обязаны раскладывать одинаковые оценки одинаково, иначе
    ранги после пересборки и после решения человека расходятся (FINDINGS,
    2026-09-19).
    """
    return sorted(members, key=lambda row: (id_of(row) != best_id,
                                            _order_key(row["score"]), id_of(row)))


def set_best(conn, series_id: int, media_id: int) -> None:
    """Ручная смена лучшего кадра серии."""
    import uuid  # noqa: PLC0415

    from ..review import AUTHOR, audit  # noqa: PLC0415 — избегаем цикла импорта

    row = conn.execute("SELECT best_media_id FROM series_members m "
                       "JOIN series s ON s.id = m.series_id "
                       "WHERE m.series_id = ? AND m.media_id = ?",
                       (series_id, media_id)).fetchone()
    if row is None:
        raise ValueError("кадр не входит в эту серию")
    conn.execute("UPDATE series SET best_media_id = ?, best_source = 'manual' "
                 "WHERE id = ?", (media_id, series_id))
    # Решение человека обязано попасть в журнал: без этого «серий разобрано» в
    # итоге сеанса нечем считать, а сам выбор неотличим от выбора по оценке.
    audit(conn, action="series-best", object_type="series", object_id=series_id,
          old_value=str(row["best_media_id"] or ""), new_value=str(media_id),
          batch_id=uuid.uuid4().hex, author=AUTHOR)
    # Ранги пересчитываются целиком тем же правилом, что и при построении серии.
    # Прежний сдвиг «всем +1, новому 1» оставлял прежнего второго на его месте:
    # рангов 2 становилось два, а на месте, откуда ушёл новый лучший, оставалась
    # дырка (FINDINGS, 2026-08-15).
    members = list(conn.execute(
        "SELECT m.media_id, COALESCE(qf.score, q.score) AS score "
        "FROM series_members m "
        "LEFT JOIN quality_results q ON q.media_id = m.media_id "
        "LEFT JOIN quality_face_results qf ON qf.media_id = m.media_id "
        "WHERE m.series_id = ?", (series_id,)))
    ranked = _ranked(members, media_id, lambda item: item["media_id"])
    conn.executemany(
        "UPDATE series_members SET rank = ? WHERE series_id = ? AND media_id = ?",
        [(index + 1, series_id, item["media_id"])
         for index, item in enumerate(ranked)])


# --- экспорт ----------------------------------------------------------------

CANDIDATES_QUERY = """
SELECT 'нулевой файл' AS reason, f.id AS media_id, f.rel_path, f.size,
       f.content_hash, NULL AS score, NULL AS keep_media_id, NULL AS group_ref,
       NULL AS keep_path
FROM media_files f WHERE f.state = 'indexed' AND f.size = 0

UNION ALL
SELECT 'повреждён', f.id, f.rel_path, f.size, f.content_hash, NULL, NULL, e.category, NULL
FROM media_files f JOIN file_errors e ON e.media_id = f.id
WHERE e.resolved_at IS NULL AND e.category IN ('corrupt', 'unsupported')

UNION ALL
SELECT 'точная копия', f.id, f.rel_path, f.size, f.content_hash, NULL,
       g.preferred_media_id, 'group ' || g.id, keep.rel_path
FROM duplicate_members d
JOIN duplicate_groups g ON g.id = d.group_id
JOIN media_files f ON f.id = d.media_id
LEFT JOIN media_files keep ON keep.id = g.preferred_media_id
WHERE g.kind = 'exact' AND g.group_class = 'copy'
  AND d.media_id <> g.preferred_media_id

UNION ALL
SELECT 'худший кадр серии', f.id, f.rel_path, f.size, f.content_hash,
       COALESCE(qf.score, q.score), s.best_media_id, 'series ' || s.id, keep.rel_path
FROM series_members m
JOIN series s ON s.id = m.series_id
JOIN media_files f ON f.id = m.media_id
LEFT JOIN media_files keep ON keep.id = s.best_media_id
LEFT JOIN quality_results q ON q.media_id = m.media_id
LEFT JOIN quality_face_results qf ON qf.media_id = m.media_id
WHERE m.media_id <> s.best_media_id
ORDER BY 1, 3
"""


#: Колонки списка и его же признак: по этой строке приложение узнаёт свой
#: прежний `candidates-to-drop.csv`, когда путь назван человеком (`--output`).
CANDIDATES_COLUMNS = ["reason", "media_id", "rel_path", "size", "content_hash",
                      "score", "keep_media_id", "keep_path", "group_ref"]
CANDIDATES_MARKER = ";".join(CANDIDATES_COLUMNS)


def export_candidates(config: Config, conn, path: Path | None = None) -> Path:
    """`candidates-to-drop.csv` — список для человека, а не команда.

    Приложение ничего не удаляет: строка в этом файле означает «посмотри», а
    колонка `keep_media_id` показывает, что предлагается оставить взамен.
    """
    target = Path(path) if path else Path(config.storage.exports) / "candidates-to-drop.csv"

    with fileops.publishing(target, encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(CANDIDATES_COLUMNS)
        for row in conn.execute(CANDIDATES_QUERY):
            writer.writerow([
                row["reason"], row["media_id"], fileops.spreadsheet_text(row["rel_path"]),
                row["size"],
                row["content_hash"] or "",
                f'{row["score"]:.3f}' if row["score"] is not None else "",
                row["keep_media_id"] or "",
                fileops.spreadsheet_text(row["keep_path"] or ""), row["group_ref"] or "",
            ])
    return target


# --- отчёт ------------------------------------------------------------------

def write_report(config: Config, conn, result: QualityResult) -> Path:
    counters = result.counters
    totals = conn.execute(
        "SELECT COUNT(*) AS files, AVG(informative) AS informative, "
        "SUM(is_scan) AS scans, AVG(detail_ratio) AS detail_ratio, "
        "SUM(source = 'original') AS from_original FROM quality_results").fetchone()
    extremes = list(conn.execute(
        "SELECT f.rel_path, q.score, q.reblur_ratio, q.tenengrad, q.iso "
        "FROM quality_results q JOIN media_files f ON f.id = q.media_id "
        "WHERE q.score IS NOT NULL ORDER BY q.score LIMIT 20"))
    best = list(conn.execute(
        "SELECT f.rel_path, q.score FROM quality_results q "
        "JOIN media_files f ON f.id = q.media_id WHERE q.score IS NOT NULL "
        "ORDER BY q.score DESC LIMIT 10"))
    series_rows = conn.execute(
        "SELECT COUNT(*) AS groups, SUM(member_count) AS frames, "
        "SUM(best_source = 'manual') AS manual FROM series").fetchone()

    lines = [
        f"# Резкость, прогон #{result.run_id} — "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        f"Версия признаков: **{feat.FEATURES_VERSION}**, сторона анализа "
        f"{feat.ANALYSIS_SIDE} px, блок {feat.BLOCK} px  ",
        f"Статус: **{result.status}**, длительность {counters.seconds} с",
        "",
        "## Счётчики прогона", "", "| Величина | Значение |", "|---|---|",
    ]
    lines += [f"| {name} | {value} |" for name, value in counters.as_dict().items()]

    lines += ["", "## Кадры с признаками", "", "| Величина | Значение |", "|---|---|",
              f"| проанализировано | {totals['files'] or 0} |",
              f"| средняя доля информативных блоков | "
              f"{(totals['informative'] or 0):.2f} |",
              f"| без камеры (сканы) | {totals['scans'] or 0} |",
              f"| среднее отношение масштабов | {(totals['detail_ratio'] or 0):.1f} |",
              f"| считано с оригинала, а не с превью | {totals['from_original'] or 0} |"]

    if series_rows and series_rows["groups"]:
        lines += ["", "## Серии", "",
                  f"Групп: **{series_rows['groups']}**, кадров "
                  f"{series_rows['frames']}, ручной выбор лучшего в "
                  f"{series_rows['manual'] or 0} сериях.", ""]

    lines += ["", "## Двадцать самых размытых", "",
              "| Файл | score | reblur | tenengrad | ISO |", "|---|---|---|---|---|"]
    lines += [f"| `{row['rel_path']}` | {row['score']:.2f} | "
              f"{(row['reblur_ratio'] or 0):.3f} | {(row['tenengrad'] or 0):.0f} | "
              f"{row['iso'] or ''} |" for row in extremes]

    lines += ["", "## Десять самых резких", "", "| Файл | score |", "|---|---|"]
    lines += [f"| `{row['rel_path']}` | {row['score']:.2f} |" for row in best]

    lines += ["", "---", "",
              "Оценка относительная: она упорядочивает кадры, но не объявляет их "
              "размытыми. Классы и пороги требуют размеченной выборки — этап 4б "
              "исключён из первой версии. Ни один файл не удалён.",
              "", "Отчёт содержит реальные пути и в Git не попадает."]

    config.storage.reports.mkdir(parents=True, exist_ok=True)
    # Тот же протокол публикации, что и у `export_candidates`: отчёт читает
    # человек или синхронизация, и оборванная посреди записи страница не должна
    # ни заменить прежнюю, ни остаться рядом с ней (FINDINGS, 2026-09-19).
    return fileops.publish_text(
        Path(config.storage.reports) / f"quality-{result.run_id:04d}.md",
        "\n".join(lines) + "\n")
