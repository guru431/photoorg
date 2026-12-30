r"""Кластеризация лиц: блочный kNN, взаимное соседство, DBSCAN (этап 1b).

Зачем это нужно вообще. Старый путь требовал вручную собрать эталоны 30 человек
по 5–20 фотографий — 150–600 кадров, найденных глазами среди сорока восьми
тысяч, при бюджете ручной работы час в неделю. Проект на этом и стоял.
Кластеризация переворачивает порядок: группы похожих лиц строит машина, человек
подтверждает их пачками, прототипы собираются из подтверждений.

Четыре решения, каждое из которых отвечает на конкретный способ получить
правдоподобно выглядящий, но негодный результат.

* **Полный перебор соседей, без ANN.** Измерено на этом архиве: 113 117 лиц —
  198 секунд блочным `A @ B.T` (`docs/decisions.md`, этап 0). Приблизительный
  поиск экономил бы минуты и добавлял бы неизвестную ошибку в основание, на
  котором потом строятся имена.

* **Граф — взаимный kNN, а не «все соседи ближе eps».** Один ошибочный мост
  между двумя людьми склеивает их в один кластер целиком, и никакое усечение до
  k соседей от этого не спасает: свойство «цепочки ограничены» из усечения не
  следует. Взаимность требует, чтобы каждый из двоих считал другого своим
  соседом, — случайное сходство редко бывает обоюдным.

* **Лицо нижнего бина качества не может быть ядром.** Оно может присоединиться
  к готовому кластеру, но не может связать через себя два. Маленькое, размытое
  или профильное лицо даёт высокое сходство случайно чаще, чем по делу, — та же
  причина, по которой `identity.decide` не пускает нижний бин в зону пакетного
  подтверждения.

* **Ручные решения становятся запретами связи — на уровне ребра.** Между двумя
  лицами, подтверждёнными за разных людей, ребра не будет; между лицом,
  отклонённым для человека, и лицом, за этого человека подтверждённым, — тоже.
  Но DBSCAN связывает транзитивно, и третье лицо всё равно способно соединить
  запрещённую пару. Гарантии «двое подтверждённых людей никогда не окажутся в
  одном кластере» здесь нет, и притворяться, что она есть, нельзя: такой
  кластер помечается `people_inside > 1`, называется смешанным на экране и
  разбирается разделением. Смешение, о котором молчат, хуже смешения, которое
  названо.

Чего здесь нет намеренно: сопоставления кластеров между пересчётами по Жаккару
и миграции их состояния. У кластеров нет собственного человеческого состояния —
обе таблицы производные, пересчёт стоит три минуты и не может отменить ни одного
подтверждения (раздел 5.2 PLAN-dashboard.md).
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np

from .. import __version__, db, dependencies
from .. import logging as applog
from ..config import Config
from ..review import ReviewError
from ..scanner.runner import utcnow
from . import embcache, identity

STAGE = "faces-cluster"
SWEEP_STAGE = "faces-cluster-sweep"

log = applog.get("faces")

#: Размер блока умножения. Измерен этапом 0: 1024 и 4096 неразличимы по времени
#: (198 против 213 с), но пиковая матрица сходств отличается вчетверо — 463 МБ
#: против 1853 МБ. Полтора гигабайта ради нуля выигрыша не берутся.
BLOCK = 1024
NEIGHBOR_WORK_BYTES = 192 * 1024 * 1024

#: Сколько соседей хранится на лицо. Двадцати хватает: кластер человека
#: связывается через взаимные пары, а не через полный список знакомств.
NEIGHBORS = 20
SERIES_SIMILARITY = 0.85

#: Минимальный размер окрестности ядра (само лицо считается). Двойка означала бы,
#: что любая случайная пара — уже кластер.
MIN_SAMPLES = 3

#: Сколько членов участвует в поиске медоида. Медоид ищется по матрице сходств
#: внутри кластера, то есть за квадрат размера; на кластере в 30 000 лиц это
#: 900 миллионов пар ради одной картинки на экране. Выборка детерминирована —
#: равномерный шаг по упорядоченным `face_id`.
MEDOID_SAMPLE = 1024

#: Значения eps для развёртки по умолчанию. Это не рабочие пороги, а сетка для
#: измерения: рабочий выбирается по отчёту и указывается явно.
SWEEP_EPS = (0.36, 0.40, 0.44, 0.48, 0.52)

NOISE = -1


# --- соседство --------------------------------------------------------------

def neighbors(vectors: np.ndarray, *, k: int = NEIGHBORS, eps: float,
              block: int = BLOCK, progress=None
              ) -> tuple[np.ndarray, np.ndarray]:
    """Ближайшие соседи каждого лица: (индексы, сходства), форма `(N, k)`.

    Пустая позиция обозначена индексом `-1`, а не нулём: ноль — это настоящая
    строка матрицы, и «нет соседа» стало бы неотличимо от «сосед — первое лицо
    архива».

    Само лицо из своих соседей исключается. Соседи упорядочены по убыванию
    сходства, при равенстве — по возрастанию индекса: порядок обязан быть
    воспроизводимым, иначе повторный прогон на тех же данных давал бы другой
    граф.
    """
    total = int(vectors.shape[0])
    limit = min(k, max(0, total - 1))
    index = np.full((total, limit), -1, dtype=np.int64)
    score = np.zeros((total, limit), dtype=np.float32)
    if total == 0 or limit == 0:
        return index, score

    matrix = np.ascontiguousarray(vectors, dtype=np.float32)
    # При разбиении NumPy выделяет индекс intp для каждой оценки float32.
    block = min(block, max(1, NEIGHBOR_WORK_BYTES // (total * (4 + np.dtype(np.intp).itemsize))))
    for start in range(0, total, block):
        stop = min(start + block, total)
        similarity = matrix[start:stop] @ matrix.T
        # Диагональ убирается до отбора: лицо всегда похоже само на себя
        # единицей и иначе занимало бы первую позицию у каждого.
        similarity[np.arange(stop - start), np.arange(start, stop)] = -2.0

        similarity *= -1
        picked = np.argpartition(similarity, limit - 1, axis=1)[:, :limit].copy()
        values = -np.take_along_axis(similarity, picked, axis=1)
        del similarity
        order = np.lexsort((picked, -values), axis=1)
        candidates = np.take_along_axis(picked, order, axis=1)
        values = np.take_along_axis(values, order, axis=1)
        keep = values >= eps
        index[start:stop][keep] = candidates[keep]
        score[start:stop][keep] = values[keep]
        if progress:
            progress(stop, total)
    return index, score


def mutual_graph(index: np.ndarray, score: np.ndarray, *, eps: float | None = None,
                 forbidden=None) -> list[list[int]]:
    """Списки смежности взаимного kNN-графа.

    Ребро появляется, только если каждый из двоих числит другого своим соседом.
    `forbidden(i, j)` — запрет связи из ручных решений; если он есть, ребра нет,
    каким бы ни было сходство.

    `eps` дочищает соседей по порогу. Он нужен развёртке: отбор двадцати
    ближайших от порога не зависит, поэтому соседство считается один раз самым
    низким порогом, а каждое следующее значение только отсекает лишние рёбра.
    Иначе развёртка по пяти порогам стоила бы пяти полных переборов — на 113 117
    лицах это двадцать минут вместо трёх.
    """
    total = int(index.shape[0])
    if eps is None:
        sets = [set(int(value) for value in row if value >= 0) for row in index]
    else:
        sets = [{int(value) for value, similarity in zip(row, values)
                 if value >= 0 and similarity >= eps}
                for row, values in zip(index, score)]
    adjacency: list[list[int]] = [[] for _ in range(total)]
    for node in range(total):
        for other in sets[node]:
            if other <= node:
                continue          # пара уже рассмотрена с другой стороны
            if node not in sets[other]:
                continue          # соседство одностороннее — не ребро
            if forbidden is not None and forbidden(node, other):
                continue
            adjacency[node].append(other)
            adjacency[other].append(node)
    return [sorted(item) for item in adjacency]


def dbscan(adjacency: list[list[int]], *, min_samples: int = MIN_SAMPLES,
           core_allowed=None) -> list[int]:
    """Метки кластеров по готовому графу; `NOISE` — лицо без группы.

    Обход идёт по возрастанию индекса, очередь — FIFO: при перестановке входа
    номера кластеров изменятся, но разбиение на группы останется тем же.
    """
    total = len(adjacency)
    labels = [NOISE] * total
    visited = [False] * total
    cluster = 0

    def is_core(node: int) -> bool:
        if core_allowed is not None and not core_allowed[node]:
            return False
        return len(adjacency[node]) + 1 >= min_samples

    for node in range(total):
        if visited[node] or not is_core(node):
            continue
        visited[node] = True
        labels[node] = cluster
        queue = [item for item in adjacency[node]]
        head = 0
        while head < len(queue):
            other = queue[head]
            head += 1
            if labels[other] == NOISE:
                labels[other] = cluster
            if visited[other]:
                continue
            visited[other] = True
            # Граничное лицо примыкает к кластеру, но не расширяет его дальше:
            # иначе цепочка из пограничных лиц соединяла бы кого угодно с кем
            # угодно.
            if is_core(other):
                queue.extend(item for item in adjacency[other]
                             if labels[item] == NOISE)
        cluster += 1
    return labels


# --- запреты связи ----------------------------------------------------------

def constraints(conn, face_ids: np.ndarray):
    """Запрет связи из ручных решений: `(позиция, позиция) → нельзя`.

    Возвращает функцию или `None`, если решений ещё нет вовсе (обычное состояние
    до первой разметки — тогда и проверять нечего).
    """
    position = {int(value): index for index, value in enumerate(face_ids)}
    confirmed: dict[int, int] = {}
    rejected: dict[int, set[int]] = {}
    query = ("SELECT face_id, person_id, status FROM face_assignments "
             "WHERE face_id IS NOT NULL AND person_id IS NOT NULL "
             "AND status IN ('confirmed', 'rejected')")
    params = ()
    if 0 < len(position) <= 512:
        params = tuple(position)
        query += " AND face_id IN (" + ",".join("?" * len(params)) + ")"
    for row in conn.execute(query, params):
        index = position.get(int(row["face_id"]))
        if index is None:
            continue
        if row["status"] == identity.STATUS_CONFIRMED:
            confirmed[index] = int(row["person_id"])
        else:
            rejected.setdefault(index, set()).add(int(row["person_id"]))
    if not confirmed and not rejected:
        return None

    def forbidden(left: int, right: int) -> bool:
        first, second = confirmed.get(left), confirmed.get(right)
        if first is not None and second is not None and first != second:
            return True
        if first is not None and first in rejected.get(right, ()):
            return True
        return second is not None and second in rejected.get(left, ())

    return forbidden


# --- разбиение --------------------------------------------------------------

@dataclass
class Partition:
    labels: list[int]
    clusters: dict[int, list[int]] = field(default_factory=dict)
    #: Было ли лицо ядром DBSCAN. Граничное лицо принадлежит кластеру, но
    #: связывать через себя не имеет права, и на экране это разные вещи.
    core: list = field(default_factory=list)
    representatives: dict[int, list[int]] = field(default_factory=dict)

    @property
    def noise(self) -> int:
        return sum(1 for value in self.labels if value == NOISE)

    @property
    def sizes(self) -> list[int]:
        return sorted((len(members) for members in self.clusters.values()),
                      reverse=True)


def partition(vectors: np.ndarray, *, eps: float, min_samples: int = MIN_SAMPLES,
              k: int = NEIGHBORS, core_allowed=None, forbidden=None,
              progress=None, precomputed=None) -> Partition:
    """Векторы → разбиение. Здесь нет ни базы, ни отчётов, только арифметика.

    `precomputed` — готовое соседство `(индексы, сходства)`, посчитанное порогом
    не выше `eps`. Развёртка считает его один раз на все пороги.
    """
    if precomputed is None:
        index, score = neighbors(vectors, k=k, eps=eps, progress=progress)
    else:
        index, score = precomputed
    adjacency = mutual_graph(index, score, eps=eps, forbidden=forbidden)
    labels = dbscan(adjacency, min_samples=min_samples, core_allowed=core_allowed)

    clusters: dict[int, list[int]] = {}
    for node, label in enumerate(labels):
        if label != NOISE:
            clusters.setdefault(label, []).append(node)
    core = [bool(len(adjacency[node]) + 1 >= min_samples
                 and (core_allowed is None or core_allowed[node]))
            for node in range(len(labels))]
    return Partition(labels=labels, clusters=clusters, core=core)


@dataclass
class SeriesView:
    vectors: np.ndarray
    groups: list[list[int]]
    representatives: list[int]
    core_allowed: np.ndarray
    member_core_allowed: np.ndarray
    forbidden: Callable[[int, int], bool] | None

    def expand(self, found: Partition) -> Partition:
        labels = [NOISE] * sum(map(len, self.groups))
        core = [False] * len(labels)
        clusters: dict[int, list[int]] = {}
        centers: dict[int, list[int]] = {}
        for node, members in enumerate(self.groups):
            label = found.labels[node]
            for member in members:
                labels[member] = label
                core[member] = found.core[node] and bool(self.member_core_allowed[member])
            if label != NOISE:
                clusters.setdefault(label, []).extend(members)
                centers.setdefault(label, []).append(self.representatives[node])
        return Partition(labels, {key: sorted(items) for key, items in clusters.items()},
                         core, centers)


def _series_groups(conn, vectors, face_ids, allowed, forbidden) -> SeriesView:
    """Схлопывает близкие лица разных кадров серии для построения графа."""
    series_by_face = {face_id: (series_id, media_id) for face_id, series_id, media_id in conn.execute(
        "SELECT d.id, MIN(s.series_id), d.media_id FROM face_detections d "
        "JOIN series_members s ON s.media_id = d.media_id GROUP BY d.id")}
    by_series: dict[int, list[tuple[int, int]]] = {}
    groups = []
    for position, face_id in enumerate(face_ids):
        source = series_by_face.get(int(face_id))
        if source is None:
            groups.append([position])
        else:
            series_id, media_id = source
            by_series.setdefault(series_id, []).append((position, media_id))
    for members in by_series.values():
        found: list[tuple[list[int], set[int]]] = []
        for position, media_id in members:
            for group, media_ids in found:
                if media_id in media_ids:
                    continue
                if forbidden is not None and any(forbidden(position, other) for other in group):
                    continue
                if np.all(vectors[group] @ vectors[position] >= SERIES_SIMILARITY):
                    group.append(position)
                    media_ids.add(media_id)
                    break
            else:
                found.append(([position], {media_id}))
        groups.extend(group for group, _ in found)
    groups.sort(key=lambda group: group[0])
    representatives = [next((position for position in group if allowed[position]), group[0])
                       for group in groups]

    def grouped_conflict(left: int, right: int) -> bool:
        return any(forbidden(a, b) for a in groups[left] for b in groups[right])

    reduced = vectors[representatives] if len(groups) != len(vectors) else vectors
    return SeriesView(reduced, groups, representatives, allowed[representatives], allowed,
                      grouped_conflict if forbidden is not None else None)


def medoid_of(vectors: np.ndarray, members: list[int], *, candidates: list[int] | None = None
              ) -> tuple[int, np.ndarray]:
    """Позиция самого «типичного» члена и сходства всех членов с ним.

    На больших кластерах медоид ищется по равномерной подвыборке: полная матрица
    сходств стоит квадрат размера, а нужна она ради одной картинки на экране.
    Подвыборка детерминирована шагом, а не случайна.
    """
    if not members:
        raise ValueError("медоид пустого кластера не определён")
    sample = candidates or members
    if len(sample) > MEDOID_SAMPLE:
        step = len(sample) / MEDOID_SAMPLE
        sample = [sample[int(index * step)] for index in range(MEDOID_SAMPLE)]

    block = np.asarray(vectors[sample], dtype=np.float32)
    center = int(np.argmax(block @ block.mean(axis=0)))
    vector = block[center]
    similarity = np.asarray(vectors[members], dtype=np.float32) @ vector
    return sample[center], similarity


def bridge_cut(adjacency: list[list[int]], labels: dict[int, int], *, limit: int = 3
               ) -> list[int]:
    """Минимальный разрез до `limit` неразмеченных вершин между двумя людьми."""
    known = Counter(labels.values()).most_common(2)
    if len(known) < 2:
        return []
    left, right = known[0][0], known[1][0]
    source, sink = 2 * len(adjacency), 2 * len(adjacency) + 1
    capacity: list[dict[int, int]] = [{} for _ in range(sink + 1)]
    large = limit + 1

    def edge(start, end, size):
        capacity[start][end] = size
        capacity[end].setdefault(start, 0)

    # Вход и выход каждой вершины разделены ребром емкости один. Размеченные
    # лица и рёбра сходства имеют ёмкость выше допустимого размера разреза.
    for node, neighbors_at in enumerate(adjacency):
        label = labels.get(node)
        edge(2 * node, 2 * node + 1, large if label is not None else 1)
        for peer in neighbors_at:
            edge(2 * node + 1, 2 * peer, large)
        if label == left:
            edge(source, 2 * node, large)
        elif label == right:
            edge(2 * node + 1, sink, large)

    flow = 0
    while flow <= limit:
        parent = {source: -1}
        queue = deque([source])
        while queue and sink not in parent:
            node = queue.popleft()
            for peer, available in capacity[node].items():
                if available > 0 and peer not in parent:
                    parent[peer] = node
                    queue.append(peer)
        if sink not in parent:
            return [node for node in range(len(adjacency))
                    if 2 * node in parent and 2 * node + 1 not in parent] if flow else []
        path = []
        node = sink
        while node != source:
            path.append((parent[node], node))
            node = parent[node]
        added = min(capacity[start][end] for start, end in path)
        for start, end in path:
            capacity[start][end] -= added
            capacity[end][start] += added
        flow += added
    return []


def bridge_preview(conn, cluster_id: int) -> dict | None:
    """Локальная оценка разделения текущего смешанного кластера без записи."""
    cluster = conn.execute(
        "SELECT size, eps, people_inside FROM face_clusters WHERE id = ?", (cluster_id,),
    ).fetchone()
    if cluster is None or cluster["people_inside"] < 2 or cluster["size"] > 512:
        return None
    rows = conn.execute(
        "SELECT d.id, d.media_id, e.vector, e.preprocessing_id, e.model_sha256, a.person_id "
        "FROM face_cluster_members m JOIN face_detections d ON d.id = m.face_id "
        "JOIN media_files f ON f.id = d.media_id AND f.state = 'indexed' "
        "JOIN face_embeddings e ON e.face_id = m.face_id "
        "LEFT JOIN face_assignments a ON a.face_id = m.face_id AND a.status = 'confirmed' "
        "WHERE m.cluster_id = ? AND m.is_core = 1 ORDER BY d.id LIMIT 513", (cluster_id,),
    ).fetchall()
    models = {(row["preprocessing_id"], row["model_sha256"], len(row["vector"])) for row in rows}
    labels = {index: row["person_id"] for index, row in enumerate(rows)
              if row["person_id"] is not None}
    if len(rows) > 512 or len(models) != 1 or len(set(labels.values())) < 2:
        return None
    vectors = np.stack([np.frombuffer(row["vector"], dtype=np.float32) for row in rows])
    index, score = neighbors(vectors, eps=cluster["eps"])
    graph = mutual_graph(index, score, forbidden=constraints(conn, np.array([row["id"] for row in rows])))
    cut = bridge_cut(graph, labels)
    if not cut:
        return None
    seen = set(cut)
    sizes = []
    for start in range(len(graph)):
        if start in seen:
            continue
        component = [start]
        seen.add(start)
        for node in component:
            for peer in graph[node]:
                if peer not in seen:
                    seen.add(peer)
                    component.append(peer)
        if any(node in labels for node in component):
            sizes.append(len(component))
    return {"faces": [{"id": rows[node]["id"], "media_id": rows[node]["media_id"]} for node in cut],
            "sizes": sorted(sizes, reverse=True)}


# --- измерение чистоты ------------------------------------------------------

def evaluate(labels: list[int], truth: dict[int, int]) -> dict:
    """Метрики разбиения по ручным меткам: pairwise precision/recall, чистота.

    Считается **только** по лицам, о которых человек высказался, и только по
    парам внутри этого множества. Число кластеров, распределение размеров и доля
    шума в этой функции не участвуют: они обнаруживают лишь крайние режимы
    (сорок тысяч одиночек или три кома по тридцать тысяч) и ничего не говорят о
    том, не склеены ли в одном кластере двое родственников.
    """
    marked = [(node, truth[node]) for node in sorted(truth) if labels[node] != NOISE]
    result = {"labelled": len(truth), "in_clusters": len(marked), "pairs": 0,
              "precision": None, "recall": None, "purity": None,
              "splits": 0, "merges": 0}
    if len(marked) < 2:
        return result

    # Пары считаются группами, а не перебором: при десяти тысячах размеченных
    # лиц перебор — это пятьдесят миллионов сравнений на каждое значение eps,
    # то есть развёртка перестала бы завершаться. Результат тот же в точности.
    def pairs_in(sizes) -> int:
        return sum(size * (size - 1) // 2 for size in sizes)

    by_cluster_count: dict[int, int] = {}
    by_person_count: dict[int, int] = {}
    by_both_count: dict[tuple[int, int], int] = {}
    for node, person in marked:
        label = labels[node]
        by_cluster_count[label] = by_cluster_count.get(label, 0) + 1
        by_person_count[person] = by_person_count.get(person, 0) + 1
        by_both_count[(label, person)] = by_both_count.get((label, person), 0) + 1

    same_cluster = pairs_in(by_cluster_count.values())
    same_person = pairs_in(by_person_count.values())
    same_cluster_same_person = pairs_in(by_both_count.values())
    result["pairs"] = len(marked) * (len(marked) - 1) // 2
    result["precision"] = (same_cluster_same_person / same_cluster
                           if same_cluster else None)
    result["recall"] = (same_cluster_same_person / same_person
                        if same_person else None)

    by_cluster: dict[int, dict[int, int]] = {}
    by_person: dict[int, set[int]] = {}
    for (label, person), count in by_both_count.items():
        by_cluster.setdefault(label, {})[person] = count
        by_person.setdefault(person, set()).add(label)
    result["purity"] = sum(max(values.values())
                           for values in by_cluster.values()) / len(marked)
    # Разделённый человек — тот, чьи лица попали в несколько кластеров; слитый
    # кластер — тот, в котором больше одного человека. Это два разных дефекта, и
    # одно число их не различает.
    result["splits"] = sum(1 for values in by_person.values() if len(values) > 1)
    result["merges"] = sum(1 for values in by_cluster.values() if len(values) > 1)
    return result


def truth_of(conn, face_ids: np.ndarray) -> dict[int, int]:
    """Подтверждённые лица калибровочной стороны: позиция → человек.

    Лица проверочной выборки исключаются: измерять чистоту на них значило бы
    расходовать единственный независимый набор на подбор eps.
    """
    position = {int(value): index for index, value in enumerate(face_ids)}
    result: dict[int, int] = {}
    for row in conn.execute(
            "SELECT face_id, person_id FROM face_assignments "
            "WHERE status = 'confirmed' AND person_id IS NOT NULL "
            "AND face_id IS NOT NULL AND validation_hold = 0"):
        index = position.get(int(row["face_id"]))
        if index is not None:
            result[index] = int(row["person_id"])
    return result


# --- прогон -----------------------------------------------------------------

@dataclass
class ClusterCounters:
    faces: int = 0
    clusters: int = 0
    clustered: int = 0
    noise: int = 0
    singletons: int = 0
    largest: int = 0
    forbidden_pairs: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class ClusterResult:
    run_id: int
    status: str
    eps: float
    min_samples: int
    counters: ClusterCounters
    quality: dict = field(default_factory=dict)
    sizes: list = field(default_factory=list)


def _open_run(conn, stage: str, params: dict) -> int:
    conn.execute(
        "UPDATE analysis_runs SET status = 'interrupted', finished_at = ? "
        "WHERE stage = ? AND status = 'running'", (utcnow(), stage))
    cursor = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, model_name, params_json, "
        "started_at, status) VALUES (?, ?, ?, ?, ?, 'running')",
        (stage, __version__, f"cluster-{identity.IDENTITY_VERSION}",
         json.dumps(params, ensure_ascii=False), utcnow()))
    return int(cursor.lastrowid)


def calibrated_eps(conn) -> list[float]:
    """Значения eps, для которых развёртка уже считалась в этом архиве."""
    values: set[float] = set()
    for row in conn.execute(
            "SELECT params_json FROM analysis_runs WHERE stage = ? "
            "AND status = 'completed'", (SWEEP_STAGE,)):
        try:
            payload = json.loads(row["params_json"] or "{}")
        except ValueError:
            continue
        for item in payload.get("eps", ()):
            values.add(round(float(item), 4))
    return sorted(values)


def require_schema(conn) -> None:
    """Отказ до начала счёта, если таблиц кластеров в базе ещё нет.

    Проверка выглядит лишней ровно до первого раза, когда её нет: база,
    созданная прежней версией, переживает четыре минуты полного перебора и
    падает на записи результата. Отказ обязан приходить в первую секунду и
    называть команду, которая его снимает.
    """
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'face_clusters'").fetchone() is None:
        raise ReviewError(
            "в базе нет таблиц кластеров: она создана версией до миграции 017. "
            "Выполните photoorg init — он применит недостающие миграции и "
            "ничего не удалит.")


def _quality_bins(conn, face_ids: np.ndarray) -> np.ndarray:
    """Разрешение быть ядром: всё, кроме нижнего бина качества."""
    bins = {int(row["id"]): row["quality_bin"] for row in conn.execute(
        "SELECT id, quality_bin FROM face_detections")}
    return np.array([bins.get(int(value)) != identity.BIN_LOW for value in face_ids],
                    dtype=bool)


def run(config: Config, conn, *, eps: float, min_samples: int = MIN_SAMPLES,
        rebuild_cache: bool = False, progress=None) -> ClusterResult:
    """Полный пересчёт кластеров архива. Ручные решения не изменяются никогда.

    Полный прогон требует, чтобы для этого eps уже считалась развёртка: порог
    кластеризации — не константа из статьи, а свойство конкретного архива, и
    выбранный на глаз даёт либо сорок тысяч одиночек, либо три кома, в которых
    интерфейс бесполезен.
    """
    require_schema(conn)
    known = calibrated_eps(conn)
    if round(float(eps), 4) not in known:
        raise ReviewError(
            f"для eps={eps} развёртка не считалась. Порог обязан быть выбран по "
            "отчёту, а не по правдоподобию: photoorg faces cluster --sweep. "
            + (f"Посчитаны: {', '.join(str(item) for item in known)}"
               if known else "Развёрток в этом архиве ещё не было."))

    started = time.perf_counter()
    counters = ClusterCounters()
    run_id = _open_run(conn, STAGE, {"eps": eps, "min_samples": min_samples,
                                     "neighbors": NEIGHBORS})
    conn.commit()

    status = "completed"
    result = ClusterResult(run_id=run_id, status=status, eps=eps,
                           min_samples=min_samples, counters=counters)
    try:
        prepared = dependencies.prepare(conn, "face-clusters")
        matrix = embcache.load(conn, config.storage.cache, rebuild=rebuild_cache)
        counters.faces = len(matrix)
        if not counters.faces:
            raise ReviewError("в базе нет эмбеддингов: сначала photoorg faces detect")

        forbidden = constraints(conn, matrix.face_ids)
        view = _series_groups(conn, matrix.vectors, matrix.face_ids,
                              _quality_bins(conn, matrix.face_ids), forbidden)
        found = view.expand(partition(view.vectors, eps=eps, min_samples=min_samples,
                                      core_allowed=view.core_allowed,
                                      forbidden=view.forbidden, progress=progress))
        counters.clusters = len(found.clusters)
        counters.clustered = sum(len(members) for members in found.clusters.values())
        counters.noise = found.noise
        counters.singletons = sum(1 for size in found.sizes if size == 1)
        counters.largest = found.sizes[0] if found.sizes else 0

        conn.execute("BEGIN IMMEDIATE")
        _store(conn, run_id, matrix, found, eps=eps, min_samples=min_samples)
        # Реестр зависимостей (раздел 12.2): кластеры посчитаны этой моделью.
        # Смена весов делает несравнимыми все векторы разом, и увидеть это
        # человек обязан раньше, чем разметит кластер чужой модели.
        dependencies.stamp(conn, "face-clusters", run_id=run_id, prepared=prepared)
        conn.commit()
    except BaseException as exc:
        # Не `Exception`: Ctrl+C шёл мимо отката и мимо смены статуса, а
        # `finally` ниже коммитил соединение. Прерывание в `_store` оставляло
        # прежние кластеры удалёнными, новые — записанными до места обрыва, и
        # прогон при этом числился `completed` (воспроизведение 2026-10-12:
        # один кластер из двух). `medoid_of` считается на каждый кластер, так
        # что окно здесь — вся запись, а не миг между двумя операторами.
        conn.rollback()
        status = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
        raise
    finally:
        counters.seconds = round(time.perf_counter() - started, 1)
        conn.execute("UPDATE analysis_runs SET status = ?, finished_at = ? WHERE id = ?",
                     (status, utcnow(), run_id))
        conn.commit()
        db.checkpoint(conn)

    # Постобработка вынесена за фазу записи намеренно: после коммита кластеры уже
    # лежат в базе и используются, а `rollback` не отменяет ничего. Отказ
    # `evaluate` внутри `try` помечал прогон `failed` поверх записанных кластеров,
    # то есть журнал расходился с состоянием (FINDINGS, 2026-08-15).
    result.sizes = found.sizes
    result.quality = evaluate(found.labels, truth_of(conn, matrix.face_ids))
    result.status = status
    applog.event(log, logging.INFO, "clustering finished", run_id=run_id,
                 status=status, eps=eps, **counters.as_dict())
    return result


LIKELY_QUERY = """
SELECT person_id, SUM(weight) AS votes FROM (
    SELECT a.person_id AS person_id, 10 AS weight
    FROM face_cluster_members m
    JOIN face_assignments a ON a.face_id = m.face_id
    WHERE m.cluster_id = ? AND a.status = 'confirmed' AND a.person_id IS NOT NULL
    UNION ALL
    SELECT s.person_id AS person_id, 1 AS weight
    FROM face_cluster_members m
    JOIN face_suggestions s ON s.face_id = m.face_id
    WHERE m.cluster_id = ? AND s.zone <> 'unknown' AND s.person_id IS NOT NULL
)
GROUP BY person_id ORDER BY votes DESC, person_id LIMIT 1
"""


def refresh_hints(conn, cluster_ids) -> None:
    """Пересчитывает подсказку и признак смешения по действующим решениям.

    Оба поля — кэш над `face_assignments`, а не самостоятельный факт, поэтому
    обновлять их обязан всякий, кто эти решения меняет, а не один прогон
    кластеризации. Иначе человек размечает кластер, возвращается к списку и
    читает там «человек не назван»: экран показывает состояние на момент
    прогона и отрицает только что сделанную работу.
    """
    for cluster_id in sorted({int(value) for value in cluster_ids
                              if value is not None}):
        row = conn.execute(LIKELY_QUERY, (cluster_id, cluster_id)).fetchone()
        conn.execute(
            "UPDATE face_clusters SET likely_person_id = ?, likely_votes = ? "
            "WHERE id = ?",
            (row["person_id"] if row else None,
             int(row["votes"]) if row else 0, cluster_id))
        # Смешение называется, а не прячется: запрет связи снимает прямое ребро
        # между лицами разных людей, но третье лицо всё равно может их
        # соединить. Пересчёт с другим порогом и разделение в интерфейсе —
        # ответы на это; молчание ответом не является.
        conn.execute(
            "UPDATE face_clusters SET people_inside = ("
            "  SELECT COUNT(DISTINCT a.person_id) FROM face_cluster_members m "
            "  JOIN face_assignments a ON a.face_id = m.face_id "
            "  WHERE m.cluster_id = ? AND a.status = 'confirmed' "
            "  AND a.person_id IS NOT NULL) WHERE id = ?",
            (cluster_id, cluster_id))


def clusters_of_faces(conn, face_ids) -> list[int]:
    """Кластеры, которым принадлежат перечисленные лица, без повторов."""
    ids = sorted({int(value) for value in face_ids if value is not None})
    if not ids:
        return []
    found: set[int] = set()
    for start in range(0, len(ids), 500):  # предел переменных SQLite
        chunk = ids[start:start + 500]
        marks = ",".join("?" * len(chunk))
        found.update(int(row["cluster_id"]) for row in conn.execute(
            f"SELECT DISTINCT cluster_id FROM face_cluster_members "
            f"WHERE face_id IN ({marks})", chunk))
    return sorted(found)


def _store(conn, run_id: int, matrix, found: Partition, *, eps: float,
           min_samples: int) -> None:
    """Записывает разбиение. Прежние кластеры удаляются целиком.

    Именно `DELETE`, а не сопоставление с прежним прогоном: у кластера нет
    человеческого состояния, которое стоило бы переносить, а Жаккар между двумя
    разбиениями создал бы видимость непрерывности там, где её нет.
    """
    conn.execute("DELETE FROM face_clusters")
    now = utcnow()
    core = found.core

    for label in sorted(found.clusters):
        members = found.clusters[label]
        center, similarity = medoid_of(matrix.vectors, members,
                                       candidates=found.representatives.get(label))
        core_size = sum(1 for node in members if core[node])
        cursor = conn.execute(
            "INSERT INTO face_clusters (analysis_run_id, label, size, core_size, "
            "medoid_face_id, eps, min_samples, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (run_id, label, len(members), core_size,
             int(matrix.face_ids[center]), eps, min_samples, now))
        cluster_id = int(cursor.lastrowid)
        conn.executemany(
            "INSERT INTO face_cluster_members (cluster_id, face_id, similarity, "
            "is_core) VALUES (?,?,?,?)",
            [(cluster_id, int(matrix.face_ids[node]), float(similarity[position]),
              int(core[node])) for position, node in enumerate(members)])

        refresh_hints(conn, [cluster_id])


# --- развёртка --------------------------------------------------------------

@dataclass
class SweepPoint:
    eps: float
    clusters: int
    clustered: int
    noise: int
    singletons: int
    largest: int
    quality: dict = field(default_factory=dict)


@dataclass
class SweepResult:
    run_id: int
    faces: int
    sample: int
    points: list = field(default_factory=list)
    labelled: int = 0
    seconds: float = 0.0


def sweep(config: Config, conn, *, eps_values=SWEEP_EPS, sample: int | None = None,
          min_samples: int = MIN_SAMPLES, rebuild_cache: bool = False,
          progress=None) -> SweepResult:
    """Разбиение при нескольких eps на одной и той же выборке.

    Выборка равномерная по `face_id`, а не случайная: повторная развёртка того
    же архива обязана давать те же числа, иначе сравнивать пороги не с чем.

    Чистота считается там, где есть ручные метки. Пока их нет, отчёт печатает
    только распределения и **прямо говорит, что чистота не измерена**: число
    кластеров и доля шума обнаруживают крайние режимы, но о смешении двух
    похожих людей в одном кластере не говорят ничего.
    """
    started = time.perf_counter()
    values = [round(float(item), 4) for item in eps_values]
    run_id = _open_run(conn, SWEEP_STAGE, {"eps": values, "min_samples": min_samples,
                                           "sample": sample})
    conn.commit()

    status = "completed"
    try:
        matrix = embcache.load(conn, config.storage.cache, rebuild=rebuild_cache)
        total = len(matrix)
        if not total:
            raise ReviewError("в базе нет эмбеддингов: сначала photoorg faces detect")

        rows = list(range(total))
        if sample and sample < total:
            step = total / sample
            rows = [int(index * step) for index in range(sample)]
        vectors = np.asarray(matrix.vectors[rows], dtype=np.float32)
        face_ids = matrix.face_ids[rows]

        allowed = _quality_bins(conn, face_ids)
        forbidden = constraints(conn, face_ids)
        view = _series_groups(conn, vectors, face_ids, allowed, forbidden)
        truth = truth_of(conn, face_ids)

        result = SweepResult(run_id=run_id, faces=total, sample=len(rows),
                             labelled=len(truth))
        # Соседство считается один раз самым низким порогом развёртки: отбор
        # двадцати ближайших от eps не зависит, а порог лишь отсекает рёбра.
        precomputed = neighbors(view.vectors, eps=min(values), progress=progress)
        for eps in values:
            found = view.expand(partition(view.vectors, eps=eps, min_samples=min_samples,
                                          core_allowed=view.core_allowed,
                                          forbidden=view.forbidden, precomputed=precomputed))
            result.points.append(SweepPoint(
                eps=eps, clusters=len(found.clusters),
                clustered=sum(len(members) for members in found.clusters.values()),
                noise=found.noise,
                singletons=sum(1 for size in found.sizes if size == 1),
                largest=found.sizes[0] if found.sizes else 0,
                quality=evaluate(found.labels, truth)))
    except BaseException as exc:
        # Прерванная развёртка числилась `completed`, а `calibrated_eps`
        # читает именно завершённые: порог, который до конца не досчитан,
        # разрешал бы полный прогон кластеризации.
        status = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
        raise
    finally:
        conn.execute("UPDATE analysis_runs SET status = ?, finished_at = ? WHERE id = ?",
                     (status, utcnow(), run_id))
        conn.commit()

    result.seconds = round(time.perf_counter() - started, 1)
    return result


# --- отчёты -----------------------------------------------------------------

def _quality_lines(quality: dict) -> list[str]:
    if not quality.get("labelled"):
        return [
            "**Чистота не измерена: ручных меток нет.** Число кластеров, размеры "
            "и доля шума обнаруживают только крайние режимы — сорок тысяч "
            "одиночек или три кома по тридцать тысяч. О том, не оказались ли в "
            "одном кластере двое похожих людей, они не говорят ничего. Разметьте "
            "десяток крупнейших кластеров и повторите развёртку: пересчёт стоит "
            "минуты и не отменяет ни одного подтверждения.", ""]
    precision = quality.get("precision")
    recall = quality.get("recall")
    return [
        f"Ручных меток в выборке: **{quality['labelled']}**, из них попало в "
        f"кластеры {quality['in_clusters']}.",
        f"Pairwise precision: {precision:.3f}  " if precision is not None
        else "Pairwise precision: — (ни одной пары в одном кластере)  ",
        f"Pairwise recall: {recall:.3f}  " if recall is not None
        else "Pairwise recall: — (нет двух лиц одного человека)  ",
        f"Чистота кластеров: {quality['purity']:.3f}  "
        if quality.get("purity") is not None else "Чистота: —  ",
        f"Людей, разложенных по нескольким кластерам: {quality['splits']}; "
        f"кластеров с несколькими людьми: {quality['merges']}", ""]


def write_sweep_report(config: Config, result: SweepResult) -> Path:
    lines = [
        f"# Развёртка кластеризации лиц, прогон #{result.run_id} — "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        f"Лиц в архиве: **{result.faces}**, в выборке {result.sample}, "
        f"длительность {result.seconds} с.",
        "Выборка равномерная по `face_id`: повторная развёртка того же архива "
        "даёт те же числа.",
        "",
        "| eps | кластеров | в кластерах | шум | одиночек | крупнейший | "
        "precision | recall | чистота |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for point in result.points:
        quality = point.quality

        def value(name: str) -> str:
            item = quality.get(name)
            return f"{item:.3f}" if isinstance(item, float) else "—"

        lines.append(
            f"| {point.eps} | {point.clusters} | {point.clustered} | {point.noise} | "
            f"{point.singletons} | {point.largest} | {value('precision')} | "
            f"{value('recall')} | {value('purity')} |")

    lines += ["", "## Как читать", ""]
    lines += _quality_lines(result.points[0].quality if result.points else {})
    lines += [
        "Порог выбирается по чистоте, а не по красоте распределения. Слишком "
        "низкий eps склеивает разных людей через случайные мосты; слишком "
        "высокий рассыпает одного человека на десятки кластеров, и разметка "
        "перестаёт экономить время.",
        "",
        "Дальше: `photoorg faces cluster --eps <выбранный>`.",
    ]
    config.storage.reports.mkdir(parents=True, exist_ok=True)
    path = Path(config.storage.reports) / f"faces-cluster-sweep-{result.run_id:04d}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path


def write_report(config: Config, result: ClusterResult) -> Path:
    counters = result.counters
    lines = [
        f"# Кластеры лиц, прогон #{result.run_id} — "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        f"Статус: **{result.status}**, eps {result.eps}, min_samples "
        f"{result.min_samples}, длительность {counters.seconds} с",
        "",
        "## Счётчики", "", "| Величина | Значение |", "|---|---|",
    ]
    lines += [f"| {name} | {value} |" for name, value in counters.as_dict().items()]

    lines += ["", "## Размеры кластеров", ""]
    if result.sizes:
        head = ", ".join(str(size) for size in result.sizes[:20])
        lines += [f"Двадцать крупнейших: {head}", ""]
    lines += ["## Чистота", ""] + _quality_lines(result.quality)
    lines += [
        "Кластер — это предположение о том, что лица принадлежат одному "
        "человеку. Именем оно становится только после подтверждения человеком: "
        "подтверждение кластера целиком — это одна кнопка на просмотренную "
        "сетку, а не автоматическое решение.",
    ]
    config.storage.reports.mkdir(parents=True, exist_ok=True)
    path = Path(config.storage.reports) / f"faces-cluster-{result.run_id:04d}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path
