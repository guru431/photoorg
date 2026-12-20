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

    Полный перебор: 113 117 векторов по 512 чисел — это одно умножение матрицы
    на вектор, десятки миллисекунд. Приблизительный поиск здесь не нужен ровно
    по той же причине, по которой он не нужен кластеризации.
    """
    matrix = embcache.load(conn, config.storage.cache)
    if not len(matrix):
        return []

    probe = np.asarray(vector, dtype=np.float32).reshape(-1)
    if probe.shape[0] != matrix.vectors.shape[1]:
        raise ReviewError(
            f"вектор длиной {probe.shape[0]} несопоставим с архивом "
            f"({matrix.vectors.shape[1]}): эмбеддинги посчитаны другой моделью")

    similarity = matrix.vectors @ probe
    if exclude is not None:
        similarity[matrix.face_ids == exclude] = -2.0
    count = min(limit, similarity.shape[0])
    top = np.argpartition(-similarity, count - 1)[:count]
    order = np.lexsort((matrix.face_ids[top], -similarity[top]))
    chosen = top[order]

    face_ids = [int(matrix.face_ids[position]) for position in chosen]
    scores = {face_id: float(similarity[position])
              for face_id, position in zip(face_ids, chosen)}
    query = MATCH_QUERY.format(placeholders=",".join("?" * len(face_ids)))
    rows = {int(row["face_id"]): dict(row) for row in conn.execute(query, face_ids)}

    result = []
    for face_id in face_ids:
        row = rows.get(face_id)
        if row is None:
            continue          # лицо исчезло между матрицей и базой — не показываем
        row["similarity"] = scores[face_id]
        result.append(row)
    return result


def similar_to(config: Config, conn, face_id: int, *, limit: int = LIMIT) -> list[dict]:
    """Похожие на лицо, которое уже есть в архиве. Модель для этого не нужна."""
    row = conn.execute("SELECT vector FROM face_embeddings WHERE face_id = ?",
                       (face_id,)).fetchone()
    if row is None:
        raise ReviewError(f"у лица {face_id} нет эмбеддинга: сравнивать нечем")
    vector = np.frombuffer(row["vector"], dtype=np.float32)
    return search(config, conn, vector, limit=limit, exclude=face_id)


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
