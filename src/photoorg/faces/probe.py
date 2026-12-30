r"""Поиск лица по образцу и по лицу из архива (этап 1b).

Два входа в одну и ту же арифметику: вектор сравнивается со всей матрицей
эмбеддингов архива, и человек получает двести самых похожих лиц. Отличаются они
только тем, откуда берётся вектор — из загруженной фотографии или из уже
посчитанного лица.

**Загруженное фото не сохраняется нигде.** Ни на диск (даже временно), ни в
таблицы: эмбеддинг считается в памяти и там же остаётся, вырезка уходит в ответ
`data:`-URL'ом, а в `audit_log` попадает только факт поиска — без имени файла,
без размера, без сходств. Это прямое следствие раздела 2.5 плана: приложение не
заводит новых мест хранения биометрии молча. Человек, ищущий по фотографии
знакомого, не обязан оставлять её копию в архиве.

Результат поиска — **не решение**. Он не пишет ни подтверждений, ни
предложений: чтобы сходство стало именем, человек нажимает кнопку на найденном
лице, и это обычный путь через `faces/people.py`.
"""

from __future__ import annotations

import base64
import uuid
from dataclasses import dataclass, field
from heapq import nlargest

import numpy as np

from ..config import Config
from ..review import ReviewError, audit
from . import embcache

#: Сколько лиц показывается. Двести — это десяток экранов сетки: больше человек
#: за один заход всё равно не просматривает, а запрос дорожает линейно.
LIMIT = 200

#: Потолок загружаемого файла. Тридцати мегабайт хватает любому JPEG с
#: телефона или зеркалки; всё, что больше, — это не фотография знакомого.
MAX_UPLOAD = 30 * 1024 * 1024
SCORE_BATCH = 2048


@dataclass
class ProbeResult:
    """Найденное по образцу. `crop` — вырезка запроса для показа, не для хранения."""
    matches: list = field(default_factory=list)
    crop: str | None = None
    faces_found: int = 0
    quality_bin: str | None = None


MATCH_QUERY = """
SELECT d.id AS face_id, d.media_id, d.crop_key, d.quality_bin, f.rel_path,
       ed.effective_at AS taken_at,
       a.status AS decision, a.person_id AS decided_id, p.name AS decided_name
FROM face_detections d
JOIN media_files f ON f.id = d.media_id
JOIN media_effective_dates ed ON ed.media_id = d.media_id
LEFT JOIN face_assignments a ON a.face_id = d.id
     AND a.status IN ('confirmed', 'not-in-directory')
LEFT JOIN people p ON p.id = a.person_id
WHERE d.id IN ({placeholders})
"""


def search(config: Config, conn, vector: np.ndarray, *, limit: int = LIMIT,
           exclude: int | None = None) -> list[dict]:
    """Вектор → самые похожие лица архива, от большего сходства к меньшему.

    Читает согласованный снимок небольшими блоками. Результат не оставляет
    полной копии эмбеддингов в памяти или на диске после запроса.
    """
    owned = not conn.in_transaction
    if owned:
        conn.execute("BEGIN")
    try:
        return _search_snapshot(config, conn, vector, limit=limit, exclude=exclude, use_cache=owned)
    finally:
        if owned:
            conn.rollback()


def _search_snapshot(config: Config, conn, vector: np.ndarray, *, limit: int,
                     exclude: int | None, use_cache: bool) -> list[dict]:
    probe = np.asarray(vector, dtype=np.float32).reshape(-1)
    limit = min(limit, LIMIT)
    if limit <= 0:
        return []

    def scores():
        query = conn.execute(
            "SELECT face_id, dim, preprocessing_id, model_sha256, vector "
            "FROM face_embeddings ORDER BY face_id")
        model = None
        while rows := query.fetchmany(SCORE_BATCH):
            vectors = np.empty((len(rows), len(probe)), dtype=np.float32)
            for index, row in enumerate(rows):
                signature = row["preprocessing_id"], row["model_sha256"]
                if model is not None and signature != model:
                    raise ReviewError("в архиве разные модели лиц. Пересчитайте эмбеддинги одной моделью")
                model = signature
                embedding = np.frombuffer(row["vector"], dtype=np.float32)
                if embedding.size != row["dim"] or embedding.size != len(probe):
                    raise ReviewError("вектор образца несовместим с эмбеддингами архива")
                vectors[index] = embedding
            for row, similarity in zip(rows, vectors @ probe):
                if row["face_id"] != exclude:
                    yield float(similarity), -int(row["face_id"])

    top = (embcache.cached_top(conn, config.storage.cache, probe, exclude=exclude, limit=limit)
           if use_cache else None)
    if top is None:
        top = nlargest(limit, scores())
    if not top:
        return []
    face_ids = [-index for _, index in top]
    sql = MATCH_QUERY.format(placeholders=",".join("?" * len(face_ids)))
    details = {int(row["face_id"]): dict(row) for row in conn.execute(sql, face_ids)}
    return [dict(details[-index], similarity=similarity)
            for similarity, index in top if -index in details]


def similar_to(config: Config, conn, face_id: int, *, limit: int = LIMIT) -> list[dict]:
    """Похожие на лицо, которое уже есть в архиве. Модель для этого не нужна."""
    owned = not conn.in_transaction
    if owned:
        conn.execute("BEGIN")
    try:
        row = conn.execute("SELECT vector FROM face_embeddings WHERE face_id = ?",
                           (face_id,)).fetchone()
        if row is None:
            raise ReviewError(f"у лица {face_id} нет эмбеддинга: сравнивать нечем")
        vector = np.frombuffer(row["vector"], dtype=np.float32)
        return _search_snapshot(config, conn, vector, limit=limit, exclude=face_id, use_cache=owned)
    finally:
        if owned:
            conn.rollback()


def from_image(config: Config, conn, data: bytes, *, limit: int = LIMIT,
               pipeline=None) -> ProbeResult:
    """Загруженный JPEG → похожие лица архива. Ничего никуда не записывается.

    Формат проверяется по содержимому, а не по имени и не по заголовку запроса:
    `frame_of` открывает картинку и отказывается работать, если это не JPEG.

    Если лиц на образце несколько, берётся самое крупное. Спрашивать «какое из
    них ваше» на этапе поиска незачем: человек видит вырезку в ответе и, если
    выбралось не то, обрежет фотографию сам.
    """
    if len(data) > MAX_UPLOAD:
        raise ReviewError(
            f"файл больше {MAX_UPLOAD // 1024 // 1024} МБ. Это ограничение на "
            "поиск, а не на архив: образцом служит обычная фотография")
    if not data:
        raise ReviewError("пустой файл")

    from . import runner  # noqa: PLC0415 — тянет Pillow и OpenCV

    frame = runner.frame_of(data)
    if pipeline is None:
        from .pipeline import Pipeline  # noqa: PLC0415

        pipeline = Pipeline(config.storage.models)

    found = pipeline.faces(frame)
    result = ProbeResult(faces_found=len(found))
    if not found:
        return result

    best = max(found, key=lambda item: item.detection.size)
    crop = runner.crop_bytes(frame, (best.detection.x1, best.detection.y1,
                                     best.detection.x2, best.detection.y2))
    if crop:
        # Вырезка уходит в разметку строкой и живёт ровно один ответ. Файла на
        # диске не появляется даже временного — иначе «не сохраняется нигде»
        # означало бы «сохраняется, но мы потом удалим».
        result.crop = "data:image/jpeg;base64," + base64.b64encode(crop).decode("ascii")

    height, width = frame.shape[:2]
    _, result.quality_bin = _quality_of(best, width, height)
    result.matches = search(config, conn, best.embedding, limit=limit)
    return result


def _quality_of(face, width: int, height: int) -> tuple[float, str]:
    from . import identity, runner  # noqa: PLC0415

    return identity.quality(
        face_px=face.detection.size,
        sharpness=runner.sharpness_of(face.aligned),
        front=identity.frontality(face.detection.landmarks),
        truncated=(face.detection.x1 <= 1 or face.detection.y1 <= 1
                   or face.detection.x2 >= width - 1
                   or face.detection.y2 >= height - 1))


def note_search(conn, *, kind: str, found: int) -> None:
    """Факт поиска в журнале: сколько лиц показано и какого рода был запрос.

    Ни имени файла, ни сходств, ни идентификаторов найденных лиц. Журнал должен
    отвечать на вопрос «искали ли по фотографии и когда», а не восстанавливать
    саму фотографию по следам.
    """
    audit(conn, action="face-probe", object_type="probe", object_id=None,
          old_value=kind, new_value=str(found), batch_id=uuid.uuid4().hex)
