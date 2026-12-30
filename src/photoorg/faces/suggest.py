r"""Прототипы, предложения и измерение качества распознавания (этап 6).

Активный цикл этапа: ручные эталоны → предложения → подтверждения → улучшенные
прототипы. Нейросеть при этом не обучается — пересчитываются только прототипы,
то есть выбор представителей среди уже подтверждённых лиц.

Разделение обязанностей жёсткое. `rebuild_prototypes` и `suggest` производят
**предположения** и вправе стирать свой прежний результат целиком.
`face_assignments` они не трогают ни при каких условиях: ручное решение
переживает любой пересчёт (раздел 2.3 плана).

Измерение (`validate`) идёт по отложенным подтверждениям — тем, что помечены
`validation_hold` и в прототипы не попали. Иначе метрика считалась бы по тем же
лицам, из которых построены эталоны, и всегда выглядела бы отличной.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np

from .. import __version__, db, dependencies, fileops
from .. import directory as directory_mod
from .. import logging as applog
from ..config import Config
from ..scanner.runner import utcnow
from ..review import ReviewError
from . import identity, validation

STAGE = "faces-identity"
CHUNK = 2000

log = applog.get("faces")


@dataclass
class SuggestCounters:
    people: int = 0
    intervals: int = 0
    prototypes: int = 0
    gaps: int = 0
    candidates: int = 0
    batch: int = 0
    suggested: int = 0
    unknown: int = 0
    suppressed: int = 0
    # Прототипы, отброшенные фильтром «та же модель и тот же препроцессинг».
    # Ненулевое значение означает эталоны, которые не участвуют в узнавании, —
    # и человек обязан это видеть, а не гадать, почему его не находят.
    prototypes_dropped: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return {key: value for key, value in self.__dict__.items()}


@dataclass
class SuggestResult:
    run_id: int | None
    status: str
    counters: SuggestCounters
    validation: dict = field(default_factory=dict)


CONFIRMED_QUERY = """
SELECT a.id, a.person_id, a.face_id, a.source,
       MAX(a.validation_hold, COALESCE(v.held, 0)) AS validation_hold,
       d.quality_bin,
       CAST(substr(ed.effective_at, 1, 4) AS INTEGER) AS year,
       fa.age, e.vector
FROM face_assignments a
JOIN face_detections d ON d.id = a.face_id
JOIN face_embeddings e ON e.face_id = a.face_id
JOIN media_effective_dates ed ON ed.media_id = a.media_id
LEFT JOIN face_attributes fa ON fa.face_id = d.id
LEFT JOIN validation_manifest v ON v.media_id = a.media_id
WHERE a.status = 'confirmed' AND a.person_id IS NOT NULL
ORDER BY a.person_id, a.id
"""

CANDIDATE_QUERY = """
SELECT d.id AS face_id, d.quality_bin, e.vector, fa.age,
       CAST(substr(ed.effective_at, 1, 4) AS INTEGER) AS year
FROM face_detections d
JOIN face_embeddings e ON e.face_id = d.id
LEFT JOIN media_effective_dates ed ON ed.media_id = d.media_id
LEFT JOIN face_attributes fa ON fa.face_id = d.id
WHERE NOT EXISTS (SELECT 1 FROM face_assignments a WHERE a.face_id = d.id
                  AND a.status IN ('confirmed', 'not-in-directory'))
ORDER BY d.id
"""


def vector_of(raw: bytes) -> np.ndarray:
    return np.frombuffer(raw, dtype=np.float32)


def open_run(conn, *, params: dict) -> int:
    conn.execute(
        "UPDATE analysis_runs SET status = 'interrupted', finished_at = ? "
        "WHERE stage = ? AND status = 'running'", (utcnow(), STAGE))
    cursor = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, model_name, params_json, "
        "started_at, status) VALUES (?, ?, ?, ?, ?, 'running')",
        (STAGE, __version__, identity.IDENTITY_VERSION,
         json.dumps(params, ensure_ascii=False), utcnow()))
    return int(cursor.lastrowid)


# --- прототипы --------------------------------------------------------------

def confirmed_faces(conn) -> list[dict]:
    rows = []
    for row in conn.execute(CONFIRMED_QUERY):
        item = dict(row)
        item["embedding"] = vector_of(item.pop("vector"))
        rows.append(item)
    return rows


def group_intervals(rows: list[dict], birth_years: dict[int, int | None]
                    ) -> dict[tuple[int, tuple[int, int]], list[dict]]:
    """Подтверждённые лица → интервалы «человек × возрастной период».

    Лицо без года съёмки в интервалы не попадает: приписать его к какому-нибудь
    периоду значило бы придумать возраст, а прототип не того периода — это
    прямой путь к чужому имени на детских снимках.
    """
    grouped: dict[tuple[int, tuple[int, int]], list[dict]] = {}
    for row in rows:
        if row["year"] is None:
            continue
        interval = identity.interval_of(int(row["year"]),
                                        birth_years.get(row["person_id"]))
        grouped.setdefault((row["person_id"], interval), []).append(row)
    return grouped


def rebuild_prototypes(conn, run_id: int, counters: SuggestCounters) -> int:
    """Пересчитывает прототипы всех людей. Подтверждения при этом не меняются."""
    rows = _prototype_rows(conn, run_id, counters)
    _store_prototypes(conn, rows, counters)
    return len(rows)


def _prototype_rows(conn, run_id: int, counters: SuggestCounters) -> list[tuple]:
    working_model(conn)
    people = {row["id"]: dict(row) for row in conn.execute(
        "SELECT id, birth_year, active, prototypes_from_confirmed FROM people")}
    birth_years = {key: value["birth_year"] for key, value in people.items()}

    rows = [row for row in confirmed_faces(conn)
            if not row["validation_hold"] and people.get(row["person_id"], {}).get("active")]
    grouped = group_intervals(rows, birth_years)

    now = utcnow()
    prepared = []
    for (person_id, interval), members in sorted(grouped.items()):
        vectors = np.stack([item["embedding"] for item in members])
        if people[person_id]["prototypes_from_confirmed"]:
            # Человек прямо распорядился (`photoorg person prototype`): его
            # подтверждения годятся в эталоны независимо от того, приняты они по
            # одному или названием кластера целиком. Иначе разметка кластерами
            # не даёт ни одного прототипа — а значит, и ни одного предложения:
            # `select_prototypes` считает пакетные подтверждения догадками
            # системы и без ручных эталонов оставляет интервал пробелом.
            # Ограничение на самоподтверждение при этом не снимается, а
            # заменяется проверкой связности: непохожее на медоид в эталоны не
            # идёт (`identity.vouched`).
            manual = identity.vouched(vectors)
            auto: list[int] = []
        else:
            manual = [index for index, item in enumerate(members)
                      if item["source"] == identity.SOURCE_MANUAL]
            auto = [index for index, item in enumerate(members)
                    if item["source"] != identity.SOURCE_MANUAL]
        chosen = identity.select_prototypes(manual, auto, vectors)
        for index in chosen:
            prepared.append((person_id, members[index]["face_id"], interval[0], interval[1],
                             members[index]["source"], run_id, now))
        counters.intervals += 1

    counters.people = sum(1 for row in people.values() if row["active"])
    counters.prototypes = len(prepared)
    return prepared


def _store_prototypes(conn, rows: list[tuple], counters: SuggestCounters) -> None:
    conn.execute("DELETE FROM person_prototypes")
    conn.executemany(
        "INSERT INTO person_prototypes (person_id, face_id, interval_start, "
        "interval_end, origin, analysis_run_id, created_at) "
        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(person_id, face_id) DO NOTHING", rows)
    counters.gaps = len(coverage_gaps(conn))


def coverage_gaps(conn, *, person_id: int | None = None) -> list[dict]:
    """Интервалы, в которых у человека есть подтверждённые лица, но нет прототипов.

    Пробел означает нехватку разнообразия эталонов этих лет, а не запрет
    распознавания: сравнение использует прототипы всех интервалов.
    """
    params = () if person_id is None else (person_id,)
    prototype_filter = "" if person_id is None else " WHERE person_id = ?"
    face_filter = "" if person_id is None else " AND a.person_id = ?"
    have = {(person, (start, end)) for person, start, end in conn.execute(
        "SELECT DISTINCT person_id, interval_start, interval_end FROM person_prototypes"
        + prototype_filter, params)}
    years = conn.execute(
        "SELECT DISTINCT a.person_id, p.birth_year, "
        "CAST(substr(ed.effective_at, 1, 4) AS INTEGER) FROM face_assignments a "
        "JOIN people p ON p.id = a.person_id AND p.active = 1 "
        "JOIN media_effective_dates ed ON ed.media_id = a.media_id "
        "WHERE a.status = 'confirmed' AND ed.effective_at IS NOT NULL AND "
        "EXISTS (SELECT 1 FROM face_embeddings e WHERE e.face_id = a.face_id)"
        + face_filter, params)
    required = {(person, identity.interval_of(year, birth_year))
                for person, birth_year, year in years}
    return [{"person_id": person, "interval": interval}
            for person, interval in sorted(required - have)]


# --- предложения ------------------------------------------------------------

LOCAL_PROTOTYPE_QUERY = """
SELECT t.person_id, e.vector, e.preprocessing_id, e.model_sha256, t.interval_start, t.interval_end
FROM person_prototypes t
JOIN face_embeddings e ON e.face_id = t.face_id
JOIN people p ON p.id = t.person_id AND p.active = 1
ORDER BY t.person_id, t.face_id
"""

CACHED_PROTOTYPE_QUERY = """
SELECT c.person_id, c.vector, c.preprocessing_id, c.model_sha256, c.interval_start, c.interval_end
FROM directory_prototype_cache c
JOIN people p ON p.id = c.person_id AND p.active = 1
ORDER BY c.person_id, c.prototype_id
"""

WORKING_MODEL_QUERY = """
SELECT preprocessing_id, model_sha256, COUNT(*) AS n
FROM face_embeddings GROUP BY preprocessing_id, model_sha256
ORDER BY n DESC, preprocessing_id, model_sha256 LIMIT 1
"""


def working_model(conn) -> tuple[str, str] | None:
    """Пара «препроцессинг + модель», которой посчитаны эмбеддинги этого архива.

    Берётся из самих данных, а не из конфигурации. Смешанный архив отказывает
    до изменения прототипов и предложений: равная размерность не делает
    пространства двух моделей совместимыми.
    """
    signatures = conn.execute(
        "SELECT DISTINCT preprocessing_id, model_sha256, dim FROM face_embeddings "
        "LIMIT 2").fetchall()
    if len(signatures) > 1:
        raise ReviewError(
            "эмбеддинги посчитаны несовместимыми моделями или препроцессингом. "
            "Завершите faces detect --restart одной моделью; предложения не изменены.")
    row = conn.execute(WORKING_MODEL_QUERY).fetchone()
    return (row["preprocessing_id"], row["model_sha256"]) if row else None


class Matcher:
    """Матрица прототипов и сравнение с ней. Полный перебор в NumPy.

    Приблизительный поиск (ANN) здесь не нужен и потому не заводится: тридцать
    человек по семь прототипов на интервал — это порядок тысячи векторов, и
    умножение матриц справляется за миллисекунды. Раздел 6.3 плана прямо
    запрещает вносить ANN в архитектуру без измерений.

    Прототипы приходят из двух мест: свои — из `person_prototypes` через
    эмбеддинги этого архива, чужие — из кэша справочника. И те и другие
    **фильтруются по `preprocessing_id` и `model_sha256`**. Без фильтра человек,
    размеченный другой моделью, «узнавался» бы по бессмысленному косинусу и
    показывался как пакетно подтверждённый: пороги в `identity` привязаны к
    конкретному препроцессингу, и вектор другой модели их просто не проходит по
    смыслу, хотя проходит по числу. Число отброшенных публикуется — молчаливое
    отбрасывание эталонов выглядит как «человек не найден».
    """

    def __init__(self, conn) -> None:
        self.model = working_model(conn)
        rows, self.dropped = self._prototypes(conn)
        self.people = sorted({row["person_id"] for row in rows})
        self.index = {person: position for position, person in enumerate(self.people)}
        self.columns = {person: [position for position, row in enumerate(rows)
                                 if row["person_id"] == person]
                        for person in self.people}
        self.matrix = (np.stack([vector_of(row["vector"]) for row in rows])
                       if rows else np.zeros((0, 512), dtype=np.float32))
        self.intervals = np.array([(row["interval_start"], row["interval_end"]) for row in rows],
                                  dtype=np.int16).reshape((-1, 2))
        people = list(conn.execute("SELECT id, birth_year, threshold_delta FROM people"))
        self.deltas = {row["id"]: row["threshold_delta"] for row in people}
        self.birth_years = {row["id"]: row["birth_year"] for row in people}
        # Действующее решение о порогах (раздел 12.5). Импорт отложенный: `lab`
        # обращается к `suggest` за матчером, и обоюдный импорт на уровне модуля
        # разошёлся бы по кругу.
        from . import lab  # noqa: PLC0415

        self.thresholds = lab.active(conn)

    def _prototypes(self, conn) -> tuple[list[dict], int]:
        """Свои и справочные прототипы одной моделью. Возвращает (строки, отброшено)."""
        candidates = [dict(row) for row in conn.execute(LOCAL_PROTOTYPE_QUERY)]
        if _has_cache(conn):
            candidates += [dict(row) for row in conn.execute(CACHED_PROTOTYPE_QUERY)]
        if self.model is None:
            # Эмбеддингов нет вовсе — сравнивать не с чем, и «подходящей моделью»
            # не является ни одна. Прототипы не молча игнорируются, а числятся
            # отброшенными.
            return [], len(candidates)
        kept = [row for row in candidates
                if (row["preprocessing_id"], row["model_sha256"]) == self.model]
        return kept, len(candidates) - len(kept)

    def __bool__(self) -> bool:
        return bool(self.people)

    def scores(self, vectors: np.ndarray, *, years=None, ages=None) -> tuple[np.ndarray, np.ndarray]:
        """Эмбеддинги → (лучшее сходство с человеком, число голосов), по людям.

        Обе матрицы имеют форму `(лиц, людей)`: сходство агрегируется внутри
        человека максимумом по его прототипам, а голоса считают, сколько
        прототипов превысило нижний порог.
        """
        raw = np.asarray(vectors, dtype=np.float32) @ self.matrix.T
        years = np.asarray(years, dtype=float) if years is not None else None
        ages = np.asarray(ages, dtype=float) if ages is not None else None
        best = np.empty((raw.shape[0], len(self.people)), dtype=np.float32)
        votes = np.empty((raw.shape[0], len(self.people)), dtype=np.int32)
        for person, columns in self.columns.items():
            part = raw[:, columns]
            if years is not None:
                capture = years
                birth = self.birth_years.get(person)
                if ages is not None and birth is not None:
                    capture = np.where(np.isnan(years) & (ages >= 0) & (ages <= 120),
                                       birth + ages, years)
                starts, ends = self.intervals[columns].T
                gap = np.maximum(starts - capture[:, None], capture[:, None] - ends)
                in_period = np.any(gap <= 0, axis=1, keepdims=True)
                part[in_period & (gap > 15)] -= 0.04
            position = self.index[person]
            best[:, position] = part.max(axis=1)
            votes[:, position] = (part >= identity.SIMILARITY_LOW).sum(axis=1)
        return best, votes

    def scores_of(self, rows: list[dict], vectors: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        def capture_year(value):
            text = str(value)
            return int(text) if len(text) == 4 and text.isascii() and text.isdecimal() else None

        return self.scores(vectors, years=[capture_year(row["year"]) for row in rows],
                          ages=[row["age"] for row in rows])

    def interval_match(self, person_id: int | None, year: int | None, age: float | None) -> bool:
        if person_id is None:
            return False
        if year is None and age is not None and 0 <= age <= 120:
            birth = self.birth_years.get(person_id)
            year = birth + age if birth is not None else None
        return year is not None and any(start <= year <= end
                                       for start, end in self.intervals[self.columns[person_id]])

    def verdict(self, best_row: np.ndarray, votes_row: np.ndarray, *,
                quality_bin: str, excluded: set[int] | None = None,
                high_override: float | None = None,
                margin_override: float | None = None) -> identity.Verdict:
        """Строка сходств → зона решения. Правило ранжирования одно на проект.

        Пороги берутся из действующего решения (`faces/lab.py`), а при его
        отсутствии — из `identity`. Переопределения нужны лаборатории: она
        считает «что было бы при другом пороге», и делать это второй копией
        правила зон нельзя.
        """
        high = self.thresholds.similarity_high if high_override is None \
            else high_override
        margin_min = self.thresholds.margin_min if margin_override is None \
            else margin_override
        person_id, similarity, votes, runner_id, runner_score = identity.rank_reduced(
            self.people, best_row, votes_row, excluded=excluded)
        if person_id is None:
            return identity.decide(person_id=None, similarity=0.0, margin=0.0, votes=0,
                                   quality_bin=quality_bin)
        return identity.decide(
            person_id=person_id, similarity=similarity,
            margin=similarity - runner_score, votes=votes,
            quality_bin=quality_bin, delta=self.deltas.get(person_id, 0.0),
            runner_up_id=runner_id, runner_up_similarity=runner_score,
            high_override=high, margin_override=margin_min)


def _has_cache(conn) -> bool:
    """Есть ли в базе кэш справочника: миграция 016 могла ещё не примениться."""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='directory_prototype_cache'").fetchone() is not None


def rejections(conn) -> dict[int, set[int]]:
    """Лицо → люди, по которым решение уже принято отрицательно."""
    found: dict[int, set[int]] = {}
    for row in conn.execute(
            "SELECT face_id, person_id FROM face_assignments "
            "WHERE status = 'rejected' AND face_id IS NOT NULL "
            "AND person_id IS NOT NULL"):
        found.setdefault(row["face_id"], set()).add(row["person_id"])
    return found


def suggest_faces(conn, run_id: int, counters: SuggestCounters, *,
                  progress=None) -> None:
    _store_suggestions(conn, _suggestion_rows(conn, run_id, counters, progress=progress))


def _suggestion_rows(conn, run_id: int, counters: SuggestCounters, *,
                     progress=None) -> list[tuple]:
    matcher = Matcher(conn)
    counters.prototypes_dropped = matcher.dropped
    if not matcher:
        return []

    excluded_by_face = rejections(conn)
    rows = [dict(row) for row in conn.execute(CANDIDATE_QUERY)]
    counters.candidates = len(rows)
    now = utcnow()
    payload = []

    for start in range(0, len(rows), CHUNK):
        block = rows[start:start + CHUNK]
        vectors = np.stack([vector_of(row["vector"]) for row in block])
        best, votes = matcher.scores_of(block, vectors)
        for position, row in enumerate(block):
            excluded = excluded_by_face.get(row["face_id"], set())
            if excluded:
                counters.suppressed += 1
            verdict = matcher.verdict(best[position], votes[position],
                                      quality_bin=row["quality_bin"],
                                      excluded=excluded)
            payload.append((row["face_id"], run_id, verdict.person_id,
                            verdict.similarity, verdict.margin, verdict.votes,
                            verdict.zone, verdict.runner_up_id,
                            verdict.runner_up_similarity, now,
                            int(matcher.interval_match(verdict.person_id, row["year"], row["age"]))))
            if verdict.zone == identity.ZONE_BATCH:
                counters.batch += 1
            elif verdict.zone == identity.ZONE_SUGGESTED:
                counters.suggested += 1
            else:
                counters.unknown += 1
        if progress:
            progress(min(start + CHUNK, len(rows)), len(rows))
    return payload


def _store_suggestions(conn, rows: list[tuple]) -> None:
    conn.execute("DELETE FROM face_suggestions")
    conn.executemany(
        "INSERT INTO face_suggestions (face_id, analysis_run_id, person_id, "
        "similarity, margin, votes, zone, runner_up_id, runner_up_similarity, "
        "created_at, interval_match) VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)


def sync_directory(conn, *, archive_id: str, directory=None) -> tuple[int, int]:
    """Обмен прототипами со справочником: выложить свои, забрать чужие.

    Делается между пересчётом прототипов и выдачей предложений — иначе человек,
    размеченный в одном архиве, в другом остался бы неизвестным до следующего
    прогона.
    """
    handle, owned = directory_mod.resolve(conn, directory)
    try:
        if not handle.in_transaction:
            handle.execute("BEGIN IMMEDIATE")
        published = directory_mod.publish(handle, conn, archive_id)
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        directory_mod.project(handle, conn)
        cached = directory_mod.refresh_cache(handle, conn, archive_id)
        handle.commit()
        # Обе базы фиксируются здесь: запись в архивную открыла неявную
        # транзакцию, и следующий `BEGIN IMMEDIATE` наткнулся бы на неё.
        conn.commit()
    except BaseException:
        # Переданный справочник остаётся открытым: без отката неудачный обмен
        # удерживает его замок записи и мешает следующей попытке.
        handle.rollback()
        conn.rollback()
        raise
    finally:
        if owned:
            handle.close()
    return published, cached


def run(config: Config, conn, *, progress=None, directory=None) -> SuggestResult:
    """Полный пересчёт: прототипы, затем предложения, затем измерение."""
    working_model(conn)
    if validation.manifest_hash(conn):
        from .. import crossref, workspace  # noqa: PLC0415
        space = workspace.of_config(config)
        try:
            shared = crossref.shared_with_others(conn, space, config.archive_id)
        except crossref.ArchiveUnreadable as exc:
            raise ReviewError(str(exc)) from exc
        if shared:
            raise ReviewError("после заморозки подключён архив с общими кадрами; "
                              "калибровка через общий справочник не изолирована")
    started = time.perf_counter()
    counters = SuggestCounters()
    run_id = open_run(conn, params={
        "low": identity.SIMILARITY_LOW, "high": identity.SIMILARITY_HIGH,
        "margin": identity.MARGIN_MIN, "prototypes": identity.PROTOTYPES_MAX,
        "auto_share": identity.AUTO_PROTOTYPE_SHARE})
    conn.commit()

    status = "completed"
    try:
        prepared = dependencies.prepare(conn, "prototypes")
        prototypes = _prototype_rows(conn, run_id, counters)
        conn.execute("BEGIN IMMEDIATE")
        if not dependencies.inputs_match(conn, prepared):
            raise ReviewError("Входы эталонов изменились. Повторите photoorg faces suggest.")
        _store_prototypes(conn, prototypes, counters)
        dependencies.stamp(conn, "prototypes", run_id=run_id, prepared=prepared)
        conn.commit()
        sync_directory(conn, archive_id=config.archive_id, directory=directory)
        prepared = dependencies.prepare(conn, "face-suggestions")
        suggestions = _suggestion_rows(conn, run_id, counters, progress=progress)
        conn.execute("BEGIN IMMEDIATE")
        if not dependencies.inputs_match(conn, prepared):
            raise ReviewError("Входы предложений изменились. Повторите photoorg faces suggest.")
        _store_suggestions(conn, suggestions)
        # Отметка реестра зависимостей (раздел 12.2): при каком состоянии входов
        # посчитаны эталоны и предложения. Без неё «устарело ли» определялось бы
        # временем прогона, а оно меняется и от пересчёта, ничего не изменившего.
        dependencies.stamp(conn, "face-suggestions", run_id=run_id, prepared=prepared)
        conn.commit()
    except BaseException as exc:
        conn.rollback()
        status = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
        raise
    finally:
        counters.seconds = round(time.perf_counter() - started, 1)
        conn.execute("UPDATE analysis_runs SET status = ?, finished_at = ? WHERE id = ?",
                     (status, utcnow(), run_id))
        conn.commit()
        db.checkpoint(conn)

    # Предложения уже применены: отказ измерения не отменяет их и не должен
    # задним числом превращать завершённую запись в failed (как у cluster.run).
    measured = validate(conn)
    applog.event(log, logging.INFO, "identity finished", run_id=run_id,
                 status=status, **counters.as_dict())
    return SuggestResult(run_id=run_id, status=status, counters=counters,
                         validation=measured)


# --- измерение --------------------------------------------------------------

def validate(conn) -> dict:
    """Метрики по отложенным подтверждениям и дистракторам.

    Три величины, каждая со своим смыслом:

    * **per-person precision** — среди лиц, которым система назвала этого
      человека, сколько названы верно. Публикуется с интервалом Уилсона и
      объёмом выборки; при малом объёме — только счётчики;
    * **кривая FAR** — доля верных идентификаций при заданной доле ложного
      принятия чужого. Считается по лицам, о которых человек сказал «в
      справочнике его нет». Без них не считается вообще;
    * **риск порога** — сколько уже принятых отрицаний попало бы в зону
      пакетного подтверждения при текущих порогах. Это прямая оценка того,
      сколько чужих имён предложит система.
    """
    matcher = Matcher(conn)
    aliases = {row["id"]: row["alias"] for row in conn.execute(
        "SELECT id, alias FROM people")}
    result: dict = {"people": {}, "curve": [], "distractors": 0, "holdout": 0,
                    "aliases": aliases, "risky_pairs": [], "rejections_in_batch": 0,
                    "prototypes": 0, "auto_confirm_allowed": False,
                    "manifest_hash": validation.manifest_hash(conn)}
    if result["manifest_hash"] is None:
        # Цифры, полученные на неизвестном разделении, хуже их отсутствия: их
        # нельзя ни сравнить со следующим прогоном, ни защитить.
        result["refused"] = (
            "проверочная выборка не зафиксирована. Метрики не считаются: "
            "выполните photoorg faces validation freeze до начала разметки.")
        return result
    result["prototypes"] = conn.execute(
        "SELECT COUNT(*) AS n FROM person_prototypes").fetchone()["n"]
    if not matcher:
        return result

    holdout = [row for row in confirmed_faces(conn) if row["validation_hold"]]
    result["holdout"] = len(holdout)
    genuine: list[tuple[bool, float]] = []
    # Каждый человек справочника присутствует в отчёте, даже если про него не
    # измерено ничего: строка с прочерками говорит «не измерено», а отсутствие
    # строки читается как «измерено и всё хорошо».
    per_person: dict[int, dict] = {person_id: {"true": 0, "found": 0}
                                   for person_id in aliases}
    pairs: dict[tuple[int, int], int] = {}

    if holdout:
        vectors = np.stack([row["embedding"] for row in holdout])
        best, votes = matcher.scores_of(holdout, vectors)
        for position, row in enumerate(holdout):
            verdict = matcher.verdict(
                best[position], votes[position], quality_bin=row["quality_bin"])
            truth = row["person_id"]
            hit = verdict.person_id == truth
            genuine.append((hit, verdict.similarity))

            stats = per_person.setdefault(truth, {"true": 0, "found": 0})
            stats["true"] += 1
            if verdict.person_id is not None:
                predicted = per_person.setdefault(verdict.person_id,
                                                  {"true": 0, "found": 0})
                predicted.setdefault("predicted", 0)
                predicted["predicted"] = predicted.get("predicted", 0) + 1
                if hit:
                    stats["found"] += 1
                    predicted["correct"] = predicted.get("correct", 0) + 1
                else:
                    pairs[(truth, verdict.person_id)] = \
                        pairs.get((truth, verdict.person_id), 0) + 1

    # Дистракторы: лица, о которых человек сказал, что их нет в справочнике.
    distractor_rows = [dict(row) for row in conn.execute(
        "SELECT e.vector, fa.age, CAST(substr(ed.effective_at, 1, 4) AS INTEGER) AS year "
        "FROM face_assignments a "
        "JOIN face_embeddings e ON e.face_id = a.face_id "
        "LEFT JOIN media_effective_dates ed ON ed.media_id = a.media_id "
        "LEFT JOIN face_attributes fa ON fa.face_id = a.face_id "
        "WHERE a.status = 'not-in-directory'")]
    impostor: list[float] = []
    if distractor_rows:
        vectors = np.stack([vector_of(row["vector"]) for row in distractor_rows])
        best, _ = matcher.scores_of(distractor_rows, vectors)
        impostor = [float(value) for value in best.max(axis=1)]
    result["distractors"] = len(impostor)

    result["curve"] = identity.far_curve(genuine, impostor)
    for person_id, stats in per_person.items():
        predicted = stats.get("predicted", 0)
        correct = stats.get("correct", 0)
        low, high = identity.wilson(correct, predicted) if predicted else (0.0, 1.0)
        stats.update({
            "precision": correct / predicted if predicted else None,
            "precision_low": low, "precision_high": high,
            "recall": stats["found"] / stats["true"] if stats["true"] else None,
            "publishable": stats["true"] >= identity.PER_PERSON_MIN_SAMPLE,
        })
    result["people"] = per_person
    result["risky_pairs"] = sorted(
        ({"true": key[0], "predicted": key[1], "count": value}
         for key, value in pairs.items()), key=lambda item: -item["count"])[:20]

    result["rejections_in_batch"] = _rejections_in_batch(conn, matcher)
    # Те же зона, дистракторы и знаменатель, что в лаборатории. Top-1 по
    # знакомым людям не измеряет риск пакетного принятия чужого имени.
    from . import lab  # noqa: PLC0415
    measured = lab.measure(conn, worst=0)
    for key in ("batch", "correct", "precision", "precision_low", "precision_high",
                "recall", "far", "auto_confirm_allowed", "evaluation_role",
                "independent", "batch_quality_sufficient"):
        result[key] = measured.get(key)
    return result


def _rejections_in_batch(conn, matcher: Matcher) -> int:
    """Сколько отрицаний попало бы в зону пакетного подтверждения сейчас."""
    rows = [dict(row) for row in conn.execute(
        "SELECT a.person_id, d.quality_bin, e.vector, fa.age, "
        "CAST(substr(ed.effective_at, 1, 4) AS INTEGER) AS year FROM face_assignments a "
        "JOIN face_detections d ON d.id = a.face_id "
        "JOIN face_embeddings e ON e.face_id = a.face_id "
        "LEFT JOIN media_effective_dates ed ON ed.media_id = a.media_id "
        "LEFT JOIN face_attributes fa ON fa.face_id = a.face_id "
        "WHERE a.status = 'rejected' AND a.person_id IS NOT NULL")]
    if not rows or not matcher:
        return 0

    vectors = np.stack([vector_of(row["vector"]) for row in rows])
    best, votes = matcher.scores_of(rows, vectors)
    risky = 0
    for position, row in enumerate(rows):
        column = matcher.index.get(row["person_id"])
        if column is None:
            continue
        similarity = float(best[position, column])
        others = np.delete(best[position], column)
        margin = similarity - (float(others.max()) if others.size else 0.0)
        # Пороги — действующие (`faces/lab.py`), те же, что у `Matcher.verdict`.
        # Без них риск считался по умолчаниям `identity`, и после решения в
        # лаборатории отчёт описывал не ту зону, в которой работают предложения
        # (ревью 2026-10-26).
        verdict = identity.decide(
            person_id=row["person_id"], similarity=similarity, margin=margin,
            votes=int(votes[position, column]), quality_bin=row["quality_bin"],
            delta=matcher.deltas.get(row["person_id"], 0.0),
            high_override=matcher.thresholds.similarity_high,
            margin_override=matcher.thresholds.margin_min)
        if verdict.zone == identity.ZONE_BATCH:
            risky += 1
    return risky


# --- отчёт ------------------------------------------------------------------

def write_report(config: Config, conn, result: SuggestResult) -> Path:
    """Читает данные каталога и публикует отчёт отдельным файлом."""
    counters = result.counters
    data = result.validation
    aliases = data.get("aliases", {})
    gaps = coverage_gaps(conn)

    if result.run_id is None:
        title = "Проверка распознавания людей"
        filename = "faces-validation.md"
    else:
        title = f"Распознавание людей, прогон #{result.run_id}"
        filename = f"faces-identity-{result.run_id:04d}.md"
    target = Path(config.storage.reports) / filename
    lines = [f"# {title} — {datetime.now().strftime('%Y-%m-%d %H:%M')}", ""]
    if result.run_id is not None:
        lines += [f"Статус: **{result.status}**, длительность {counters.seconds} с  "]
    lines += [f"Пороги: нижний {identity.SIMILARITY_LOW}, верхний "
              f"{identity.SIMILARITY_HIGH}, минимальный отрыв {identity.MARGIN_MIN}"]
    if result.run_id is not None:
        lines += ["", "## Счётчики", "", "| Величина | Значение |", "|---|---|"]
        lines += [f"| {name} | {value} |" for name, value in counters.as_dict().items()]

    intervals = f"интервалов {counters.intervals}, " if result.run_id is not None else ""
    lines += ["", "## Прототипы", "",
              f"Всего прототипов: **{data.get('prototypes', 0)}**, "
              f"{intervals}пробелов покрытия {len(gaps)}.", ""]
    if counters.prototypes_dropped:
        lines += [
            f"**Отброшено эталонов: {counters.prototypes_dropped}.** Они посчитаны "
            "другой моделью или другим препроцессингом, чем эмбеддинги этого "
            "архива, и в узнавании не участвуют. Сходство между такими векторами "
            "числом считается, но смысла не имеет: пороги привязаны к "
            "препроцессингу. Пересчитайте эталоны действующей моделью.", ""]
    if gaps:
        lines += ["| Человек | Интервал без прототипов |", "|---|---|"]
        lines += [f"| {aliases.get(item['person_id'], item['person_id'])} | "
                  f"{item['interval'][0]}–{item['interval'][1]} |" for item in gaps]

    if data.get("refused"):
        lines += ["", "## Per-person метрики", "",
                  f"**Не измерены:** {data['refused']}", ""]
        return fileops.publish_text(target, "\n".join(lines) + "\n")

    manifest = validation.summary(conn)
    lines += ["", "## Проверочная выборка", "",
              f"Манифест зафиксирован {manifest.get('frozen_at')}, отпечаток "
              f"`{data.get('manifest_hash')}`.  ",
              f"Кадров в манифесте: {manifest.get('media')}, групп "
              f"{manifest.get('groups')}, отложено кадров {manifest.get('held')}.  ",
              "Разделение идёт по событию (папке архива), расширенному сериями: "
              "кадры одной серии не могут оказаться по разные стороны.", ""]

    lines += ["", "## Per-person метрики", "",
              f"Отложено для проверки: **{data.get('holdout', 0)}** подтверждений. "
              f"Люди с числом подтверждённых лиц меньше "
              f"{identity.PER_PERSON_MIN_SAMPLE} показаны только счётчиками — "
              "метрика на таком объёме статистически бессмысленна.", "",
              "| Человек | Проверочных | Предложено | Верно | Precision | "
              "95% интервал | Recall |",
              "|---|---|---|---|---|---|---|"]
    for person_id, stats in sorted(data.get("people", {}).items()):
        alias = aliases.get(person_id, person_id)
        if not stats.get("publishable"):
            lines.append(f"| {alias} | {stats['true']} | "
                         f"{stats.get('predicted', 0)} | {stats.get('correct', 0)} | "
                         "— | — | — |")
            continue
        precision = stats.get("precision")
        lines.append(
            f"| {alias} | {stats['true']} | {stats.get('predicted', 0)} | "
            f"{stats.get('correct', 0)} | "
            f"{precision:.3f} | "
            f"{stats['precision_low']:.3f}…{stats['precision_high']:.3f} | "
            f"{(stats.get('recall') or 0):.3f} |"
            if precision is not None else
            f"| {alias} | {stats['true']} | 0 | 0 | — | — | — |")

    lines += ["", "## Ложное принятие чужого", ""]
    if not data.get("distractors"):
        lines += ["Дистракторов нет: ни одно лицо не помечено как «человека нет в "
                  "справочнике». **FAR не оценивается вообще** — без дистракторов "
                  "измеряется удобство ранжирования, а не риск чужого имени."]
    else:
        lines += [f"Дистракторов: **{data['distractors']}**.", "",
                  "| FAR | Порог | Доля верных идентификаций |", "|---|---|---|"]
        for target in (0.01, 0.001):
            point = identity.rate_at_far(data.get("curve", []), target)
            lines.append(f"| {target:.3%} | "
                         + (f"{point['threshold']:.3f} | {point['rate']:.3f} |"
                            if point else "— | не достигается |"))

    lines += ["", "## Риск текущих порогов", "",
              f"Отрицаний, которые при нынешних порогах попали бы в зону пакетного "
              f"подтверждения: **{data.get('rejections_in_batch', 0)}**. Это прямая "
              "оценка того, сколько чужих имён предложила бы система."]

    if data.get("risky_pairs"):
        lines += ["", "## Наиболее опасные пары", "",
                  "| Кто на самом деле | Кого предложили | Случаев |", "|---|---|---|"]
        lines += [f"| {aliases.get(item['true'], item['true'])} | "
                  f"{aliases.get(item['predicted'], item['predicted'])} | "
                  f"{item['count']} |" for item in data["risky_pairs"]]

    lines += ["", "## Автоматическое подтверждение", "",
              "**Не разрешено.** Этот набор — калибровочный: по нему выбирают "
              "пороги и просматривают ошибки. Независимого финального контроля "
              "этот путь не выделяет, даже при высокой точности. Пакетное "
              "подтверждение оставляет человека в цикле.", "",
              f"В пакетной зоне: {data.get('batch', 0)}, верно: {data.get('correct', 0)}; "
              f"precision: {data.get('precision')}. Ложные имена людей вне "
              "справочника входят в знаменатель, как в лаборатории."]

    lines += ["", "---", "",
              "Имена заменены псевдонимами: таблица соответствия хранится только в "
              "базе. Отчёт в Git не попадает."]

    return fileops.publish_text(target, "\n".join(lines) + "\n")
