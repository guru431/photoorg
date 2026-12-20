r"""Лаборатория качества распознавания (раздел 12.5 плана дашборда).

`faces validate` отвечает на вопрос «каково качество при нынешних порогах». Это
одно число на весь архив, и оно скрывает ровно то, что важно: родственные пары,
изменение внешности с возрастом, разные размеры лица. Порог, хороший в среднем,
может систематически путать брата с сестрой и при этом выглядеть отличным.

Модуль отвечает на другой вопрос — **что будет, если порог сдвинуть**, — и
показывает не только числа, но и лица, на которых система ошибается. Четыре
свойства, определяющие его устройство:

* **всё считается на замороженной калибровочной выборке.** По ней выбирают
  пороги и смотрят ошибки: независимой приёмки на ней быть не может. Каждый
  результат несёт отпечаток манифеста; без манифеста модуль отказывается
  считать. Цифры, полученные на неизвестном разделении, нельзя ни сравнить со
  следующим прогоном, ни защитить;

* **правило зон одно на проект.** Пороги передаются в `identity.decide`
  переопределениями, а не воспроизводятся здесь второй раз. Две копии правила
  разошлись бы в том, чьё имя показывается как подтверждённое;

* **ошибки показываются поимённо.** Средняя precision не говорит, кого именно
  система путает; список опасных пар и галереи худших ложных принятий и
  пропусков — говорят. Поэтому здесь возвращаются `face_id`, а не только
  счётчики;

* **смена порога — решение, а не настройка.** Она записывается журналом с
  метриками до и после, отпечатком манифеста и объёмом выборки. Автоматическое
  подтверждение при этом не включается ничем: планка `identity` про него —
  отдельная и проверяется отдельно.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import numpy as np

from ..db import utcnow
from ..review import AUTHOR, ReviewError
from . import identity, suggest, validation

#: Сетка развёртки по порогу сходства. Шаг 0.02 — это примерно та разница, при
#: которой на архиве меняется состав зоны пакетного подтверждения; мельче — шум
#: измерения, крупнее — пропущенный оптимум.
SWEEP_STEP = 0.02
SWEEP_SPAN = 5

#: Сколько ошибок каждого рода показывается галереей. Больше человек не
#: просматривает за один заход, а список без предела превращается в отчёт,
#: который никто не открывает.
WORST = 24


@dataclass(frozen=True)
class Thresholds:
    """Действующие пороги и то, откуда они взялись."""
    similarity_high: float
    margin_min: float
    decision_id: int | None = None
    created_at: str | None = None

    @property
    def default(self) -> bool:
        return self.decision_id is None


def defaults() -> Thresholds:
    return Thresholds(similarity_high=identity.SIMILARITY_HIGH,
                      margin_min=identity.MARGIN_MIN)


def active(conn) -> Thresholds:
    """Действующее решение о порогах либо умолчания `identity`.

    Отсутствие решений — законное состояние: пороги проекта заданы кодом и
    названы операционными. Строка появляется только тогда, когда человек
    подвинул их по измерению.
    """
    if not _table_exists(conn):
        return defaults()
    row = conn.execute(
        "SELECT id, similarity_high, margin_min, created_at FROM threshold_decisions "
        "WHERE active = 1 ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        return defaults()
    return Thresholds(similarity_high=float(row["similarity_high"]),
                      margin_min=float(row["margin_min"]),
                      decision_id=int(row["id"]), created_at=row["created_at"])


def _table_exists(conn) -> bool:
    """Миграция 021 могла ещё не примениться — база старше приложения."""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='threshold_decisions'").fetchone() is not None


# --- выборка ----------------------------------------------------------------

HOLDOUT_QUERY = """
SELECT a.face_id, a.person_id, d.media_id, d.quality_bin, d.crop_key,
       e.vector, substr(ed.effective_at, 1, 4) AS year
FROM face_assignments a
JOIN face_detections d ON d.id = a.face_id
JOIN face_embeddings e ON e.face_id = a.face_id
LEFT JOIN media_effective_dates ed ON ed.media_id = d.media_id
WHERE a.status = 'confirmed' AND a.validation_hold = 1 AND a.person_id IS NOT NULL
ORDER BY a.face_id
"""

DISTRACTOR_QUERY = """
SELECT a.face_id, d.media_id, d.quality_bin, d.crop_key, e.vector,
       substr(ed.effective_at, 1, 4) AS year
FROM face_assignments a
JOIN face_detections d ON d.id = a.face_id
JOIN face_embeddings e ON e.face_id = a.face_id
LEFT JOIN media_effective_dates ed ON ed.media_id = d.media_id
WHERE a.status = 'not-in-directory'
ORDER BY a.face_id
"""


def _decade_of(year: str | None) -> str | None:
    return f"{year[:3]}0" if year and year.isdigit() else None


def _matching(rows: list[dict], *, person_id: int | None, decade: str | None,
              quality_bin: str | None) -> list[dict]:
    """Фильтры человека, десятилетия и бина качества — там, где порог лжёт.

    Фильтры применяются к проверочным лицам, а не к прототипам: сужается то, на
    чём измеряют, а не то, чем узнают. Иначе «метрика по десятилетию» отвечала бы
    на вопрос, которого никто не задавал, — как узнаётся человек, у которого
    отобрали половину эталонов.
    """
    found = rows
    if person_id:
        found = [row for row in found if row.get("person_id") == person_id]
    if decade:
        found = [row for row in found if _decade_of(row.get("year")) == decade]
    if quality_bin:
        found = [row for row in found if row["quality_bin"] == quality_bin]
    return found


def decades(conn) -> list[str]:
    """Десятилетия, представленные в проверочной выборке."""
    rows = conn.execute(
        "SELECT DISTINCT substr(ed.effective_at, 1, 3) || '0' AS decade "
        "FROM face_assignments a JOIN face_detections d ON d.id = a.face_id "
        "JOIN media_effective_dates ed ON ed.media_id = d.media_id "
        "WHERE a.validation_hold = 1 AND ed.effective_at IS NOT NULL "
        "ORDER BY decade")
    return [row["decade"] for row in rows if row["decade"]]


# --- измерение --------------------------------------------------------------

def measure(conn, *, similarity_high: float | None = None,
            margin_min: float | None = None, person_id: int | None = None,
            decade: str | None = None, quality_bin: str | None = None,
            worst: int = WORST) -> dict:
    """Метрики и ошибки при заданных порогах, на замороженной выборке.

    Возвращает счётчики, precision с интервалом Уилсона, кривую FAR, опасные
    пары и два списка лиц: худшие ложные принятия (система назвала чужое имя
    увереннее всего) и худшие пропуски (свой человек не узнан). Именно эти
    списки, а не среднее число, показывают, где порог лжёт.
    """
    manifest = validation.manifest_hash(conn)
    thresholds = active(conn)
    high = thresholds.similarity_high if similarity_high is None else similarity_high
    margin = thresholds.margin_min if margin_min is None else margin_min

    result: dict = {
        "manifest_hash": manifest, "similarity_high": high, "margin_min": margin,
        "active": thresholds, "holdout": 0, "distractors": 0, "batch": 0,
        "correct": 0, "false_accept": [], "false_reject": [], "pairs": [],
        "precision": None, "precision_low": 0.0, "precision_high": 1.0,
        "recall": None, "far": None, "auto_confirm_allowed": False,
        "curve": [], "filters": {"person_id": person_id, "decade": decade,
                                 "quality_bin": quality_bin},
        "evaluation_role": "calibration", "independent": False,
        "batch_quality_sufficient": False,
    }
    if manifest is None:
        result["refused"] = (
            "проверочная выборка не зафиксирована. Пока разделение неизвестно, "
            "любые числа здесь несравнимы со следующим прогоном: "
            "photoorg faces validation freeze.")
        return result

    matcher = suggest.Matcher(conn)
    if not matcher:
        result["refused"] = (
            "эталонов нет ни одного: сравнивать проверочные лица не с чем. "
            "Разметьте кластеры и выполните photoorg faces suggest.")
        return result

    holdout = _matching([dict(row) for row in conn.execute(HOLDOUT_QUERY)],
                        person_id=person_id, decade=decade, quality_bin=quality_bin)
    distractors = _matching([dict(row) for row in conn.execute(DISTRACTOR_QUERY)],
                            person_id=None, decade=decade, quality_bin=quality_bin)
    result["holdout"] = len(holdout)
    result["distractors"] = len(distractors)
    if not holdout:
        result["refused"] = (
            "в проверочной выборке нет ни одного подтверждения под эти условия. "
            "Это «не измерено», а не «плохо».")
        return result

    excluded = suggest.rejections(conn)
    names = {row["id"]: row["name"] for row in conn.execute(
        "SELECT id, name FROM people")}

    vectors = np.stack([suggest.vector_of(row["vector"]) for row in holdout])
    best, votes = matcher.scores(vectors)

    genuine: list[tuple[bool, float]] = []
    accepted = missed = correct = 0
    pairs: dict[tuple[int, int], int] = {}
    false_accept: list[dict] = []
    false_reject: list[dict] = []

    for position, row in enumerate(holdout):
        verdict = matcher.verdict(
            best[position], votes[position], quality_bin=row["quality_bin"],
            excluded=excluded.get(row["face_id"], set()),
            high_override=high, margin_override=margin)
        hit = verdict.person_id == row["person_id"]
        genuine.append((hit, verdict.similarity))
        in_batch = verdict.zone == identity.ZONE_BATCH
        if in_batch:
            accepted += 1
            if hit:
                correct += 1
            else:
                pairs[(row["person_id"], verdict.person_id or 0)] = pairs.get(
                    (row["person_id"], verdict.person_id or 0), 0) + 1
                false_accept.append({
                    "face_id": row["face_id"], "media_id": row["media_id"],
                    "crop_key": row["crop_key"], "quality_bin": row["quality_bin"],
                    "year": row["year"], "similarity": verdict.similarity,
                    "margin": verdict.margin,
                    "truth": names.get(row["person_id"], "—"),
                    "predicted": names.get(verdict.person_id, "—"),
                })
        elif hit:
            # Свой человек узнан, но уверенности не хватило до пакетной зоны:
            # это не ошибка распознавания, а стоимость выбранного порога, и она
            # обязана быть видна рядом с выигрышем от него.
            missed += 1
            false_reject.append({
                "face_id": row["face_id"], "media_id": row["media_id"],
                "crop_key": row["crop_key"], "quality_bin": row["quality_bin"],
                "year": row["year"], "similarity": verdict.similarity,
                "margin": verdict.margin,
                "truth": names.get(row["person_id"], "—"),
                "predicted": names.get(verdict.person_id, "—"),
            })

    impostor: list[float] = []
    if distractors:
        vectors = np.stack([suggest.vector_of(row["vector"]) for row in distractors])
        rival, rival_votes = matcher.scores(vectors)
        impostor = [float(value) for value in rival.max(axis=1)]
        for position, row in enumerate(distractors):
            verdict = matcher.verdict(
                rival[position], rival_votes[position],
                quality_bin=row["quality_bin"],
                excluded=excluded.get(row["face_id"], set()),
                high_override=high, margin_override=margin)
            if verdict.zone != identity.ZONE_BATCH:
                continue
            accepted += 1
            # Чужой человек, попавший в зону пакетного подтверждения, — самая
            # дорогая ошибка: одна кнопка припишет его кому-то из своих.
            false_accept.append({
                "face_id": row["face_id"], "media_id": row["media_id"],
                "crop_key": row["crop_key"], "quality_bin": row["quality_bin"],
                "year": row["year"], "similarity": verdict.similarity,
                "margin": verdict.margin, "truth": "нет в справочнике",
                "predicted": names.get(verdict.person_id, "—"),
            })
        result["far"] = sum(
            1 for item in false_accept if item["truth"] == "нет в справочнике"
        ) / len(distractors)

    low, high_bound = identity.wilson(correct, accepted) if accepted else (0.0, 1.0)
    result.update({
        "batch": accepted, "correct": correct,
        "precision": correct / accepted if accepted else None,
        "precision_low": low, "precision_high": high_bound,
        "recall": correct / len(holdout) if holdout else None,
        "missed": missed,
        "curve": identity.far_curve(genuine, impostor),
        # Этот набор открыт для развёрток и просмотра ошибок: по нему выбирают
        # пороги. Его нельзя одновременно предъявлять независимой приёмкой.
        "batch_quality_sufficient": bool(distractors) and identity.auto_confirm_allowed(correct, accepted),
        "auto_confirm_allowed": False,
        "pairs": sorted(({"truth": names.get(key[0], "—"),
                          "predicted": names.get(key[1], "—"), "count": value}
                         for key, value in pairs.items()),
                        key=lambda item: -item["count"])[:20],
    })
    result["false_accept"] = sorted(
        false_accept, key=lambda item: -item["similarity"])[:worst]
    result["false_reject"] = sorted(
        false_reject, key=lambda item: item["similarity"])[:worst]
    return result


def sweep(conn, *, values: list[float] | None = None, margin_min: float | None = None,
          person_id: int | None = None, decade: str | None = None,
          quality_bin: str | None = None) -> list[dict]:
    """Метрики при нескольких порогах сразу — таблица, по которой выбирают.

    Одно число («precision 0.97») не позволяет выбрать порог: неизвестно, чем за
    него заплачено. Строка развёртки показывает обе стороны сразу — сколько лиц
    попадает в пакетную зону и сколько чужих туда же.
    """
    if values is None:
        current = active(conn).similarity_high
        values = [round(current + step * SWEEP_STEP, 4)
                  for step in range(-SWEEP_SPAN, SWEEP_SPAN + 1)]
    rows: list[dict] = []
    for value in values:
        found = measure(conn, similarity_high=value, margin_min=margin_min,
                        person_id=person_id, decade=decade, quality_bin=quality_bin,
                        worst=0)
        rows.append({
            "similarity_high": value, "batch": found["batch"],
            "correct": found["correct"], "precision": found["precision"],
            "precision_low": found["precision_low"], "recall": found["recall"],
            "far": found["far"], "refused": found.get("refused"),
            "auto_confirm_allowed": found["auto_confirm_allowed"],
        })
    return rows


# --- решение ----------------------------------------------------------------

SNAPSHOT_KEYS = ("similarity_high", "margin_min", "holdout", "distractors", "batch",
                 "correct", "precision", "precision_low", "recall", "far",
                 "auto_confirm_allowed", "evaluation_role", "independent",
                 "batch_quality_sufficient")


def snapshot(found: dict) -> dict:
    """Только числа: ни лиц, ни идентификаторов кадров в журнал не попадает."""
    return {key: found.get(key) for key in SNAPSHOT_KEYS}


def decide(conn, *, similarity_high: float, margin_min: float,
           note: str | None = None, author: str = AUTHOR) -> dict:
    """Записывает решение о порогах с метриками до и после.

    Отказ без замороженного манифеста здесь такой же обязательный, как в
    измерении: решение, обоснованное числами с неизвестного разделения, ничем не
    обосновано. Автоматическое подтверждение решением не включается — оно
    требует отдельной приёмки и своей планки (`identity.auto_confirm_allowed`).
    """
    if not _table_exists(conn):
        raise ReviewError(
            "схема базы старше приложения: нет таблицы threshold_decisions. "
            "Выполните photoorg init")
    manifest = validation.manifest_hash(conn)
    if manifest is None:
        raise ReviewError(
            "проверочная выборка не зафиксирована: решение о порогах нечем "
            "обосновать. Выполните photoorg faces validation freeze")
    if not 0.0 < similarity_high < 1.0:
        raise ReviewError("порог сходства лежит между 0 и 1")
    if not 0.0 <= margin_min < 1.0:
        raise ReviewError("минимальный отрыв лежит между 0 и 1")

    before = measure(conn, worst=0)
    after = measure(conn, similarity_high=similarity_high, margin_min=margin_min,
                    worst=0)
    # Манифест есть, а измерять всё равно нечем — нет эталонов или подтверждений
    # в проверочной выборке. Строка с пустыми метриками становилась действующим
    # решением, обоснованным ничем, — тот же отказ, что без манифеста.
    refused = after.get("refused") or before.get("refused")
    if refused:
        raise ReviewError(f"решение о порогах нечем обосновать: {refused}")

    conn.execute("UPDATE threshold_decisions SET active = 0 WHERE active = 1")
    cursor = conn.execute(
        "INSERT INTO threshold_decisions (similarity_high, margin_min, "
        "metrics_before, metrics_after, manifest_hash, holdout, distractors, "
        "note, author, active, created_at) VALUES (?,?,?,?,?,?,?,?,?,1,?)",
        (similarity_high, margin_min,
         json.dumps(snapshot(before), ensure_ascii=False),
         json.dumps(snapshot(after), ensure_ascii=False), manifest,
         after["holdout"], after["distractors"], note, author, utcnow()))
    return {"id": int(cursor.lastrowid), "before": snapshot(before),
            "after": snapshot(after), "manifest_hash": manifest}


def history(conn, *, limit: int = 20) -> list[dict]:
    if not _table_exists(conn):
        return []
    rows = []
    for row in conn.execute(
            "SELECT * FROM threshold_decisions ORDER BY id DESC LIMIT ?", (limit,)):
        item = dict(row)
        item["metrics_before"] = json.loads(item["metrics_before"])
        item["metrics_after"] = json.loads(item["metrics_after"])
        rows.append(item)
    return rows
