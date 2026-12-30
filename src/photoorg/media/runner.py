r"""Оркестрация этапа 3: одно чтение файла — все производные признаки.

Файл читается по сети один раз, и из этого буфера получаются сразу четыре вещи:
миниатюра сетки, превью карточки, контрольная сумма содержимого и перцептивный
хеш. Второй проход ради любой из них означал бы ещё 59 ГБ по SMB.

Перцептивный хеш считается **тем же кодом**, что и на этапе 2б
(`dedup.phash.hash_bytes` от исходных байтов), а не из уже декодированного
кадра: иначе один и тот же файл получал бы разный хеш в зависимости от того,
какой этап посчитал его первым, и группы близких копий поехали бы.

Ничего не пишется в оригинал: производные изображения идут в локальный кэш и в
сетевой каталог превью (раздел 2.1 плана).
"""

from __future__ import annotations

import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from .. import __version__, archivegate, db, errors as err, paths
from .. import logging as applog
from ..config import Config
from ..dedup import phash
from ..scanner.content import (ChangedDuringRead, FULL_HASH_ALGO,
                               MAX_IN_MEMORY_BYTES, indexed_digest, read_all)
from ..scanner.runner import record_error, utcnow
from . import cache, decode

STAGE = "thumbs"
BLOCK_SIZE = 200

PREVIEW_DONE = "done"
PREVIEW_DEFERRED = "deferred"

log = applog.get("thumbs")


@dataclass
class ThumbnailCounters:
    pending: int = 0
    rendered: int = 0
    thumbnails: int = 0
    previews: int = 0
    deferred: int = 0
    oversized: int = 0
    corrupt: int = 0
    skipped_permanent: int = 0   # файлы с прежней постоянной ошибкой этапа
    hashed: int = 0        # контрольные суммы, посчитанные попутно
    signatures: int = 0    # перцептивные хеши, посчитанные попутно
    errors: int = 0
    thumbnail_bytes: int = 0
    preview_bytes: int = 0
    decode_seconds: float = 0.0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return {key: value for key, value in self.__dict__.items()}


@dataclass
class ThumbnailResult:
    run_id: int
    status: str
    counters: ThumbnailCounters
    previews_root: str | None


@dataclass(frozen=True)
class Rendered:
    media_id: int
    rel_path: str
    cache_key: str
    content_hash: str
    content_hash_new: bool
    phash: str | None
    phash_new: bool
    preview_state: str
    thumbnail_bytes: int
    preview_bytes: int
    width: int
    height: int
    color_mode: str
    oversized: bool
    seconds: float
    payload: decode.Derivatives | None = None


# --- выборка ----------------------------------------------------------------

PENDING_QUERY = """
SELECT f.id, f.rel_path, f.size, f.content_hash, f.content_hash_algo, f.quick_key, f.phash_algo,
       d.cache_key, d.pipeline_version, d.preview_state,
       EXISTS (SELECT 1 FROM file_errors e WHERE e.media_id = f.id
               AND e.stage = 'thumbs' AND e.transient = 0
               AND e.resolved_at IS NULL) AS permanent_error
FROM media_files f
LEFT JOIN media_derivatives d ON d.media_id = f.id
WHERE f.state = 'indexed'
ORDER BY f.id
"""


def open_run(conn, *, previews: str | None) -> int:
    # Прогон, оборванный вместе с процессом, остаётся `running` навсегда: писать
    # конец было некому. Писатель в базе один, поэтому чужого живого прогона тут
    # быть не может — всё, что числится запущенным, мертво.
    conn.execute(
        "UPDATE analysis_runs SET status = 'interrupted', finished_at = ? "
        "WHERE stage = ? AND status = 'running'", (utcnow(), STAGE))

    params = json.dumps({
        "pipeline": decode.PIPELINE_VERSION,
        "thumbnail": decode.THUMBNAIL_SIZE,
        "preview": decode.PREVIEW_SIZE,
        "quality": decode.JPEG_QUALITY,
        "previews_available": bool(previews),
    }, ensure_ascii=False)
    cursor = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, params_json, started_at, status) "
        "VALUES (?, ?, ?, ?, 'running')",
        (STAGE, __version__, params, utcnow()),
    )
    return int(cursor.lastrowid)


def previews_root(config: Config) -> str | None:
    """Сетевой каталог превью, если он сейчас доступен.

    Недоступность не останавливает этап: превью помечаются отложенными и
    достраиваются повторным запуском (раздел «Этап 3» плана).
    """
    previews = config.storage.previews
    if not previews:
        return None
    if not os.path.isdir(paths.extended(previews)):
        # Путь в журнал не пишется: контекст события не проходит через фильтр
        # редакции, а `[storage].previews` и так известен из конфигурации.
        applog.event(log, logging.WARNING, "previews directory unavailable")
        return None
    return previews


def classify(exc: BaseException):
    if isinstance(exc, ChangedDuringRead):
        return err.Classified(err.CHANGED_DURING_READ, True, None, str(exc))
    if isinstance(exc, decode.CorruptImage):
        return err.Classified(err.CORRUPT, False, None, str(exc))
    if isinstance(exc, decode.UnsupportedFormat):
        return err.Classified(err.UNSUPPORTED, False, None, str(exc))
    if isinstance(exc, decode.MemoryBudgetExceeded):
        return err.Classified(err.DECODE_MEMORY, False, None, str(exc))
    if isinstance(exc, decode.ReadTimeout):
        return err.Classified(err.DECODE_TIMEOUT, True, None, str(exc))
    return err.classify(exc)


class ThumbnailBuilder:
    def __init__(self, config: Config, conn, *, progress=None) -> None:
        self.config = config
        self.conn = conn
        self.progress = progress
        self.counters = ThumbnailCounters()
        self.gate = archivegate.Gate(config.archive.path)
        self.thumbnails = cache.thumbnails_root(config.storage.cache)
        self.previews = previews_root(config)

    # -- выбор работы --------------------------------------------------------

    def pending(self, *,
                restart: bool) -> list[tuple[int, str, int | None, str | None, bool, str | None]]:
        """Файлы, которым производные ещё нужны.

        Отсутствие файла миниатюры — тоже основание: кэш разрешено удалять, и
        этап обязан уметь построить его заново по БД и оригиналам.

        Отсутствие превью при `done` — нет, и асимметрия намеренная: превью
        лежат на сетевом каталоге, и `stat` каждого из 47 814 стоил бы обычному
        прогону 20–76 мс на файл по SMB (замер 2026-08-03), то есть от четверти
        часа до часа ради случая, который бывает после чистки каталога руками.
        Потерянные превью возвращает `thumbnails build --restart`.
        """
        items = []
        for row in self.conn.execute(PENDING_QUERY):
            need_phash = row["phash_algo"] is None
            # Размер не подменяется нулём: `None` означает «в индексе размера
            # нет», и предохранитель памяти обязан отличать это от пустого
            # файла — с нулём он просто не срабатывал (FINDINGS, 2026-09-20).
            known_hash = row["content_hash"] if row["content_hash_algo"] == FULL_HASH_ALGO else None
            item = (row["id"], row["rel_path"], row["size"], known_hash,
                    need_phash, row["quick_key"])
            if row["permanent_error"] and not restart:
                # Усечённый файл не станет целым от повторного чтения. Без этого
                # исключения каждый запуск заново тянул бы его по сети целиком и
                # заново получал ту же ошибку. Вернуть его в очередь может
                # `--restart` либо успешный `scan`, снимающий ошибку с файла.
                self.counters.skipped_permanent += 1
                continue
            if restart or not row["cache_key"] \
                    or row["pipeline_version"] != decode.PIPELINE_VERSION:
                items.append(item)
                continue
            if not cache.exists(self.thumbnails, row["cache_key"]):
                items.append(item)
                continue
            if row["preview_state"] == PREVIEW_DEFERRED and self.previews:
                items.append(item)
        return items

    # -- работа над одним файлом --------------------------------------------

    def _render_one(self, item) -> Rendered:
        media_id, rel_path, size, known_hash, need_phash, quick_key = item
        started = time.monotonic()

        if size is None:
            # Размера в индексе нет — узнаём его у файловой системы, а не
            # пропускаем проверку. Один `stat` на такой файл дешевле того, чем
            # кончается безлимитное чтение восемью воркерами.
            size = os.stat(paths.extended(self.gate.read_path(rel_path))).st_size
        if size > MAX_IN_MEMORY_BYTES:
            # Отказ до чтения, а не после: восемь воркеров, читающих в память по
            # сотне мегабайт, кончаются не ошибкой, а смертью процесса.
            raise decode.MemoryBudgetExceeded(
                f"файл {size / 1024 / 1024:.0f} МБ при пределе на чтение в память "
                f"{MAX_IN_MEMORY_BYTES / 1024 / 1024:.0f} МБ")

        # Оригинал читается через шлюз: миниатюра и превью — это то, что человек
        # потом видит вместо самого кадра, и построить их из файла по ту сторону
        # подменённого junction'а значило бы показать чужую фотографию под своим
        # именем. Здесь дешёвый вход шлюза — проверка каталогов по дороге, один
        # `lstat` на папку за весь прогон, а не на файл.
        data = read_all(paths.extended(self.gate.read_path(rel_path)))
        if time.monotonic() - started > decode.READ_BUDGET_SECONDS:
            raise decode.ReadTimeout(
                f"байты получены за {time.monotonic() - started:.0f} с при бюджете "
                f"{decode.READ_BUDGET_SECONDS:.0f} с — декодирование не начиналось")

        content_hash = indexed_digest(data, sha256=known_hash, quick_key=quick_key)
        derivatives = decode.render(data)
        value = phash.hash_bytes(data) if need_phash else None

        key = cache.cache_key(media_id, content_hash)
        return Rendered(
            media_id=media_id, rel_path=rel_path, cache_key=key,
            content_hash=content_hash, content_hash_new=not known_hash,
            phash=value, phash_new=need_phash, preview_state=PREVIEW_DEFERRED,
            thumbnail_bytes=0, preview_bytes=0,
            width=derivatives.width, height=derivatives.height,
            color_mode=derivatives.color_mode, oversized=derivatives.oversized,
            seconds=derivatives.seconds, payload=derivatives,
        )

    def _render_block(self, pool: ThreadPoolExecutor, block) -> list:
        def work(item):
            try:
                return self._render_one(item)
            except Exception as exc:  # noqa: BLE001 — один файл не рушит блок
                return item[0], item[1], exc

        return list(pool.map(work, block))

    # -- запись --------------------------------------------------------------

    def _store_block(self, run_id: int, results) -> None:
        conn = self.conn
        prepared = []
        for outcome in results:
            if isinstance(outcome, Rendered) and outcome.payload is not None:
                # Публикация одного кадра согласована со сводом удалений.
                # Между кадрами SQLite свободна на запись.
                conn.execute("BEGIN IMMEDIATE")
                try:
                    with conn:
                        outcome = self._publish(conn, outcome)
                except OSError as exc:
                    outcome = (outcome.media_id, outcome.rel_path, exc)
            prepared.append(outcome)
        conn.execute("BEGIN IMMEDIATE")
        try:
            for outcome in prepared:
                if isinstance(outcome, Rendered):
                    try:
                        self._store_one(conn, run_id, outcome)
                    except OSError as exc:
                        outcome = (outcome.media_id, outcome.rel_path, exc)
                    else:
                        continue
                media_id, rel_path, exc = outcome
                classified = classify(exc)
                record_error(conn, media_id=media_id, run_id=None, rel_path=rel_path,
                             stage=STAGE, classified=classified)
                self.counters.errors += 1
                if classified.category == err.CORRUPT:
                    self.counters.corrupt += 1
            conn.commit()
        except BaseException:
            # Именно `BaseException`: Ctrl+C — штатный способ прервать этап, а
            # `KeyboardInterrupt` мимо `except Exception` проходит. Блок
            # оставался открытой транзакцией, и `finally` в `run()` вместе со
            # статусом прогона коммитил его половину — вплоть до кадра, у
            # которого строка производных уже есть, а контрольная сумма и
            # перцептивный хеш ещё нет: в очередь такой кадр больше не попадал
            # (FINDINGS, 2026-10-10).
            conn.rollback()
            raise

    def _store_one(self, conn, run_id: int, item: Rendered) -> None:
        conn.execute(
            "INSERT INTO media_derivatives (media_id, analysis_run_id, "
            "pipeline_version, cache_key, thumbnail_bytes, preview_bytes, "
            "preview_state, source_width, source_height, color_mode, oversized, "
            "decode_seconds, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(media_id) DO UPDATE SET "
            "analysis_run_id=excluded.analysis_run_id, "
            "pipeline_version=excluded.pipeline_version, "
            "cache_key=excluded.cache_key, thumbnail_bytes=excluded.thumbnail_bytes, "
            "preview_bytes=excluded.preview_bytes, "
            "preview_state=excluded.preview_state, "
            "source_width=excluded.source_width, source_height=excluded.source_height, "
            "color_mode=excluded.color_mode, oversized=excluded.oversized, "
            "decode_seconds=excluded.decode_seconds, updated_at=excluded.updated_at",
            (item.media_id, run_id, decode.PIPELINE_VERSION, item.cache_key,
             item.thumbnail_bytes, item.preview_bytes, item.preview_state,
             item.width, item.height, item.color_mode, int(item.oversized),
             item.seconds, utcnow()),
        )

        if item.content_hash_new:
            conn.execute(
                "UPDATE media_files SET content_hash = ?, content_hash_algo = ?, "
                "content_hash_at = ? WHERE id = ?",
                (item.content_hash, FULL_HASH_ALGO, utcnow(), item.media_id))
            self.counters.hashed += 1
        if item.phash_new:
            # phash_algo проставляется и однотонному кадру без содержательного
            # хеша: иначе он перечитывался бы при каждом запуске.
            conn.execute(
                "UPDATE media_files SET phash = ?, phash_algo = ? WHERE id = ?",
                (item.phash, phash.PHASH_ALGO, item.media_id))
            self.counters.signatures += 1

        conn.execute("UPDATE file_errors SET resolved_at = ? WHERE media_id = ? "
                     "AND stage = ? AND resolved_at IS NULL",
                     (utcnow(), item.media_id, STAGE))

        self.counters.rendered += 1
        self.counters.thumbnails += 1
        self.counters.thumbnail_bytes += item.thumbnail_bytes
        self.counters.decode_seconds += item.seconds
        if item.oversized:
            self.counters.oversized += 1
        if item.preview_state == PREVIEW_DONE:
            self.counters.previews += 1
            self.counters.preview_bytes += item.preview_bytes
        else:
            self.counters.deferred += 1

    def _publish(self, conn, item: Rendered) -> Rendered:
        # Дисковая публикация и отмена существующей задачи свода согласованы.
        key = item.cache_key
        thumbnail_bytes = cache.write(self.thumbnails, key, item.payload.thumbnail)
        cache.cancel_deletion(conn, cache.KIND_THUMBNAILS, key)
        if self.previews:
            try:
                preview_bytes = cache.write(self.previews, key, item.payload.preview)
            except OSError as exc:
                applog.event(log, logging.WARNING, "preview write failed",
                             media_id=item.media_id, error=type(exc).__name__,
                             winerror=getattr(exc, "winerror", None))
            else:
                cache.cancel_deletion(conn, cache.KIND_PREVIEWS,
                                      cache.preview_deletion_key(self.previews, key))
                return replace(item, preview_state=PREVIEW_DONE,
                               thumbnail_bytes=thumbnail_bytes, preview_bytes=preview_bytes,
                               payload=None)
        return replace(item, thumbnail_bytes=thumbnail_bytes, payload=None)

    # -- основной проход -----------------------------------------------------

    def run(self, *, restart: bool = False) -> ThumbnailResult:
        started = time.perf_counter()
        conn = self.conn
        run_id = open_run(conn, previews=self.previews)
        conn.commit()

        status = "completed"
        try:
            # Очередь — под `finally`, как у детекции лиц: отказ выбора оставлял
            # закоммиченную строку прогона `running` (FINDINGS, 2026-09-26).
            items = self.pending(restart=restart)
            self.counters.pending = len(items)
            applog.event(log, logging.INFO, "thumbs started", run_id=run_id,
                         pending=len(items), previews=bool(self.previews),
                         pipeline=decode.PIPELINE_VERSION)
            total = len(items)
            done = 0
            if items:
                with ThreadPoolExecutor(
                        max_workers=self.config.processing.io_workers) as pool:
                    for start in range(0, total, BLOCK_SIZE):
                        block = items[start:start + BLOCK_SIZE]
                        self._store_block(run_id, self._render_block(pool, block))
                        done += len(block)
                        if self.progress:
                            self.progress(done, total)
        except KeyboardInterrupt:
            status = "interrupted"
            raise
        except Exception:
            status = "failed"
            raise
        finally:
            self.counters.seconds = round(time.perf_counter() - started, 1)
            self.counters.decode_seconds = round(self.counters.decode_seconds, 1)
            conn.execute(
                "UPDATE analysis_runs SET status = ?, finished_at = ? WHERE id = ?",
                (status, utcnow(), run_id))
            conn.commit()
            db.checkpoint(conn)

        applog.event(log, logging.INFO, "thumbs finished", run_id=run_id,
                     status=status, **self.counters.as_dict())
        return ThumbnailResult(run_id=run_id, status=status, counters=self.counters,
                               previews_root=self.previews)


def build(config: Config, conn, *, restart: bool = False,
          progress=None) -> ThumbnailResult:
    return ThumbnailBuilder(config, conn, progress=progress).run(restart=restart)


# --- отчёт ------------------------------------------------------------------

def write_report(config: Config, conn, result: ThumbnailResult) -> Path:
    counters = result.counters
    totals = conn.execute(
        "SELECT COUNT(*) AS files, SUM(thumbnail_bytes) AS thumbs, "
        "SUM(preview_bytes) AS previews, SUM(oversized) AS oversized "
        "FROM media_derivatives WHERE pipeline_version = ?",
        (decode.PIPELINE_VERSION,)).fetchone()
    deferred = conn.execute(
        "SELECT COUNT(*) AS n FROM media_derivatives WHERE preview_state = ?",
        (PREVIEW_DEFERRED,)).fetchone()["n"]
    modes = list(conn.execute(
        "SELECT color_mode, COUNT(*) AS n FROM media_derivatives "
        "GROUP BY color_mode ORDER BY n DESC"))
    problems = list(conn.execute(
        "SELECT category, transient, COUNT(*) AS n FROM file_errors "
        "WHERE stage = ? AND resolved_at IS NULL GROUP BY category, transient "
        "ORDER BY n DESC", (STAGE,)))
    worst = list(conn.execute(
        "SELECT rel_path, category, message FROM file_errors WHERE stage = ? "
        "AND resolved_at IS NULL ORDER BY last_seen_at DESC LIMIT 30", (STAGE,)))

    megabyte = 1024 * 1024
    lines = [
        f"# Миниатюры, прогон #{result.run_id} — "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        f"Источник: `{config.archive.path}`  ",
        f"Конвейер: **{decode.PIPELINE_VERSION}**, миниатюра "
        f"{decode.THUMBNAIL_SIZE}px, превью {decode.PREVIEW_SIZE}px, "
        f"качество {decode.JPEG_QUALITY}  ",
        f"Каталог превью: {result.previews_root or 'не задан или недоступен'}  ",
        f"Статус: **{result.status}**, длительность {counters.seconds} с",
        "",
        "## Счётчики прогона",
        "",
        "| Величина | Значение |",
        "|---|---|",
    ]
    lines += [f"| {name} | {value} |" for name, value in counters.as_dict().items()]

    lines += ["", "## Кэш целиком", "", "| Величина | Значение |", "|---|---|",
              f"| файлов с производными | {totals['files'] or 0} |",
              f"| миниатюры | {(totals['thumbs'] or 0) / megabyte:.1f} МБ |",
              f"| превью | {(totals['previews'] or 0) / megabyte:.1f} МБ |",
              f"| крупных кадров (oversized) | {totals['oversized'] or 0} |",
              f"| превью отложено | {deferred} |"]

    if modes:
        lines += ["", "## Цветовые режимы источника", "",
                  "| Режим | Файлов |", "|---|---|"]
        lines += [f"| {row['color_mode'] or 'неизвестен'} | {row['n']} |"
                  for row in modes]

    lines += ["", "## Открытые ошибки этапа", ""]
    if problems:
        lines += ["| Категория | Тип | Файлов |", "|---|---|---|"]
        lines += [f"| {row['category']} | "
                  f"{'временная' if row['transient'] else 'постоянная'} | {row['n']} |"
                  for row in problems]
        lines += ["", "Подробно:", ""]
        lines += [f"- `{row['rel_path']}` — {row['category']}: {row['message']}"
                  for row in worst]
    else:
        lines.append("Открытых ошибок нет.")

    lines += ["", "---", "",
              "Кэш восстановим: `photoorg thumbnails build` строит его заново по "
              "БД и оригиналам. Отчёт содержит реальные пути и в Git не попадает."]

    config.storage.reports.mkdir(parents=True, exist_ok=True)
    path = Path(config.storage.reports) / f"thumbs-{result.run_id:04d}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path
