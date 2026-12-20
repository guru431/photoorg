"""Правила формирования групп копий и выбора предпочтительного файла.

Чистые функции без обращений к БД и файловой системе: их поведение и есть
содержание проверки этапа 2б.

Приложение ничего не удаляет и не перемещает — «предпочтительная копия» это
подсказка для экспорта, а не команда (раздел 1.1 плана).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import phash

DEFAULT_NEAR_DISTANCE = 6

KIND_EXACT = "exact"
KIND_NEAR = "near"

REASON_RESOLUTION = "наибольшее разрешение"
REASON_EXIF = "полнее EXIF при равном разрешении"
REASON_PATH = "короче путь при равных разрешении и EXIF"
REASON_TIE = "есть равноценная копия, выбрана первая по идентификатору"


@dataclass(frozen=True)
class Candidate:
    media_id: int
    rel_path: str
    identity: str | None
    pixels: int
    exif_fields: int
    phash: str | None = None
    size: int = 0
    content_hash: str | None = None
    # Время съёмки — только достоверное (EXIF/XMP). Дата, выведенная из имени
    # папки, у всей папки одинакова и для сравнения кадров непригодна.
    taken_at: str | None = None


# Кадры, снятые в пределах этого окна, считаются одной съёмкой. Значение
# согласовано с окном серии этапа 4a; замер архива показал, что 77% близких пар
# сняты с интервалом в секунды.
SERIES_WINDOW_SECONDS = 30

CLASS_COPY = "copy"
CLASS_SERIES = "series"
CLASS_DIFFERENT = "different"
CLASS_UNDATED = "undated"

CLASS_TITLES = {
    CLASS_COPY: "копия",
    CLASS_SERIES: "серия",
    CLASS_DIFFERENT: "разные кадры",
    CLASS_UNDATED: "дата недостоверна",
}

# Порядок от самого надёжного к самому сомнительному: класс группы — это класс
# худшей пары в ней, иначе одна сомнительная пара пряталась бы за надёжными.
CLASS_ORDER = (CLASS_COPY, CLASS_UNDATED, CLASS_SERIES, CLASS_DIFFERENT)


def _seconds_apart(first: Candidate, second: Candidate) -> float | None:
    if not first.taken_at or not second.taken_at:
        return None
    from datetime import datetime  # noqa: PLC0415

    try:
        left = datetime.fromisoformat(first.taken_at)
        right = datetime.fromisoformat(second.taken_at)
    except ValueError:
        return None
    if (left.tzinfo is None) != (right.tzinfo is None):
        # Одна дата со смещением, другая без — вычитание таких возбуждает
        # TypeError, который здесь никто не ловил и который ронял формирование
        # групп целиком (FINDINGS, 2026-09-20). Несопоставимые даты — это то же
        # самое, что их отсутствие: сравнивать нечего, решает хеш.
        return None
    return abs((left - right).total_seconds())


def classify_pair(first: Candidate, second: Candidate, distance: int) -> str:
    """Копия одного кадра, соседний кадр съёмки или разные кадры.

    Перцептивное расстояние этого не различает: замер на архиве в 47 814 файлов
    дал 3 854 близкие пары при пороге 6 бит, и 77% из них — снимки, сделанные
    подряд с интервалом в секунды. Пометить такую пару дубликатом значит
    предложить человеку удалить уникальный кадр.

    Копия наследует `DateTimeOriginal` оригинала, но несколько кадров
    серии могут уместиться в одну секунду. При одинаковом времени и разных
    хешах пара остаётся в серии, чтобы человек мог увидеть оба кадра.

    Достоверное время сильнее точного совпадения хеша: 64 бита совпадают и у
    двух разных кадров статичной сцены, снятых подряд. На архиве так совпали
    хеши в 100 случаях из 476 — при разном времени съёмки. Хеш решает при
    одинаковом времени или когда сравнить даты невозможно.
    """
    apart = _seconds_apart(first, second)
    if apart is None:
        # Дата из имени папки одинакова у всей папки и о кадре не говорит
        # ничего: остаётся хеш, а при неточном совпадении — просмотр глазами.
        return CLASS_COPY if distance == 0 else CLASS_UNDATED
    if apart == 0 and distance == 0:
        return CLASS_COPY
    return CLASS_SERIES if apart <= SERIES_WINDOW_SECONDS else CLASS_DIFFERENT


@dataclass(frozen=True)
class Group:
    kind: str
    signature: str | None
    members: tuple[Candidate, ...]
    preferred: Candidate
    reason: str
    hardlinks_collapsed: int = 0
    distances: dict[int, int] = field(default_factory=dict)
    group_class: str = CLASS_COPY


def _rank(item: Candidate) -> tuple:
    """Порядок предпочтения: разрешение, полнота EXIF, короткий путь, id."""
    return (-item.pixels, -item.exif_fields, len(item.rel_path), item.media_id)


def preferred(members) -> tuple[Candidate, str]:
    ordered = sorted(members, key=_rank)
    best = ordered[0]
    if len(ordered) == 1:
        return best, REASON_TIE

    runner_up = ordered[1]
    if best.pixels > runner_up.pixels:
        return best, REASON_RESOLUTION
    if best.exif_fields > runner_up.exif_fields:
        return best, REASON_EXIF
    if len(best.rel_path) < len(runner_up.rel_path):
        return best, REASON_PATH
    return best, REASON_TIE


def collapse_hardlinks(members) -> tuple[list[Candidate], int]:
    """Убирает лишние пути к одному физическому файлу.

    Жёсткие ссылки — это одно содержимое под несколькими именами: предлагать
    такую пару к удалению бессмысленно и опасно. Неизвестная идентичность
    (`None`) поводом для схлопывания не является.
    """
    kept: list[Candidate] = []
    best_by_identity: dict[str, int] = {}
    dropped = 0

    for member in members:
        if member.identity is None:
            kept.append(member)
            continue
        position = best_by_identity.get(member.identity)
        if position is None:
            best_by_identity[member.identity] = len(kept)
            kept.append(member)
            continue
        dropped += 1
        if _rank(member) < _rank(kept[position]):
            kept[position] = member

    return kept, dropped


def make_group(kind: str, signature: str | None, members,
               group_class: str = CLASS_COPY) -> Group | None:
    """Группа или `None`, если после схлопывания жёстких ссылок копий не осталось."""
    kept, collapsed = collapse_hardlinks(members)
    if len(kept) < 2:
        return None

    best, reason = preferred(kept)
    distances = {}
    if kind == KIND_NEAR and best.phash:
        distances = {member.media_id: phash.hamming(best.phash, member.phash)
                     for member in kept if member.phash}

    return Group(kind=kind, signature=signature,
                 members=tuple(sorted(kept, key=_rank)), preferred=best,
                 reason=reason, hardlinks_collapsed=collapsed, distances=distances,
                 group_class=group_class)


def components_by_class(candidates, pairs) -> list[tuple[str, list[int]]]:
    """Компоненты связности, построенные отдельно внутри каждого класса пар.

    Единая компонента по всем парам сразу склеивала бы копию с серией: на
    реальном архиве цепочка `a≈b≈c` собрала группу из 29 кадров съёмки, где
    крайние кадры отличались на 18 бит при пороге 6. Класс пары — это разные
    утверждения о разных отношениях, и смешивать их в одной группе нельзя.
    """
    by_class: dict[str, list] = {}
    for left, right, distance in pairs:
        found = classify_pair(candidates[left], candidates[right], distance)
        by_class.setdefault(found, []).append((left, right, distance))

    result = []
    for name in CLASS_ORDER:
        for component in connected_groups(len(candidates), by_class.get(name, ())):
            result.append((name, component))
    return result


def connected_groups(count: int, pairs) -> list[list[int]]:
    """Компоненты связности по парам близких кадров.

    Близость не транзитивна: `a≈b` и `b≈c` не гарантируют `a≈c`. Для просмотра
    групп человеком объединение всё же удобнее — цепочка пересохранений одного
    кадра должна оказаться в одной группе, а не в трёх пересекающихся.
    """
    parent = list(range(count))

    def find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for left, right, _ in pairs:
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[max(root_left, root_right)] = min(root_left, root_right)

    buckets: dict[int, list[int]] = {}
    for node in range(count):
        buckets.setdefault(find(node), []).append(node)
    return [sorted(members) for _, members in sorted(buckets.items())
            if len(members) > 1]
