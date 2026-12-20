r"""Замороженная проверочная выборка (раздел 12.4 плана).

Метрики распознавания измеряются на лицах, которые не участвовали в построении
прототипов. Чтобы это утверждение было верным, нужны три вещи, и все три —
свойства **манифеста**, а не отдельного подтверждения:

* **список зафиксирован до первой разметки.** Набор, складывающийся по ходу
  подтверждений, меняется вместе с работой человека, и «та же выборка» перестаёт
  быть тем же множеством;

* **разделение идёт по событию, а не по кадру.** Кадры одной серии почти
  идентичны. Разделение по кадру (прежний вариант — хеш геометрии рамки) кладёт
  копию обучающего кадра в проверочную выборку, и измеренная precision
  оказывается завышена на неизвестную величину. Единица здесь — папка-событие,
  расширенная сериями: серия, пересекающая границу папок, сливает их в одну
  группу;

* **у манифеста есть отпечаток, и он попадает в каждый прогон метрик.** Отчёт,
  не называющий, на каком множестве он получен, нечем сверить со следующим.

Пока манифест не зафиксирован, `faces suggest --validate` метрики считать
отказывается: цифры без известного разделения хуже их отсутствия.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from ..db import utcnow
from ..review import ReviewError

#: Каждая пятая группа откладывается для проверки. Выбор детерминирован порядком
#: групп, а не случаен: повторная заморозка того же архива даёт тот же манифест.
HOLD_EVERY_GROUP = 5


@dataclass
class FreezeResult:
    manifest_hash: str
    frozen_at: str
    media: int = 0
    groups: int = 0
    held_media: int = 0
    held_groups: int = 0
    merged_by_series: int = 0
    notes: list = field(default_factory=list)


def _folder_of(rel_path: str) -> str:
    """Папка-событие кадра. Корень архива событием не является."""
    head, _, _ = (rel_path or "").replace("/", "\\").rpartition("\\")
    return head.lower()


def _find(parents: dict[str, str], key: str) -> str:
    while parents.get(key, key) != key:
        parents[key] = parents.get(parents[key], parents[key])
        key = parents[key]
    return key


def _union(parents: dict[str, str], left: str, right: str) -> bool:
    root_left, root_right = _find(parents, left), _find(parents, right)
    if root_left == root_right:
        return False
    # Меньший ключ становится представителем: состав групп не должен зависеть от
    # порядка обхода, иначе манифест перестанет воспроизводиться.
    low, high = sorted((root_left, root_right))
    parents[high] = low
    return True


def groups_of(conn) -> tuple[dict[int, str], int]:
    """Кадры по группам разделения. Возвращает (media_id → группа, слияний групп)."""
    media = {row["id"]: _folder_of(row["rel_path"]) for row in conn.execute(
        "SELECT id, rel_path FROM media_files WHERE state = 'indexed' ORDER BY id")}
    parents: dict[str, str] = {folder: folder for folder in set(media.values())}

    merged = 0
    by_series: dict[int, list[int]] = {}
    for row in conn.execute(
            "SELECT series_id, media_id FROM series_members ORDER BY series_id, media_id"):
        by_series.setdefault(row["series_id"], []).append(row["media_id"])
    for members in by_series.values():
        folders = [media[item] for item in members if item in media]
        for other in folders[1:]:
            if _union(parents, folders[0], other):
                merged += 1

    return {media_id: _find(parents, folder)
            for media_id, folder in media.items()}, merged


def freeze(conn, *, hold_every: int = HOLD_EVERY_GROUP,
           shared: list[int] | None = None) -> FreezeResult:
    """Строит и фиксирует манифест. Повторная заморозка запрещена после разметки.

    `shared` — кадры этого архива, содержимое которых есть и в другом архиве
    рабочего пространства (`crossref.shared_with_others`). При непустом
    пересечении заморозка отклоняется: справочник людей и прототипы общие, и
    подтверждение лица во втором архиве может попасть в прототип, а копия того
    же кадра — оказаться в проверочной выборке первого. Утечка была бы тихой:
    измеренная precision выросла бы без изменения реального качества.
    """
    if shared:
        raise ReviewError(
            f"кадров, лежащих ещё и в другом архиве пространства: {len(shared)}. "
            "Разделение считается по одной базе, а справочник людей и прототипы "
            "общие: подтверждение в соседнем архиве попадёт в прототип, а копия "
            "того же кадра — в проверочную выборку этого. Метрика вырастет, "
            "качество — нет. Уберите пересечение (photoorg copies) или "
            "замораживайте до подключения второго архива.")
    if conn.execute("SELECT 1 FROM validation_manifest LIMIT 1").fetchone():
        raise ReviewError(
            "манифест уже зафиксирован. Пересобрать его после начала разметки "
            "значит поменять множество, на котором получены прежние метрики: "
            "сравнивать их станет не с чем.")
    if conn.execute("SELECT 1 FROM face_assignments LIMIT 1").fetchone():
        raise ReviewError(
            "в базе уже есть ручные решения о лицах: манифест обязан быть "
            "зафиксирован до первой разметки, иначе разделение подстраивается "
            "под уже сделанный выбор.")

    assignment, merged = groups_of(conn)
    if not assignment:
        raise ReviewError("в индексе нет проиндексированных файлов")

    ordered = sorted(set(assignment.values()))
    held_groups = {group for index, group in enumerate(ordered)
                   if index % hold_every == 0}

    rows = sorted((media_id, group, int(group in held_groups))
                  for media_id, group in assignment.items())
    digest = hashlib.sha256()
    for media_id, group, held in rows:
        digest.update(f"{media_id}|{group}|{held}\n".encode())
    manifest_hash = digest.hexdigest()

    now = utcnow()
    conn.executemany(
        "INSERT INTO validation_manifest (media_id, group_key, held, frozen_at, "
        "manifest_hash) VALUES (?,?,?,?,?)",
        [(media_id, group, held, now, manifest_hash) for media_id, group, held in rows])

    return FreezeResult(
        manifest_hash=manifest_hash, frozen_at=now, media=len(rows),
        groups=len(ordered), held_media=sum(item[2] for item in rows),
        held_groups=len(held_groups), merged_by_series=merged,
        # Число — слияния групп, а не серии: серия в трёх папках сливает две
        # группы, вторая серия по тем же папкам — ни одной. Подпись та же, что
        # у `photoorg faces freeze` (FINDINGS, 2026-10-25).
        notes=[f"групп слито сериями: {merged}"] if merged else [])


def manifest_hash(conn) -> str | None:
    """Отпечаток зафиксированного манифеста либо None."""
    row = conn.execute(
        "SELECT manifest_hash FROM validation_manifest LIMIT 1").fetchone()
    return row["manifest_hash"] if row else None


def summary(conn) -> dict:
    row = conn.execute(
        "SELECT COUNT(*) AS media, SUM(held) AS held, "
        "COUNT(DISTINCT group_key) AS groups, MIN(frozen_at) AS frozen_at, "
        "MIN(manifest_hash) AS manifest_hash FROM validation_manifest").fetchone()
    data = dict(row)
    data["held"] = data["held"] or 0
    return data


def is_held(conn, media_id: int) -> bool:
    """Принадлежит ли кадр проверочной выборке.

    Принадлежность определяется манифестом, а не свойствами конкретной рамки:
    все лица одного кадра оказываются по одну сторону разделения.
    """
    row = conn.execute("SELECT held FROM validation_manifest WHERE media_id = ?",
                       (media_id,)).fetchone()
    return bool(row["held"]) if row else False
