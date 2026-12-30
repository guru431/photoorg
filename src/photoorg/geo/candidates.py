r"""Подбор координат по треку и групповое подтверждение (этап 7б.3).

Кандидат — это не координата, а координата вместе с тем, из чего она получена:
опорные точки, интервал до них, применённый сдвиг часов и оценка
неопределённости в метрах. Без этих полей решение невозможно ни объяснить, ни
воспроизвести, а «фотография была здесь» превращается в утверждение, которое
нечем проверить.

Три правила, определяющие модуль:

* **координата не выдаётся как факт.** Кандидат хранится в `geo_candidates` со
  статусом `suggested` и попадает в `geo_points` только после подтверждения
  человеком — с источником `inferred-track`, отличным и от `exif`, и от `manual`;

* **подтверждение групповое.** 27 694 кадра поштучно не помещаются в бюджет
  «час в неделю». Кандидаты собираются в съёмки (папка, день, камера), и
  подтверждается съёмка целиком;

* **статичная съёмка получает одну координату на всех.** Если опорные точки
  группы лежат в пределах 300 м, индивидуальная координата на кадр — это
  имитация точности: три школьные съёмки 2022 года дают одну точку на
  территории школы, а не 1 017 разных.

Файлы 2004–2010 годов не получают кандидатов вовсе: треков до августа 2011 не
существует ни в одном источнике. Предлагать нечего, и имитация предложения здесь
была бы враньём.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..db import utcnow
from ..review import AUTHOR, ReviewError, audit
from . import offsets as offsets_mod
from . import points as points_mod
from .geometry import centroid, haversine, slerp
from .tracks import TrackIndex, epoch_to_iso

STATUS_SUGGESTED = "suggested"
STATUS_CONFIRMED = "confirmed"
STATUS_REJECTED = "rejected"

METHOD_INTERPOLATED = "interpolated"
METHOD_NEAREST = "nearest"
METHOD_STATIC = "group-static"

# Значения по умолчанию соответствуют `[geo.matching]` в config.example.toml.
DEFAULT_MAX_GAP = 1800
DEFAULT_INTERPOLATE_BELOW = 300
DEFAULT_MAX_UNCERTAINTY_M = 2000.0

# Разброс опорных точек, при котором съёмка считается статичной.
STATIC_RADIUS_M = 300.0

# Точность источника, когда он её не сообщает (OpenGTS и GPX не сообщают).
DEFAULT_ACCURACY_M = 50.0

# Скорость, с которой человек мог уйти от последней известной точки, когда
# скорость по треку неизвестна. 1.5 м/с — шаг пешехода.
DEFAULT_SPEED_MPS = 1.5

# Штрафы за неуверенность в сдвиге часов. Известный пояс без поправки хода часов
# всё же оставляет запас на «часы врали»; полное отсутствие сдвига — гораздо
# больший.
OFFSET_SOURCE_PENALTY_M = {
    offsets_mod.METHOD_MANUAL: 0.0,
    offsets_mod.METHOD_SOLVED: 0.0,
    offsets_mod.METHOD_RECOVERED: 0.0,
    "exif-timezone": 200.0,
    "none": 1000.0,
}

_TZ_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})$")


@dataclass
class Candidate:
    media_id: int
    latitude: float
    longitude: float
    track_source_id: int | None
    before_point_id: int | None
    after_point_id: int | None
    gap_seconds: int
    span_m: float
    uncertainty_m: float
    method: str
    group_key: str
    offset_seconds: int
    offset_method: str
    #: Доля `uncertainty_m` за возможный уход от опорной точки. В базу не идёт:
    #: она нужна `collapse_static`, которая заменяет именно её, а не всю оценку.
    drift_m: float = 0.0


@dataclass
class CandidateCounters:
    pending: int = 0
    groups: int = 0
    suggested: int = 0
    static_groups: int = 0
    interpolated: int = 0
    nearest: int = 0
    too_far_in_time: int = 0
    too_uncertain: int = 0
    no_track: int = 0
    failed_groups: int = 0
    before_tracks_exist: int = 0
    without_date: int = 0
    #: Кадры с решением человека — и подтверждённые, и отклонённые: пересчёт не
    #: трогает ни те, ни другие. Прежнее имя `kept_confirmed` в отчёте прогона
    #: стояло над строкой «подтверждено» и расходилось с ней на число
    #: отклонённых (FINDINGS, 2026-10-10).
    kept_decided: int = 0
    retry_frames: int = 0
    dropped_stale: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class CandidateResult:
    run_id: int
    status: str
    counters: CandidateCounters
    notes: list = field(default_factory=list)


def timezone_seconds(value: str | None) -> int | None:
    match = _TZ_RE.match((value or "").strip())
    if not match:
        return None
    sign = 1 if match.group(1) == "+" else -1
    return sign * (int(match.group(2)) * 3600 + int(match.group(3)) * 60)


def settings_of(config) -> dict:
    raw = (config.geo or {}).get("matching", {})
    return {
        "max_gap_seconds": int(raw.get("max_gap_seconds", DEFAULT_MAX_GAP)),
        "interpolate_below": int(raw.get("interpolate_below",
                                         DEFAULT_INTERPOLATE_BELOW)),
        "max_uncertainty_m": float(raw.get("max_uncertainty_m",
                                           DEFAULT_MAX_UNCERTAINTY_M)),
        "static_radius_m": float(raw.get("static_radius_m", STATIC_RADIUS_M)),
    }


# --- отбор ------------------------------------------------------------------

PENDING_QUERY = """
SELECT f.id, f.rel_path, mm.camera_model, mm.timezone_offset,
       ed.effective_at AS taken_at, f.content_hash, f.file_identity, f.size,
       f.mtime_ns, c.date_stale
FROM media_files f
JOIN media_metadata mm ON mm.media_id = f.id
JOIN media_effective_dates ed ON ed.media_id = f.id
LEFT JOIN geo_points g ON g.media_id = f.id
LEFT JOIN geo_candidates c ON c.media_id = f.id
WHERE f.state = 'indexed' AND g.media_id IS NULL
"""


def group_frames(conn, counters: CandidateCounters) -> dict[str, list[dict]]:
    """Файлы без координат, сгруппированные по съёмкам."""
    groups: dict[str, list[dict]] = {}
    for row in conn.execute(PENDING_QUERY + " ORDER BY f.rel_path, f.id"):
        counters.pending += 1
        if not row["taken_at"]:
            counters.without_date += 1
            continue
        key = offsets_mod.group_key(row["rel_path"], row["taken_at"],
                                    row["camera_model"])
        groups.setdefault(key, []).append(dict(row))
    counters.groups = len(groups)
    return groups


def current_frames(conn, media_ids: list[int]) -> dict[int, dict]:
    """Входы подбора под блокировкой публикации для уже прочитанных кадров."""
    result = {}
    for start in range(0, len(media_ids), 400):
        chunk = media_ids[start:start + 400]
        placeholders = ",".join("?" * len(chunk))
        result.update((row["id"], dict(row)) for row in conn.execute(
            PENDING_QUERY + f" AND f.id IN ({placeholders}) "
            "AND (c.status IS NULL OR c.status=?)", (*chunk, STATUS_SUGGESTED)))
    return result


def resolve_offset(active: dict, frame: dict) -> tuple[int, str]:
    """Сдвиг часов для кадра и то, откуда он взят.

    Порядок: личная поправка файла, поправка съёмки, часовой пояс из EXIF,
    отсутствие сдвига. Последний вариант не отказ — он честно оплачивается
    увеличением неопределённости.
    """
    moment = recorded_instant(frame["taken_at"])
    if moment is not None and moment.tzinfo is not None:
        return int(moment.utcoffset().total_seconds()), "exif-timezone"
    found = offsets_mod.offset_for(active, frame["rel_path"], frame["taken_at"],
                                   frame["camera_model"], media_id=frame["id"])
    if found:
        return int(found["seconds"]), found["method"]
    zone = timezone_seconds(frame.get("timezone_offset"))
    if zone is not None:
        return zone, "exif-timezone"
    return 0, "none"


# --- подбор -----------------------------------------------------------------

def uncertainty_of(*, gap_seconds: int, span_m: float, span_seconds: int,
                   accuracy_m: float | None, offset_method: str,
                   interpolated: bool) -> float:
    """Оценка неопределённости в метрах.

    Складывается из точности источника, возможного перемещения за интервал до
    ближайшей опорной точки и штрафа за неуверенность в сдвиге часов. Для
    интерполяции добавка ограничена расстоянием между опорными точками: дальше
    них человек за этот интервал не ушёл.
    """
    base = accuracy_m if accuracy_m and accuracy_m > 0 else DEFAULT_ACCURACY_M
    drift = drift_of(gap_seconds=gap_seconds, span_m=span_m,
                     span_seconds=span_seconds, interpolated=interpolated)
    return base + drift + OFFSET_SOURCE_PENALTY_M.get(offset_method, 500.0)


def drift_of(*, gap_seconds: int, span_m: float, span_seconds: int,
             interpolated: bool) -> float:
    """Слагаемое `uncertainty_of` за возможное перемещение от опорной точки."""
    speed = (span_m / span_seconds) if span_seconds > 0 and span_m > 0 \
        else DEFAULT_SPEED_MPS
    drift = gap_seconds * max(speed, DEFAULT_SPEED_MPS)
    if interpolated and span_m > 0:
        drift = min(drift, span_m / 2)
    return drift


def match_frame(index: TrackIndex, moment: int, settings: dict, *,
                offset_seconds: int, offset_method: str,
                group_key: str, media_id: int) -> tuple[Candidate | None, str]:
    """Кандидат для одного кадра либо причина отказа."""
    before, after = index.bracket(moment)
    if before is None and after is None:
        return None, "no_track"

    gap_before = moment - index.times[before] if before is not None else None
    gap_after = index.times[after] - moment if after is not None else None
    gap = min(value for value in (gap_before, gap_after) if value is not None)
    if gap > settings["max_gap_seconds"]:
        return None, "too_far_in_time"

    span_m, span_seconds = 0.0, 0
    same_source = (before is not None and after is not None
                   and index.sources[before] == index.sources[after])
    if same_source and before != after:
        span_m = haversine(index.latitudes[before], index.longitudes[before],
                           index.latitudes[after], index.longitudes[after])
        span_seconds = index.times[after] - index.times[before]

    interpolate = (same_source and before != after
                   and span_seconds <= settings["interpolate_below"])
    if interpolate:
        share = (moment - index.times[before]) / span_seconds if span_seconds else 0.0
        latitude, longitude = slerp((index.latitudes[before], index.longitudes[before]),
                                    (index.latitudes[after], index.longitudes[after]), share)
        anchor = before
        method = METHOD_INTERPOLATED
    else:
        anchor = index.nearest_index(moment)
        latitude, longitude = index.latitudes[anchor], index.longitudes[anchor]
        method = METHOD_NEAREST
        # Чужой трек не служит ни опорой, ни оценкой скорости движения.
        if not same_source:
            before = before if before == anchor else None
            after = after if after == anchor else None

    accuracy = index.accuracies[anchor]
    if interpolate:
        accuracy = max(accuracy if accuracy is not None else DEFAULT_ACCURACY_M,
                       index.accuracies[after] if index.accuracies[after] is not None
                       else DEFAULT_ACCURACY_M)
    uncertainty = uncertainty_of(
        gap_seconds=int(gap), span_m=span_m, span_seconds=int(span_seconds),
        accuracy_m=accuracy, offset_method=offset_method,
        interpolated=interpolate)
    if uncertainty > settings["max_uncertainty_m"]:
        return None, "too_uncertain"

    return Candidate(
        media_id=media_id, latitude=latitude, longitude=longitude,
        track_source_id=index.sources[anchor],
        before_point_id=index.ids[before] if before is not None else None,
        after_point_id=index.ids[after] if after is not None else None,
        gap_seconds=int(gap), span_m=round(span_m, 1),
        uncertainty_m=round(uncertainty, 1), method=method, group_key=group_key,
        offset_seconds=offset_seconds, offset_method=offset_method,
        drift_m=round(drift_of(gap_seconds=int(gap), span_m=span_m,
                               span_seconds=int(span_seconds),
                               interpolated=interpolate), 1)), ""


def collapse_static(items: list[Candidate], radius_m: float) -> list[Candidate]:
    """Статичная съёмка получает одну координату на группу.

    Проверяется разброс уже подобранных точек: если он меньше радиуса, разные
    координаты у соседних кадров — это шум приёмника, а не перемещение.
    """
    if len(items) < 2 or len({item.track_source_id for item in items}) > 1:
        return items
    coordinates = [(item.latitude, item.longitude) for item in items]
    center = centroid(coordinates)
    spread = max(haversine(center[0], center[1], lat, lon)
                 for lat, lon in coordinates)
    if spread > radius_m:
        return items

    # Неопределённость группы — не лучшая из кадров, а худшая плюс разброс: одна
    # точка на всех обязана честно накрывать всю съёмку.
    #
    # Сверху она ограничена размером самой сцены. Индивидуальная оценка платит за
    # гипотезу «человек уходил от последней точки со скоростью пешехода» — при
    # редком треке это километры. Но статичной группа стала именно потому, что
    # все её точки уложились в радиус: гипотеза уже опровергнута данными, и
    # держать её в оценке значит противоречить самим себе.
    #
    # Опровергнута только она. Точность источника и штраф за сдвиг часов
    # статичность не отменяет, поэтому у каждого кадра размером сцены
    # заменяется лишь слагаемое ухода (`drift_m`). Прежде граница бралась как
    # 50 м + сцена, и группа по источнику с точностью в километр выходила
    # точнее любого своего кадра (FINDINGS, 2026-10-17).
    walked = max(entry.uncertainty_m for entry in items) + spread
    stood = max(entry.uncertainty_m - entry.drift_m for entry in items) \
        + radius_m + spread
    return [Candidate(
        media_id=item.media_id, latitude=center[0], longitude=center[1],
        track_source_id=item.track_source_id, before_point_id=item.before_point_id,
        after_point_id=item.after_point_id, gap_seconds=item.gap_seconds,
        span_m=item.span_m,
        uncertainty_m=round(min(walked, stood), 1),
        method=METHOD_STATIC, group_key=item.group_key,
        offset_seconds=item.offset_seconds, offset_method=item.offset_method)
        for item in items]


def store(conn, run_id: int, items: list[Candidate]) -> None:
    now = utcnow()
    conn.executemany(
        "INSERT INTO geo_candidates (media_id, analysis_run_id, latitude, longitude, "
        "track_source_id, before_point_id, after_point_id, gap_seconds, span_m, "
        "uncertainty_m, method, group_key, offset_seconds, offset_method, status, "
        "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(media_id) DO UPDATE SET analysis_run_id=excluded.analysis_run_id, "
        "latitude=excluded.latitude, longitude=excluded.longitude, "
        "track_source_id=excluded.track_source_id, "
        "before_point_id=excluded.before_point_id, "
        "after_point_id=excluded.after_point_id, gap_seconds=excluded.gap_seconds, "
        "span_m=excluded.span_m, uncertainty_m=excluded.uncertainty_m, "
        "method=excluded.method, group_key=excluded.group_key, "
        "offset_seconds=excluded.offset_seconds, "
        # Кандидат пересчитан из действующей даты — значит, снова ей
        # соответствует, и пометка устаревания снимается.
        "offset_method=excluded.offset_method, created_at=excluded.created_at, "
        "date_stale=0 WHERE geo_candidates.status=excluded.status",
        [(item.media_id, run_id, item.latitude, item.longitude, item.track_source_id,
          item.before_point_id, item.after_point_id, item.gap_seconds, item.span_m,
          item.uncertainty_m, item.method, item.group_key, item.offset_seconds,
          item.offset_method, STATUS_SUGGESTED, now) for item in items])


# --- решения человека -------------------------------------------------------

def drop_stale(conn, run_id: int, *, media_ids: list[int] | None = None) -> int:
    """Убирает предположения, которые этот прогон больше не выдвигает.

    Записи обновляются по `media_id`, поэтому кадр, переставший получать
    кандидата — сдвиг часов уточнился, трек изменился, — сохранял бы прежнее
    предложение навсегда, и оно выглядело бы актуальным. Решения человека
    (`confirmed`, `rejected`) не трогаются: их пересчёт не пересматривает.
    `media_ids` ограничивает очистку успешно рассчитанными областями частичного
    прогона; неизвестное состояние соседней группы не доказывает исчезновение.
    """
    if media_ids is None:
        return conn.execute(
            "DELETE FROM geo_candidates WHERE status = ? AND analysis_run_id <> ? "
            "AND media_id IN (SELECT id FROM media_files WHERE state='indexed')",
            (STATUS_SUGGESTED, run_id)).rowcount
    removed = 0
    for start in range(0, len(media_ids), 400):
        chunk = media_ids[start:start + 400]
        placeholders = ",".join("?" * len(chunk))
        removed += conn.execute(
            "DELETE FROM geo_candidates WHERE status = ? AND analysis_run_id <> ? "
            f"AND media_id IN ({placeholders}) "
            "AND media_id IN (SELECT id FROM media_files WHERE state='indexed')",
            (STATUS_SUGGESTED, run_id, *chunk)).rowcount
    return removed


def groups(conn, *, status: str = STATUS_SUGGESTED, limit: int = 200) -> list[dict]:
    """Кандидаты, собранные в съёмки: то, что показывает интерфейс."""
    rows = [dict(row) for row in conn.execute(
        "SELECT c.group_key, COUNT(*) AS frames, "
        "       MIN(c.uncertainty_m) AS best_m, MAX(c.uncertainty_m) AS worst_m, "
        "       AVG(c.uncertainty_m) AS mean_m, MIN(c.method) AS method, "
        "       MIN(c.offset_method) AS offset_method, "
        "       MIN(c.latitude) AS lat_min, MAX(c.latitude) AS lat_max, "
        "       MIN(c.longitude) AS lon_min, MAX(c.longitude) AS lon_max, "
        "       MIN(c.media_id) AS sample_id "
        "FROM geo_candidates c JOIN media_files f ON f.id=c.media_id "
        "WHERE c.status = ? AND f.state='indexed' GROUP BY c.group_key "
        "ORDER BY worst_m, frames DESC LIMIT ?", (status, limit))]
    sources = group_sources(conn, [row["group_key"] for row in rows], status=status)
    for row in rows:
        row["sources"] = sources.get(row["group_key"], [])
    return rows


def group_sources(conn, keys: list[str], *, status: str | None = None) -> dict:
    if not keys:
        return {}
    placeholders = ",".join("?" * len(keys))
    sources: dict = {}
    for row in conn.execute(
            "SELECT DISTINCT c.group_key, s.code, s.owner "
            "FROM geo_candidates c JOIN media_files f ON f.id=c.media_id "
            "LEFT JOIN track_points b ON b.id=c.before_point_id "
            "LEFT JOIN track_points a ON a.id=c.after_point_id "
            "JOIN track_sources s ON s.id IN (c.track_source_id,b.track_source_id,a.track_source_id) "
            f"WHERE f.state='indexed' AND c.group_key IN ({placeholders}) "
            "AND (? IS NULL OR c.status=?) ORDER BY s.code, s.owner", (*keys, status, status)):
        sources.setdefault(row["group_key"], []).append((row["code"], row["owner"]))
    return sources


def group_counts(conn, group_key: str) -> dict[str, int]:
    return {row["status"]: row["n"] for row in conn.execute(
        "SELECT c.status, COUNT(*) AS n FROM geo_candidates c "
        "JOIN media_files f ON f.id=c.media_id "
        "WHERE c.group_key=? AND f.state='indexed' GROUP BY c.status", (group_key,))}


def frames_of(conn, group_key: str, *, status: str | None = None,
              limit: int = 500, offset: int = 0) -> list[dict]:
    status_filter = "" if status is None else " AND c.status = ?"
    parameters = [group_key] if status is None else [group_key, status]
    return [dict(row) for row in conn.execute(
        "SELECT c.*, f.rel_path, md.cache_key, "
        "f.effective_at AS taken_at "
        "FROM geo_candidates c JOIN media_files f ON f.id = c.media_id "
        "LEFT JOIN media_derivatives md ON md.media_id = c.media_id "
        "WHERE c.group_key = ? AND f.state='indexed'" + status_filter
        + " ORDER BY taken_at, c.media_id LIMIT ? OFFSET ?",
        (*parameters, limit, offset))]


def _suggestions(conn, group_key: str) -> list[dict]:
    # В отпечаток входит и занятость кадра другой координатой: она влияет
    # на число кадров, которое в действительности можно подтвердить.
    return [dict(row) for row in conn.execute(
        "SELECT c.*, f.content_hash, f.file_identity, f.size, f.mtime_ns, "
        "g.source AS point_source FROM geo_candidates c "
        "JOIN media_files f ON f.id=c.media_id "
        "LEFT JOIN geo_points g ON g.media_id=c.media_id "
        "WHERE c.group_key=? AND c.status=? AND f.state='indexed' ORDER BY c.media_id",
        (group_key, STATUS_SUGGESTED))]


def decision_snapshot(conn, group_key: str) -> dict:
    items = _suggestions(conn, group_key)
    stale = sum(item["date_stale"] for item in items)
    confirmable = sum(item["point_source"] in (None, points_mod.SOURCE_TRACK)
                      for item in items)
    return {"revision": hashlib.sha256(json.dumps(items).encode()).hexdigest(),
            "suggested": len(items), "confirmable": confirmable, "stale": stale}


def confirm_group(conn, group_key: str, *, author: str = AUTHOR) -> int:
    """Проверка всей съёмки и её подтверждение видят одну версию базы."""
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN IMMEDIATE")
    conn.execute("SAVEPOINT geo_confirm")
    try:
        result = _confirm_group(conn, group_key, author=author)
    except BaseException:
        conn.execute("ROLLBACK TO geo_confirm")
        conn.execute("RELEASE geo_confirm")
        if own_transaction:
            conn.rollback()
        raise
    conn.execute("RELEASE geo_confirm")
    return result


def _confirm_group(conn, group_key: str, *, author: str) -> int:
    """Подтверждает съёмку целиком: кандидаты становятся координатами.

    Координата получает источник `inferred-track` — она не показания приёмника и
    не ручная привязка, и в интерфейсе обязана выглядеть иначе, чем обе.
    """
    items = _suggestions(conn, group_key)
    if not items:
        raise ReviewError(f"в съёмке {group_key!r} нет кандидатов к подтверждению")
    if any(item["date_stale"] for item in items):
        raise ReviewError(
            f"в съёмке {group_key!r} есть устаревшие кандидаты: сначала "
            "пересчитайте их командой photoorg geo candidates")

    # Координата из чужого источника не перезаписывается. Кандидаты выдвигаются
    # только для кадров без координат, но между подбором и решением человека
    # `extract` успевает записать GPS из EXIF, и безусловный `DO UPDATE` молча
    # заменял показание приёмника интерполяцией по треку — против правила,
    # записанного тут же, в `revoke_stale` (FINDINGS, 2026-09-20).
    items = [item for item in items if item["point_source"] in (None, points_mod.SOURCE_TRACK)]
    if not items:
        raise ReviewError(
            f"в съёмке {group_key!r} у всех кадров координата уже есть и взята "
            "не из трека: подтверждение по треку её не заменяет")

    run_id = _last_run(conn)
    now = utcnow()
    batch = uuid.uuid4().hex
    for item in items:
        conn.execute(
            "INSERT INTO geo_points (media_id, analysis_run_id, latitude, longitude, "
            "altitude, accuracy_m, source, status, updated_at) "
            "VALUES (?,?,?,?,NULL,?,?,?,?) "
            "ON CONFLICT(media_id) DO UPDATE SET latitude=excluded.latitude, "
            "longitude=excluded.longitude, accuracy_m=excluded.accuracy_m, "
            "source=excluded.source, status=excluded.status, "
            "analysis_run_id=excluded.analysis_run_id, updated_at=excluded.updated_at",
            (item["media_id"], item["analysis_run_id"] or run_id, item["latitude"],
             item["longitude"], item["uncertainty_m"], points_mod.SOURCE_TRACK,
             points_mod.STATUS_CONFIRMED, now))
    conn.executemany(
        "UPDATE geo_candidates SET status=?, author=?, decided_at=? WHERE media_id=?",
        [(STATUS_CONFIRMED, author, now, item["media_id"]) for item in items])
    audit(conn, action="geo-candidates-confirm", object_type="geo_group",
          object_id=None, old_value=group_key, new_value=str(len(items)),
          batch_id=batch, author=author)
    return len(items)


def revoke_stale(conn, *, author: str = AUTHOR) -> int:
    """Возвращает к предложениям подтверждения, устаревшие после коррекции даты.

    Явное действие человека, а не автоматика: подтверждение — его решение, и
    снимать его молча нельзя. Но и оставить как есть нельзя тоже: пока у кадра
    стоит координата, подбор его не рассматривает (он ищет кадры без координат),
    поэтому пересчитать пару «дата → координата» иначе невозможно, а запись в
    оригинал заблокирована.

    Снимается только координата с источником `inferred-track`. Родной GPS из
    EXIF и ручная привязка события этой командой не затрагиваются: они из даты
    кадра не выводились.
    """
    stale_ids = (
        "SELECT media_id FROM geo_candidates "
        "WHERE status = ? AND date_stale = 1 "
        "AND media_id IN (SELECT id FROM media_files WHERE state='indexed')")
    conn.execute(f"DELETE FROM geo_points WHERE source = ? AND media_id IN ({stale_ids})",
                 (points_mod.SOURCE_TRACK, STATUS_CONFIRMED))
    changed = conn.execute(
        f"UPDATE geo_candidates SET status = ?, author = NULL, decided_at = NULL "
        f"WHERE media_id IN ({stale_ids})", (STATUS_SUGGESTED, STATUS_CONFIRMED)).rowcount
    if changed:
        audit(conn, action="geo-candidates-revoke-stale", object_type="geo_group",
              object_id=None, old_value=None, new_value=str(changed),
              batch_id=uuid.uuid4().hex, author=author)
    return changed


def reject_group(conn, group_key: str, *, author: str = AUTHOR) -> int:
    """Отклоняет съёмку. Строки остаются: отклонённое не предлагается заново."""
    now = utcnow()
    changed = conn.execute(
        "UPDATE geo_candidates SET status = ?, author = ?, decided_at = ? "
        "WHERE group_key = ? AND status = ? "
        "AND media_id IN (SELECT id FROM media_files WHERE state='indexed')",
        (STATUS_REJECTED, author, now, group_key, STATUS_SUGGESTED)).rowcount
    if not changed:
        raise ReviewError(f"в съёмке {group_key!r} нет кандидатов к отклонению")
    audit(conn, action="geo-candidates-reject", object_type="geo_group",
          object_id=None, old_value=group_key, new_value=str(changed),
          batch_id=uuid.uuid4().hex, author=author)
    return changed


def _last_run(conn) -> int:
    row = conn.execute("SELECT id FROM analysis_runs WHERE stage = 'geo-candidates' "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        raise ReviewError("подбор координат ещё не выполнялся")
    return int(row["id"])


# --- ручная привязка (7б.5; область обобщена этапом 3 дашборда) --------------

#: Потолок одной пакетной простановки. Не защита от опечатки — защита от
#: масштаба: «поставить координату всему найденному» на десяти тысячах кадров
#: выглядит как одно нажатие, а откатывается перечислением того, что изменилось.
MAX_SELECTION = 1000


_POINT_FIELDS = ("analysis_run_id", "latitude", "longitude", "altitude", "accuracy_m",
                 "source", "status", "legacy_signals", "tagger", "gps_datetime",
                 "altitude_suspect", "updated_at")
_PLACE_ROWS = (
    "SELECT f.id, f.rel_path, f.state, "
    "json_array(f.archive_root_id,f.rel_path_key,f.content_hash,f.file_identity,"
    "f.size,f.mtime_ns,ed.effective_at) AS media_version, "
    "CASE WHEN g.media_id IS NOT NULL THEN json_array("
    + ",".join(f"g.{field}" for field in _POINT_FIELDS) + ") END AS point "
    "FROM media_files f LEFT JOIN geo_points g ON g.media_id=f.id "
    "JOIN media_effective_dates ed ON ed.media_id=f.id")
_SAVE_POINT = (
    f"INSERT INTO geo_points (media_id,{','.join(_POINT_FIELDS)}) "
    f"VALUES ({','.join('?' for _ in range(len(_POINT_FIELDS) + 1))}) "
    "ON CONFLICT(media_id) DO UPDATE SET "
    + ",".join(f"{field}=excluded.{field}" for field in _POINT_FIELDS))


@contextmanager
def _placement_write(conn):
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN IMMEDIATE")
    conn.execute("SAVEPOINT geo_placement")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO geo_placement")
        conn.execute("RELEASE geo_placement")
        if own:
            conn.rollback()
        raise
    conn.execute("RELEASE geo_placement")


def _write_points(conn, rows, chosen: int, latitude: float, longitude: float,
                  accuracy_m: float) -> dict:
    now = utcnow()
    batch = uuid.uuid4().hex
    from .. import __version__  # noqa: PLC0415

    # Свой прогон у каждой привязки. Даже повтор точно той же точки в ту же
    # секунду считается новым решением и защищён от отмены прежнего пакета.
    run_id = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, model_name, started_at, "
        "status) VALUES ('geo-manual', ?, 'manual-1', ?, 'completed')",
        (__version__, now)).lastrowid
    point = (run_id, float(latitude), float(longitude), None, float(accuracy_m),
             points_mod.SOURCE_MANUAL, points_mod.STATUS_CONFIRMED, None, None,
             None, 0, now)
    replaced = sum(row["point"] is not None for row in rows)
    conn.execute("INSERT INTO geo_place_batches (id,created_at,chosen,placed,replaced) "
                 "VALUES (?,?,?,?,?)", (batch, now, chosen, len(rows), replaced))
    after = json.dumps(point)
    conn.executemany(
        "INSERT INTO geo_place_undo (batch_id,media_id,media_version,before_point,after_point) "
        "VALUES (?,?,?,?,?)",
        [(batch, row["id"], row["media_version"], row["point"], after) for row in rows])
    conn.executemany(_SAVE_POINT, [(row["id"], *point) for row in rows])
    return {"id": batch, "chosen": chosen, "placed": len(rows), "replaced": replaced,
            "new": len(rows) - replaced, "skipped": chosen - len(rows)}


def _check_coordinates(latitude: float, longitude: float,
                       accuracy_m: float | None = None) -> None:
    """Проверка до транзакции: в `geo_points` не попадает то, что нечем сравнить.

    Заявленная точность проверяется здесь же, а не только в форме: у ручной
    простановки два входа (веб и CLI), и `accuracy_m` раньше доезжала до
    `INSERT` без единой проверки — отрицательный радиус рисовал круг наизнанку,
    а `nan` проходил любое сравнение и потом ломал форматирование.
    """
    if not math.isfinite(latitude) or not math.isfinite(longitude):
        raise ReviewError(f"координаты не являются числами: {latitude}, {longitude}")
    if not (-90 <= latitude <= 90) or not (-180 <= longitude <= 180):
        raise ReviewError(f"координаты вне диапазона: {latitude}, {longitude}")
    if accuracy_m is not None and (not math.isfinite(accuracy_m) or accuracy_m <= 0):
        raise ReviewError(f"заявленная точность должна быть больше нуля: {accuracy_m}")


def place_event(conn, rel_dir: str, latitude: float, longitude: float, *,
                accuracy_m: float = 500.0, author: str = AUTHOR,
                only_without_gps: bool = True, detailed: bool = False) -> int | dict:
    """Ручная координата на всю папку — единственный путь для 2004–2010 годов.

    Треков до августа 2011 не существует, автоматических предложений для этого
    периода не делается вовсе. Координата ставится с источником `manual`, а
    заявленная точность — радиус места, а не точка: человек указывает, где была
    съёмка, а не где стоял фотограф.

    Папка — частный случай области. Общий случай — произвольный список кадров
    (`place_media`); здесь папка лишь разворачивается в такой список, и запись
    у обоих одна, иначе «поставить координату» означало бы разное в двух местах.
    """
    from ..review import folder_key  # noqa: PLC0415

    _check_coordinates(latitude, longitude, accuracy_m)
    key = folder_key(rel_dir)
    if not key:
        raise ReviewError("папка не задана: корень архива событием не является")

    query = (_PLACE_ROWS + " WHERE f.state='indexed' AND substr(f.rel_path_key,1,?)=?")
    with _placement_write(conn):
        rows = list(conn.execute(query, (len(key), key)))
        targets = [row for row in rows if not (only_without_gps and row["point"] is not None)]
        if not targets:
            suffix = " без координат" if only_without_gps else ""
            raise ReviewError(f"в папке нет проиндексированных файлов{suffix}")
        result = _write_points(conn, targets, len(rows), latitude, longitude, accuracy_m)
        audit(conn, action="geo-place-event", object_type="folder", object_id=None,
              old_value=key, new_value=f"{latitude:.6f},{longitude:.6f}",
              batch_id=result["id"], author=author)
    return result if detailed else result["placed"]


def place_media(conn, media_ids, latitude: float, longitude: float, *,
                accuracy_m: float = 500.0, author: str = AUTHOR,
                only_without_gps: bool = True, detailed: bool = False) -> dict:
    """Ручная координата выбранным кадрам. Область — список, а не папка.

    Возвращает не одно число, а три: сколько выбрано, скольким поставлено и
    сколько пропущено как уже имеющие координату. Одно число «поставлено 12»
    при выбранных двадцати читалось бы как ошибка интерфейса, тогда как это
    ровно то поведение, о котором просили галочкой «только без координат».

    Существующая координата по умолчанию не перезаписывается: снимок с GPS из
    камеры знает своё место точнее, чем человек, ткнувший в карту, и молча
    заменять первое вторым — это потеря данных, а не уточнение.
    """
    _check_coordinates(latitude, longitude, accuracy_m)
    chosen = list(dict.fromkeys(int(value) for value in media_ids))
    if not chosen:
        raise ReviewError("не выбрано ни одного кадра")
    if len(chosen) > MAX_SELECTION:
        raise ReviewError(
            f"выбрано {len(chosen)} кадров при потолке {MAX_SELECTION}: "
            "сузьте выбор")

    placeholders = ",".join("?" * len(chosen))
    query = _PLACE_ROWS + f" WHERE f.state='indexed' AND f.id IN ({placeholders})"
    with _placement_write(conn):
        targets = [row for row in conn.execute(query, chosen)
                   if not (only_without_gps and row["point"] is not None)]
        if not targets:
            raise ReviewError(
                "среди выбранных нет кадров для привязки. Проверьте, что они "
                "проиндексированы, и снимите отметку «только без координат» "
                "при необходимости замены")
        result = _write_points(conn, targets, len(chosen), latitude, longitude, accuracy_m)
        audit(conn, action="geo-place-media", object_type="selection", object_id=None,
              old_value=f"{len(targets)} кадров", new_value=f"{latitude:.6f},{longitude:.6f}",
              batch_id=result["id"], author=author)
    return result if detailed else {field: result[field] for field in ("chosen", "placed", "skipped")}


def placement_batches(conn, *, limit: int = 50) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT * FROM geo_place_batches ORDER BY rowid DESC LIMIT ?", (limit,))]


def _undo_details(conn, batch_id: str) -> tuple[dict, list]:
    row = conn.execute("SELECT * FROM geo_place_batches WHERE id=?", (batch_id,)).fetchone()
    if row is None:
        raise ReviewError(f"пакет привязки {batch_id!r} не найден")
    result = dict(row)
    result["conflicts"] = []
    result["missing"] = 0
    if result["undone_at"] is not None:
        return result, []
    rows = list(conn.execute(
        "SELECT u.*, current.rel_path, current.state, current.point, "
        "current.media_version AS current_version FROM geo_place_undo u "
        f"JOIN ({_PLACE_ROWS}) current ON current.id=u.media_id "
        "WHERE u.batch_id=? ORDER BY u.media_id", (batch_id,)))
    result["missing"] = result["placed"] - len(rows)
    for frame in rows:
        if frame["state"] != "indexed" or frame["current_version"] != frame["media_version"]:
            reason = "версия или состояние кадра изменились"
        elif frame["point"] is None or json.loads(frame["point"]) != json.loads(frame["after_point"]):
            reason = "координата уже исправлена"
        else:
            continue
        result["conflicts"].append({"id": frame["media_id"], "name": frame["rel_path"],
                                    "reason": reason})
    return result, rows


def placement_plan(conn, batch_id: str) -> dict:
    """Показывает все препятствия к отмене. Сама отмена повторяет проверку."""
    result, _ = _undo_details(conn, batch_id)
    return result


def undo_placement(conn, batch_id: str, *, author: str = AUTHOR) -> dict:
    """Возвращает прежние точки только для целиком сверенного пакета."""
    with _placement_write(conn):
        result, rows = _undo_details(conn, batch_id)
        if result["undone_at"] is not None or result["conflicts"] or result["missing"]:
            return result
        conn.executemany("DELETE FROM geo_points WHERE media_id=?",
                         [(frame["media_id"],) for frame in rows if frame["before_point"] is None])
        conn.executemany(_SAVE_POINT, [
            (frame["media_id"], *json.loads(frame["before_point"]))
            for frame in rows if frame["before_point"] is not None])
        result["undone_at"] = utcnow()
        conn.execute("UPDATE geo_place_batches SET undone_at=? WHERE id=?",
                     (result["undone_at"], batch_id))
        audit(conn, action="geo-place-undo", object_type="selection", object_id=None,
              old_value=batch_id, new_value=str(len(rows)), batch_id=uuid.uuid4().hex, author=author)
        return result


def summary(conn) -> dict:
    row = conn.execute(
        "WITH live AS (SELECT c.* FROM geo_candidates c JOIN media_files f "
        "ON f.id=c.media_id WHERE f.state='indexed') "
        "SELECT (SELECT COUNT(*) FROM live WHERE status = 'suggested') "
        "  AS suggested, "
        "(SELECT COUNT(DISTINCT group_key) FROM live "
        "  WHERE status = 'suggested') AS groups, "
        "(SELECT COUNT(*) FROM live WHERE status = 'confirmed') AS confirmed, "
        "(SELECT COUNT(*) FROM live WHERE status = 'rejected') AS rejected, "
        # Кандидаты, вычисленные из даты, которую после этого исправили.
        "(SELECT COUNT(*) FROM live WHERE date_stale = 1) AS date_stale, "
        "(SELECT COUNT(*) FROM live WHERE date_stale = 1 "
        "  AND status = 'confirmed') AS date_stale_confirmed, "
        "(SELECT COUNT(*) FROM track_points WHERE duplicate = 0 AND outlier = 0) AS points, "
        "(SELECT COUNT(*) FROM track_sources) AS sources").fetchone()
    return dict(row)


def time_bounds(conn) -> tuple[int | None, int | None]:
    row = conn.execute("SELECT MIN(ts_utc) AS first, MAX(ts_utc) AS last "
                       "FROM track_points WHERE duplicate = 0 AND outlier = 0").fetchone()
    return (row["first"], row["last"]) if row else (None, None)


def iso_bounds(conn) -> tuple[str | None, str | None]:
    first, last = time_bounds(conn)
    return epoch_to_iso(first), epoch_to_iso(last)


def local_epoch(taken_at: str | None) -> int | None:
    """Дата съёмки как эпоха. Наивное значение трактуется как UTC: разница с
    настоящим UTC и есть та поправка, которую подбирает этап 7б.2."""
    moment = recorded_instant(taken_at)
    if moment is None:
        return None
    return int(moment.replace(tzinfo=timezone.utc).timestamp())


def recorded_instant(taken_at: str | None) -> datetime | None:
    value = (taken_at or "").strip()
    if "T" not in value and " " not in value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None
