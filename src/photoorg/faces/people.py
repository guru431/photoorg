r"""Справочник людей и ручные решения о лицах (этап 6).

Ручное решение здесь — единственный источник имён. Автоматика умеет только
предлагать (`faces/suggest.py`), и её результат живёт в отдельной таблице:
смешать их значило бы показывать догадку как факт (раздел 2.4 плана).

Три правила модуля:

* **метка держится за геометрию, а не за строку детекции.** Смена модели
  пересоздаёт `face_detections` целиком, и подтверждение, сославшееся на её id,
  исчезло бы вместе со строкой. Здесь хранится собственная копия рамки, а связь
  восстанавливается сопоставлением (`identity.relink`);
* **имена не попадают в `audit_log`.** Журнал хранит идентификаторы, имя
  подставляется при показе из `people`; поэтому удаление человека обезличивает
  историю само собой, а не отдельной чисткой текста;
* **отмена пакета возвращает состояние, а не удаляет строки.** Пакет может
  перекрыть прежнее ручное решение; удаление одних только своих строк оставило
  бы лицо вообще без решения. Снимок каждой затронутой строки пишется в
  `face_assignment_undo`, и отмена восстанавливает его одной транзакцией либо
  отказывается работать, если после пакета эти лица уже размечали;
* **удаление человека — полная операция.** Эмбеддинг лица и вырезка — это
  биометрия, а не кэш: из эмбеддинга частично восстановимо изображение лица
  (раздел 2.5 плана). `forget --purge` уносит и то и другое и честно перечисляет
  то, до чего дотянуться не может.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

from .. import directory as directory_mod
from ..db import utcnow
from ..media import cache
from ..review import AUTHOR, ReviewError, audit
from . import embcache, identity, validation


@dataclass(frozen=True)
class ForgetResult:
    person_id: int
    name: str
    assignments: int
    prototypes: int
    embeddings: int
    crops: int
    attributes: int
    cached_prototypes: int
    external: tuple[str, ...]


# --- справочник -------------------------------------------------------------

def add_person(conn, name: str, *, alias: str | None = None,
               birth_year: int | None = None, notes: str | None = None,
               author: str = AUTHOR, directory=None) -> int:
    """Заводит человека в общем справочнике и проецирует его в этот архив.

    Владелец записи — справочник, а не архивная база: иначе один и тот же
    человек существовал бы в двух базах двумя строками с разными
    идентификаторами, и `face_assignments.person_id` означал бы разное в
    зависимости от того, в каком архиве смотреть.

    `directory` — соединение со справочником, путь к нему или `None`. `None`
    означает «справочник рядом с этой базой»: пара «база и её справочник»
    сохраняется и там, куда рабочее пространство не доехало.
    """
    handle, owned = directory_mod.resolve(conn, directory)
    try:
        try:
            with directory_mod.write_transaction(handle):
                person_id = directory_mod.add_person(
                    handle, name, alias=alias, birth_year=birth_year, notes=notes)
        except directory_mod.DirectoryError as exc:
            raise ReviewError(str(exc)) from exc
        directory_mod.project(handle, conn)
    finally:
        if owned:
            handle.close()

    note_added(conn, person_id, author=author)
    return person_id


def note_added(conn, person_id: int, *, author: str = AUTHOR) -> None:
    row = person(conn, person_id)
    if row is None or conn.execute(
        "SELECT 1 FROM audit_log WHERE action = 'person-add' AND object_type = 'person' "
        "AND object_id = ?", (person_id,),
    ).fetchone():
        return
    # В журнал идёт псевдоним, а не имя: `audit_log` переживает удаление
    # человека, и имя в нём означало бы, что «полное удаление» неполно.
    audit(conn, action="person-add", object_type="person", object_id=person_id,
          old_value=None, new_value=row["alias"],
          batch_id=uuid.uuid4().hex, author=author)


def list_people(conn) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT p.*, "
        "(SELECT COUNT(*) FROM face_assignments a WHERE a.person_id = p.id "
        " AND a.status = 'confirmed') AS confirmed, "
        "(SELECT COUNT(*) FROM face_assignments a WHERE a.person_id = p.id "
        " AND a.status = 'rejected') AS rejected, "
        "(SELECT COUNT(*) FROM person_prototypes t WHERE t.person_id = p.id) "
        " AS prototypes, "
        "(SELECT COUNT(*) FROM face_suggestions s WHERE s.person_id = p.id "
        " AND s.zone <> 'unknown') AS suggested "
        "FROM people p ORDER BY p.name")]


def person(conn, person_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM people WHERE id = ?", (person_id,)).fetchone()
    return dict(row) if row else None


def set_threshold_delta(conn, person_id: int, delta: float, *,
                        author: str = AUTHOR, directory=None) -> None:
    """Персональная поправка порога. Разрешена только при достатке измерений.

    Поправка принадлежит человеку, а не архиву: она пишется в справочник и
    оттуда проецируется. Локальная правка означала бы, что один и тот же
    человек узнаётся в двух архивах по разным порогам.
    """
    total = conn.execute(
        "SELECT COUNT(*) AS n FROM face_assignments WHERE person_id = ? "
        "AND status IN ('confirmed', 'rejected')", (person_id,)).fetchone()["n"]
    if total < identity.PERSONAL_THRESHOLD_MIN:
        raise ReviewError(
            f"персональный порог требует не менее {identity.PERSONAL_THRESHOLD_MIN} "
            f"проверенных решений, есть {total}: на меньшем объёме это подгонка "
            "под шум, а не калибровка")

    handle, owned = directory_mod.resolve(conn, directory)
    try:
        try:
            with directory_mod.write_transaction(handle):
                directory_mod.update_person(handle, person_id, threshold_delta=float(delta))
        except directory_mod.DirectoryError as exc:
            raise ReviewError(str(exc)) from exc
        directory_mod.project(handle, conn)
    finally:
        if owned:
            handle.close()

    conn.execute("UPDATE people SET updated_at = ? WHERE id = ?",
                 (utcnow(), person_id))
    audit(conn, action="person-threshold", object_type="person", object_id=person_id,
          old_value=None, new_value=f"{delta:+.3f}", batch_id=uuid.uuid4().hex,
          author=author)


# --- решения о лицах --------------------------------------------------------

def face_row(conn, face_id: int) -> dict:
    row = conn.execute(
        "SELECT id, media_id, bbox_x, bbox_y, bbox_w, bbox_h, crop_key, quality_bin "
        "FROM face_detections WHERE id = ?", (face_id,)).fetchone()
    if row is None:
        raise ReviewError(f"лица {face_id} нет в индексе")
    return dict(row)


# Поля строки решения, которые отмена обязана вернуть в прежнее состояние.
# `media_id`, `geom_key` и `person_key` в список не входят: они образуют ключ и
# при замене не меняются.
_UNDO_FIELDS = ("person_id", "status", "source", "similarity", "margin",
                "validation_hold", "author", "created_at", "updated_at", "face_id")


def _current_row(conn, media_id: int, key: str, person_key: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM face_assignments WHERE media_id = ? AND geom_key = ? "
        "AND person_key = ?", (media_id, key, person_key)).fetchone()
    return dict(row) if row else None


def _record_undo(conn, *, batch_id: str, kind: str, media_id: int, key: str,
                 person_key: int, row: dict | None) -> None:
    """Снимок строки до изменения. Пишется на каждое решение, а не только на пакет:
    одиночное подтверждение тоже имеет свой batch_id и тоже должно отменяться."""
    values = {field: (row or {}).get(field) for field in _UNDO_FIELDS}
    conn.execute(
        "INSERT INTO face_assignment_undo (batch_id, kind, media_id, geom_key, "
        "person_key, person_id, status, source, similarity, margin, "
        "validation_hold, author, prev_batch_id, created_at, updated_at, face_id, "
        "recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (batch_id, kind, media_id, key, person_key, values["person_id"],
         values["status"], values["source"], values["similarity"], values["margin"],
         values["validation_hold"], values["author"], (row or {}).get("batch_id"),
         values["created_at"], values["updated_at"], values["face_id"], utcnow()))


def _upsert(conn, *, face: dict, person_id: int | None, status: str, source: str,
            similarity: float | None, margin: float | None, hold: int,
            batch_id: str, author: str) -> int:
    key = identity.geom_key(face["bbox_x"], face["bbox_y"],
                            face["bbox_w"], face["bbox_h"])
    previous = _current_row(conn, face["media_id"], key, person_id or 0)
    _record_undo(conn, batch_id=batch_id,
                 kind="replaced" if previous else "created",
                 media_id=face["media_id"], key=key, person_key=person_id or 0,
                 row=previous)
    now = utcnow()
    conn.execute(
        "INSERT INTO face_assignments (media_id, geom_key, person_id, person_key, "
        "status, source, similarity, margin, validation_hold, author, batch_id, "
        "created_at, updated_at, face_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        # `validation_hold` и `author` тоже обновляются. Иначе состав проверочной
        # выборки зависел бы от истории строки: ранее отклонённое лицо,
        # подтверждённое позже, сохраняло прежний признак, даже когда манифест
        # относит кадр к другой стороне разделения.
        "ON CONFLICT(media_id, geom_key, person_key) DO UPDATE SET "
        "status = excluded.status, source = excluded.source, "
        "similarity = excluded.similarity, margin = excluded.margin, "
        "validation_hold = excluded.validation_hold, author = excluded.author, "
        "batch_id = excluded.batch_id, updated_at = excluded.updated_at, "
        "face_id = excluded.face_id",
        (face["media_id"], key, person_id, person_id or 0, status, source, similarity,
         margin, hold, author, batch_id, now, now, face["id"]))
    row = conn.execute(
        "SELECT id FROM face_assignments WHERE media_id = ? AND geom_key = ? "
        "AND person_key = ?",
        (face["media_id"], key, person_id or 0)).fetchone()
    return int(row["id"])


def _drop_conflicting(conn, face: dict, key: str, *, condition: str,
                      params: tuple = (), batch_id: str, author: str) -> int:
    """Снимает несовместимые прежние решения по лицу, записав каждое в журнал."""
    query = ("SELECT * FROM face_assignments WHERE media_id = ? "
             "AND (geom_key = ? OR face_id = ?) AND (" + condition + ")")
    rows = [dict(row) for row in conn.execute(
        query, (face["media_id"], key, face["id"], *params))]
    for row in rows:
        audit(conn, action="face-decision-replaced", object_type="face_assignment",
              object_id=row["id"], old_value=row["status"],
              new_value=None, batch_id=batch_id, author=author)
        # Журнал фиксирует сам факт замены, но не даёт вернуть решение обратно:
        # для этого нужен полный снимок строки.
        _record_undo(conn, batch_id=batch_id, kind="deleted", media_id=row["media_id"],
                     key=row["geom_key"], person_key=row["person_key"], row=row)
        conn.execute("DELETE FROM face_assignments WHERE id = ?", (row["id"],))
    return len(rows)


def refresh_cluster_hints(conn, face_ids) -> None:
    """Обновляет подсказку кластеров, которым принадлежат затронутые лица.

    Живёт здесь, а не у вызывающих экранов: кэш обязан следовать за решением
    независимо от того, откуда решение пришло — из сетки кластера, из очереди
    лиц или из CLI. Импорт локальный: путь подтверждения не должен тянуть за
    собой весь модуль кластеризации ради двух `UPDATE`.
    """
    from . import cluster  # noqa: PLC0415
    cluster.refresh_hints(conn, cluster.clusters_of_faces(conn, face_ids))


def confirm(conn, face_id: int, person_id: int, *, source: str = identity.SOURCE_MANUAL,
            similarity: float | None = None, margin: float | None = None,
            batch_id: str | None = None, author: str = AUTHOR,
            crops_root: Path | None = None, keep_crops: bool = False,
            refresh: bool = True) -> int:
    """«Это такой-то». Одно лицо принадлежит одному человеку.

    `refresh` выключается только пакетом: пересчитывать подсказку кластера на
    каждом из двухсот лиц значит перечитывать его целиком двести раз.

    Файл вырезки здесь не удаляется: удаление записывается в очередь
    `cache_deletions` той же транзакцией, что обнуляет `crop_key`, и
    исполняется после коммита (`cache.sweep_deletions`). Удалять внутри
    транзакции нельзя — она откатывается, а байты уже не вернуть
    (FINDINGS, 2026-08-09); удалять сразу после коммита списком из памяти
    недостаточно — отказ доступа или гибель процесса оставляли бы вырезку
    навсегда, потому что прежний ключ после коммита не знает уже никто
    (FINDINGS, 2026-08-12).
    """
    if person(conn, person_id) is None:
        raise ReviewError(f"человека {person_id} нет в справочнике")
    face = face_row(conn, face_id)
    batch_id = batch_id or uuid.uuid4().hex
    key = identity.geom_key(face["bbox_x"], face["bbox_y"],
                            face["bbox_w"], face["bbox_h"])

    # Лицо не может одновременно принадлежать человеку и «никому из справочника»,
    # а также двум людям сразу. Прежние решения снимаются — и каждое снятие
    # попадает в журнал: тихо переписанное подтверждение выглядит как решение,
    # которого человек не принимал.
    _drop_conflicting(
        conn, face, key, batch_id=batch_id, author=author,
        condition="status = 'not-in-directory' "
                  "OR (status = 'confirmed' AND person_key <> ?) "
                  "OR (person_key = ? AND geom_key <> ?)",
        params=(person_id, person_id, key))

    assignment_id = _upsert(
        conn, face=face, person_id=person_id, status=identity.STATUS_CONFIRMED,
        source=source, similarity=similarity, margin=margin,
        hold=int(validation.is_held(conn, face["media_id"])), batch_id=batch_id,
        author=author)
    audit(conn, action="face-confirm", object_type="face", object_id=face_id,
          old_value=None, new_value=str(person_id), batch_id=batch_id, author=author)

    # Вырезка нужна была для проверки; после неё её хранение — это лишняя копия
    # биометрии (раздел 2.5 плана).
    if not keep_crops and crops_root is not None and face["crop_key"]:
        conn.execute("UPDATE face_detections SET crop_key = NULL WHERE id = ?",
                     (face_id,))
        cache.enqueue_deletion(conn, cache.KIND_FACE_CROPS, face["crop_key"],
                               reason="confirm")
    if refresh:
        refresh_cluster_hints(conn, [face_id])
    return assignment_id


def reject(conn, face_id: int, person_id: int, *, author: str = AUTHOR,
           batch_id: str | None = None, refresh: bool = True) -> int:
    """Подавляет предложения по этому человеку, сохраняя общую отметку «не из справочника»."""
    face = face_row(conn, face_id)
    batch_id = batch_id or uuid.uuid4().hex
    key = identity.geom_key(face["bbox_x"], face["bbox_y"],
                            face["bbox_w"], face["bbox_h"])
    _drop_conflicting(conn, face, key, batch_id=batch_id, author=author,
                      condition="person_key = ? AND geom_key <> ?", params=(person_id, key))
    assignment_id = _upsert(
        conn, face=face, person_id=person_id, status=identity.STATUS_REJECTED,
        source=identity.SOURCE_MANUAL, similarity=None, margin=None,
        hold=int(validation.is_held(conn, face["media_id"])),
        batch_id=batch_id, author=author)
    audit(conn, action="face-reject", object_type="face", object_id=face_id,
          old_value=str(person_id), new_value=None, batch_id=batch_id, author=author)
    if refresh:
        refresh_cluster_hints(conn, [face_id])
    return assignment_id


def orphan_snapshot(row) -> str:
    return f"{row['media_id']}:{row['geom_key']}:{row['person_key']}:{row['batch_id'] or ''}"


def reattach(conn, assignment_id: int, expected: str, face_id: int, *,
             author: str = AUTHOR, keep_crops: bool = False) -> None:
    """Меняет геометрию сохранённого решения с возможностью отмены."""
    label = conn.execute("SELECT * FROM face_assignments WHERE id = ? AND face_id IS NULL",
                         (assignment_id,)).fetchone()
    if label is None or orphan_snapshot(label) != expected:
        raise ReviewError("сохранённое решение изменилось. Обновите страницу")
    face = face_row(conn, face_id)
    media_id = label["media_id"]
    if face["media_id"] != media_id:
        raise ReviewError("выберите детекцию того же кадра")
    old_key = label["geom_key"]
    key = identity.geom_key(face["bbox_x"], face["bbox_y"], face["bbox_w"], face["bbox_h"])
    if conn.execute(
            "SELECT 1 FROM face_assignments WHERE media_id = ? AND id <> ? "
            "AND (geom_key = ? OR face_id = ?) "
            "AND ((geom_key = ? AND face_id <> ?) OR person_key = ? "
            "OR (? IN ('confirmed','not-in-directory') "
            "AND status IN ('confirmed','not-in-directory'))) LIMIT 1",
            (media_id, assignment_id, key, face_id, key, face_id,
             label["person_key"], label["status"])).fetchone():
        raise ReviewError("на выбранной рамке уже есть несовместимое решение")

    batch_id = uuid.uuid4().hex
    _record_undo(conn, batch_id=batch_id, kind="replaced" if old_key == key else "deleted",
                 media_id=media_id, key=old_key, person_key=label["person_key"], row=dict(label))
    if old_key != key:
        _record_undo(conn, batch_id=batch_id, kind="created", media_id=media_id,
                     key=key, person_key=label["person_key"], row=None)
    conn.execute("UPDATE face_assignments SET geom_key = ?, face_id = ?, batch_id = ?, "
                 "updated_at = ? WHERE id = ?", (key, face_id, batch_id, utcnow(), assignment_id))
    audit(conn, action="face-reattach", object_type="face_assignment", object_id=assignment_id,
          old_value=None, new_value=str(face_id), batch_id=batch_id, author=author)
    if label["status"] == identity.STATUS_CONFIRMED and not keep_crops and face["crop_key"]:
        conn.execute("UPDATE face_detections SET crop_key = NULL WHERE id = ?", (face_id,))
        cache.enqueue_deletion(conn, cache.KIND_FACE_CROPS, face["crop_key"], reason="reattach")
    refresh_cluster_hints(conn, [face_id])


def mark_not_in_directory(conn, face_id: int, *, author: str = AUTHOR,
                          batch_id: str | None = None,
                          refresh: bool = True) -> int:
    """«Этого человека нет в справочнике». Подавляет все предложения по лицу.

    Такие лица служат дистракторами при измерении: без них ложное принятие
    чужого не оценивается вообще (раздел «Политика качества» плана).
    """
    face = face_row(conn, face_id)
    batch_id = batch_id or uuid.uuid4().hex
    key = identity.geom_key(face["bbox_x"], face["bbox_y"],
                            face["bbox_w"], face["bbox_h"])
    _drop_conflicting(conn, face, key, batch_id=batch_id, author=author,
                      condition="status = 'confirmed' OR (person_key = 0 AND geom_key <> ?)",
                      params=(key,))
    assignment_id = _upsert(
        conn, face=face, person_id=None, status=identity.STATUS_NOT_IN_DIRECTORY,
        source=identity.SOURCE_MANUAL, similarity=None, margin=None,
        hold=int(validation.is_held(conn, face["media_id"])),
        batch_id=batch_id, author=author)
    audit(conn, action="face-not-in-directory", object_type="face", object_id=face_id,
          old_value=None, new_value=None, batch_id=batch_id, author=author)
    if refresh:
        refresh_cluster_hints(conn, [face_id])
    return assignment_id


def confirm_batch(conn, face_ids: list[int], person_id: int, *,
                  author: str = AUTHOR, crops_root: Path | None = None,
                  keep_crops: bool = False, batch_id: str | None = None) -> tuple[str, int]:
    """Пакетное подтверждение: один просмотр сетки — одна кнопка.

    Все строки получают общий `batch_id`, и каждое затронутое решение попадает в
    журнал отмены со снимком прежнего состояния — поэтому пакет отменяется
    целиком, включая возврат перекрытых им решений (раздел 9.1 плана).
    """
    batch_id = batch_id or uuid.uuid4().hex
    count = 0
    for face_id in face_ids:
        row = conn.execute(
            "SELECT similarity, margin FROM face_suggestions WHERE face_id = ?",
            (face_id,)).fetchone()
        confirm(conn, face_id, person_id, source=identity.SOURCE_BATCH,
                similarity=row["similarity"] if row else None,
                margin=row["margin"] if row else None, batch_id=batch_id,
                author=author, crops_root=crops_root, keep_crops=keep_crops,
                refresh=False)
        count += 1
    refresh_cluster_hints(conn, face_ids)
    return batch_id, count


def undo_batch(conn, batch_id: str, *, author: str = AUTHOR) -> int:
    """Отмена пакета целиком: созданное удаляется, заменённое возвращается.

    Одной транзакцией и только если после пакета никто не трогал затронутые лица.
    Частичная отмена здесь опаснее отказа: она восстановила бы часть прежних
    решений и молча оставила поверх них более поздние.
    """
    entries = [dict(row) for row in conn.execute(
        "SELECT * FROM face_assignment_undo WHERE batch_id = ? ORDER BY id",
        (batch_id,))]
    if not entries:
        if conn.execute("SELECT 1 FROM face_assignments WHERE batch_id = ?",
                        (batch_id,)).fetchone():
            raise ReviewError(
                f"пакет {batch_id} сделан до появления журнала отмены: вернуть "
                "прежние решения нечем, поэтому автоматическая отмена запрещена")
        raise ReviewError(f"пакет {batch_id} не найден")

    # Каждое изменение решения пишет свою запись в журнал, поэтому «после пакета
    # эти лица никто не трогал» — это в точности «более поздних записей по тем же
    # ключам нет». Отменённый пакет свои записи убирает, и предыдущий становится
    # отменяемым снова: состояние и журнал остаются согласованными.
    keys = {(entry["media_id"], entry["geom_key"], entry["person_key"])
            for entry in entries}
    media_ids = sorted({entry["media_id"] for entry in entries})
    later = conn.execute(
        "SELECT media_id, geom_key, person_key FROM face_assignment_undo "
        "WHERE id > ? AND media_id IN (SELECT media_id FROM face_assignment_undo "
        "WHERE batch_id = ?)",
        (max(entry["id"] for entry in entries), batch_id))
    for row in later:
        if (row["media_id"], row["geom_key"], row["person_key"]) in keys:
            raise ReviewError(
                f"пакет {batch_id} отменить нельзя: решение по лицу в кадре "
                f"{row['media_id']} изменяли после него. Сначала отмените более "
                "поздние изменения.")

    # Состояние до пакета — это первый снимок каждого ключа: последующие шаги
    # того же пакета описывают уже его собственные промежуточные состояния.
    before: dict[tuple, dict | None] = {}
    for entry in entries:
        key = (entry["media_id"], entry["geom_key"], entry["person_key"])
        if key not in before:
            before[key] = entry if entry["kind"] in ("replaced", "deleted") else None

    # Лица собираются до удаления строк: у решения, созданного пакетом, снимок в
    # журнале пуст по определению — до него строки не существовало, — и `face_id`
    # в нём пуст тоже. После `DELETE` спрашивать уже некого.
    # `None` отсеивается тут же: у решения, созданного пакетом, снимка до него
    # нет, и `face_id` в записи журнала пуст — пустой идентификатор доезжал до
    # `clusters_of_faces` и искал кластер несуществующего лица
    # (FINDINGS, 2026-08-15).
    # Номер детекции из журнала мог уже получить другой кадр. Отмена возвращает
    # решение по его устойчивому якорю, а не по историческому SQLite rowid.
    anchors_by_media: dict[int, set[str]] = {}
    for entry in before.values():
        if entry is not None and entry["face_id"] is not None:
            anchors_by_media.setdefault(entry["media_id"], set()).add(entry["geom_key"])
    linked = {}
    for media_id in media_ids:
        anchors = sorted(anchors_by_media.get(media_id, ()))
        if not anchors:
            continue
        detections = [dict(row) for row in conn.execute(
            "SELECT * FROM face_detections WHERE media_id=?", (media_id,))]
        for row in detections:
            row["geom_key"] = identity.geom_key(*(row[name] for name in
                ("bbox_x", "bbox_y", "bbox_w", "bbox_h")))
        labels = []
        for index, key in enumerate(anchors):
            box = identity.box_of_key(key)
            if box is not None:
                label = {"id": index, "geom_key": key}
                label.update(zip(("bbox_x", "bbox_y", "bbox_w", "bbox_h"), box))
                labels.append(label)
        mapping = identity.relink(labels, detections)
        for index, face_id in mapping.items():
            linked[(media_id, anchors[index])] = face_id
    # Другой человек мог занять эту рамку, не изменив прежний ключ решения.
    exclusive = {identity.STATUS_CONFIRMED, identity.STATUS_NOT_IN_DIRECTORY}
    for entry in before.values():
        if entry is None or entry["status"] not in exclusive:
            continue
        anchor = (entry["media_id"], entry["geom_key"])
        rows = conn.execute(
            "SELECT media_id, geom_key, person_key, status FROM face_assignments "
            "WHERE media_id = ? AND (geom_key = ? OR face_id = ?)",
            (*anchor, linked.get(anchor)))
        if any(row["status"] in exclusive and
               (row["media_id"], row["geom_key"], row["person_key"]) not in before
               for row in rows):
            raise ReviewError(f"пакет {batch_id} отменить нельзя: рамку в кадре "
                              f"{anchor[0]} занимает другое решение")
    touched = {face_id for face_id in linked.values() if face_id is not None}
    for media_id, geom_key, person_key in before:
        row = conn.execute(
            "SELECT face_id FROM face_assignments WHERE media_id = ? AND "
            "geom_key = ? AND person_key = ?",
            (media_id, geom_key, person_key)).fetchone()
        if row is not None and row["face_id"] is not None:
            touched.add(row["face_id"])
        conn.execute("DELETE FROM face_assignments WHERE media_id = ? AND "
                     "geom_key = ? AND person_key = ?",
                     (media_id, geom_key, person_key))

    restored = 0
    for entry in before.values():
        if entry is None:
            continue
        conn.execute(
            "INSERT INTO face_assignments (media_id, geom_key, person_id, "
            "person_key, status, source, similarity, margin, validation_hold, "
            "author, batch_id, created_at, updated_at, face_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (entry["media_id"], entry["geom_key"], entry["person_id"],
             entry["person_key"], entry["status"], entry["source"],
             entry["similarity"], entry["margin"], entry["validation_hold"],
             entry["author"], entry["prev_batch_id"], entry["created_at"],
             entry["updated_at"], linked.get((entry["media_id"], entry["geom_key"]))
             if entry["face_id"] is not None else None))
        restored += 1

    conn.execute("DELETE FROM face_assignment_undo WHERE batch_id = ?", (batch_id,))
    audit(conn, action="face-batch-undo", object_type="batch", object_id=None,
          old_value=batch_id, new_value=f"restored={restored}",
          batch_id=uuid.uuid4().hex, author=author)
    # Отменённое решение обязано забрать с собой и имя кластера: подсказка,
    # пережившая отмену, утверждает то, чего в решениях больше нет.
    refresh_cluster_hints(conn, touched)
    return len(before)


# --- удаление ---------------------------------------------------------------

def forget(conn, person_id: int, *, purge: bool = False,
           crops_root: Path | None = None, cache_root: Path | None = None,
           author: str = AUTHOR) -> ForgetResult:
    """Удаление человека из ОДНОЙ архивной базы вместе с его биометрией.

    Выполняется одной транзакцией вызывающей стороной: половинчатое удаление
    биометрии хуже, чем его отсутствие, потому что выглядит как выполненное.

    Это шаг, а не вся команда. Справочник, остальные архивы, их кэши и внешние
    реплики закрывает `cli.cmd_person_forget` по журналу
    `directory.forget_outbox`: транзакция одной базы не может ничего
    гарантировать про остальные.
    """
    row = person(conn, person_id)
    if row is None:
        raise ReviewError(f"человека {person_id} нет в справочнике")

    faces = [dict(item) for item in conn.execute(
        "SELECT d.id, d.crop_key FROM face_assignments a "
        "JOIN face_detections d ON d.id = a.face_id "
        "WHERE a.person_id = ? AND a.status = 'confirmed'", (person_id,))]
    prototypes = conn.execute(
        "SELECT COUNT(*) AS n FROM person_prototypes WHERE person_id = ?",
        (person_id,)).fetchone()["n"]
    assignments = conn.execute(
        "SELECT COUNT(*) AS n FROM face_assignments WHERE person_id = ?",
        (person_id,)).fetchone()["n"]
    # Кэш чужих прототипов — тоже биометрия, и он уходит тем же каскадом. Число
    # считается до удаления: иначе отчёт сообщал бы ноль там, где данные были.
    cached = conn.execute(
        "SELECT COUNT(*) AS n FROM directory_prototype_cache WHERE person_id = ?",
        (person_id,)).fetchone()["n"]

    embeddings = crops = attributes = 0
    if purge:
        if cache_root is not None and any(face["crop_key"] for face in faces):
            blind = cache.blind_kinds(cache_root, {cache.KIND_FACE_CROPS})
            if blind:
                raise ReviewError(blind[cache.KIND_FACE_CROPS])
        for face in faces:
            embeddings += conn.execute(
                "DELETE FROM face_embeddings WHERE face_id = ?",
                (face["id"],)).rowcount or 0
            if face["crop_key"] and crops_root is not None:
                # Здесь файл удаляется прямо в транзакции — в отличие от
                # подтверждения, где удаление уходит в очередь `cache_deletions`.
                # Разница не в невнимательности, а в направлении отказа: откат
                # оставит человека в базе, но без вырезок, то есть уничтожит
                # биометрии больше обещанного, а не меньше. Очередь защищает от
                # обратного — от «ссылку сняли, байты остались», — и переносить
                # её сюда значило бы получить окно, в котором биометрия удалённого
                # человека ещё лежит на диске.
                crops += int(cache.remove(crops_root, face["crop_key"]))
                if cache.exists(crops_root, face["crop_key"]):
                    raise ReviewError("вырезка лица осталась после удаления")
        confirmed = "SELECT face_id FROM face_assignments WHERE person_id = ? AND status = 'confirmed'"
        conn.execute(f"UPDATE face_detections SET crop_key = NULL WHERE id IN ({confirmed})",
                     (person_id,))
        # Возраст и пол — производные от биометрии; детекции остаются обезличенными.
        attributes = conn.execute(
            f"DELETE FROM face_attributes WHERE face_id IN ({confirmed})", (person_id,)
        ).rowcount
        if cache_root is not None:
            # Матрица эмбеддингов на диске содержит те же векторы. Удалить их из
            # базы и оставить копию в кэше значило бы объявить биометрию
            # уничтоженной, не уничтожив её. Матрица восстановима из базы, а
            # удалить из неё одного человека нельзя — она собирается целиком.
            embcache.clear(cache_root)

    # Каскад уносит присвоения, прототипы и предложения этого человека.
    forget_history(conn, person_id)
    conn.execute("DELETE FROM people WHERE id = ?", (person_id,))
    # Псевдоним попал в журнал при заведении человека — здесь он снимается:
    # иначе «полное удаление» оставляло бы прослеживаемый след.
    conn.execute("UPDATE audit_log SET old_value = NULL, new_value = NULL "
                 "WHERE object_type = 'person' AND object_id = ?", (person_id,))
    audit(conn, action="person-forget", object_type="person", object_id=None,
          old_value=None, new_value=None, batch_id=uuid.uuid4().hex, author=author)

    return ForgetResult(
        person_id=person_id, name=row["name"], assignments=assignments,
        prototypes=prototypes, embeddings=embeddings, crops=crops,
        attributes=attributes, cached_prototypes=cached,
        external=EXTERNAL_ARTIFACTS)


def forget_history(conn, person_id: int) -> None:
    conn.execute("DELETE FROM face_assignment_undo WHERE person_id = ?1 OR person_key = ?1",
                 (person_id,))
    # Событие решения остаётся, а связка идентификатора человека и рамки исчезает.
    conn.execute(
        "UPDATE audit_log SET object_id = NULL, old_value = NULL, new_value = NULL "
        "WHERE object_type = 'face' AND "
        "((action = 'face-confirm' AND new_value = ?1) "
        "OR (action = 'face-reject' AND old_value = ?1))", (str(person_id),))


# Что удаление достать не может. Перечисляется всегда: молчание здесь означало
# бы, что человек считает данные уничтоженными, пока они лежат в выгрузке.
# Каталоги названы ключами конфигурации, а не путями: путь задаётся в
# config.toml, и его копия здесь разошлась бы с ним при первой же правке.
EXTERNAL_ARTIFACTS = (
    "выгрузки в [storage].exports — экспортированные ранее строки с именами",
    "отчёты в [storage].reports — псевдонимы и пути",
    "резервные копии базы в [backup].path — прежнее состояние целиком",
    "превью в [storage].previews — уменьшенные копии кадров, обычно на сервере",
    "кэш браузера, в котором открывался интерфейс",
)
