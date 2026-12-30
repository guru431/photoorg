r"""Обнаружение лиц по всему архиву (этап 6).

Пиксели берутся из **оригинала**, а не из превью этапа 3. Это осознанная плата:
превью имеет длинную сторону 1024, и лицо, занимающее в кадре пять процентов
ширины, получает там 50 px — эмбеддер с входом 112 px считал бы его по
достроенным пикселям. Детекции превью хватило бы (детектор всё равно приводит
кадр к 640), а эмбеддингу — нет, и именно эмбеддинг определяет, будет ли человеку
показано чужое имя.

Кадр декодируется с ограничением длинной стороны: 24-мегапиксельный оригинал
уменьшается до 2560 px. На выходе детектора это не сказывается (там 640 в любом
случае), а лицо в 4% ширины кадра всё ещё даёт 100 px на вход эмбеддера. Верхняя
граница входит в паспорт прогона: сменить её значит получить другие эмбеддинги.

Ручная разметка на строки этого этапа не ссылается: она держится за геометрию
рамки и восстанавливает связь после каждого пересчёта (`identity.relink`).
Поэтому повторный прогон с другой моделью не уничтожает подтверждения.
"""

from __future__ import annotations

import io
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np

from .. import __version__, db
from .. import errors
from .. import logging as applog
from ..config import Config
from ..media import cache, decode
from ..scanner import Walker
from ..scanner.content import MAX_IN_MEMORY_BYTES, read_all
from ..scanner.runner import record_error, utcnow
from . import detect, embed, identity
from .pipeline import PIPELINE_VERSION, Pipeline

STAGE = "faces"

# Стадия отдельная, а не 'faces': пропавшая вырезка не делает лицо непригодным
# для анализа, и попадать в `permanent_error` очереди этапа она не должна.
# Отдельная строка нужна, чтобы пропажа была видна в отчёте об ошибках, а не
# через год в интерфейсе, где выглядит как след работы человека.
CROP_STAGE = "faces-crop"

# Кадров в блоке. Блок читается и декодируется пулом, инференс идёт в главном
# потоке: сессия ONNX Runtime одна, и гонять её из восьми потоков незачем.
# Шестнадцать кадров по 2560 px — это около 200 МБ, что укладывается в бюджет.
BLOCK_SIZE = 16

# Верхняя граница длинной стороны кадра анализа. Входит в паспорт прогона.
ANALYSIS_MAX_SIDE = 2560

# Seed пилотной выборки. Тот же, что у `faces selftest`: пилот и замер скорости
# должны говорить об одних и тех же кадрах, иначе их числа несравнимы.
SAMPLE_SEED = 20260803

# Вырезка лица для просмотра: рамка, расширенная в полтора раза, ужатая до
# 160 px. Больше не нужно — её задача дать человеку узнать лицо, а не хранить
# биометрию в двойном экземпляре (раздел 2.5 плана).
CROP_SIZE = 160
CROP_MARGIN = 1.5
CROP_VERSION = "crop-v1"
CROP_QUALITY = 82

log = applog.get("faces")


def signature() -> str:
    """Строка, отличающая результаты одной версии конвейера от другой."""
    return f"{PIPELINE_VERSION}/{detect.DETECTOR_ID}/{embed.PREPROCESSING_ID}"


@dataclass
class FaceCounters:
    pending: int = 0
    processed: int = 0
    faces: int = 0
    frames_without_faces: int = 0
    crops: int = 0
    crops_missing: int = 0
    relinked: int = 0
    orphaned: int = 0
    skipped_permanent: int = 0
    errors: int = 0
    seconds: float = 0.0
    by_bin: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {key: value for key, value in self.__dict__.items()}


@dataclass
class FaceResult:
    run_id: int
    status: str
    counters: FaceCounters
    passport: dict


PENDING_QUERY = """
SELECT f.id, f.rel_path, f.size,
       j.status AS job_status, r.model_name AS done_signature,
       EXISTS (SELECT 1 FROM file_errors e WHERE e.media_id = f.id
               AND e.stage = 'faces' AND e.transient = 0
               AND e.resolved_at IS NULL) AS permanent_error
FROM media_files f
LEFT JOIN job_results j ON j.media_id = f.id AND j.stage = 'faces'
LEFT JOIN analysis_runs r ON r.id = j.analysis_run_id
WHERE f.state = 'indexed'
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
        (STAGE, __version__, signature(), passport.get("embedder_sha256"),
         passport.get("provider"), json.dumps(passport, ensure_ascii=False),
         utcnow()))
    return int(cursor.lastrowid)


# --- пиксели ----------------------------------------------------------------

def frame_of(data: bytes, *, max_side: int = ANALYSIS_MAX_SIDE) -> np.ndarray:
    """Байты JPEG → кадр BGR, ориентированный по EXIF, не длиннее `max_side`.

    Ориентация применяется здесь и только здесь: рамка лица, найденная на
    неповёрнутом кадре, указывала бы не туда, а нормализованные координаты
    оказались бы несопоставимы с превью интерфейса.
    """
    from PIL import Image, ImageOps, UnidentifiedImageError  # noqa: PLC0415

    decode.configure()
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format != "JPEG":
                raise decode.UnsupportedFormat(
                    f"формат по содержимому: {image.format or 'неизвестен'}")
            image.draft(None, (max_side, max_side))
            if decode.estimated_bytes(image) > decode.DECODE_MEMORY_BUDGET:
                raise decode.MemoryBudgetExceeded(
                    f"кадр {image.size[0]}×{image.size[1]} не влезает в бюджет "
                    "памяти воркера")
            image.load()
            frame = decode.to_rgb(ImageOps.exif_transpose(image) or image)
            if max(frame.size) > max_side:
                frame.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            rgb = np.asarray(frame, dtype=np.uint8)
    except Image.DecompressionBombError as exc:
        raise decode.MemoryBudgetExceeded(str(exc)) from exc
    except UnidentifiedImageError as exc:
        raise decode.CorruptImage(f"содержимое не распознано: {exc}") from exc
    except OSError as exc:
        raise decode.CorruptImage(f"декодирование прервано: {exc}") from exc
    return rgb[:, :, ::-1].copy()      # PIL отдаёт RGB, конвейер ждёт BGR


def sharpness_of(aligned: np.ndarray) -> float:
    """Дисперсия лапласиана выровненного лица — ковариата пригодности."""
    import cv2  # noqa: PLC0415

    gray = cv2.cvtColor(aligned, cv2.COLOR_BGR2GRAY)
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def crop_bytes(frame: np.ndarray, box: tuple[float, float, float, float]) -> bytes:
    """Вырезка вокруг рамки для просмотра человеком."""
    import cv2  # noqa: PLC0415

    height, width = frame.shape[:2]
    x1, y1, x2, y2 = box
    centre_x, centre_y = (x1 + x2) / 2, (y1 + y2) / 2
    half = max(x2 - x1, y2 - y1) * CROP_MARGIN / 2
    left = int(max(0, round(centre_x - half)))
    top = int(max(0, round(centre_y - half)))
    right = int(min(width, round(centre_x + half)))
    bottom = int(min(height, round(centre_y + half)))
    if right - left < 2 or bottom - top < 2:
        return b""

    patch = frame[top:bottom, left:right]
    if max(patch.shape[:2]) > CROP_SIZE:
        scale = CROP_SIZE / max(patch.shape[:2])
        patch = cv2.resize(patch, (max(1, int(patch.shape[1] * scale)),
                                   max(1, int(patch.shape[0] * scale))),
                           interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(".jpg", patch,
                               [int(cv2.IMWRITE_JPEG_QUALITY), CROP_QUALITY])
    return encoded.tobytes() if ok else b""


# --- проход -----------------------------------------------------------------

class Detector:
    def __init__(self, config: Config, conn, *, progress=None,
                 verify_models: bool = True) -> None:
        self.config = config
        self.conn = conn
        self.progress = progress
        self.counters = FaceCounters()
        self.walker = Walker(config.archive.path)
        self.crops = cache.face_crops_root(config.storage.cache)
        self.keep_crops = bool(config.faces.get("keep_crops", False))
        self.pipeline = Pipeline(config.storage.models, verify=verify_models)

    # -- выбор работы --------------------------------------------------------

    def pending(self, *, restart: bool, limit: int | None = None,
                sample: int | None = None, seed: int = SAMPLE_SEED) -> list[dict]:
        """Очередь этапа. `sample` берёт кадры вразброс по десятилетиям.

        Пилотный прогон, взявший первые N кадров по порядку обхода, измерил бы
        один 2004 год: `limit` обрывает очередь, а не рассеивает её.
        """
        chosen = None
        if sample:
            from .selftest import sample as pick  # noqa: PLC0415 — только для пилота
            chosen = {row["id"] for row in pick(self.conn, frames=sample, seed=seed)}

        current = signature()
        items = []
        for row in self.conn.execute(PENDING_QUERY):
            if chosen is not None and row["id"] not in chosen:
                continue
            if row["permanent_error"] and not restart:
                self.counters.skipped_permanent += 1
                continue
            done = (row["job_status"] == "succeeded"
                    and row["done_signature"] == current)
            if done and not restart:
                continue
            items.append(dict(row))
            if limit and len(items) >= limit:
                break
        return items

    # -- один кадр -----------------------------------------------------------

    def _load(self, item: dict) -> dict:
        if item["size"] and item["size"] > MAX_IN_MEMORY_BYTES:
            raise decode.MemoryBudgetExceeded(
                f"файл {item['size'] / 1024 / 1024:.0f} МБ — читать в память "
                "целиком не будем")
        data = read_all(self.walker.absolute(item["rel_path"]))
        return {"item": item, "frame": frame_of(data)}

    def _analyze(self, item: dict, frame: np.ndarray) -> list[dict]:
        height, width = frame.shape[:2]
        found = self.pipeline.detector.detect(frame)
        if not found:
            return []

        aligned = [embed.align(frame, face.landmarks) for face in found]
        vectors = self.pipeline.embedder.embed(aligned)

        faces = []
        for ordinal, (face, crop, vector) in enumerate(zip(found, aligned, vectors)):
            box = (face.x1 / width, face.y1 / height,
                   face.width / width, face.height / height)
            front = identity.frontality(face.landmarks)
            sharp = sharpness_of(crop)
            value, name = identity.quality(
                face_px=face.size, sharpness=sharp, front=front,
                truncated=_touches_edge(face, width, height))
            points = [[float(x) / width, float(y) / height]
                      for x, y in np.asarray(face.landmarks).reshape(-1, 2)]
            faces.append({
                "ordinal": ordinal,
                "bbox": box,
                "geom_key": identity.geom_key(*box),
                "landmarks": json.dumps(points),
                "det_score": face.score,
                "face_px": float(face.size),
                "sharpness": sharp,
                "frontality": front,
                "quality": value,
                "quality_bin": name,
                "truncated": int(_touches_edge(face, width, height)),
                "vector": np.asarray(vector, dtype=np.float32),
                "crop": crop_bytes(frame, (face.x1, face.y1, face.x2, face.y2)),
            })
        return faces

    # -- запись --------------------------------------------------------------

    def _store(self, run_id: int, outcomes: list) -> None:
        conn = self.conn
        staged: list[tuple[int, str, bytes]] = []
        rel_paths: dict[int, str] = {}
        conn.execute("BEGIN IMMEDIATE")
        try:
            for outcome in outcomes:
                if isinstance(outcome, tuple):
                    item, exc = outcome
                    record_error(conn, media_id=item["id"], run_id=None,
                                 rel_path=item["rel_path"], stage=STAGE,
                                 classified=_classify(exc))
                    _mark_job(conn, item["id"], run_id, "failed")
                    self.counters.errors += 1
                    continue

                item, faces = outcome["item"], outcome["faces"]
                rel_paths[int(item["id"])] = item["rel_path"]
                replace_faces(conn, run_id, item["id"], faces,
                              rel_path=item["rel_path"], crops_root=self.crops,
                              model_name=self.pipeline.embedder_model.name,
                              model_sha256=self.pipeline.embedder_model.sha256,
                              counters=self.counters, staged=staged)
                _mark_job(conn, item["id"], run_id, "succeeded")
                conn.execute("UPDATE file_errors SET resolved_at = ? WHERE media_id = ? "
                             "AND stage = ? AND resolved_at IS NULL",
                             (utcnow(), item["id"], STAGE))
                self.counters.processed += 1
                self.counters.faces += len(faces)
                if not faces:
                    self.counters.frames_without_faces += 1
                for face in faces:
                    name = face["quality_bin"]
                    self.counters.by_bin[name] = self.counters.by_bin.get(name, 0) + 1
            conn.commit()
        except BaseException:
            # Не `Exception`: Ctrl+C посреди блока проходил мимо отката, и
            # `finally` в `run` коммитил вместе со статусом прогона половину
            # блока — лица без опубликованных вырезок и поставленные в очередь
            # удаления прежних (ревью 2026-10-04).
            conn.rollback()
            raise

        # Файлы — только после коммита: до него любая ошибка следующего кадра
        # откатила бы строки, но не байты (FINDINGS, 2026-08-12). Очередь
        # удалений закрывается тем же порядком — сперва база, потом диск.
        publish_crops(conn, self.crops, staged, counters=self.counters,
                      keep_crops=self.keep_crops, rel_paths=rel_paths)
        cache.sweep_deletions(conn, self.config.storage.cache,
                              previews_root=self.config.storage.previews)

    # -- цикл ----------------------------------------------------------------

    def run(self, *, restart: bool = False, limit: int | None = None,
            sample: int | None = None, seed: int = SAMPLE_SEED) -> FaceResult:
        started = time.perf_counter()
        conn = self.conn
        passport = {**self.pipeline.describe(), "analysis_max_side": ANALYSIS_MAX_SIDE}
        run_id = open_run(conn, passport=passport)
        conn.commit()

        status = "completed"
        try:
            # Очередь выбирается уже под `finally`: строка прогона закоммичена
            # выше, и отказ здесь оставлял её `running` — карточка здоровья
            # показывала оборванный этап, а следующий запуск закрывал его как
            # `interrupted`, хотя он упал (FINDINGS, 2026-09-26; тот же дефект в
            # `geo/trackruns.py` закрыт 2026-08-15).
            items = self.pending(restart=restart, limit=limit, sample=sample,
                                 seed=seed)
            self.counters.pending = len(items)
            applog.event(log, logging.INFO, "faces started", run_id=run_id,
                         pending=len(items), signature=signature())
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

        applog.event(log, logging.INFO, "faces finished", run_id=run_id,
                     status=status, **self.counters.as_dict())
        return FaceResult(run_id=run_id, status=status, counters=self.counters,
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
                faces = self._analyze(loaded["item"], loaded["frame"])
            except Exception as exc:  # noqa: BLE001
                outcomes.append((loaded["item"], exc))
                continue
            outcomes.append({"item": loaded["item"], "faces": faces})
        return outcomes


def replace_faces(conn, run_id: int, media_id: int, faces: list[dict], *,
                  crops_root, model_name: str, model_sha256: str,
                  counters: FaceCounters, staged: list,
                  rel_path: str | None = None) -> list[int]:
    """Заменяет лица файла и восстанавливает связь ручной разметки.

    Строки детекции пересоздаются целиком — повторный анализ не должен плодить
    дубликаты лиц. Ручные метки при этом не трогаются: они хранят собственную
    геометрию и переприсоединяются к новым строкам. Метка, для которой рамки не
    нашлось, не удаляется — она остаётся без привязки и видна в счётчиках:
    молча выбросить ручное решение хуже, чем показать, что оно осиротело. И
    осиротение обратимо: если следующий прогон вернёт ту же рамку, метка снова
    к ней присоединится — геометрия метки хранится в её ключе и живёт дольше
    строки детекции.

    **Файлы кэша здесь не трогаются вовсе.** Раньше вырезки и писались, и
    удалялись прямо тут — то есть внутри чужой транзакции, которая может
    откатиться: ошибка на следующем кадре блока возвращала строки базы, но не
    байты. Получались одновременно пропавшие вырезки (база ссылается на
    удалённое) и неучтённая биометрия (новые файлы без единой ссылки)
    — FINDINGS, 2026-08-12. Теперь удаление уходит в очередь `cache_deletions`
    (откатывается вместе с транзакцией и исполняется после коммита), а новые
    вырезки складываются в `staged` и публикуются `publish_crops` — после
    коммита и с проставлением `crop_key` вторым шагом.

    Порядок «строка сперва без ключа, ключ после файла» выбран не ради красоты:
    обрыв между коммитом и записью оставляет `crop_key IS NULL`, а это ровно то
    состояние, которое умеет починить `faces crops` (`backfill_crops`). Обратный
    порядок оставил бы ссылку на файл, которого нет, и чинить её было бы нечем.
    """
    labels = [dict(row) for row in conn.execute(
        "SELECT a.id, a.geom_key, d.bbox_x, d.bbox_y, d.bbox_w, d.bbox_h "
        "FROM face_assignments a "
        "LEFT JOIN face_detections d ON d.id = a.face_id "
        "WHERE a.media_id = ?", (media_id,))]

    previous = {row["crop_key"] for row in conn.execute(
        "SELECT crop_key FROM face_detections WHERE media_id = ?", (media_id,))
        if row["crop_key"]}
    conn.execute("DELETE FROM face_detections WHERE media_id = ?", (media_id,))

    now = utcnow()
    stored: list[dict] = []
    pending: list[tuple[int, str, bytes]] = []
    for face in faces:
        # Вырезка готовится всегда: без неё нечего показать в очереди проверки.
        # Удаляется она после подтверждения лица (`people.confirm`), если
        # постоянное хранение не включено настройкой (раздел 2.5 плана).
        key = None
        if face.get("crop"):
            key = cache.face_crop_key(media_id, face["ordinal"], CROP_VERSION)
            previous.discard(key)
        else:
            # Пустой результат `crop_bytes` — вырожденная рамка или отказ
            # кодировщика. Молчать здесь нельзя: лицо навсегда остаётся без
            # вырезки, а в очереди проверки это выглядит как последствие
            # подтверждения, которого не было.
            counters.crops_missing += 1
            record_error(conn, media_id=media_id, run_id=None, rel_path=rel_path,
                         stage=CROP_STAGE,
                         classified=errors.Classified(
                             errors.CROP_MISSING, True, None,
                             f"вырезка лица {face['ordinal']} не получилась: "
                             "вырожденная рамка или отказ кодировщика"))
        cursor = conn.execute(
            "INSERT INTO face_detections (media_id, analysis_run_id, ordinal, "
            "bbox_x, bbox_y, bbox_w, bbox_h, landmarks, det_score, face_px, "
            "sharpness, frontality, quality, quality_bin, truncated, crop_key, "
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (media_id, run_id, face["ordinal"], *face["bbox"], face["landmarks"],
             face["det_score"], face["face_px"], face["sharpness"],
             face["frontality"], face["quality"], face["quality_bin"],
             face["truncated"], None, now))
        face_id = int(cursor.lastrowid)
        if key is not None:
            pending.append((face_id, key, face["crop"]))
        conn.execute(
            "INSERT INTO face_embeddings (face_id, vector, dim, model_name, "
            "model_sha256, preprocessing_id) VALUES (?,?,?,?,?,?)",
            (face_id, face["vector"].tobytes(), int(face["vector"].size),
             model_name, model_sha256, embed.PREPROCESSING_ID))
        stored.append({"id": face_id, "geom_key": face["geom_key"],
                       "bbox_x": face["bbox"][0], "bbox_y": face["bbox"][1],
                       "bbox_w": face["bbox"][2], "bbox_h": face["bbox"][3]})

    for key in previous:
        cache.enqueue_deletion(conn, cache.KIND_FACE_CROPS, key, reason="replace")

    staged.extend(pending)
    from . import tasks  # noqa: PLC0415 — отсрочка переживает замену детекций
    tasks.relink(conn, media_id, stored)

    if labels:
        # Метке, уже оставшейся без привязки на прошлом прогоне, рамку берём из
        # её собственного ключа. Раньше такие метки просто отбрасывались перед
        # relink — и не возвращались никогда, даже когда детекция находила ровно
        # ту же рамку: осиротение оказывалось необратимым, хотя документировано
        # как временное состояние (FINDINGS, 2026-08-09). Восстановить рамку
        # обязательно: второй проход relink считает IoU и на `None` упал бы.
        # Один якорь может хранить несколько отказов по разным людям. Рамка
        # участвует в сопоставлении один раз, решение переносится для каждой строки.
        anchors = {}
        attached = {}
        for item in labels:
            if item["bbox_x"] is not None:
                match_key = identity.geom_key(item["bbox_x"], item["bbox_y"],
                                              item["bbox_w"], item["bbox_h"])
                attached[item["geom_key"]] = match_key
                anchors.setdefault(match_key, {**item, "geom_key": match_key})
        for item in labels:
            key = item["geom_key"]
            if key in attached:
                continue
            box = identity.box_of_key(key)
            if box is None:
                continue
            anchors.setdefault(key, {**item, "bbox_x": box[0],
                               "bbox_y": box[1], "bbox_w": box[2], "bbox_h": box[3]})
        mapping = identity.relink(list(anchors.values()), stored)
        for label in labels:
            key = label["geom_key"]
            anchor = anchors.get(attached.get(key, key))
            target = mapping.get(anchor["id"]) if anchor else None
            conn.execute("UPDATE face_assignments SET face_id = ? WHERE id = ?",
                         (target, label["id"]))
            if target is not None:
                counters.relinked += 1
            else:
                counters.orphaned += 1
    return [item["id"] for item in stored]


# Условие «лицо ещё ждёт вырезку», проверяемое в той же строке UPDATE, что
# проставляет ключ. Одного `crop_key IS NULL` мало: подтверждение лица без
# вырезки ничего не пишет, и ключ получало уже подтверждённое лицо — между
# выбором работы и записью байтов человек успевает решить в вебе, а веб
# `catalog.lock` не берёт (FINDINGS, 2026-09-26). Одно на детекцию и достройку:
# второе условие («решения нет вовсе») разводило их на отклонённых лицах.
NOT_CONFIRMED = ("NOT EXISTS (SELECT 1 FROM face_assignments a WHERE "
                 "a.face_id = face_detections.id AND a.status = 'confirmed')")


def _attach_crop(conn, face_id: int, key: str, condition: str | None) -> int | None:
    """Проставляет ключ записанной вырезки; не вышло — хоронит её байты.

    Вызывается внутри транзакции. Файл уже на диске, и без ссылки на него это
    ровно та неучтённая биометрия, от которой заведена очередь удалений. В
    очередь он уходит, только если ключ не занят другой строкой: ключ
    детерминирован (кадр + номер лица), и новая детекция того же кадра получает
    тот же.
    """
    query = ("UPDATE face_detections SET crop_key = ? WHERE id = ? "
             "AND crop_key IS NULL")
    if condition:
        query += f" AND {condition}"
    row = conn.execute(query + " RETURNING media_id", (key, face_id)).fetchone()
    if row is not None:
        cache.cancel_deletion(conn, cache.KIND_FACE_CROPS, key)
        return int(row["media_id"])
    if conn.execute("SELECT 1 FROM face_detections WHERE crop_key = ?",
                    (key,)).fetchone() is None:
        cache.enqueue_deletion(conn, cache.KIND_FACE_CROPS, key, reason="confirm")
    return None


def _resolve_crop_errors(conn, media_ids: set[int], condition: str | None) -> None:
    # Ошибка относится к целому кадру: одна вырезка не исправляет его,
    # пока хотя бы одна другая всё ещё ждёт записи.
    missing = ("SELECT 1 FROM face_detections "
               "WHERE media_id = file_errors.media_id AND crop_key IS NULL")
    if condition:
        missing += " AND " + condition
    now = utcnow()
    conn.executemany("UPDATE file_errors SET resolved_at = ? WHERE media_id = ? "
                     f"AND stage = ? AND resolved_at IS NULL AND NOT EXISTS ({missing})",
                     [(now, media_id, CROP_STAGE) for media_id in media_ids])


def publish_crops(conn, crops_root, staged: list[tuple[int, str, bytes]], *,
                  counters: FaceCounters, keep_crops: bool = False,
                  rel_paths: dict[int, str] | None = None) -> int:
    """Записывает подготовленные вырезки и проставляет `crop_key`. После коммита.

    Лицо, к которому после `relink` вернулось подтверждение человека, вырезки не
    получает. Прежний порядок публиковал её безусловно: человек подтверждал лицо
    (вырезка удалялась по разделу 2.5), следующая детекция находила ту же рамку,
    `relink` возвращал решение — и биометрическая копия, которую велели стереть,
    появлялась снова, без единого нового решения (FINDINGS, 2026-08-12).
    Настройка `[faces].keep_crops` этот запрет снимает: она и означает «хранить».
    """
    if not staged:
        return 0

    attached = 0
    repaired_media: set[int] = set()
    condition = None if keep_crops else NOT_CONFIRMED
    for face_id, key, data in staged:
        # Запись и появление ссылки согласованы со сводом и подтверждением.
        # Один медленный SMB-запрос не держит транзакцию на весь пакет.
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            if conn.execute(
                    "SELECT 1 FROM face_detections WHERE id = ? AND crop_key IS NULL"
                    + (f" AND {condition}" if condition else ""), (face_id,)).fetchone() is None:
                if conn.execute("SELECT 1 FROM face_detections WHERE crop_key = ?",
                                (key,)).fetchone() is not None:
                    continue
                cache.enqueue_deletion(conn, cache.KIND_FACE_CROPS, key, reason="confirm")
                continue
            try:
                cache.write(crops_root, key, data)
            except OSError as exc:
                counters.crops_missing += 1
                media = conn.execute("SELECT media_id FROM face_detections WHERE id = ?",
                                     (face_id,)).fetchone()
                media_id = int(media["media_id"]) if media else None
                record_error(conn, media_id=media_id, run_id=None,
                             rel_path=(rel_paths or {}).get(media_id), stage=CROP_STAGE,
                             classified=errors.Classified(
                                 errors.CROP_MISSING, True, None,
                                 f"вырезка лица {face_id} не записана: {exc}"))
                continue
            media_id = _attach_crop(conn, face_id, key, condition)
            if media_id is not None:
                attached += 1
                repaired_media.add(media_id)
    if repaired_media:
        with conn:
            _resolve_crop_errors(conn, repaired_media, condition)
    counters.crops += attached
    return attached


def _touches_edge(face, width: int, height: int) -> bool:
    """Рамка упирается в край кадра: у лица отрезана часть признаков."""
    edge = 1.0
    return (face.x1 <= edge or face.y1 <= edge
            or face.x2 >= width - edge or face.y2 >= height - edge)


def _mark_job(conn, media_id: int, run_id: int, status: str) -> None:
    conn.execute(
        "INSERT INTO job_results (stage, media_id, analysis_run_id, status, attempts, "
        "started_at, finished_at) VALUES (?,?,?,?,1,?,?) "
        "ON CONFLICT(stage, media_id) DO UPDATE SET "
        "analysis_run_id = excluded.analysis_run_id, status = excluded.status, "
        "attempts = job_results.attempts + 1, finished_at = excluded.finished_at",
        (STAGE, media_id, run_id, status, utcnow(), utcnow()))


def _classify(exc: BaseException):
    from ..media.runner import classify  # noqa: PLC0415 — общая таблица категорий

    return classify(exc)


def detect_faces(config: Config, conn, *, restart: bool = False,
                 limit: int | None = None, sample: int | None = None,
                 seed: int = SAMPLE_SEED, progress=None,
                 verify_models: bool = True) -> FaceResult:
    return Detector(config, conn, progress=progress, verify_models=verify_models).run(
        restart=restart, limit=limit, sample=sample, seed=seed)


# --- достройка вырезок ------------------------------------------------------

@dataclass
class CropFixCounters:
    faces: int = 0
    media: int = 0
    restored: int = 0
    still_empty: int = 0
    errors: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return {key: value for key, value in self.__dict__.items()}


# Лица без вырезки, которые не подтверждены. Условие о подтверждении здесь
# главное: после него вырезка удаляется намеренно (раздел 2.5 плана), и
# «достройка», не различающая эти два случая, восстанавливала бы биометрию,
# которую человек уже велел стереть. Удаляет её только подтверждение
# (`faces/people.py`); отказ «это не он» и «чужой» вырезку оставляют, и детекция
# пишет её таким лицам (`publish_crops`, `NOT_CONFIRMED`). Здесь стояло «нет
# никакого решения», и отклонённому лицу потерянная вырезка не возвращалась,
# хотя повторная детекция её давала (ревью 2026-10-26).
MISSING_CROPS_QUERY = """
SELECT d.id, d.media_id, d.ordinal, d.bbox_x, d.bbox_y, d.bbox_w, d.bbox_h,
       f.rel_path, f.size
FROM face_detections d
JOIN media_files f ON f.id = d.media_id
WHERE d.crop_key IS NULL
  AND f.state = 'indexed'
  AND NOT EXISTS (SELECT 1 FROM face_assignments a
                  WHERE a.face_id = d.id AND a.status = 'confirmed')
ORDER BY d.media_id, d.ordinal
"""


def missing_crops(conn) -> list[dict]:
    return [dict(row) for row in conn.execute(MISSING_CROPS_QUERY)]


def backfill_crops(config: Config, conn, *, limit: int | None = None,
                   progress=None) -> CropFixCounters:
    """Достраивает пропавшие вырезки, не трогая ничего больше.

    Точечная операция вместо `faces detect --restart`: пересчёт всего архива
    ради двух десятков вырезок стоит семнадцать часов и меняет `analysis_run_id`
    у всех лиц — то есть обесценивает связь с уже посчитанными этапами.

    Кадр читается и декодируется тем же `frame_of` с той же верхней границей
    стороны, поэтому нормализованные рамки указывают туда же, куда указывали при
    детекции. Ни строки детекции, ни эмбеддинги не пересоздаются: вырезка —
    производное для показа человеку, а не результат анализа.
    """
    started = time.perf_counter()
    counters = CropFixCounters()
    walker = Walker(config.archive.path)
    crops_root = cache.face_crops_root(config.storage.cache)

    by_media: dict[int, list[dict]] = {}
    for row in missing_crops(conn):
        by_media.setdefault(int(row["media_id"]), []).append(row)
    chosen = list(by_media.items())[:limit] if limit else list(by_media.items())
    counters.media = len(chosen)
    counters.faces = sum(len(items) for _, items in chosen)

    for done, (media_id, items) in enumerate(chosen, start=1):
        first = items[0]
        try:
            if first["size"] and first["size"] > MAX_IN_MEMORY_BYTES:
                raise decode.MemoryBudgetExceeded(
                    f"файл {first['size'] / 1024 / 1024:.0f} МБ — читать в "
                    "память целиком не будем")
            frame = frame_of(read_all(walker.absolute(first["rel_path"])))
        except Exception as exc:  # noqa: BLE001 — один кадр не рушит проход
            conn.execute("BEGIN IMMEDIATE")
            try:
                record_error(conn, media_id=media_id, run_id=None,
                             rel_path=first["rel_path"], stage=CROP_STAGE,
                             classified=_classify(exc))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            counters.errors += 1
            if progress:
                progress(done, len(chosen))
            continue

        height, width = frame.shape[:2]
        # Байты — вне транзакции, ключ — после них, тем же порядком, что у
        # `publish_crops`. Прежде файл писался внутри BEGIN IMMEDIATE: отказ
        # записи следующего лица того же кадра откатывал уже проставленный
        # `crop_key`, а байты оставались. Пока лицо без решения, их перезапишет
        # следующая достройка (ключ детерминирован), но подтверждению такого
        # лица удалять нечего — ключ пуст, — и копия биометрии жила без единой
        # ссылки (FINDINGS, 2026-09-26). Отказ записи одной вырезки поэтому —
        # ошибка этой вырезки, а не всего прохода, как и при детекции.
        written: list[tuple[int, str]] = []
        failures: list[tuple[int, OSError]] = []
        for row in items:
            box = (row["bbox_x"] * width, row["bbox_y"] * height,
                   (row["bbox_x"] + row["bbox_w"]) * width,
                   (row["bbox_y"] + row["bbox_h"]) * height)
            data = crop_bytes(frame, box)
            if not data:
                counters.still_empty += 1
                continue
            key = cache.face_crop_key(media_id, row["ordinal"], CROP_VERSION)
            try:
                cache.write(crops_root, key, data)
            except OSError as exc:  # noqa: PERF203 — одна вырезка не рушит кадр
                failures.append((row["ordinal"], exc))
                continue
            written.append((row["id"], key))

        attached = 0
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Условие то же, что у выборки `MISSING_CROPS_QUERY`: очередь
            # прочитана в начале прохода, а подтверждение могло прийти за
            # часы до этого кадра.
            for face_id, key in written:
                attached += _attach_crop(conn, face_id, key, NOT_CONFIRMED) is not None
            if attached:
                _resolve_crop_errors(conn, {media_id}, NOT_CONFIRMED)
            for ordinal, exc in failures:
                record_error(conn, media_id=media_id, run_id=None,
                             rel_path=first["rel_path"], stage=CROP_STAGE,
                             classified=errors.Classified(
                                 errors.CROP_MISSING, True, None,
                                 f"вырезка лица {ordinal} не записана: {exc}"))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        counters.restored += attached
        counters.errors += len(failures)
        if progress:
            progress(done, len(chosen))

    # Вырезки лиц, решённых во время прохода, стоят в очереди — диск после базы.
    cache.sweep_deletions(conn, config.storage.cache, previews_root=config.storage.previews)
    counters.seconds = round(time.perf_counter() - started, 1)
    applog.event(log, logging.INFO, "face crops backfilled",
                 **counters.as_dict())
    db.checkpoint(conn)
    return counters


# --- отчёт ------------------------------------------------------------------

def write_report(config: Config, conn, result: FaceResult) -> Path:
    counters = result.counters
    totals = conn.execute(
        "SELECT COUNT(*) AS faces, COUNT(DISTINCT media_id) AS media, "
        "AVG(det_score) AS score, AVG(quality) AS quality, "
        "SUM(truncated) AS truncated FROM face_detections").fetchone()
    bins = list(conn.execute(
        "SELECT quality_bin, COUNT(*) AS n, AVG(face_px) AS px FROM face_detections "
        "GROUP BY quality_bin ORDER BY quality_bin"))
    per_year = list(conn.execute(
        "SELECT substr(ed.effective_at, 1, 4) AS year, "
        "COUNT(DISTINCT f.id) AS media, COUNT(d.id) AS faces "
        "FROM media_files f "
        "JOIN media_effective_dates ed ON ed.media_id = f.id "
        "LEFT JOIN face_detections d ON d.media_id = f.id "
        "JOIN job_results j ON j.media_id = f.id AND j.stage = 'faces' "
        "AND j.status = 'succeeded' "
        "GROUP BY year ORDER BY year"))
    crowded = list(conn.execute(
        "SELECT f.rel_path, COUNT(d.id) AS faces FROM face_detections d "
        "JOIN media_files f ON f.id = d.media_id GROUP BY d.media_id "
        "ORDER BY faces DESC LIMIT 10"))

    lines = [
        f"# Лица, прогон #{result.run_id} — "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        f"Подпись конвейера: `{signature()}`  ",
        f"Статус: **{result.status}**, длительность {counters.seconds} с",
        "",
        "## Паспорт прогона", "", "| Параметр | Значение |", "|---|---|",
    ]
    lines += [f"| {name} | `{value}` |" for name, value in result.passport.items()]

    lines += ["", "## Счётчики прогона", "", "| Величина | Значение |", "|---|---|"]
    lines += [f"| {name} | {value} |" for name, value in counters.as_dict().items()
              if name != "by_bin"]

    lines += ["", "## Найденные лица", "", "| Величина | Значение |", "|---|---|",
              f"| всего лиц | {totals['faces'] or 0} |",
              f"| кадров с лицами | {totals['media'] or 0} |",
              f"| средняя уверенность детектора | {(totals['score'] or 0):.3f} |",
              f"| средняя пригодность | {(totals['quality'] or 0):.3f} |",
              f"| обрезано краем кадра | {totals['truncated'] or 0} |"]

    lines += ["", "## Пригодность по бинам", "",
              "| Бин | Лиц | Средний размер, px |", "|---|---|---|"]
    lines += [f"| {row['quality_bin']} | {row['n']} | {(row['px'] or 0):.0f} |"
              for row in bins]
    lines += ["",
              "Нижний бин в зону пакетного подтверждения не попадает никогда: "
              "маленькое, размытое или профильное лицо даёт высокое сходство "
              "случайно чаще, чем по делу."]

    lines += ["", "## По годам", "", "| Год | Кадров | Лиц | Лиц на кадр |",
              "|---|---|---|---|"]
    for row in per_year:
        share = row["faces"] / row["media"] if row["media"] else 0
        lines.append(f"| {row['year'] or '—'} | {row['media']} | {row['faces']} | "
                     f"{share:.2f} |")

    lines += ["", "## Кадры с наибольшим числом лиц", "", "| Файл | Лиц |", "|---|---|"]
    lines += [f"| `{row['rel_path']}` | {row['faces']} |" for row in crowded]

    lines += ["", "---", "",
              "Этап 6 не присваивает имён: он находит лица и считает эмбеддинги. "
              "Имена появляются только после ручных эталонов и подтверждений "
              "(`photoorg faces suggest`, интерфейс).",
              "", "Отчёт содержит реальные пути и в Git не попадает."]

    config.storage.reports.mkdir(parents=True, exist_ok=True)
    path = Path(config.storage.reports) / f"faces-{result.run_id:04d}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path
