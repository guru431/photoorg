r"""Оркестрация этапа 7б: импорт треков, поправки часов, кандидаты координат.

Три команды идут строго по порядку, и порядок — не удобство, а зависимость:
без точек нечем подбирать сдвиг, без сдвига подбор координат даст место, где
человека не было. Каждая часть возобновляема и идемпотентна: повторный запуск
обновляет результат, а не удваивает его.

Запись в оригиналы сюда не входит и входить не может — она отделена в
`writejob.py` и выполняется только явной командой человека (раздел 7б.4 плана).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .. import db, dependencies
from .. import logging as applog
from ..config import Config, ConfigError
from ..review import format_offset
from . import candidates as candidates_mod
from . import offsets as offsets_mod
from . import tracks as tracks_mod
from .runner import close_run, open_run, write_lines
from .tracks import TrackIndex, epoch_to_iso

STAGE_TRACKS = "geo-tracks"
STAGE_OFFSETS = "geo-offsets"
STAGE_CANDIDATES = "geo-candidates"

TRACKS_VERSION = "geo-tracks-1"
OFFSETS_VERSION = "geo-offsets-1"
CANDIDATES_VERSION = "geo-candidates-2"

# Запас вокруг съёмки при загрузке точек: неизвестный сдвиг часов может унести
# время кадра на 14 часов, и трек нужен с обеих сторон от этого окна.
SEARCH_MARGIN_SECONDS = offsets_mod.SEARCH_RANGE_SECONDS + 3 * 3600

log = applog.get("geo")

# Отчёт обязан называть причину поправки, а не только её величину: через год
# «−14400 с» без объяснения выглядит как произвол, и проверить его будет нечем.
REASONS = {
    tracks_mod.KIND_GPX:
        "Конвертер Google записал в `<time>` местное московское время, тогда как "
        "спецификация GPX требует UTC (измерено 2026-08-04 по снимкам с родным "
        "GPS: с поправкой медиана расхождения 109 м, без неё — 6174 м).",
    tracks_mod.KIND_OPENGTS:
        "Поправка задана конфигурацией источника. Измерение 2026-08-04 показало, "
        "что время OpenGTS верно на всём протяжении, поэтому в рабочих настройках "
        "поправки для него нет; если она здесь появилась — её нужно обосновать "
        "заново.",
}


@dataclass
class TrackCounters:
    sources: int = 0
    read: int = 0
    accepted: int = 0
    rejected: int = 0
    shifted: int = 0
    duplicates: int = 0
    outliers: int = 0
    points_total: int = 0
    failed_sources: int = 0
    #: Источники, выключенные в конфигурации: их точки больше не используются.
    deactivated: int = 0
    #: Активные источники, работающие на прежних точках после отказа импорта.
    stale_sources: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class TrackResult:
    run_id: int
    status: str
    counters: TrackCounters
    sources: list = field(default_factory=list)
    notes: list = field(default_factory=list)


# --- 7б.1 импорт ------------------------------------------------------------

def _config_moment(value, where: str) -> int | None:
    """Дата границы из конфигурации источника → эпоха; пустое значение — границы нет.

    `iso_to_epoch` на нераспознанное отвечает `None`, а `None` здесь и значит «без
    границы»: опечатка в `import_offset_until` молча распространяла поправку часов
    на весь источник, а в `valid_from` — снимала отсев точек до появления аппарата
    (FINDINGS, 2026-10-25). Дата без кавычек приходит из TOML объектом `datetime` и
    роняла разбор на `.strip()`. Поэтому непустое значение обязано разобраться.
    """
    if value in (None, ""):
        return None
    moment = tracks_mod.iso_to_epoch(value) if isinstance(value, str) else None
    if moment is None:
        raise ConfigError(
            f"{where} = {value!r} не разбирается как дата: нужна строка в кавычках "
            'вида "2018-01-01T00:00:00Z". С неверной границей поправка или отсев '
            "молча применились бы ко всему источнику.")
    return moment


def _specs_for(entry: dict) -> list[tracks_mod.SourceSpec]:
    """Описание источника из конфигурации → паспорта устройств.

    У баз одна строка конфигурации порождает несколько источников: у OpenGTS
    четыре устройства, и владелец у них разный. Смешать их в один «источник»
    значило бы потерять признак «это точки чужого телефона».
    """
    kind, settings, priority = entry["kind"], entry["settings"], entry["priority"]
    owners = settings.get("owners", {})
    offset_seconds = int(settings.get("import_offset_seconds", 0))
    offset_until = _config_moment(settings.get("import_offset_until"),
                                  f"[geo.sources.{kind}].import_offset_until")

    if kind == tracks_mod.KIND_GPX:
        # Поправка нужна и файлу: конвертер Google записал в `<time>` местное
        # время вместо обязательного по спецификации UTC (измерено 2026-08-04).
        return [tracks_mod.SourceSpec(
            code=f"gpx:{Path(path).name}", kind=kind, device=None,
            owner=owners.get(Path(path).name), priority=priority, origin=str(path),
            offset_seconds=offset_seconds, offset_until=offset_until)
            for path in settings.get("paths", [])]

    if kind == tracks_mod.KIND_PHOTO_EXIF:
        return [tracks_mod.SourceSpec(
            code=f"photo-exif:{Path(path).name}", kind=kind, device=Path(path).name,
            owner=owners.get(Path(path).name), priority=priority, origin=str(path))
            for path in settings.get("paths", [])]

    # Дата появления аппарата, если она известна: «когда куплен» знает только
    # человек, зато точка раньше этой даты — заведомо мусор.
    since = settings.get("valid_from", {})
    return [tracks_mod.SourceSpec(
        code=f"{kind}:{device}", kind=kind, device=device, owner=owners.get(device),
        priority=priority,
        offset_seconds=offset_seconds,
        offset_until=offset_until,
        valid_from=_config_moment(since.get(device),
                                  f"[geo.sources.{kind}].valid_from.{device}"))
        for device in settings.get("devices", [])]


def _refuse_shared_codes(entries: list[dict]) -> None:
    """Два разных файла под одним кодом источника — отказ до начала импорта.

    Код файлового источника — имя файла или каталога, и два `2024.gpx` из разных
    каталогов делили одну строку `track_sources`: импорт второго начинался с
    удаления точек первого, а прогон завершался `completed` с одним источником
    в отчёте (воспроизведение 2026-10-12). Различать их путём в самом коде
    нельзя без переноса данных: код — ключ уже сохранённых источников, и новая
    форма осиротила бы их точки и ссылки кандидатов. Тот же путь, названный
    дважды, отказом не считается: это лишняя работа, а не потеря.
    """
    origins: dict[str, str | None] = {}
    for entry in entries:
        for spec in _specs_for(entry):
            known = origins.setdefault(spec.code, spec.origin)
            if known != spec.origin:
                raise ConfigError(
                    f"[geo.sources.{entry['kind']}]: {known} и {spec.origin} дают "
                    f"один код источника {spec.code!r} — он строится из имени, и "
                    "импорт второго заменил бы точки первого. Переименуйте файл "
                    "или каталог так, чтобы имена различались.")


def import_tracks(config: Config, conn, *, only: list[str] | None = None,
                  progress=None) -> TrackResult:
    """Загружает включённые источники и пересобирает пометки дубликатов."""
    started = time.perf_counter()
    counters = TrackCounters()
    notes: list[str] = []
    results: list[tracks_mod.SourceResult] = []

    entries = tracks_mod.enabled_sources(config)
    if only:
        wanted = {name.lower() for name in only}
        entries = [entry for entry in entries if entry["kind"].lower() in wanted]

    # До строки прогона и до первого источника: отказ посреди импорта оставил бы
    # часть треков уже заменённой, а пометки дубликатов — не пересобранными.
    _refuse_shared_codes(entries)

    run_id = open_run(conn, stage=STAGE_TRACKS, version=TRACKS_VERSION,
                      params={"sources": [entry["kind"] for entry in entries]})
    conn.commit()

    if not entries:
        notes.append("Ни один источник координат не включён: в `[geo.sources]` "
                     "каждый источник выключается независимо, и офлайн-прогон "
                     "проходит именно так.")

    status = "completed"
    done = 0
    seen_codes: list[str] = []
    try:
        for entry in entries:
            specs = _specs_for(entry)
            counters.sources += len(specs)
            for spec in specs:
                seen_codes.append(spec.code)
                try:
                    result = _import_one(config, conn, entry, spec)
                except Exception as exc:      # noqa: BLE001
                    # Отказ одного источника не обесценивает остальные: причина
                    # может быть любой (нет драйвера, чужая схема, оборванная
                    # сеть), и во всех случаях правильный ответ один — записать
                    # источник как несостоявшийся и идти дальше.
                    counters.failed_sources += 1
                    notes.append(f"{spec.code}: {exc}")
                    applog.event(log, logging.WARNING, "track source failed",
                                 source=spec.code, reason=str(exc))
                    conn.rollback()
                    # Прежние точки этого источника остаются в работе, но сам он
                    # помечен: прогон не имеет права выглядеть завершённым, пока
                    # часть данных заведомо не обновлена.
                    tracks_mod.mark_failed(conn, spec.code, str(exc))
                    conn.commit()
                    continue
                results.append(result)
                counters.read += result.read
                counters.accepted += result.accepted
                counters.shifted += result.shifted
                counters.rejected += sum(result.rejected.values())
                done += 1
                if progress:
                    progress(done, counters.sources)

        conn.execute("BEGIN IMMEDIATE")
        try:
            if only is None:
                # Полный прогон описывает состав источников целиком: то, чего в
                # конфигурации больше нет, деактивируется. Частичный прогон
                # (`--only`) о невыбранных источниках ничего не утверждает.
                counters.deactivated = tracks_mod.deactivate_missing(conn, seen_codes)
            counters.outliers = tracks_mod.mark_outliers(conn)
            counters.duplicates = tracks_mod.deduplicate(conn)
            conn.commit()
        except BaseException:
            # BaseException, а не Exception: Ctrl+C посреди пересборки пометок
            # иначе оставлял транзакцию открытой, и close_run ниже коммитил её
            # вместе со сброшенными, но не расставленными заново пометками
            # (ревью 2026-10-03).
            conn.rollback()
            raise
    except KeyboardInterrupt:
        status = "interrupted"
    except Exception:
        status = "failed"
        counters.seconds = round(time.perf_counter() - started, 1)
        close_run(conn, run_id, status)
        raise

    counters.points_total = conn.execute(
        "SELECT COUNT(*) AS n FROM track_points p "
        "JOIN track_sources s ON s.id = p.track_source_id "
        "WHERE p.duplicate = 0 AND p.outlier = 0 AND s.active = 1").fetchone()["n"]

    # Отказ источника делает прогон частичным, а не завершённым: часть точек
    # заведомо не обновлена, и подбор координат работает по устаревшему срезу.
    stale = tracks_mod.stale_sources(conn)
    counters.stale_sources = len(stale)
    if status == "completed" and stale:
        status = "partial"
        for item in stale:
            notes.append(
                f"{item['code']}: используются прежние точки "
                f"({item['points']} шт., последний успешный импорт "
                f"{item['last_success_at'] or 'неизвестен'})")
    counters.seconds = round(time.perf_counter() - started, 1)
    close_run(conn, run_id, status)
    db.checkpoint(conn)
    applog.event(log, logging.INFO, "track import finished", run_id=run_id,
                 **counters.as_dict())
    return TrackResult(run_id=run_id, status=status, counters=counters,
                       sources=results, notes=notes)


def _import_one(config: Config, conn, entry: dict,
                spec: tracks_mod.SourceSpec) -> tracks_mod.SourceResult:
    """Один источник в одной транзакции: частично загруженный трек не остаётся."""
    import os  # noqa: PLC0415

    kind, settings = entry["kind"], entry["settings"]
    database = None
    try:
        if kind == tracks_mod.KIND_GPX:
            if not os.path.isfile(spec.origin):
                raise tracks_mod.TrackError(f"файл не найден: {spec.origin}")
            stream = tracks_mod.iter_gpx(spec.origin)
            normalizer = tracks_mod.normalize_gpx

        elif kind == tracks_mod.KIND_PHOTO_EXIF:
            # Правила исключения берутся у архива: донорские каталоги лежат
            # рядом с бэкапами синхронизаторов, и `.stversions` содержит кадры,
            # которые владелец уже удалил.
            files = tracks_mod.walk_photos(
                [spec.origin],
                tuple(settings.get("extensions", (".jpg", ".jpeg", ".heic"))),
                exclude_dirs=config.archive.exclude_dirs,
                exclude_globs=config.archive.exclude_globs)
            assume = settings.get("assume_utc_offset_seconds")
            stream = tracks_mod.iter_photo_exif(
                config.exiftool_path, files,
                io_workers=config.processing.io_workers,
                assume_offset_seconds=int(assume) if assume is not None else None)
            normalizer = tracks_mod.normalize_photo

        else:
            dsn = os.environ.get(settings.get("dsn_env", ""))
            if not dsn:
                raise tracks_mod.TrackError(
                    f"переменная окружения {settings.get('dsn_env')!r} не задана — "
                    "строки подключения в конфигурации не хранятся")
            spec.origin = tracks_mod.safe_origin(dsn)
            database = tracks_mod.open_database(dsn)
            if kind == tracks_mod.KIND_OPENGTS:
                stream = tracks_mod.iter_opengts(database, spec.device)
                normalizer = tracks_mod.normalize_opengts
            else:
                stream = tracks_mod.iter_phonetrack(
                    database, settings.get("session", "my"), spec.device)
                normalizer = tracks_mod.normalize_phonetrack

        try:
            result = tracks_mod.stage_points(conn, spec, stream, normalizer)
            # У staging отдельное хранилище SQLite. До публикации основной
            # каталог свободен для веб-записей, в том числе при медленном MySQL.
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            tracks_mod.replace_staged(conn, result)
            conn.commit()
        except BaseException:
            # По той же причине, что и у пересборки пометок: прерванный Ctrl+C
            # импорт иначе доезжал до коммита в close_run наполовину загруженным.
            conn.rollback()
            raise
        finally:
            tracks_mod.discard_staged(conn)
        return result
    finally:
        if database is not None:
            database.close()


# --- 7б.2 поправки часов ----------------------------------------------------

GROUPS_QUERY = """
SELECT f.id, f.rel_path, mm.camera_model,
       ed.effective_at AS taken_at,
       g.latitude, g.longitude, g.media_id AS has_gps
FROM media_files f
JOIN media_metadata mm ON mm.media_id = f.id
JOIN media_effective_dates ed ON ed.media_id = f.id
LEFT JOIN geo_points g ON g.media_id = f.id
WHERE f.state = 'indexed'
  AND ed.effective_at IS NOT NULL
ORDER BY f.rel_path, f.id
"""


def build_offsets(config: Config, conn, *, solve: bool = True,
                  progress=None) -> offsets_mod.OffsetResult:
    """Восстанавливает сдвиги кампании 2018 и подбирает недостающие."""
    started = time.perf_counter()
    counters = offsets_mod.OffsetCounters()
    run_id = open_run(conn, stage=STAGE_OFFSETS, version=OFFSETS_VERSION,
                      params={"solve": bool(solve),
                              "step": offsets_mod.SEARCH_STEP_SECONDS})
    conn.commit()

    # Чтение — под тем же `try`, что и запись, и ловится `BaseException`: строка
    # прогона закоммичена выше, и Ctrl+C в любом месте ниже оставлял её
    # `running` — веток для прерывания здесь не было вовсе (ревизия 2026-10-12;
    # тот же порядок, что у `build_candidates`).
    try:
        recovered = offsets_mod.recover(conn)
        counters.legacy_files = sum(item.samples for item in recovered)
        counters.groups = len(recovered)

        conn.execute("BEGIN IMMEDIATE")
        for item in recovered:
            if item.native_gps:
                counters.native_gps += 1
                continue
            offsets_mod.save(conn, scope_value=item.scope_value, seconds=item.seconds,
                             method=offsets_mod.METHOD_RECOVERED, run_id=run_id,
                             camera=item.camera, day=item.day, samples=item.samples,
                             spread_seconds=item.spread)
            counters.recovered += 1
        conn.commit()
    except BaseException as exc:
        conn.rollback()
        close_run(conn, run_id, "interrupted"
                  if isinstance(exc, KeyboardInterrupt) else "failed")
        raise

    solved: list[offsets_mod.SolvedGroup] = []
    if solve:
        try:
            solved = _solve_missing(conn, run_id, counters, progress)
        except BaseException as exc:
            # Прогон, оставшийся `running`, выглядит вечно идущим этапом:
            # следующий запуск не отличит его от работающего сейчас
            # (FINDINGS, 2026-08-15). Откат — раньше `close_run`: тот коммитит
            # соединение, а прерывание внутри подбора уходит мимо его
            # собственного `except Exception` с открытой транзакцией.
            conn.rollback()
            close_run(conn, run_id, "interrupted"
                      if isinstance(exc, KeyboardInterrupt) else "failed")
            raise

    counters.seconds = round(time.perf_counter() - started, 1)
    close_run(conn, run_id, "completed")
    db.checkpoint(conn)
    applog.event(log, logging.INFO, "offsets finished", run_id=run_id,
                 **counters.as_dict())
    return offsets_mod.OffsetResult(run_id=run_id, status="completed",
                                    counters=counters, recovered=recovered,
                                    solved=solved)


def _solve_missing(conn, run_id: int, counters: offsets_mod.OffsetCounters,
                   progress) -> list[offsets_mod.SolvedGroup]:
    """Численный подбор по треку для всех съёмок, где есть чем мерить.

    Восстановленный из EXIF сдвиг подбор не отменяет: он взят из `GPSDateTime`,
    который записал чужой инструмент по своей выгрузке, и её собственный сдвиг
    наследует молча. Подбор опирается только на наш трек и координаты кадров,
    поэтому служит независимой проверкой; чьё значение возьмёт конвейер, решает
    `METHOD_PRIORITY`.
    """
    known = {key: item for key, item in offsets_mod.active(conn).items()
             if offsets_mod.blocks_solving(item["method"])}
    groups: dict[str, list[dict]] = {}
    for row in conn.execute(GROUPS_QUERY):
        key = offsets_mod.group_key(row["rel_path"], row["taken_at"],
                                    row["camera_model"])
        groups.setdefault(key, []).append(dict(row))

    # Подбирать имеет смысл только там, где есть и что размечать, и чем мерить:
    # съёмка без единого кадра с координатой якоря не даёт, а съёмка, у которой
    # координаты уже у всех, в поправке не нуждается.
    targets = [(key, frames) for key, frames in sorted(groups.items())
               if f"{offsets_mod.SCOPE_FOLDER_DAY}:{key}" not in known
               and any(frame["has_gps"] is None for frame in frames)
               and sum(1 for frame in frames
                       if frame["has_gps"] is not None) >= offsets_mod.MIN_ANCHORS
               and len(frames) >= offsets_mod.MIN_GROUP_SIZE]

    found: list[offsets_mod.SolvedGroup] = []
    for position, (key, frames) in enumerate(targets):
        times, coordinates = [], []
        for frame in frames:
            moment = candidates_mod.local_epoch(frame["taken_at"])
            if moment is None:
                continue
            times.append(moment)
            coordinates.append((frame["latitude"], frame["longitude"])
                               if frame["has_gps"] is not None else None)
        if not times:
            continue

        index = TrackIndex.load(conn, min(times) - SEARCH_MARGIN_SECONDS,
                                max(times) + SEARCH_MARGIN_SECONDS)
        if len(index) == 0:
            counters.no_track += 1
            continue

        result = offsets_mod.solve_group(index, times, coordinates)
        if progress:
            progress(position + 1, len(targets))
        if result is None:
            counters.no_track += 1
            continue
        # Счётчик по факту, а не по попытке: инкремент до `solve_group` учитывал
        # группу и как подобранную, и как оставшуюся без трека, а в отчёте это
        # строка «групп подобрано численно» (FINDINGS, 2026-09-19).
        counters.solved_groups += 1

        folder, day, camera = offsets_mod.parts_of(key)
        result.scope_value, result.folder, result.day, result.camera = \
            key, folder, day, camera
        found.append(result)
        if not result.accepted:
            counters.flat_minimum += 1
            continue

        conn.execute("BEGIN IMMEDIATE")
        try:
            offsets_mod.save(conn, scope_value=key, seconds=result.seconds,
                             method=offsets_mod.METHOD_SOLVED, run_id=run_id,
                             camera=camera, day=day, fit_quality=result.contrast,
                             samples=result.samples)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        counters.solved += 1
    return found


# --- 7б.3 кандидаты ---------------------------------------------------------

def _candidate_input_revisions(conn) -> tuple[int, ...]:
    return tuple(row["revision"] for row in conn.execute(
        "SELECT revision FROM dependency_input_revisions "
        "WHERE input IN ('dates','tracks','geo-offsets') ORDER BY input"))


def build_candidates(config: Config, conn, *,
                     progress=None) -> candidates_mod.CandidateResult:
    """Подбирает координаты кадрам без GPS и складывает их в съёмки."""
    started = time.perf_counter()
    counters = candidates_mod.CandidateCounters()
    settings = candidates_mod.settings_of(config)
    notes: list[str] = []

    run_id = open_run(conn, stage=STAGE_CANDIDATES, version=CANDIDATES_VERSION,
                      params=settings)
    conn.commit()

    status = "completed"
    completed_media: list[int] = []
    try:
        # Подготовка — под `try`: группировка всех кадров стояла между коммитом
        # строки прогона и защищённым блоком, и отказ там оставлял прогон
        # `running` (FINDINGS, 2026-09-26; `build_offsets` исправлен 2026-08-15).
        first_ts, _ = candidates_mod.time_bounds(conn)
        if first_ts is None:
            notes.append("Точек треков нет: сначала photoorg geo import-tracks.")

        conn.execute("BEGIN")
        initial_inputs = _candidate_input_revisions(conn)
        active = offsets_mod.active(conn)
        groups = candidates_mod.group_frames(conn, counters)

        # Решения человека не пересматриваются: подтверждённая и отклонённая
        # съёмка остаются как есть, иначе каждый пересчёт возвращал бы
        # отклонённое обратно.
        decided = {row["media_id"] for row in conn.execute(
            "SELECT media_id FROM geo_candidates WHERE status <> ?",
            (candidates_mod.STATUS_SUGGESTED,))}
        conn.commit()
        counters.kept_decided = len(decided)

        for position, (key, frames) in enumerate(sorted(groups.items())):
            frames = [frame for frame in frames if frame["id"] not in decided]
            if not frames:
                continue
            before_group = counters.as_dict()
            try:
                changed = _build_group(conn, run_id, key, frames, active, settings,
                                       counters, first_ts) or set()
                completed_media.extend(frame["id"] for frame in frames
                                       if frame["id"] not in changed)
                if changed:
                    status = "partial"
            except Exception as exc:          # noqa: BLE001
                # Съёмок тысячи; одна испорченная не должна отбрасывать работу по
                # остальным. Ошибка попадает в журнал и в счётчик, прогон идёт.
                counters.__dict__.update(before_group)
                counters.failed_groups += 1
                conn.rollback()
                status = "partial"
                notes.append(f"Съёмка {key}: расчёт не удался ({exc}); прежние "
                             "предложения сохранены и требуют пересчёта.")
                # Старую координату нельзя подтвердить как результат нового
                # подбора. Тот же барьер снимается только успешным `store`.
                for frame in frames:
                    conn.execute("UPDATE geo_candidates SET date_stale=1 "
                                 "WHERE media_id=? AND status=?",
                                 (frame["id"], candidates_mod.STATUS_SUGGESTED))
                conn.commit()
                applog.event(log, logging.WARNING, "candidate group failed",
                             group=key, reason=str(exc))
            if progress:
                progress(position + 1, len(groups))
    except KeyboardInterrupt:
        # Прерванный прогон закрывается ниже как `interrupted`, и `close_run`
        # коммитит соединение: откат — раньше, чтобы туда не попало ничего
        # недописанного.
        conn.rollback()
        status = "interrupted"
    except Exception:
        conn.rollback()
        counters.seconds = round(time.perf_counter() - started, 1)
        close_run(conn, run_id, "failed")
        raise

    # Глобальное отсутствие кандидата доказано только полным прогоном; при
    # частичном можно чистить лишь успешно рассчитанные области.
    try:
        prepared = dependencies.prepare(conn, "geo-candidates") if status == "completed" else {}
        conn.execute("BEGIN IMMEDIATE")
        if status == "completed" and initial_inputs != _candidate_input_revisions(conn):
            status = "partial"
            notes.append("Даты, треки или поправки часов изменились во время подбора.")
        if counters.retry_frames:
            notes.append(f"Во время расчёта изменились входы {counters.retry_frames} "
                         "кадров. Их предложения требуют повторного подбора.")
        if status != "interrupted":
            counters.dropped_stale = candidates_mod.drop_stale(
                conn, run_id, media_ids=None if status == "completed" else completed_media)
        # Отметка реестра (раздел 12.2) — только у полного прогона: у
        # прерванного список предложений неполон, и объявлять кандидатов
        # соответствующими текущим датам и трекам было бы неправдой.
        if status == "completed":
            dependencies.stamp(conn, "geo-candidates", run_id=run_id, prepared=prepared)
        else:
            conn.execute("DELETE FROM artifact_state WHERE artifact='geo-candidates'")
        conn.commit()
    except BaseException as exc:
        # Отказ здесь уходил мимо `close_run` ниже, и прогон оставался
        # `running` — тот же дефект, что закрыт выше для подготовки и цикла
        # (FINDINGS, 2026-10-10). BaseException, а не Exception: Ctrl+C
        # оставлял ещё и открытую транзакцию.
        conn.rollback()
        close_run(conn, run_id, "interrupted"
                  if isinstance(exc, KeyboardInterrupt) else "failed")
        raise

    counters.seconds = round(time.perf_counter() - started, 1)
    close_run(conn, run_id, status)
    db.checkpoint(conn)
    applog.event(log, logging.INFO, "candidates finished", run_id=run_id,
                 **counters.as_dict())
    return candidates_mod.CandidateResult(run_id=run_id, status=status,
                                          counters=counters, notes=notes)


def _calculate_group(conn, key: str, frames: list[dict], active: dict,
                     settings: dict, counters: candidates_mod.CandidateCounters,
                     first_ts: int | None) -> list[candidates_mod.Candidate]:
    moments: list[tuple[dict, int, int, str]] = []
    for frame in frames:
        local = candidates_mod.local_epoch(frame["taken_at"])
        if local is None:
            counters.without_date += 1
            continue
        offset, method = candidates_mod.resolve_offset(active, frame)
        moments.append((frame, local - offset, offset, method))
    if not moments:
        return []

    times = [item[1] for item in moments]
    if first_ts is not None and max(times) < first_ts:
        # Съёмка старше любого трека: 14 403 кадра 2004-2010 годов сюда и
        # попадают. Кандидатов для них не существует, и делать вид, что они
        # есть, нельзя — остаётся ручная привязка события (7б.5).
        counters.before_tracks_exist += len(moments)
        return []

    index = TrackIndex.load(conn, min(times) - settings["max_gap_seconds"] - 60,
                            max(times) + settings["max_gap_seconds"] + 60)
    if len(index) == 0:
        counters.no_track += len(moments)
        return []

    found: list[candidates_mod.Candidate] = []
    for frame, moment, offset, method in moments:
        candidate, reason = candidates_mod.match_frame(
            index, moment, settings, offset_seconds=offset, offset_method=method,
            group_key=key, media_id=frame["id"])
        if candidate is None:
            setattr(counters, reason, getattr(counters, reason, 0) + 1)
            continue
        found.append(candidate)

    return found


def _build_group(conn, run_id: int, key: str, frames: list[dict], active: dict,
                 settings: dict, counters: candidates_mod.CandidateCounters,
                 first_ts: int | None) -> set[int]:
    found = _calculate_group(conn, key, frames, active, settings, counters, first_ts)
    conn.execute("BEGIN IMMEDIATE")
    try:
        latest = candidates_mod.current_frames(conn, [frame["id"] for frame in frames])
        current_offsets = offsets_mod.active(conn)
        changed = {frame["id"] for frame in frames
                   if latest.get(frame["id"]) != frame
                   or (candidates_mod.resolve_offset(active, frame)
                       != candidates_mod.resolve_offset(current_offsets, frame))}
        retry = sorted(changed & latest.keys())
        conn.executemany("UPDATE geo_candidates SET date_stale=1 WHERE media_id=?",
                         [(media_id,) for media_id in retry])
        counters.retry_frames += len(retry)
        # Не использовать изменённый кадр даже для центра остальных кадров.
        stable = [item for item in found if item.media_id not in changed]
        collapsed = candidates_mod.collapse_static(stable, settings["static_radius_m"])
        if collapsed and collapsed[0].method == candidates_mod.METHOD_STATIC:
            counters.static_groups += 1
        counters.interpolated += sum(item.method == candidates_mod.METHOD_INTERPOLATED
                                     for item in collapsed)
        counters.nearest += sum(item.method == candidates_mod.METHOD_NEAREST
                                for item in collapsed)
        counters.suggested += len(collapsed)
        if collapsed:
            candidates_mod.store(conn, run_id, collapsed)
        conn.commit()
    except BaseException:
        # Как в `_import_one`: Ctrl+C посреди записи группы уходил мимо
        # `except Exception`, а `close_run` в `build_candidates` коммитил
        # соединение — и съёмка оставалась с частью кандидатов (ревью
        # 2026-10-26).
        conn.rollback()
        raise
    return changed


# --- отчёты -----------------------------------------------------------------

def write_tracks_report(config: Config, conn, result: TrackResult) -> Path:
    counters = result.counters
    sources = list(conn.execute(
        "SELECT code, kind, device, owner, priority, points, duplicates, "
        "first_ts, last_ts, offset_seconds, offset_until, origin, rejected_json "
        "FROM track_sources ORDER BY priority, code"))

    lines = [
        f"# Треки, прогон #{result.run_id} — "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "", f"Версия импорта: **{TRACKS_VERSION}**  ",
        f"Статус: **{result.status}**, длительность {counters.seconds} с",
        "", "## Счётчики прогона", "", "| Величина | Значение |", "|---|---|",
    ]
    lines += [f"| {name} | {value} |" for name, value in counters.as_dict().items()]

    lines += ["", "## Источники", "",
              "| Источник | Тип | Владелец | Приоритет | Точек | Дублей | Период |",
              "|---|---|---|---|---|---|---|"]
    for row in sources:
        period = f"{(epoch_to_iso(row['first_ts']) or '—')[:10]} … " \
                 f"{(epoch_to_iso(row['last_ts']) or '—')[:10]}"
        lines.append(f"| `{row['code']}` | {row['kind']} | {row['owner'] or '—'} | "
                     f"{row['priority']} | {row['points']} | {row['duplicates']} | "
                     f"{period} |")

    shifted = [row for row in sources if row["offset_seconds"]]
    if shifted:
        lines += ["", "## Применённые поправки времени импорта", ""]
        for row in shifted:
            # Причина у каждого источника своя, и приписывать её всем подряд
            # нельзя: до 2026-08-04 отчёт объяснял дефектом `run.php:68` любую
            # поправку, тогда как измерение показало обратное — сдвинута
            # выгрузка GPX, а время OpenGTS верно.
            reason = REASONS.get(row["kind"], "Причина зафиксирована в конфигурации.")
            border = epoch_to_iso(row["offset_until"])
            scope = f"для точек до {border}" if border else "для всех точек источника"
            lines.append(f"- `{row['code']}`: {row['offset_seconds']:+d} с {scope}. "
                         f"{reason}")

    rejected_rows = [row for row in sources if row["rejected_json"]
                     and row["rejected_json"] != "{}"]
    if rejected_rows:
        lines += ["", "## Отброшенные записи", "", "| Источник | Причины |",
                  "|---|---|"]
        lines += [f"| `{row['code']}` | {row['rejected_json']} |"
                  for row in rejected_rows]

    for note in result.notes:
        lines += ["", f"> {note}"]

    lines += ["", "---", "",
              "Точки хранятся в настоящем UTC: поправка импорта применена один раз "
              "при загрузке и в сопоставлении не участвует. Отчёт содержит реальные "
              "пути и в Git не попадает."]
    return write_lines(config, f"geo-tracks-{result.run_id:04d}.md", lines)


def write_offsets_report(config: Config, conn,
                         result: offsets_mod.OffsetResult) -> Path:
    """Отчёт восстановленных сдвигов — обязательный артефакт раздела 15 плана.

    До его появления величины кампании 2018 существуют в единственном экземпляре
    внутри 2 600 файлов и теряются при любой их перезаписи.
    """
    counters = result.counters
    lines = [
        f"# Поправки часов камер, прогон #{result.run_id} — "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "", f"Версия: **{OFFSETS_VERSION}**  ",
        f"Статус: **{result.status}**, длительность {counters.seconds} с",
        "", "## Счётчики прогона", "", "| Величина | Значение |", "|---|---|",
    ]
    lines += [f"| {name} | {value} |" for name, value in counters.as_dict().items()]

    recovered = [item for item in result.recovered if not item.native_gps]
    if recovered:
        lines += ["", "## Восстановлено из файлов кампании 2018", "",
                  "| Папка | День | Камера | Сдвиг | Кадров | Разброс | Шкала источника |",
                  "|---|---|---|---|---|---|---|"]
        for item in sorted(recovered, key=lambda entry: (entry.day, entry.folder)):
            if item.source_scale_shift is None:
                scale = "трека нет"
            else:
                scale = format_offset(item.source_scale_shift)
                if not item.scale_verified:
                    scale += " (по правилу)"
            lines.append(f"| `{item.folder}` | {item.day} | {item.camera or '—'} | "
                         f"{format_offset(item.seconds)} | {item.samples} | "
                         f"{item.spread} с | {scale} |")

        verified = [item for item in recovered if item.scale_verified]
        if verified:
            values = {item.source_scale_shift for item in verified}
            lines += ["", f"Шкала источника сверена по местам кадров у "
                          f"{len(verified)} групп из {len(recovered)}; "
                          f"встреченные величины: "
                          f"{', '.join(format_offset(value) for value in sorted(values))}. "
                          "Кампания взяла место из своей выгрузки, и оно совпадает с "
                          "точкой трека — а записанное рядом время нет. Там, где "
                          "различить гипотезы нечем (съёмка простояла на одном "
                          "месте), поправка применена по общему правилу и помечена "
                          "как непроверенная: инструмент у кампании был один."]

    native = [item for item in result.recovered if item.native_gps]
    if native:
        lines += ["", "## Не поправка часов: родной GPS или чужой след", "",
                  "| Папка | День | Камера | Медиана | Кадров | Разброс |",
                  "|---|---|---|---|---|---|"]
        for item in sorted(native, key=lambda entry: (entry.day, entry.folder))[:50]:
            lines.append(f"| `{item.folder}` | {item.day} | {item.camera or '—'} | "
                         f"{format_offset(item.seconds)} | {item.samples} | "
                         f"{item.spread} с |")
        lines += ["", "Ненулевой разброс внутри дня — отпечаток приёмника, а не "
                      "пакетной операции: такие значения поправкой часов не "
                      "считаются и в подборе не участвуют."]

    if result.solved:
        lines += ["", "## Подобрано численно", "",
                  "| Папка | День | Камера | Сдвиг | Контраст | Медиана, м | Принято |",
                  "|---|---|---|---|---|---|---|"]
        for item in result.solved:
            lines.append(
                f"| `{item.folder}` | {item.day} | {item.camera or '—'} | "
                f"{format_offset(item.seconds or 0)} | {item.contrast:.1f} | "
                f"{item.best_median_m:.0f} | "
                f"{'да' if item.accepted else 'нет, минимум плоский'} |")
        lines += ["", f"Порог контрастности — {offsets_mod.MIN_CONTRAST:.0f}×. "
                      "Съёмка, простоявшая на месте, даёт одинаковую медиану при "
                      "любом сдвиге, и подобранное значение для неё бессмысленно."]

        # Съёмка, где сдвиг и восстановлен из файла, и подобран по треку, —
        # единственное место, где показания чужого инструмента можно сверить с
        # собственным измерением. Расхождение прячется приоритетом методов,
        # поэтому его нужно назвать вслух.
        recovered_by_scope = {item.scope_value: item for item in result.recovered
                              if not item.native_gps}
        both = [(item, recovered_by_scope[item.scope_value]) for item in result.solved
                if item.accepted and item.scope_value in recovered_by_scope]
        if both:
            lines += ["", "## Сверка: восстановлено из файла против подобранного по треку",
                      "", "| Папка | День | Из файла | По треку | Расхождение |",
                      "|---|---|---|---|---|"]
            for solved_item, recovered_item in sorted(
                    both, key=lambda pair: (pair[0].day, pair[0].folder)):
                delta = (solved_item.seconds or 0) - recovered_item.seconds
                lines.append(
                    f"| `{solved_item.folder}` | {solved_item.day} | "
                    f"{format_offset(recovered_item.seconds)} | "
                    f"{format_offset(solved_item.seconds or 0)} | "
                    f"{format_offset(delta)} |")
            lines += ["", "Расхождение около +4:00 означает, что `GPSDateTime` в файле "
                          "записан по сдвинутой выгрузке: величина из файла наследует "
                          "её ошибку, значение по треку — нет. В конвейер идёт "
                          "подобранное (см. приоритет методов)."]

    lines += ["", "---", "",
              "Сдвиг применяется только ко времени сопоставления и никогда не "
              "изменяет `datetime_original`: для исправления самих дат существует "
              "`date_overrides`. Отчёт содержит реальные пути и в Git не попадает."]
    # Номер прогона в имени обязателен, дата — для человека: по одной дате второй
    # прогон того же дня молча заменял отчёт первого, а отчёт существует ровно
    # затем, чтобы величины кампании не терялись (FINDINGS, 2026-09-26).
    return write_lines(
        config, f"geo-legacy-offsets-{datetime.now():%Y-%m-%d}-{result.run_id:04d}.md",
        lines)


def write_candidates_report(config: Config, conn,
                            result: candidates_mod.CandidateResult) -> Path:
    counters = result.counters
    summary = candidates_mod.summary(conn)
    groups = candidates_mod.groups(conn, limit=30)
    coverage = list(conn.execute(
        "SELECT substr(ed.effective_at, 1, 4) AS year, "
        "COUNT(*) AS total, "
        "SUM(CASE WHEN c.media_id IS NOT NULL THEN 1 ELSE 0 END) AS candidates "
        "FROM media_files f "
        "LEFT JOIN media_metadata mm ON mm.media_id = f.id "
        "JOIN media_effective_dates ed ON ed.media_id = f.id "
        "LEFT JOIN geo_points g ON g.media_id = f.id "
        "LEFT JOIN geo_candidates c ON c.media_id = f.id AND c.status = 'suggested' "
        "WHERE f.state = 'indexed' AND g.media_id IS NULL "
        "GROUP BY year ORDER BY year"))

    lines = [
        f"# Кандидаты координат, прогон #{result.run_id} — "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "", f"Версия подбора: **{CANDIDATES_VERSION}**  ",
        f"Статус: **{result.status}**, длительность {counters.seconds} с",
        "", "## Счётчики прогона", "", "| Величина | Значение |", "|---|---|",
    ]
    lines += [f"| {name} | {value} |" for name, value in counters.as_dict().items()]

    lines += ["", "## Итог", "", "| Величина | Значение |", "|---|---|",
              f"| предложено | {summary['suggested']} |",
              f"| съёмок к просмотру | {summary['groups']} |",
              f"| подтверждено | {summary['confirmed']} |",
              f"| отклонено | {summary['rejected']} |",
              f"| точек в треках | {summary['points']} |"]

    if groups:
        lines += ["", "## Съёмки к подтверждению", "",
                  "| Съёмка | Кадров | Неопределённость, м | Способ | Сдвиг часов |",
                  "|---|---|---|---|---|"]
        for row in groups:
            lines.append(f"| `{row['group_key']}` | {row['frames']} | "
                         f"{row['best_m']:.0f}…{row['worst_m']:.0f} | "
                         f"{row['method']} | {row['offset_method']} |")

    if coverage:
        lines += ["", "## Кадры без координат по годам", "",
                  "| Год | Без координат | Есть кандидат |", "|---|---|---|"]
        lines += [f"| {row['year'] or '—'} | {row['total']} | {row['candidates']} |"
                  for row in coverage]

    for note in result.notes:
        lines += ["", f"> {note}"]

    lines += ["", "---", "",
              "Кандидат — предположение. Координатой он становится только после "
              "подтверждения человеком, и тогда её источник — `inferred-track`, "
              "отличный и от показаний приёмника, и от ручной привязки.",
              "", "Кадры, снятые до появления треков (август 2011), кандидатов не "
              "получают вовсе: для них существует только ручная привязка события.",
              "", "Отчёт содержит реальные пути и в Git не попадает."]
    return write_lines(config, f"geo-candidates-{result.run_id:04d}.md", lines)
