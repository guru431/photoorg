"""Оркестрация сканирования: обход, метаданные, запись в БД.

Один писатель — этот процесс; воркеры только читают сеть и возвращают
результаты. Прогресс сохраняется небольшими транзакциями, поэтому прерывание
не отбрасывает работу к началу.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from queue import SimpleQueue

from .. import db, errors as err, paths, review
from .. import logging as applog
from ..config import Config
from ..metadata import ExifTool, ExifToolTimeout, chunks, normalize
from ..metadata.normalize import mtime_to_iso
from .content import ChangedDuringRead, probe, unchanged
from .walk import STATE_CLOUD_PLACEHOLDER, STATE_SKIPPED_REPARSE, \
    STATE_SKIPPED_SERVICE, Walker

STATE_NEW = "new"
STATE_INDEXED = "indexed"
STATE_MISSING = "missing"
STATE_CHANGED = "changed"
STATE_DELETED = "deleted"
STATE_ERROR = "error"
STATE_UNSUPPORTED = "unsupported"

# Файл, отсутствующий в трёх последовательных прогонах при доступном корне,
# считается удалённым; история при этом не стирается (раздел 2 плана).
MISSING_STREAK_TO_DELETE = 3

# Предохранитель: столько подряд идущих сетевых ошибок останавливают run вместо
# того, чтобы проставить тысячам файлов постоянный статус.
NETWORK_ERROR_LIMIT = 20
NETWORK_RETRY_DELAYS = (1, 2, 4, 8, 16)

BLOCK_SIZE = 600
EXIFTOOL_BATCH = 150

SUPPORTED_SIGNATURES = {"JPEG"}

log = applog.get("scan")


class NetworkPaused(Exception):
    """Корень недоступен: run остановлен, остаток подхватит следующий scan."""


class _RootUnavailable(Exception):
    """Пора ждать возвращения шары — но не здесь.

    Сигнал изнутри транзакции наружу: сам сигнал ничего не ждёт, потому что
    поднимается он под `BEGIN IMMEDIATE`, а ждать под замком записи базы нельзя.
    """


@dataclass
class Counters:
    seen: int = 0
    unchanged: int = 0
    new: int = 0
    changed: int = 0
    indexed: int = 0
    unsupported: int = 0
    missing: int = 0
    deleted: int = 0
    errors: int = 0
    skipped_service: int = 0
    skipped_reparse: int = 0
    cloud_placeholder: int = 0
    pending_after_pause: int = 0
    #: Файлы, чьё имя отличается от уже увиденного только регистром. В индекс
    #: они не идут: строка каталога у них была бы общая.
    case_collisions: int = 0
    exiftool_restarts: int = 0
    exiftool_timeouts: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return {key: value for key, value in self.__dict__.items()}


@dataclass
class ScanResult:
    run_id: int
    status: str
    counters: Counters
    access_errors: list = field(default_factory=list)


class ExifToolPool:
    """Несколько долгоживущих процессов ExifTool.

    Замер 2026-08-03: один процесс — 39 мс на файл, четыре — 6 мс. Узкое место
    не CPU, а ожидание сетевых ответов, поэтому процессов больше, чем ядер, не
    нужно, но один процесс недогружает канал в разы.
    """

    def __init__(self, executable, size: int = 4, timeout: float = 60.0) -> None:
        self.tools = [ExifTool(executable, timeout=timeout) for _ in range(max(1, size))]
        self._available: SimpleQueue[ExifTool] = SimpleQueue()
        for tool in self.tools:
            self._available.put(tool)
        self.pool = ThreadPoolExecutor(max_workers=len(self.tools))

    def __enter__(self) -> "ExifToolPool":
        attempted = []
        try:
            for tool in self.tools:
                # start() может успеть создать процесс до отказа потока чтения.
                attempted.append(tool)
                tool.start()
        except BaseException as exc:
            self.pool.shutdown(wait=True)
            for tool in reversed(attempted):
                try:
                    tool.stop()
                except Exception as cleanup_error:
                    exc.add_note(f"Не удалось остановить ExifTool: {cleanup_error}")
            raise
        return self

    def __exit__(self, *exc_info) -> None:
        self.pool.shutdown(wait=True)
        for tool in self.tools:
            tool.stop()

    @property
    def restarts(self) -> int:
        return sum(tool.stats.restarts for tool in self.tools)

    @property
    def timeouts(self) -> int:
        return sum(tool.stats.timeouts for tool in self.tools)

    def read(self, paths_list: list[str], *, tags: tuple[str, ...] = (),
             duplicates: bool = False) -> tuple[dict[str, dict], list[str]]:
        """Метаданные для списка путей.

        Возвращает (записи по нормализованному пути, пути с таймаутом). Пачка,
        не ответившая за таймаут, не теряется: её файлы возвращаются отдельно и
        повторяются поштучно вызывающей стороной.
        """
        batches = list(chunks(paths_list, EXIFTOOL_BATCH))

        def work(batch):
            # Поток берёт освободившийся процесс. Совпадение номера пачки
            # не гарантирует, что предыдущий обмен с ним уже закончился.
            tool = self._available.get()
            try:
                return batch, tool.read_batch(batch, tags=tags,
                                              duplicates=duplicates), None
            except ExifToolTimeout as exc:
                return batch, [], exc
            except Exception as exc:  # noqa: BLE001 — пачка не должна ронять run
                return batch, [], exc
            finally:
                self._available.put(tool)

        records: dict[str, dict] = {}
        failed: list[str] = []
        for batch, result, error in self.pool.map(work, batches):
            if error is not None:
                failed.extend(batch)
                continue
            for record in result:
                source = record.get("SourceFile")
                if source:
                    records[paths.path_key(source)] = record

        if failed:
            # Пачка не должна пропадать целиком из-за одного зависшего файла:
            # повторяем поштучно, и без метаданных остаётся только виновник.
            retried = list(self.pool.map(work, ([path] for path in failed)))
            failed = []
            for batch, result, error in retried:
                if error is not None:
                    failed.extend(batch)
                    continue
                for record in result:
                    source = record.get("SourceFile")
                    if source:
                        records[paths.path_key(source)] = record

        return records, failed


def utcnow() -> str:
    return datetime.now(tz=timezone.utc).isoformat(timespec="seconds")


# --- работа с БД ------------------------------------------------------------

def check_new_archive_root(conn, archive: str) -> None:
    rebound = conn.execute(
        "SELECT a.unc_path FROM audit_log l JOIN archive_roots a ON a.id=l.object_id "
        "WHERE l.action='archive-rebind' AND l.object_type='archive-root' "
        "AND l.old_value=? ORDER BY l.id DESC LIMIT 1", (archive,)).fetchone()
    if rebound is not None:
        raise RuntimeError("Каталог уже перепривязан. Проверьте [archive].path "
                           f"и укажите {rebound['unc_path']}.")


def archive_root_id(conn, config: Config) -> int:
    archive = config.archive.path
    row = conn.execute("SELECT id, volume_serial, volume_label, host "
                       "FROM archive_roots WHERE unc_path = ?", (archive,)).fetchone()
    volume = paths.volume_id(archive)
    if volume.get("filesystem") == "autofs":
        raise RuntimeError(f"Automount ещё не подключил файловую систему архива {archive}.")
    if row is None:
        check_new_archive_root(conn, archive)
        cursor = conn.execute(
            "INSERT INTO archive_roots (unc_path, host, volume_serial, volume_label, "
            "filesystem, read_only, created_at, last_seen_at) VALUES (?,?,?,?,?,1,?,?)",
            (archive, paths.host_of(archive), volume["serial"], volume["label"],
             volume["filesystem"], utcnow(), utcnow()),
        )
        return int(cursor.lastrowid)

    stored = {"serial": row["volume_serial"], "label": row["volume_label"]}
    if not paths.same_source(stored, volume):
        raise RuntimeError(
            f"Источник архива изменился: в индексе том {row['volume_serial']} "
            f"({row['volume_label']}), сейчас {volume['serial']} "
            f"({volume['label']}). На машине несколько шар с одинаковым именем "
            "— сканирование прекращено, чтобы индекс не привязался к чужому "
            "источнику."
        )
    # Признаки тома переписываются на каждом прогоне. На POSIX `st_dev` ядро
    # выдаёт заново при монтировании, и хранить прежнее число значило бы копить
    # заведомо устаревшую величину; заодно записи, сделанные до появления
    # устройства монтирования, получают его здесь (FINDINGS, 2026-08-09).
    conn.execute("UPDATE archive_roots SET last_seen_at = ?, volume_serial = ?, "
                 "volume_label = ?, filesystem = ? WHERE id = ?",
                 (utcnow(), volume["serial"], volume["label"],
                  volume["filesystem"], row["id"]))
    return int(row["id"])


def open_run(conn, config: Config, root_id: int, mode: str, *, restart: bool) -> tuple[int, bool]:
    """Возвращает (run_id, продолжение_прежнего).

    Прогон продолжается только тем же кодом, которым начат. Версия сравнивается
    строкой `app_version`, и с 2026-08-12 она несёт отпечаток Git: прежняя
    статичная `0.1.0` совпадала у любых двух коммитов, поэтому после kill,
    выката и обычного `scan` часть файлов оставалась результатом старого кода,
    а остальные считал новый — под одним run_id и с одинаковым паспортом
    (FINDINGS, 2026-08-12). Несовпадение не отказ: прежний прогон честно
    закрывается как прерванный, и начинается новый.
    """
    from .. import __version__  # noqa: PLC0415 — отпечаток кода этого процесса

    row = conn.execute(
        "SELECT id, app_version FROM scan_runs WHERE archive_root_id = ? AND mode = ? "
        "AND status = 'running' ORDER BY id DESC LIMIT 1",
        (root_id, mode),
    ).fetchone()

    changed_code = row is not None and row["app_version"] != __version__
    if row is not None and not restart and not changed_code:
        return int(row["id"]), True

    if row is not None and (restart or changed_code):
        if changed_code:
            applog.event(log, logging.WARNING, "previous scan run built from another commit",
                         run_id=int(row["id"]), was=row["app_version"],
                         now=__version__)
        conn.execute("UPDATE scan_runs SET status = 'interrupted', finished_at = ? "
                     "WHERE id = ?", (utcnow(), row["id"]))

    cursor = conn.execute(
        "INSERT INTO scan_runs (archive_root_id, mode, app_version, host, pid, "
        "started_at, status) VALUES (?,?,?,?,?,?, 'running')",
        # Имя машины — тем же способом, что в `locking` и в журнале CLI:
        # `COMPUTERNAME` есть только на Windows, и на рабочем сервере колонка
        # `host` всегда оставалась пустой (FINDINGS, 2026-09-19).
        (root_id, mode, __version__, socket.gethostname(), os.getpid(),
         utcnow()),
    )
    return int(cursor.lastrowid), False


def known_files(conn, root_id: int) -> dict[str, dict]:
    # `has_metadata` — ответил ли ExifTool на этот файл хоть раз: без ответа файл
    # остаётся `indexed`, но строки в `media_metadata` у него нет, и пропускать
    # его как неизменившийся нельзя (см. условие пропуска в `Scanner.run`).
    rows = conn.execute(
        "SELECT id, rel_path_key, size, mtime_ns, state, last_scan_run_id, "
        "missing_streak, quick_key, "
        "EXISTS (SELECT 1 FROM media_metadata m WHERE m.media_id = media_files.id) "
        "AS has_metadata FROM media_files WHERE archive_root_id = ?",
        (root_id,),
    )
    return {row["rel_path_key"]: dict(row) for row in rows}


def record_error(conn, *, media_id, run_id, rel_path, stage, classified):
    # У этапов есть id файла, а обход может встретить ошибку до появления id.
    # Для обхода путь различает ошибки только в пределах корня прогона.
    if run_id is None:
        scope, params = "media_id = ?", (media_id,)
    else:
        scope = ("rel_path = ? AND scan_run_id IN (SELECT id FROM scan_runs "
                 "WHERE archive_root_id = (SELECT archive_root_id FROM scan_runs WHERE id = ?))")
        params = (rel_path, run_id)
    row = conn.execute(
        "SELECT id FROM file_errors WHERE " + scope + " AND stage = ? "
        "AND category = ? AND resolved_at IS NULL",
        (*params, stage, classified.category),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO file_errors (media_id, scan_run_id, rel_path, stage, "
            "category, transient, os_error_code, message, attempts, first_seen_at, "
            "last_seen_at) VALUES (?,?,?,?,?,?,?,?,1,?,?)",
            (media_id, run_id, rel_path, stage, classified.category,
             int(classified.transient), classified.os_error_code,
             classified.message, utcnow(), utcnow()),
        )
    else:
        conn.execute(
            "UPDATE file_errors SET attempts = attempts + 1, last_seen_at = ?, "
            "message = ?, transient = ?, os_error_code = ?, rel_path = ?, "
            "scan_run_id = ?, media_id = COALESCE(?, media_id) WHERE id = ?",
            (utcnow(), classified.message, int(classified.transient), classified.os_error_code,
             rel_path, run_id, media_id, row["id"]),
        )


def resolve_errors(conn, media_id: int, root_id: int, rel_path: str) -> None:
    conn.execute(
        "UPDATE file_errors SET resolved_at = ? WHERE resolved_at IS NULL "
        "AND (media_id = ? OR (media_id IS NULL "
        "AND rel_path = ? AND scan_run_id IN (SELECT id FROM scan_runs WHERE archive_root_id = ?)))",
        (utcnow(), media_id, rel_path, root_id))


#: Источники координат, которые принадлежат человеку, а не файлу. Их смена байтов
#: оригинала не отменяет: `manual` — решение, `inferred-track` — вывод этапа 7б по
#: треку. Остальные (`exif`, `legacy-manual`) прочитаны из самого файла и вместе с
#: ним устарели. Тот же список, по которому решает и сам этап (`geo/runner.py`).
GEO_SOURCES_FROM_FILE = ("exif", "legacy-manual")


def invalidate_derivatives(conn, media_id: int, *, previews_root=None) -> None:
    """Снимает все машинные производные файла: содержимое у него уже другое.

    Смена `quick_key` означает, что под тем же именем лежит другой файл. Раньше
    сканер очищал только контрольную сумму и перцептивный хеш, а миниатюра,
    превью, оценка резкости, лица и координаты оставались от прежнего
    содержимого — и оставались **навсегда**: каждый следующий этап сверяет
    наличие результата и версию алгоритма, но не поколение исходника. Веб
    показывал бы старое изображение и старые лица поверх новых байтов, а решение
    о корзине принималось бы по превью уже другого файла (FINDINGS, 2026-08-12).

    Ручное не трогается: подтверждения лиц держатся за геометрию рамки и
    переживают пересчёт сами, ручные координаты и координаты по треку
    принадлежат человеку и этапу 7б.

    Вырезки лиц и миниатюра не удаляются здесь с диска — они уходят в очередь
    `cache_deletions` той же транзакцией: удаление файла внутри транзакции,
    которая может откатиться, необратимо.
    """
    from ..media import cache  # noqa: PLC0415 — сканер не знает про раскладку кэша

    row = conn.execute("SELECT cache_key FROM media_derivatives WHERE media_id = ?",
                       (media_id,)).fetchone()
    if row and row["cache_key"]:
        cache.enqueue_deletion(conn, cache.KIND_THUMBNAILS, row["cache_key"],
                               reason="rescan")
        if previews_root:
            cache.enqueue_deletion(conn, cache.KIND_PREVIEWS,
                                   cache.preview_deletion_key(previews_root, row["cache_key"]),
                                   reason="rescan")
    for crop in conn.execute("SELECT crop_key FROM face_detections WHERE media_id = ? "
                             "AND crop_key IS NOT NULL", (media_id,)):
        cache.enqueue_deletion(conn, cache.KIND_FACE_CROPS, crop["crop_key"],
                               reason="rescan")

    conn.execute("DELETE FROM media_derivatives WHERE media_id = ?", (media_id,))
    conn.execute("DELETE FROM quality_results WHERE media_id = ?", (media_id,))
    conn.execute("DELETE FROM quality_face_results WHERE media_id = ?", (media_id,))
    conn.execute("DELETE FROM face_detections WHERE media_id = ?", (media_id,))
    conn.execute("UPDATE geo_candidates SET date_stale = 1 WHERE media_id = ?", (media_id,))
    marks = ",".join("?" * len(GEO_SOURCES_FROM_FILE))
    conn.execute(f"DELETE FROM geo_points WHERE media_id = ? AND source IN ({marks})",
                 (media_id, *GEO_SOURCES_FROM_FILE))
    # Метаданные прочитаны из прежних байтов так же, как координаты `exif`. Пока
    # строка жила, сбой ExifTool на новом содержимом оставлял файлу старые дату,
    # камеру и GPS, а правило пропуска («строка метаданных есть, размер и время
    # совпадают») не давало перечитать его уже никогда (ревью 2026-10-25). Без
    # строки файл попадает под то же правило, что и не прочитанный ни разу.
    # Ручная коррекция даты живёт в своей таблице и здесь не задевается.
    previous = _effective_date(conn, media_id)
    conn.execute("DELETE FROM media_metadata WHERE media_id = ?", (media_id,))
    _refresh_date(conn, media_id, previous)
    # `stale`, а не удаление строки: очередь этапа обязана снова взять файл, но
    # число попыток и история задания остаются видимыми.
    conn.execute("UPDATE job_results SET status = 'stale' WHERE media_id = ? "
                 "AND status = 'succeeded'", (media_id,))


def upsert_media(conn, root_id: int, run_id: int, rel_path: str, *, state: str,
                 size: int, mtime_ns: int, quick_key=None, signature=None,
                 identity=None, previews_root=None) -> int:
    key = rel_path.lower()
    row = conn.execute(
        "SELECT id, quick_key FROM media_files WHERE archive_root_id = ? "
        "AND rel_path_key = ?", (root_id, key),
    ).fetchone()
    now = utcnow()
    if row is None:
        cursor = conn.execute(
            "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
            "mtime_ns, state, format, quick_key, file_identity, "
            "first_seen_at, last_seen_at, last_scan_run_id, missing_streak) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0)",
            (root_id, rel_path, key, size, mtime_ns, state, signature, quick_key,
             identity, now, now, run_id),
        )
        return int(cursor.lastrowid)

    if quick_key is not None and row["quick_key"] != quick_key:
        # Содержимое изменилось — прежние контрольная сумма и перцептивный хеш
        # относятся к другому файлу. Оставить их значит молча собрать группу
        # дубликатов по устаревшим признакам. То же и со всем остальным, что
        # посчитано по прежним байтам.
        conn.execute(
            "UPDATE media_files SET content_hash = NULL, content_hash_algo = NULL, "
            "content_hash_at = NULL, phash = NULL, phash_algo = NULL "
            "WHERE id = ?", (row["id"],))
        invalidate_derivatives(conn, row["id"], previews_root=previews_root)

    conn.execute(
        "UPDATE media_files SET rel_path = ?, size = ?, mtime_ns = ?, state = ?, "
        "format = COALESCE(?, format), quick_key = COALESCE(?, quick_key), "
        "file_identity = COALESCE(?, file_identity), last_seen_at = ?, "
        "last_scan_run_id = ?, missing_streak = 0 WHERE id = ?",
        (rel_path, size, mtime_ns, state, signature, quick_key, identity, now,
         run_id, row["id"]),
    )
    return int(row["id"])


def _effective_date(conn, media_id: int) -> str | None:
    # Представление даёт строку на каждый media_files.id, в том числе до записи даты.
    return conn.execute("SELECT effective_at FROM media_effective_dates WHERE media_id = ?",
                        (media_id,)).fetchone()[0]


def _refresh_date(conn, media_id: int, previous: str | None) -> None:
    # У первого сканирования обычно нет материализованной даты и коррекций.
    # В остальных случаях пересчёт учитывает решения кадра и папки.
    if conn.execute(
        "SELECT 1 FROM media_dates WHERE media_id = ? UNION ALL "
        "SELECT 1 FROM date_overrides WHERE revoked_at IS NULL LIMIT 1", (media_id,)
    ).fetchone():
        review.recompute(conn, [media_id])
    if _effective_date(conn, media_id) != previous:
        review.invalidate_by_date(conn, [media_id])


def write_metadata(conn, media_id: int, run_id: int, values) -> None:
    previous = _effective_date(conn, media_id)
    conn.execute(
        "INSERT INTO media_metadata (media_id, scan_run_id, mime_type, width, height, "
        "orientation, camera_make, camera_model, lens, iso, exposure_time, f_number, "
        "focal_length, datetime_original, datetime_source, datetime_confidence, "
        "timezone_offset, gps_latitude, gps_longitude, gps_altitude, "
        "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(media_id) DO UPDATE SET "
        "scan_run_id=excluded.scan_run_id, mime_type=excluded.mime_type, "
        "width=excluded.width, height=excluded.height, "
        "orientation=excluded.orientation, camera_make=excluded.camera_make, "
        "camera_model=excluded.camera_model, lens=excluded.lens, iso=excluded.iso, "
        "exposure_time=excluded.exposure_time, f_number=excluded.f_number, "
        "focal_length=excluded.focal_length, "
        "datetime_original=excluded.datetime_original, "
        "datetime_source=excluded.datetime_source, "
        "datetime_confidence=excluded.datetime_confidence, "
        "timezone_offset=excluded.timezone_offset, "
        "gps_latitude=excluded.gps_latitude, gps_longitude=excluded.gps_longitude, "
        "gps_altitude=excluded.gps_altitude, "
        "updated_at=excluded.updated_at",
        (media_id, run_id, values.mime_type, values.width, values.height,
         values.orientation, values.camera_make, values.camera_model, values.lens,
         values.iso, values.exposure_time, values.f_number, values.focal_length,
         values.datetime_original, values.datetime_source, values.datetime_confidence,
         values.timezone_offset, values.gps_latitude, values.gps_longitude,
         values.gps_altitude, utcnow()),
    )
    _refresh_date(conn, media_id, previous)


# --- сканирование -----------------------------------------------------------

class Scanner:
    def __init__(self, config: Config, conn, *, progress=None) -> None:
        self.config = config
        self.conn = conn
        self.progress = progress
        self.counters = Counters()
        self.network_error_streak = 0

    # -- вспомогательное ----------------------------------------------------

    def _check_root_available(self) -> bool:
        try:
            os.scandir(paths.extended(self.config.archive.path)).close()
            return True
        except OSError:
            return False

    def _network_guard(self, classified) -> None:
        """Предохранитель: обрыв SMB не должен превращаться в массовый брак.

        Здесь только счёт. Ожидание вынесено в `_wait_for_root`, потому что
        вызывают эту проверку изнутри `BEGIN IMMEDIATE`: пауза до 31 секунды
        шла прямо отсюда и всё это время держала замок записи каталога — веб и
        соседние этапы ловили занятость базы на каждой серии сетевых ошибок
        (FINDINGS, 2026-09-19).
        """
        # Признак берётся из самой классификации, а не сличением кода с таблицей
        # Windows: на debian обрыв CIFS приходит с errno и без winerror, и такая
        # проверка не срабатывала ни разу — предохранитель на рабочем контуре
        # был мёртв (FINDINGS, 2026-09-20).
        if not classified.network:
            self.network_error_streak = 0
            return

        self.network_error_streak += 1
        if self.network_error_streak >= NETWORK_ERROR_LIMIT:
            raise _RootUnavailable

    def _wait_for_root(self) -> None:
        """Ждёт возвращения корня. Вызывается только вне транзакции."""
        applog.event(log, logging.WARNING, "network errors in a row, pausing",
                     streak=self.network_error_streak)
        for delay in NETWORK_RETRY_DELAYS:
            time.sleep(delay)
            if self._check_root_available():
                self.network_error_streak = 0
                applog.event(log, logging.INFO, "archive root is back")
                return
        raise NetworkPaused(
            f"{self.network_error_streak} сетевых ошибок подряд, корень архива "
            "не восстановился — run остановлен"
        )

    # -- основной проход -----------------------------------------------------

    def run(self, *, mode: str = "metadata-only", restart: bool = False,
            only: list[str] | None = None) -> ScanResult:
        config = self.config
        conn = self.conn
        started = time.perf_counter()

        root_id = archive_root_id(conn, config)
        run_id, resumed = open_run(conn, config, root_id, mode, restart=restart)
        conn.commit()

        applog.event(log, logging.INFO, "scan started", run_id=run_id, mode=mode,
                     resumed=resumed, root_id=root_id)

        walker = Walker(config.archive.path,
                        exclude_dirs=config.archive.exclude_dirs,
                        exclude_globs=config.archive.exclude_globs)

        # Исходно «failed», а не «completed»: в `finally` пишется тот статус,
        # какой есть на момент выхода, и заранее выставленный успех означал, что
        # любое неучтённое исключение (скажем, sqlite3.DatabaseError на
        # повреждённой базе) закрывало прогон как удачный. Следующий запуск
        # честно продолжал его как свой, и под одним run_id смешивались две
        # половины обхода — ровно то, от чего бережёт `open_run` (FINDINGS,
        # 2026-09-20).
        #
        # Защищённый блок начинается сразу за строкой прогона, а не после
        # обхода: `known_files` и обход стояли снаружи, и отказ в них оставлял
        # прогон `running` без `finished_at` — идущим, хотя его никто не вёл
        # (FINDINGS, 2026-09-26).
        status = "failed"
        try:
            from ..media import cache  # noqa: PLC0415

            # Незавершённое удаление превью повторяется и на проходе без
            # изменившихся кадров, когда этап не создаст ни одного блока.
            cache.sweep_deletions(conn, config.storage.cache, previews_root=config.storage.previews)
            known = known_files(conn, root_id)

            to_process: list[tuple[str, int, int]] = []
            seen_keys: set[str] = set()
            seen_paths: dict[str, str] = {}
            only_keys = {path.lower() for path in only} if only else None
            pending_writes = []

            def flush_walk() -> None:
                if not pending_writes:
                    return
                with conn:
                    for write in pending_writes:
                        write()
                pending_writes.clear()

            # Ключ строки каталога регистр не различает (`rel_path_key`), и на
            # файловой системе, которая различает, два имени сходятся в одну
            # строку: второй файл занял бы её у первого вместе с метаданными,
            # эмбеддингами и подтверждениями лиц — молча и необратимо.
            #
            # Защита включена всегда, без предварительной пробы файловой
            # системы. Проба (`paths.case_sensitive`) отвечает `None`, когда
            # узнать нечем — пустой корень, имена без букв, отказ доступа, — и
            # условие «только при точном True» превращало незнание в отключённую
            # защиту на архиве, где регистр как раз значим. Обратной цены у
            # безусловной проверки нет: на регистронезависимой файловой системе
            # обход не вернёт обе записи, и ветка просто не срабатывает.

            for entry in walker:
                if len(pending_writes) >= BLOCK_SIZE:
                    flush_walk()
                key = entry.rel_path.lower()
                if key in seen_keys and seen_paths.get(key) != entry.rel_path:
                    self.counters.case_collisions += 1
                    self.counters.errors += 1
                    pending_writes.append(partial(record_error,
                        conn, media_id=None, run_id=run_id, rel_path=entry.rel_path,
                        stage="walk",
                        classified=err.Classified(
                            err.CASE_COLLISION, False, None,
                            f"имя отличается от {seen_paths.get(key)!r} только "
                            "регистром; строка каталога у них общая, и в индекс "
                            "взят первый. Переименуйте один из файлов")))
                    continue
                seen_keys.add(key)
                seen_paths[key] = entry.rel_path

                if entry.kind == STATE_SKIPPED_SERVICE:
                    self.counters.skipped_service += 1
                    continue
                if entry.kind == STATE_SKIPPED_REPARSE:
                    self.counters.skipped_reparse += 1
                    pending_writes.append(partial(
                        upsert_media, conn, root_id, run_id, entry.rel_path,
                        state=STATE_SKIPPED_REPARSE, size=entry.size, mtime_ns=entry.mtime_ns))
                    continue
                if entry.kind == STATE_CLOUD_PLACEHOLDER:
                    self.counters.cloud_placeholder += 1
                    pending_writes.append(partial(
                        upsert_media, conn, root_id, run_id, entry.rel_path,
                        state=STATE_CLOUD_PLACEHOLDER, size=entry.size, mtime_ns=entry.mtime_ns))
                    continue

                self.counters.seen += 1
                if only_keys is not None and key not in only_keys:
                    continue

                previous = known.get(key)
                if previous is None:
                    self.counters.new += 1
                    to_process.append((entry.rel_path, entry.size, entry.mtime_ns))
                    continue

                same_content = unchanged(entry.size, entry.mtime_ns, previous["size"],
                                         previous["mtime_ns"])
                already_done_in_this_run = (same_content and resumed
                                            and previous["last_scan_run_id"] == run_id
                                            and (previous["state"] == STATE_UNSUPPORTED
                                                 or (previous["state"] == STATE_INDEXED
                                                     and previous["has_metadata"])))
                if already_done_in_this_run:
                    self.counters.unchanged += 1
                    continue

                # Файл без строки метаданных неизменившимся не считается:
                # ExifTool не ответил на него (таймаут, отказ), файл всё равно
                # записан `indexed`, и без этого условия его не перечитывал ни
                # следующий прогон, ни `errors retry`, который идёт через это же
                # место. Дата у кадра не появлялась никогда, а временная ошибка
                # висела открытой (FINDINGS, 2026-09-26). Проверка здесь, а не
                # другим состоянием файла: кадр читаем, и этапы после скана
                # обязаны его видеть; к тому же так лечатся и строки, оставленные
                # прежними прогонами.
                if same_content and previous["state"] == STATE_INDEXED \
                        and previous["has_metadata"] and mode != "rehash":
                    self.counters.unchanged += 1
                    pending_writes.append(partial(
                        conn.execute, "UPDATE media_files SET last_seen_at = ?, "
                        "last_scan_run_id = ?, missing_streak = 0 WHERE id = ?",
                        (utcnow(), run_id, previous["id"])))
                    continue

                if previous["state"] == STATE_INDEXED:
                    self.counters.changed += 1
                to_process.append((entry.rel_path, entry.size, entry.mtime_ns))

            flush_walk()

            for rel_dir, exc in walker.stats.access_errors:
                classified = err.classify(exc)
                record_error(conn, media_id=None, run_id=run_id, rel_path=rel_dir,
                             stage="walk", classified=classified)
                self.counters.errors += 1
            conn.commit()

            self._process(walker, root_id, run_id, to_process)
            complete = self._mark_missing(
                root_id, run_id, known, seen_keys, only_keys,
                unreadable=[rel for rel, _ in walker.stats.access_errors])
            status = "incomplete" if not complete or walker.stats.access_errors else "completed"
        except NetworkPaused as exc:
            status = "paused-network"
            applog.event(log, logging.ERROR, "scan paused", run_id=run_id,
                         reason=str(exc), pending_after_pause=self.counters.pending_after_pause)
        except KeyboardInterrupt:
            status = "interrupted"
            raise
        finally:
            self.counters.seconds = round(time.perf_counter() - started, 1)
            conn.execute(
                "UPDATE scan_runs SET status = ?, finished_at = ?, counters_json = ? "
                "WHERE id = ?",
                (status, utcnow(), json.dumps(self.counters.as_dict(),
                                              ensure_ascii=False), run_id),
            )
            conn.commit()
            db.checkpoint(conn)

        applog.event(log, logging.INFO, "scan finished", run_id=run_id, status=status,
                     **self.counters.as_dict())
        return ScanResult(run_id=run_id, status=status, counters=self.counters,
                          access_errors=walker.stats.access_errors)

    # -- обработка блоков ----------------------------------------------------

    def _process(self, walker: Walker, root_id: int, run_id: int,
                 items: list[tuple[str, int, int]]) -> None:
        if not items:
            return

        total = len(items)
        done = 0
        io_workers = self.config.processing.io_workers
        pool_size = max(1, min(4, io_workers))

        with ExifToolPool(self.config.exiftool_path, size=pool_size) as tools, \
                ThreadPoolExecutor(max_workers=io_workers) as io_pool:
            for block in chunks(items, BLOCK_SIZE):
                probes = self._probe_block(walker, io_pool, block)
                readable = [rel for rel, result in probes.items()
                            if not isinstance(result, Exception)
                            and result.signature in SUPPORTED_SIGNATURES]
                records, failed = tools.read(
                    [walker.plain(rel) for rel in readable])

                metadata_errors = self._metadata_errors(walker, io_pool, readable,
                                                        records, failed)
                self._write_block(walker, root_id, run_id, block, probes, records,
                                  metadata_errors)
                done += len(block)
                if self.progress:
                    self.progress(done, total)

            self.counters.exiftool_restarts = tools.restarts
            self.counters.exiftool_timeouts = tools.timeouts

    def _probe_block(self, walker: Walker, io_pool: ThreadPoolExecutor,
                     block) -> dict[str, object]:
        def work(item):
            rel_path, _, _ = item
            try:
                return rel_path, probe(walker.absolute(rel_path))
            except Exception as exc:  # noqa: BLE001 — ошибка одного файла не рушит блок
                return rel_path, exc

        return dict(io_pool.map(work, block))

    @staticmethod
    def _metadata_errors(walker: Walker, io_pool: ThreadPoolExecutor,
                         readable: list[str], records: dict,
                         failed: list[str]) -> dict[str, err.Classified]:
        timeout_keys = {paths.path_key(path) for path in failed}
        suspect = []
        for rel_path in readable:
            key = paths.path_key(walker.plain(rel_path))
            record = records.get(key)
            if record is None:
                category = err.METADATA_TIMEOUT if key in timeout_keys else err.METADATA_ERROR
                message = "ExifTool не вернул запись для файла"
            else:
                message = record.get("ExifTool:Error") or record.get("Error")
                if not message:
                    continue
                category = err.METADATA_ERROR
            suspect.append((rel_path, key, err.Classified(
                category, err.is_transient(category), None, str(message))))

        def recheck(item):
            rel_path, key, metadata_error = item
            # ExifTool не сообщает код ОС для отдельного файла. Перепроверяем
            # доступ к файлу до транзакции: таймаут процесса сам по себе ещё
            # не означает обрыв связи с архивом.
            try:
                with open(walker.absolute(rel_path), "rb") as handle:
                    handle.read(1)
            except OSError as exc:
                classified = err.classify(exc)
                if classified.network:
                    return key, classified
            return key, metadata_error

        return dict(io_pool.map(recheck, suspect))

    def _write_block(self, walker: Walker, root_id: int, run_id: int, block,
                     probes: dict, records: dict, metadata_errors: dict) -> None:
        """Пачка одной транзакцией, а пауза на пропавшую шару — между ними.

        Пачка делится ровно там, где предохранитель просит паузу: обработанная
        часть коммитится, ожидание идёт без замка, и остаток дописывается той же
        процедурой. Так остаток не теряется, а транзакция не живёт полминуты.
        """
        # Производные изменившихся файлов удаляются с диска только после
        # коммита: до него транзакция ещё может откатиться, а удаление файла —
        # нет. Неудача остаётся строкой очереди и будет повторена.
        from ..media import cache  # noqa: PLC0415

        pending = list(block)
        while True:
            pending = self._write_part(walker, root_id, run_id, pending, probes,
                                       records, metadata_errors)
            cache.sweep_deletions(self.conn, self.config.storage.cache,
                                  previews_root=self.config.storage.previews)
            # Условие паузы — взведённый счётчик, а не непустой остаток: просьба
            # на последнем файле пачки оставляет остаток пустым, но ждать всё
            # равно надо. `_wait_for_root` либо снимет счётчик, либо остановит run.
            if self.network_error_streak >= NETWORK_ERROR_LIMIT:
                try:
                    self._wait_for_root()
                except NetworkPaused:
                    self.counters.pending_after_pause = len(pending)
                    raise
            if not pending:
                return

    def _write_part(self, walker: Walker, root_id: int, run_id: int, items,
                    probes: dict, records: dict, metadata_errors: dict) -> list:
        """Пишет пачку до первой просьбы о паузе. Возвращает необработанный остаток."""
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            for position, item in enumerate(items):
                # Ошибка обработки одного файла не должна откатывать весь блок:
                # 600 успешно прочитанных файлов дороже одной проблемной записи.
                #
                # Отдельный SAVEPOINT на файл — условие этого обещания, а не
                # украшение. `_write_one` выполняет несколько записей подряд
                # (строка файла, снятие производных, метаданные), и отказ на
                # середине оставлял уже выполненные в транзакции: файл
                # коммитился как `indexed` без строки в `media_metadata`, а
                # следующий прогон пропускал его как неизменившийся — дата у
                # него не появлялась уже никогда (FINDINGS, 2026-09-20).
                conn.execute("SAVEPOINT file")
                try:
                    self._write_one(conn, walker, root_id, run_id, item, probes,
                                    records, metadata_errors)
                except _RootUnavailable:
                    # Строка ошибки этого файла уже записана и нужна: отпускаем
                    # точку, а не откатываемся к ней.
                    conn.execute("RELEASE SAVEPOINT file")
                    conn.commit()   # сохранить уже обработанную часть блока
                    return items[position + 1:]
                except Exception as exc:  # noqa: BLE001
                    conn.execute("ROLLBACK TO SAVEPOINT file")
                    conn.execute("RELEASE SAVEPOINT file")
                    classified = err.classify(exc)
                    record_error(conn, media_id=None, run_id=run_id,
                                 rel_path=item[0], stage="scan", classified=classified)
                    self.counters.errors += 1
                else:
                    conn.execute("RELEASE SAVEPOINT file")
            conn.commit()
        except BaseException:
            # Не `Exception`: Ctrl+C внутри `_write_one` шёл мимо отката, а
            # `finally` в `run()` коммитил пачку вместе со статусом прогона — с
            # файлом, записанным наполовину. У изменившегося файла это новые
            # размер, время и `quick_key` при прежней строке метаданных: правило
            # «без строки метаданных неизменившимся не считается» его не ловит,
            # строка-то есть, и следующий прогон оставлял новым байтам старые
            # дату и координаты. Откат целой пачки возвращает и очередь
            # `cache_deletions` — намерение живёт в той же транзакции, а файлы
            # кэша до коммита никто не трогал.
            conn.rollback()
            raise
        return []

    def _write_one(self, conn, walker: Walker, root_id: int, run_id: int, item,
                   probes: dict, records: dict, metadata_errors: dict) -> None:
        rel_path, size, mtime_ns = item
        result = probes.get(rel_path)

        if isinstance(result, ChangedDuringRead):
            # Архив синхронизируется в фоне: файл изменился во время чтения.
            # Это повтор, а не повреждение.
            classified = err.Classified(err.CHANGED_DURING_READ, True, None,
                                        str(result))
            media_id = upsert_media(conn, root_id, run_id, rel_path,
                                    state=STATE_ERROR, size=size, mtime_ns=mtime_ns)
            record_error(conn, media_id=media_id, run_id=run_id, rel_path=rel_path,
                         stage="scan", classified=classified)
            self.counters.errors += 1
            self._network_guard(classified)
            return

        if isinstance(result, Exception):
            classified = err.classify(result)
            media_id = upsert_media(conn, root_id, run_id, rel_path,
                                    state=STATE_ERROR, size=size, mtime_ns=mtime_ns)
            record_error(conn, media_id=media_id, run_id=run_id, rel_path=rel_path,
                         stage="scan", classified=classified)
            self.counters.errors += 1
            self._network_guard(classified)
            return

        if result.signature not in SUPPORTED_SIGNATURES:
            # Не ошибка чтения, а детектор появления в архиве нового формата.
            media_id = upsert_media(
                conn, root_id, run_id, rel_path, state=STATE_UNSUPPORTED,
                size=result.size, mtime_ns=result.mtime_ns,
                quick_key=result.quick_key, signature=result.signature,
                identity=result.identity, previews_root=self.config.storage.previews)
            record_error(
                conn, media_id=media_id, run_id=run_id, rel_path=rel_path,
                stage="scan",
                classified=err.Classified(
                    err.UNSUPPORTED, False, None,
                    f"формат по содержимому: {result.signature or 'неизвестен'}"),
            )
            self.counters.unsupported += 1
            self.network_error_streak = 0
            return

        key = paths.path_key(walker.plain(rel_path))
        metadata_error = metadata_errors.get(key)
        media_id = upsert_media(
            conn, root_id, run_id, rel_path,
            state=STATE_ERROR if metadata_error and metadata_error.network else STATE_INDEXED,
            size=result.size, mtime_ns=result.mtime_ns, quick_key=result.quick_key,
            signature=result.signature, identity=result.identity,
            previews_root=self.config.storage.previews)

        if metadata_error is not None:
            record_error(
                conn, media_id=media_id, run_id=run_id, rel_path=rel_path,
                stage="metadata", classified=metadata_error,
            )
            self.counters.errors += 1
            self._network_guard(metadata_error)
            return

        values = normalize(records[key], rel_path=rel_path,
                           mtime_iso=mtime_to_iso(result.mtime_ns))
        write_metadata(conn, media_id, run_id, values)
        resolve_errors(conn, media_id, root_id, rel_path)
        self.counters.indexed += 1
        self.network_error_streak = 0

    def _mark_missing(self, root_id: int, run_id: int, known: dict,
                      seen_keys: set[str], only_keys: set[str] | None, *,
                      unreadable: list[str] | None = None) -> bool:
        """Исчезнувший файл получает `missing`, а не удаление истории."""
        if only_keys is not None:
            return True
        if known and not seen_keys:
            # Обход не вернул ни одного файла там, где индекс знает тысячи. Это
            # не «архив опустел», а нечитаемый корень: отвалившаяся шара
            # выглядит пустым каталогом, а не ошибкой доступа, и три таких
            # прохода помечали весь архив удалённым (FINDINGS, 2026-08-12).
            self.counters.errors += 1
            record_error(
                self.conn, media_id=None, run_id=run_id,
                rel_path=self.config.archive.path, stage="walk",
                classified=err.Classified(
                    err.ACCESS, True, None,
                    f"обход вернул ноль файлов при {len(known)} в индексе — "
                    "корень архива не прочитан. Состояния файлов не менялись; "
                    "проверьте монтирование архива"))
            self.conn.commit()
            applog.event(log, logging.ERROR, "empty walk over a known archive",
                         known=len(known), run_id=run_id)
            return False
        conn = self.conn
        # Ошибка stat может относиться и к файлу, и к каталогу: охраняем сам
        # ключ и его потомков. Недоступность не доказывает исчезновение.
        blocked = {rel.replace("/", "\\").rstrip("\\").lower()
                   for rel in unreadable or []}
        conn.execute("BEGIN IMMEDIATE")
        try:
            for key, previous in known.items():
                # Возобновление после коммита пропусков продолжает прежнее
                # наблюдение. Второй проход с тем же run_id его не удваивает.
                if (key in seen_keys or previous["state"] == STATE_DELETED
                        or previous["last_scan_run_id"] == run_id):
                    continue
                if any(rel in ("", ".") or key == rel or key.startswith(rel + "\\")
                       for rel in blocked):
                    continue
                streak = (previous["missing_streak"] or 0) + 1
                state = STATE_DELETED if streak >= MISSING_STREAK_TO_DELETE else STATE_MISSING
                conn.execute(
                    "UPDATE media_files SET state = ?, missing_streak = ?, "
                    "last_scan_run_id = ? WHERE id = ?",
                    (state, streak, run_id, previous["id"]),
                )
                if state == STATE_DELETED:
                    self.counters.deleted += 1
                else:
                    self.counters.missing += 1
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return True


def scan(config: Config, conn, *, mode: str = "metadata-only", restart: bool = False,
         only: list[str] | None = None, progress=None) -> ScanResult:
    return Scanner(config, conn, progress=progress).run(mode=mode, restart=restart,
                                                        only=only)


def write_report(config: Config, conn, result: ScanResult) -> Path:
    """Отчёт прохода: счётчики, состояния и ошибки по категориям.

    Содержит реальные пути, поэтому пишется в `data/reports/` и в Git не попадает.
    """

    root = conn.execute(
        "SELECT archive_roots.id, archive_roots.unc_path FROM scan_runs "
        "JOIN archive_roots ON archive_roots.id = scan_runs.archive_root_id "
        "WHERE scan_runs.id = ?", (result.run_id,)).fetchone()
    if root is None:
        raise RuntimeError(f"Прогон #{result.run_id} отсутствует в базе")
    root_id = root["id"]
    states = list(conn.execute(
        "SELECT state, COUNT(*) AS n FROM media_files WHERE archive_root_id = ? "
        "GROUP BY state ORDER BY n DESC", (root_id,)))
    # Ошибки обхода могут появиться до того, как у пути появился media_id.
    open_errors = (
        "FROM file_errors WHERE resolved_at IS NULL AND ("
        "media_id IN (SELECT id FROM media_files WHERE archive_root_id = ?) OR "
        "(media_id IS NULL AND scan_run_id IN ("
        "SELECT id FROM scan_runs WHERE archive_root_id = ?))) "
    )
    errors = list(conn.execute(
        "SELECT category, transient, COUNT(*) AS n " + open_errors
        + "GROUP BY category, transient ORDER BY n DESC", (root_id, root_id)))
    worst = list(conn.execute(
        "SELECT rel_path, category, attempts " + open_errors
        + "ORDER BY attempts DESC, last_seen_at DESC LIMIT 50", (root_id, root_id)))
    sources = list(conn.execute(
        "SELECT datetime_source, COUNT(*) AS n FROM media_metadata "
        "JOIN media_files ON media_files.id = media_metadata.media_id "
        "WHERE media_files.archive_root_id = ? GROUP BY datetime_source ORDER BY n DESC",
        (root_id,)))
    gps = conn.execute("SELECT COUNT(*) AS n FROM media_metadata "
                       "JOIN media_files ON media_files.id = media_metadata.media_id "
                       "WHERE media_files.archive_root_id = ? AND gps_latitude IS NOT NULL",
                       (root_id,)).fetchone()["n"]

    counters = result.counters
    lines = [
        f"# Проход #{result.run_id} — {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        f"Источник: `{root['unc_path']}`  ",
        f"Статус: **{result.status}**, длительность {counters.seconds} с",
        "",
        "## Счётчики прохода",
        "",
        "| Величина | Значение |",
        "|---|---|",
    ]
    for name, value in counters.as_dict().items():
        lines.append(f"| {name} | {value} |")

    lines += ["", "## Состояния файлов в индексе", "",
              "| Состояние | Файлов |", "|---|---|"]
    lines += [f"| {row['state']} | {row['n']} |" for row in states]

    lines += ["", "## Источники дат", "", "| Источник | Файлов |", "|---|---|"]
    lines += [f"| {row['datetime_source'] or 'нет даты'} | {row['n']} |"
              for row in sources]
    lines += ["", f"Фотографий с координатами: **{gps}**.", ""]

    lines += ["## Открытые ошибки", ""]
    if errors:
        lines += ["| Категория | Тип | Файлов |", "|---|---|---|"]
        lines += [f"| {row['category']} | "
                  f"{'временная' if row['transient'] else 'постоянная'} | {row['n']} |"
                  for row in errors]
        lines += ["", "Наиболее упорные:", ""]
        lines += [f"- `{row['rel_path']}` — {row['category']}, "
                  f"попыток {row['attempts']}" for row in worst]
    else:
        lines.append("Открытых ошибок нет.")

    lines += ["", "---", "",
              "Отчёт содержит реальные пути и в Git не попадает."]

    config.storage.reports.mkdir(parents=True, exist_ok=True)
    path = Path(config.storage.reports) / f"scan-{result.run_id:04d}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path
