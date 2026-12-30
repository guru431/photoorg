r"""Правила распознавания: пригодность лица, прототипы, зоны решения (этап 6).

Здесь нет ни базы, ни ONNX — только арифметика, которую можно проверить
напрямую. Это не эстетика: пороги и зоны решают, будет ли человеку показано
чужое имя как подтверждённое, и такое правило обязано быть отделимо от
инфраструктуры и проверяемо числами.

Четыре решения, каждое отвечает на конкретный способ получить правдоподобно
выглядящую ошибку:

* **отрыв считается до top-2 другого человека.** Отрыв между прототипами одного
  и того же человека признаком неуверенности не является: иначе чем лучше
  покрыт человек, тем хуже его margin и тем реже он попадает в зону пакетного
  подтверждения;
* **прототипы — медоиды, а не первые подтверждённые и не средний вектор.**
  Среднее размывает то самое различие, ради которого эмбеддинг считается, а
  «первые» привязывают человека к одной съёмке и одной камере;
* **доля самоподтверждений в интервале ограничена половиной.** Иначе система
  замыкается на одном периоде: recall на непохожих годах падает, а метрики при
  этом растут, потому что считаются по тем же лицам;
* **нижний бин качества в зону пакетного подтверждения не попадает никогда**,
  какое бы сходство ни получилось. Маленькое, размытое или профильное лицо даёт
  высокое сходство случайно чаще, чем по делу.

Числовые значения порогов — операционные, а не доказанные. Они задают порядок
работы (что показать, что спросить), но не дают права называть предположение
фактом: автоматическое подтверждение включается только измерением на случайной
выборке (раздел «Политика качества» плана).
"""

from __future__ import annotations

import math
import re
from bisect import bisect_left
from dataclasses import dataclass

import numpy as np

# --- пороги -----------------------------------------------------------------

# Ниже — `unknown`, между — `suggested`, выше и с отрывом — зона пакетного
# подтверждения. Значения подобраны по типичному разделению ArcFace-эмбеддингов
# и подлежат калибровке отчётом `faces validate`.
SIMILARITY_LOW = 0.32
SIMILARITY_HIGH = 0.52
MARGIN_MIN = 0.06

# Персональная поправка разрешена только тем, у кого набрано столько проверенных
# присвоений: на меньшем объёме «персональный порог» — это подгонка под шум.
PERSONAL_THRESHOLD_MIN = 30

PROTOTYPES_MIN = 3
PROTOTYPES_MAX = 7
AUTO_PROTOTYPE_SHARE = 0.5

# Версия правил. Входит в analysis_runs: смена порогов или способа отбора
# прототипов делает прежние предложения несравнимыми с новыми.
IDENTITY_VERSION = "identity-v1"

CHILD_UNTIL_AGE = 12
INTERVAL_CHILD_YEARS = 1
INTERVAL_ADULT_YEARS = 3

# Принадлежность проверочной выборке определяется замороженным манифестом
# (`faces/validation.py`), а не свойствами отдельной рамки: разделение идёт по
# событию, иначе near-duplicate кадры серии оказываются по обе стороны.

ZONE_UNKNOWN = "unknown"
ZONE_SUGGESTED = "suggested"
ZONE_BATCH = "batch"

BIN_LOW = "low"
BIN_MID = "mid"
BIN_HIGH = "high"

STATUS_CONFIRMED = "confirmed"
STATUS_REJECTED = "rejected"
STATUS_NOT_IN_DIRECTORY = "not-in-directory"

SOURCE_MANUAL = "manual"
SOURCE_BATCH = "batch"

# Вход эмбеддера — 112 px. Лицо мельче него выравнивается увеличением, то есть
# эмбеддинг считается по достроенным пикселям, а не по снятым.
EMBEDDER_INPUT = 112

# Ориентир шкалы резкости лица: дисперсия лапласиана выровненного кадра 112×112.
# Не порог, а делитель для приведения признака к 0..1.
#
# Замер 2026-08-03 на 748 лицах архива: медиана 184, p25 = 56, p05 = 17. То есть
# при этом значении множитель резкости насыщается примерно у трёх четвертей лиц
# и почти не участвует в разделении — бины сейчас определяются размером и
# поворотом. Это осознанное состояние, а не недосмотр: подобрать делитель по
# размеченным лицам можно будет только тогда, когда они появятся, а подгонять
# его «на глаз» ради красивого распределения значило бы выдать вкус за
# калибровку.
SHARPNESS_REFERENCE = 60.0

QUALITY_HIGH = 0.60
QUALITY_MID = 0.30


# --- геометрия --------------------------------------------------------------

# Рамка квантуется к десятитысячным долям кадра: у кадра 6000 px это 0.6 px, то
# есть точнее, чем воспроизводимость самого детектора, и при этом даёт
# устойчивый текстовый ключ для ручной разметки.
GEOM_SCALE = 10_000


def geom_key(x: float, y: float, w: float, h: float) -> str:
    """Устойчивый ключ рамки. Якорь ручной разметки: строки детекции версионные."""
    return "-".join(str(int(round(value * GEOM_SCALE))) for value in (x, y, w, h))


def box_of_key(key: str) -> tuple[float, float, float, float] | None:
    """Обратное к `geom_key`: рамка из её ключа, либо None для чужой строки.

    Нужно ровно одному случаю — ручной метке, оставшейся без привязки. Строки
    детекции у неё уже нет, и ключ остаётся единственным местом, где записана
    её геометрия; без обратного преобразования такая метка не доходит до
    второго прохода `relink` и не восстанавливается уже никогда
    (FINDINGS, 2026-08-09).

    Разделитель ключа и знак минуса — один и тот же символ, а рамка детектора
    вылезает за край кадра и приходит с отрицательной координатой (`_touches_edge`
    существует ровно поэтому). Поэтому режется не по любому дефису, а по тому,
    перед которым стоит цифра: `-5--3-100-200` разбирается верно, а `split("-")`
    дал бы пустую строку.
    """
    parts = re.split(r"(?<=\d)-", key or "")
    if len(parts) != 4:
        return None
    try:
        x, y, w, h = (int(value) / GEOM_SCALE for value in parts)
    except ValueError:
        return None
    return x, y, w, h


def iou(first: tuple[float, float, float, float],
        second: tuple[float, float, float, float]) -> float:
    """Пересечение к объединению для рамок вида (x, y, w, h)."""
    ax1, ay1, aw, ah = first
    bx1, by1, bw, bh = second
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx2, by2 = bx1 + bw, by1 + bh

    overlap_w = min(ax2, bx2) - max(ax1, bx1)
    overlap_h = min(ay2, by2) - max(ay1, by1)
    if overlap_w <= 0 or overlap_h <= 0:
        return 0.0
    overlap = overlap_w * overlap_h
    union = aw * ah + bw * bh - overlap
    return float(overlap / union) if union > 0 else 0.0


# Сопоставление ручной метки с новой детекцией. Порог тот же, что план задаёт
# для оценки детекции: рамка, совпавшая наполовину, — то же самое лицо.
RELINK_IOU = 0.5


def relink(labels: list[dict], detections: list[dict]) -> dict[int, int | None]:
    """Метка → id новой детекции. Сначала точное совпадение ключа, затем IoU.

    Возвращает отображение `id метки → id детекции` (None, если пары нет).
    Каждая детекция достаётся не более чем одному якорю. Вызывающий код
    передаёт якорь один раз, даже если у него несколько решений о людях.
    """
    by_key = {item["geom_key"]: item for item in detections}
    taken: set[int] = set()
    result: dict[int, int | None] = {}

    for label in labels:
        exact = by_key.get(label["geom_key"])
        if exact is not None and exact["id"] not in taken:
            taken.add(exact["id"])
            result[label["id"]] = exact["id"]

    for label in labels:
        if label["id"] in result:
            continue
        box = (label["bbox_x"], label["bbox_y"], label["bbox_w"], label["bbox_h"])
        best, best_score = None, RELINK_IOU
        for item in detections:
            if item["id"] in taken:
                continue
            score = iou(box, (item["bbox_x"], item["bbox_y"],
                              item["bbox_w"], item["bbox_h"]))
            if score >= best_score:
                best, best_score = item, score
        if best is not None:
            taken.add(best["id"])
        result[label["id"]] = best["id"] if best is not None else None

    return result


def frontality(landmarks: np.ndarray) -> float:
    """Косвенная оценка поворота головы по пяти точкам: 1 — анфас, 0 — профиль.

    Нос у повёрнутого лица смещается от середины между глазами. Это именно
    косвенная оценка геометрии, а не распознавание позы: она используется только
    как ковариата пригодности лица.
    """
    points = np.asarray(landmarks, dtype=np.float64).reshape(-1, 2)
    if points.shape[0] < 5:
        return 0.0
    eye_left, eye_right, nose = points[0], points[1], points[2]
    span = float(np.linalg.norm(eye_right - eye_left))
    if span < 1e-9:
        return 0.0
    middle = (eye_left + eye_right) / 2.0
    offset = abs(float(np.dot(nose - middle, (eye_right - eye_left) / span))) / span
    return float(max(0.0, min(1.0, 1.0 - 2.0 * offset)))


def quality(*, face_px: float, sharpness: float, front: float,
            truncated: bool) -> tuple[float, str]:
    """Пригодность лица для распознавания и её бин.

    Три множителя с разным весом. Размер входит линейно, потому что он не
    ковариата, а прямая потеря: лицо в 20 px растягивается до входа модели в
    112 px, и эмбеддинг считается по девяти десятым достроенных пикселей.
    Резкость и поворот входят корнем — они портят вектор, но не подменяют его.

    Обрезанное краем кадра лицо не поднимается выше среднего бина, каким бы
    крупным и резким оно ни было: половина признаков у него просто отсутствует.
    """
    size_term = min(1.0, max(0.0, face_px / EMBEDDER_INPUT))
    sharp_term = min(1.0, max(0.0, sharpness / SHARPNESS_REFERENCE))
    front_term = min(1.0, max(0.0, front))
    value = float(size_term * sharp_term ** 0.5 * front_term ** 0.5)

    if value >= QUALITY_HIGH:
        name = BIN_HIGH
    elif value >= QUALITY_MID:
        name = BIN_MID
    else:
        name = BIN_LOW
    if truncated and name == BIN_HIGH:
        name = BIN_MID
    return value, name


# --- возрастные интервалы ---------------------------------------------------

def interval_of(year: int, birth_year: int | None) -> tuple[int, int]:
    """Год съёмки → интервал прототипов [начало, конец].

    До двенадцати лет внешность меняется за год сильнее, чем у взрослого за три,
    поэтому интервал короче. Без года рождения возраст неизвестен, и интервал
    берётся взрослый — предполагать возраст по снимку приложение не умеет и не
    должно (раздел 4 плана).
    """
    span = INTERVAL_ADULT_YEARS
    if birth_year is not None and year - birth_year < CHILD_UNTIL_AGE:
        span = INTERVAL_CHILD_YEARS
    anchor = birth_year if birth_year is not None else 0
    index = (year - anchor) // span
    start = anchor + index * span
    return start, start + span - 1


# --- прототипы --------------------------------------------------------------

def medoids(vectors: np.ndarray, count: int) -> list[int]:
    """Индексы `count` представителей: центральный плюс наиболее непохожие на него.

    Первый — медоид набора (максимум среднего сходства со всеми): это «типичный»
    вид человека. Остальные добираются жадно как наиболее далёкие от уже
    выбранных, потому что задача прототипов — покрыть разброс, а не подтвердить
    центр ещё раз. Алгоритм детерминирован: при равенстве побеждает меньший
    индекс.
    """
    matrix = np.asarray(vectors, dtype=np.float32)
    total = matrix.shape[0]
    if total == 0:
        return []
    limit = max(1, min(count, total))
    # Среднее попарных сходств равно скалярному произведению со средним вектором.
    center = int(np.argmax(matrix @ matrix.mean(axis=0)))
    chosen = [center]
    closeness = matrix @ matrix[center]
    while len(chosen) < limit:
        closeness[chosen[-1]] = np.inf
        candidate = int(np.argmin(closeness))
        chosen.append(candidate)
        np.maximum(closeness, matrix @ matrix[candidate], out=closeness)
    return chosen


def vouched(vectors: np.ndarray) -> list[int]:
    """Позиции подтверждений, годных в эталоны по прямому решению человека.

    Отбрасываются те, чьё сходство с медоидом группы ниже `SIMILARITY_LOW`.
    Причина в том, откуда такие подтверждения берутся: человек называет кластер
    целиком, глядя на сетку, и чужое лицо, затесавшееся в кластер, получает имя
    вместе со всеми. Эталоном оно стать не должно — иначе одна ошибка расходится
    по всему архиву именем этого человека.

    Порог берётся существующий — тот, ниже которого сходство не считается
    голосом вообще. Заводить ради этой проверки второе, ни на чём не
    откалиброванное число значило бы иметь два ответа на один вопрос.
    """
    matrix = np.asarray(vectors, dtype=np.float32)
    if matrix.shape[0] < 2:
        return list(range(matrix.shape[0]))
    center = int(np.argmax(matrix @ matrix.mean(axis=0)))
    similarity = matrix @ matrix[center]
    return [index for index in range(matrix.shape[0])
            if index == center or similarity[index] >= SIMILARITY_LOW]


def prototype_budget(total: int) -> int:
    return max(PROTOTYPES_MIN, min(PROTOTYPES_MAX, total))


def select_prototypes(manual: list[int], auto: list[int], vectors: np.ndarray,
                      *, budget: int | None = None) -> list[int]:
    """Отбор прототипов интервала с ограничением на самоподтверждение.

    `manual` и `auto` — позиции строк в `vectors`: подтверждённые вручную и
    пришедшие из зоны автоматических предложений. Доля вторых ограничена
    половиной бюджета, и это ограничение жёсткое: без него человек, у которого
    все подтверждения сделаны пакетно по одной съёмке, получает прототипы
    исключительно этой съёмки.
    """
    total = len(manual) + len(auto)
    if total == 0:
        return []
    size = budget if budget is not None else prototype_budget(total)

    # Ограничение жёсткое: автоматических прототипов не может быть больше, чем
    # ручных. Из этого следует и «не более половины», и то, что интервал вовсе
    # без ручных эталонов прототипов не получает — он остаётся пробелом
    # покрытия, а не закрывается собственными догадками системы.
    reserved = min(len(manual), size - size // 2)
    auto_limit = min(len(auto), reserved, size - reserved)
    manual_limit = min(len(manual), size - auto_limit)

    chosen: list[int] = []
    for group, limit in ((manual, manual_limit), (auto, auto_limit)):
        if not group or limit <= 0:
            continue
        picked = medoids(vectors[group], limit)
        chosen += [group[index] for index in picked]
    return sorted(chosen)


# --- ранжирование и зоны ----------------------------------------------------

@dataclass(frozen=True)
class Verdict:
    person_id: int | None
    similarity: float
    margin: float
    votes: int
    zone: str
    runner_up_id: int | None
    runner_up_similarity: float


def rank_reduced(people: list[int], best: np.ndarray, votes: np.ndarray, *,
                 excluded: set[int] | None = None
                 ) -> tuple[int | None, float, int, int | None, float]:
    """Лучшие сходства по людям → top-1, его голоса и top-2 другого человека.

    Единственное место, где сформулировано правило ранжирования. Массовый путь
    (`suggest.Matcher`) считает максимумы матрицей ради скорости, но решение
    принимает здесь: два независимых ранжировщика неизбежно разошлись бы, а
    расходятся они в том, чьё имя показать человеку.

    Отрицание не «понижает вероятность», а снимает человека с рассмотрения по
    этому лицу целиком: решение по нему уже принято.
    """
    scores = np.asarray(best, dtype=np.float32).copy()
    for person in (excluded or set()):
        if person in people:
            # Косинусное сходство законно бывает отрицательным, вплоть до -1.
            # Исключение должно лежать за пределами всего диапазона сходств.
            scores[people.index(person)] = -np.inf
    if scores.size == 0:
        return None, 0.0, 0, None, 0.0

    order = np.argsort(-scores, kind="stable")
    top = int(order[0])
    if not np.isfinite(scores[top]):
        return None, 0.0, 0, None, 0.0

    runner_id, runner_score = None, 0.0
    if order.size > 1 and np.isfinite(scores[int(order[1])]):
        runner_id = people[int(order[1])]
        runner_score = float(scores[int(order[1])])
    return (people[top], float(scores[top]), int(votes[top]), runner_id, runner_score)


def aggregate(similarities: dict[int, np.ndarray]) -> tuple[list[int], np.ndarray,
                                                            np.ndarray]:
    """Сходства по прототипам каждого человека → максимум и голоса, по людям.

    Первая половина правила раздела 6.3: сходство агрегируется внутри человека,
    и только потом ранжируются люди. Массовый путь делает ту же свёртку матрицей
    (`suggest.Matcher.scores`), эта форма — для одиночных проверок.
    """
    people = sorted(person for person, values in similarities.items() if len(values))
    if not people:
        return [], np.zeros(0, dtype=np.float32), np.zeros(0, dtype=np.int32)
    best = np.array([float(np.max(similarities[person])) for person in people],
                    dtype=np.float32)
    votes = np.array([int(np.sum(np.asarray(similarities[person]) >= SIMILARITY_LOW))
                      for person in people], dtype=np.int32)
    return people, best, votes


def thresholds_for(delta: float) -> tuple[float, float]:
    return SIMILARITY_LOW + delta, SIMILARITY_HIGH + delta


def decide(*, person_id: int | None, similarity: float, margin: float, votes: int,
           quality_bin: str, delta: float = 0.0,
           runner_up_id: int | None = None,
           runner_up_similarity: float = 0.0,
           high_override: float | None = None,
           margin_override: float | None = None) -> Verdict:
    """Сходство и качество лица → зона решения.

    Зона `batch` — это «показать сеткой и подтвердить одной кнопкой», а не
    «записать как факт»: человек остаётся в цикле в любом случае.

    Переопределения порогов существуют ради лаборатории качества (раздел 12.5):
    она обязана считать метрики при *других* порогах, не подменяя действующие, а
    решение человека о новом пороге — применять ко всему проекту через одну и ту
    же функцию. Две копии правила зон разошлись бы, и разошлись бы они в том,
    какое имя показывается как подтверждённое.
    """
    low, high = thresholds_for(delta)
    if high_override is not None:
        high = high_override + delta
    minimal_margin = MARGIN_MIN if margin_override is None else margin_override
    if person_id is None or similarity < low:
        zone = ZONE_UNKNOWN
        person_id = None
    elif (similarity >= high and margin >= minimal_margin and quality_bin != BIN_LOW
            and votes >= 2):
        # Единственное совпадение при остальных прототипах ниже порога — признак
        # случайного выброса, а не узнавания, поэтому голосов нужно минимум два.
        zone = ZONE_BATCH
    else:
        zone = ZONE_SUGGESTED
    return Verdict(person_id=person_id, similarity=similarity, margin=margin,
                   votes=votes, zone=zone, runner_up_id=runner_up_id,
                   runner_up_similarity=runner_up_similarity)


# --- статистика -------------------------------------------------------------

WILSON_Z = 1.96      # 95%-доверительный интервал


def wilson(successes: int, total: int, z: float = WILSON_Z) -> tuple[float, float]:
    """Доверительный интервал Уилсона для доли.

    Именно он, а не «доля ± пара процентов»: при малом числе наблюдений и доле,
    близкой к единице, нормальное приближение даёт верхнюю границу больше 100%
    и нижнюю, которая ничего не гарантирует.
    """
    if total <= 0:
        return 0.0, 1.0
    share = successes / total
    denominator = 1 + z * z / total
    centre = (share + z * z / (2 * total)) / denominator
    spread = z * math.sqrt(share * (1 - share) / total
                           + z * z / (4 * total * total)) / denominator
    return max(0.0, centre - spread), min(1.0, centre + spread)


# Планка автоматического подтверждения (раздел «Политика качества» плана):
# нижняя граница интервала Уилсона не ниже 98%.
AUTO_CONFIRM_PRECISION = 0.98
AUTO_CONFIRM_MIN_SAMPLE = 189

# Ниже этого числа подтверждённых лиц per-person метрика статистически
# бессмысленна и в отчёте публикуются только счётчики.
PER_PERSON_MIN_SAMPLE = 50


def auto_confirm_allowed(successes: int, total: int) -> bool:
    """Достаточно ли измерений, чтобы включать автоматическое подтверждение."""
    if total < AUTO_CONFIRM_MIN_SAMPLE:
        return False
    lower, _ = wilson(successes, total)
    return lower >= AUTO_CONFIRM_PRECISION


def far_curve(genuine: list[tuple[bool, float]],
              impostor: list[float]) -> list[dict]:
    """Кривая «доля верных идентификаций от доли ложных принятий чужого».

    `genuine` — пары «top-1 угадан, сходство» по проверочным лицам известных
    людей; `impostor` — сходства лиц, о которых человек сказал, что их в
    справочнике нет. Без второго списка FAR не оценивается вообще: без
    дистракторов измеряется не риск чужого имени, а лишь удобство ранжирования.
    """
    if not impostor:
        return []
    scores = sorted({round(value, 3) for _, value in genuine} | set(
        round(value, 3) for value in impostor), reverse=True)
    impostor_sorted = sorted(impostor)
    genuine_hits = sorted(value for hit, value in genuine if hit)
    curve = []
    for threshold in scores:
        accepted = len(impostor_sorted) - bisect_left(impostor_sorted, threshold)
        correct = len(genuine_hits) - bisect_left(genuine_hits, threshold)
        curve.append({
            "threshold": threshold,
            "far": accepted / len(impostor),
            "rate": correct / len(genuine) if genuine else 0.0,
        })
    return curve


def rate_at_far(curve: list[dict], target: float) -> dict | None:
    """Точка кривой с наибольшим FAR, не превышающим целевой."""
    allowed = [point for point in curve if point["far"] <= target]
    return max(allowed, key=lambda point: (point["rate"], -point["far"])) \
        if allowed else None
