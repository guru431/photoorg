"""Снимок задания и отсрочка живут отдельно от ответа о личности.

Идентификатор детекции SQLite переиспользует. Снимок страницы связывает его
с кадром, прогоном и геометрией; проверка выполняется внутри транзакции ответа.
Долговечная отсрочка привязана к геометрии, как ручная разметка.
"""

from __future__ import annotations

from datetime import datetime, timezone
import uuid

from ..db import utcnow
from ..review import ReviewError, audit
from . import identity


def snapshot(row) -> str:
    key = identity.geom_key(*(row[name] for name in
                              ("bbox_x", "bbox_y", "bbox_w", "bbox_h")))
    return f"{row['media_id']}:{row['analysis_run_id']}:{key}"


def guard(conn, face_id: int, expected: str) -> None:
    row = conn.execute("SELECT * FROM face_detections WHERE id = ?", (face_id,)).fetchone()
    if row is None or not expected or snapshot(row) != expected:
        raise ReviewError("лицо изменилось после открытия страницы. Обновите страницу и повторите решение")


def defer(conn, face_id: int, *, reason: str = "", until: str | None = None) -> int:
    if len(reason) > 1000:
        raise ReviewError("причина отсрочки — не длиннее 1000 знаков")
    if until:
        try:
            stamp = datetime.fromisoformat(until)
            if len(until) == 10:
                stamp = stamp.replace(tzinfo=timezone.utc)
            if stamp.tzinfo is None:
                raise ValueError("нужен часовой пояс")
            until = stamp.astimezone(timezone.utc).isoformat(timespec="seconds")
            if until <= utcnow():
                raise ValueError("срок уже наступил")
        except ValueError as exc:
            raise ReviewError("срок возврата — будущая дата ГГГГ-ММ-ДД (UTC)") from exc
    row = conn.execute("SELECT * FROM face_detections WHERE id = ?", (face_id,)).fetchone()
    if row is None:
        raise ReviewError("лица больше нет — обновите страницу")
    key = snapshot(row).split(":", 2)[2]
    cursor = conn.execute(
        "INSERT INTO face_deferrals (media_id, geom_key, face_id, reason, until_at, created_at) "
        "VALUES (?,?,?,?,?,?) ON CONFLICT(media_id, geom_key) DO UPDATE SET "
        "face_id=excluded.face_id, reason=excluded.reason, until_at=excluded.until_at, "
        "created_at=excluded.created_at RETURNING id",
        (row["media_id"], key, face_id, reason.strip(), until, utcnow()))
    deferred_id = int(cursor.fetchone()[0])
    audit(conn, action="face-defer", object_type="face_deferral", object_id=deferred_id,
          old_value=None, new_value=reason.strip() or None, batch_id=uuid.uuid4().hex)
    return deferred_id


def cancel(conn, deferred_id: int) -> None:
    row = conn.execute("SELECT reason FROM face_deferrals WHERE id=?", (deferred_id,)).fetchone()
    if row is None:
        raise ReviewError("отсрочка не найдена — обновите страницу")
    conn.execute("DELETE FROM face_deferrals WHERE id=?", (deferred_id,))
    audit(conn, action="face-resume", object_type="face_deferral", object_id=deferred_id,
          old_value=row["reason"], new_value=None, batch_id=uuid.uuid4().hex)


def listing(conn) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT q.*, f.rel_path, d.crop_key, d.analysis_run_id, d.bbox_x, d.bbox_y, "
        "d.bbox_w, d.bbox_h FROM face_deferrals q "
        "JOIN media_files f ON f.id=q.media_id "
        "LEFT JOIN face_detections d ON d.id=q.face_id ORDER BY q.created_at, q.id")]


def relink(conn, media_id: int, detections: list[dict]) -> None:
    labels = [dict(row) for row in conn.execute(
        "SELECT id, geom_key FROM face_deferrals WHERE media_id=?", (media_id,))]
    for row in labels:
        box = identity.box_of_key(row["geom_key"])
        if box:
            row.update(zip(("bbox_x", "bbox_y", "bbox_w", "bbox_h"), box))
    mapping = identity.relink([row for row in labels if "bbox_x" in row], detections)
    for row in labels:
        conn.execute("UPDATE face_deferrals SET face_id=? WHERE id=?",
                     (mapping.get(row["id"]), row["id"]))


# SQLite и db.utcnow используют одинаковый UTC ISO формат; сравнение не зависит
# от локальной даты сервера, а наступивший срок возвращает задачу без фонового job.
AVAILABLE_SQL = (
    "NOT EXISTS (SELECT 1 FROM face_deferrals fd WHERE fd.face_id=d.id "
    "AND (fd.until_at IS NULL OR fd.until_at > photoorg_now())) ")
