"""Командная строка photoorg.

Длительные команды продолжают незавершённый run того же этапа; `--restart`
начинает новый, помечая прежний прерванным. Отдельного `--resume` нет
(раздел 11 плана).
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import shutil
import socket
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from . import __version__, backup as backup_mod, db, dedup, directory, doctor
from . import health
from . import exifwrite, exports, faces, fileops, geo, inventory, locking, media, paths
from . import privacy, purge
from . import completeness, crossref, dependencies, quality, review, runtime
from . import scanner, scratch
from . import significance
from . import stories, storyexport
from . import passwords, trash, web
from . import worklist, workspace
from .faces import selftest as faces_selftest  # noqa: F401 — подмодуль для faces.selftest
from .media import packstore as cache_packstore
from . import logging as applog
from .config import (Config, ConfigError, check_output_target,
                     check_writable_target, load, writable_dirs)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIG = 2
EXIT_BUSY = 3
EXIT_INTERRUPTED = 130


def _output_target(config: Config, name: str, given, default: Path | None, *,
                   marker: str) -> Path:
    """Единственный способ получить путь выпуска в командах.

    Умолчание и путь из аргумента проходят одну проверку: опечатка в `--output`
    иначе заменяла бы кадр архива или чужой файл отчётом, молча и с кодом 0
    (воспроизведено 2026-08-09 на `recovery export --file`). Ошибку печатает
    вызывающий: ему же решать, что вернуть человеку.
    """
    target = Path(given) if given else Path(default)
    check_output_target(config, name, target, marker=marker)
    return target


# --- init -------------------------------------------------------------------

def cmd_init(config: Config, args: argparse.Namespace) -> int:
    log = applog.get("init")

    for path in writable_dirs(config):
        path.mkdir(parents=True, exist_ok=True)
    (config.storage.cache / "thumbnails").mkdir(parents=True, exist_ok=True)
    (config.storage.cache / "face-crops").mkdir(parents=True, exist_ok=True)

    lock = locking.WriterLock(config.storage.lock_file, purpose="init")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    space = workspace.of_config(config)
    try:
        conn = db.connect(config.storage.database)
        try:
            applied = db.apply_migrations(conn)
            # Справочник людей создаётся вместе с базой и сразу проецируется:
            # архив, подключённый к готовому пространству, обязан видеть уже
            # заведённых людей, а не заводить их заново своими строками.
            if not space.directory.is_file():
                directory.check_pair(None, conn)
            handle = directory.connect(space.directory)
            try:
                projected = directory.project(handle, conn)
                handle.commit()
            finally:
                handle.close()
            root_id = register_archive_root(conn, config)
            conn.commit()
            db.checkpoint(conn)
        finally:
            conn.close()
    except directory.DirectoryError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        lock.release()

    if applied:
        print("Применены миграции: " +
              ", ".join(f"{m.version:03d}-{m.name}" for m in applied))
    else:
        print("Миграции не требуются — схема актуальна")
    print(f"База: {config.storage.database}")
    print(f"Архив «{config.archive_id}»: {config.archive.path}")
    print(f"Справочник людей: {space.directory} ({projected} чел.)")
    print(f"Архивный корень #{root_id}")
    applog.event(log, logging.INFO, "init completed",
                 migrations=[m.name for m in applied], archive_root_id=root_id)
    return EXIT_OK


def register_archive_root(conn, config: Config) -> int:
    """Записывает UNC-путь, хост и серийный номер тома. Повторный init обновляет
    last_seen_at, но не создаёт вторую запись.

    Признаки тома **сверяются** перед обновлением, а не переписываются молча.
    Разница видна ровно в том случае, ради которого запись и заведена: если шара
    не смонтирована, `volume_id` поднимается до ближайшего существующего предка
    и отвечает признаками локального корня. Прежний безусловный UPDATE записывал
    их эталоном, после чего `scan` сравнивал локальный том с локальным же, не
    находил расхождения и помечал 47 тысяч строк отсутствующими за три пустых
    прохода (FINDINGS, 2026-08-12).
    """
    archive = config.archive.path
    volume = paths.volume_id(archive)
    row = conn.execute(
        "SELECT id, volume_serial, volume_label FROM archive_roots "
        "WHERE unc_path = ?", (archive,)).fetchone()
    now = db.utcnow()
    if row is not None and not paths.same_source(
            {"serial": row["volume_serial"], "label": row["volume_label"]}, volume):
        raise ConfigError(
            f"Источник архива {archive} не тот, по которому построен индекс: "
            f"в базе том {row['volume_serial']} ({row['volume_label']}), "
            f"сейчас {volume['serial']} ({volume['label']}). Чаще всего это "
            "несмонтированная шара — проверьте `mount` и повторите. Если архив "
            "действительно переехал, запись `archive_roots` меняется осознанно "
            "и вручную: молча перепривязать индекс к чужому источнику нельзя.")
    if row is None:
        cursor = conn.execute(
            "INSERT INTO archive_roots (unc_path, host, volume_serial, volume_label, "
            "filesystem, read_only, created_at, last_seen_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
            (archive, paths.host_of(archive), volume["serial"], volume["label"],
             volume["filesystem"], now, now),
        )
        return int(cursor.lastrowid)

    conn.execute(
        "UPDATE archive_roots SET host = ?, volume_serial = ?, volume_label = ?, "
        "filesystem = ?, last_seen_at = ? WHERE id = ?",
        (paths.host_of(archive), volume["serial"], volume["label"],
         volume["filesystem"], now, row["id"]),
    )
    return int(row["id"])


# --- doctor -----------------------------------------------------------------

SYMBOL = {doctor.OK: "OK  ", doctor.WARN: "ВНИМ", doctor.FAIL: "ОТКАЗ"}


def cmd_doctor(config: Config, args: argparse.Namespace) -> int:
    checks = doctor.run(config)
    stored = _store_doctor_snapshot(config, checks)

    if args.json or args.json_output is not None:
        payload = [{"name": c.name, "status": c.status, "message": c.message,
                    "details": c.details} for c in checks]
        report = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        if args.json:
            print(report)
        else:
            try:
                fileops.publish_text(args.json_output, report + "\n")
            except OSError as exc:
                print(f"Отчёт doctor не сохранён: {exc}", file=sys.stderr)
                return EXIT_ERROR
    else:
        width = max(len(c.name) for c in checks)
        for check in checks:
            head = f"[{SYMBOL[check.status]:5}] {check.name.ljust(width)}  "
            body = check.message.replace("\n", "\n" + " " * (len(head)))
            print(head + body)
        print()
        summary = {"ok": 0, "warn": 0, "fail": 0}
        for check in checks:
            summary[check.status] += 1
        print(f"Итог: {summary['ok']} ok, {summary['warn']} внимание, "
              f"{summary['fail']} отказ")
    if not stored:
        print("Снимок для страницы «Здоровье» не сохранён: база занята "
              "или не создана", file=sys.stderr)
        if getattr(args, "require_snapshot", False):
            return EXIT_ERROR

    return EXIT_OK if doctor.worst(checks) != doctor.FAIL else EXIT_ERROR


def _store_doctor_snapshot(config: Config, checks: list) -> bool:
    """Оставляет результат `doctor` в базе для страницы «Здоровье».

    Короткая транзакция без `catalog.lock`: `doctor` — диагностика, и требовать
    ради неё право записи значило бы, что во время многочасовой детекции лиц
    диагностику запустить нельзя. Занятая база здесь не отказ команды: снимок
    не сохранился, и это сказано, а сами проверки уже напечатаны.
    """
    if not config.storage.database.is_file():
        return False
    try:
        conn = db.connect(config.storage.database)
    except sqlite3.Error:
        return False
    try:
        health.save_snapshot(conn, checks)
        conn.commit()
        return True
    except sqlite3.Error:
        return False
    finally:
        conn.close()


# --- scan -------------------------------------------------------------------

def _progress_printer(quiet: bool):
    state = {"last": 0.0}

    def report(done: int, total: int) -> None:
        if quiet:
            return
        now = time.monotonic()
        if now - state["last"] < 1.0 and done < total:
            return
        state["last"] = now
        share = done / total * 100 if total else 100.0
        print(f"\r  обработано {done}/{total} ({share:.0f}%)", end="", flush=True)

    return report


def cmd_scan(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    mode = "rehash" if args.rehash else "metadata-only"
    lock = locking.WriterLock(config.storage.lock_file, purpose=f"scan:{mode}")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    report = None
    try:
        result = scanner.scan(config, conn, mode=mode, restart=args.restart,
                              progress=_progress_printer(args.quiet))
        report = scanner.write_report(config, conn, result)
    except RuntimeError as exc:
        print(f"\nОтказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    print_counters(result)
    if report:
        print(f"Отчёт: {report}")
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


def print_counters(result) -> None:
    counters = result.counters
    print(f"Проход #{result.run_id}: {result.status}, {counters.seconds} с")
    rows = [
        ("найдено файлов", counters.seen),
        ("без изменений", counters.unchanged),
        ("новых", counters.new),
        ("изменившихся", counters.changed),
        ("проиндексировано", counters.indexed),
        ("неподдерживаемый формат", counters.unsupported),
        ("пропало (missing)", counters.missing),
        ("переведено в deleted", counters.deleted),
        ("ошибок", counters.errors),
        ("служебных файлов", counters.skipped_service),
        ("reparse points", counters.skipped_reparse),
        ("заглушек облака", counters.cloud_placeholder),
        ("перезапусков ExifTool", counters.exiftool_restarts),
        ("таймаутов ExifTool", counters.exiftool_timeouts),
    ]
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value:>8}")


# --- errors -----------------------------------------------------------------

def cmd_errors_list(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        query = ("SELECT category, transient, COUNT(*) AS n FROM file_errors "
                 "WHERE resolved_at IS NULL GROUP BY category, transient "
                 "ORDER BY n DESC")
        rows = list(conn.execute(query))
        detail = list(conn.execute(
            "SELECT rel_path, stage, category, transient, attempts, message "
            "FROM file_errors WHERE resolved_at IS NULL "
            "ORDER BY last_seen_at DESC LIMIT ?", (args.limit,)
        ))
    finally:
        conn.close()

    if not rows:
        print("Открытых ошибок нет")
        return EXIT_OK

    print("Открытые ошибки по категориям:")
    for row in rows:
        kind = "временная" if row["transient"] else "постоянная"
        print(f"  {row['category']:<22} {kind:<11} {row['n']:>8}")

    print(f"\nПоследние {len(detail)}:")
    for row in detail:
        kind = "T" if row["transient"] else "P"
        print(f"  [{kind}] {row['category']:<20} {row['stage']:<9} "
              f"попыток {row['attempts']:<3} {row['rel_path']}")
        if args.verbose and row["message"]:
            print(f"      {row['message']}")
    return EXIT_OK


def cmd_errors_retry(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        query = "SELECT DISTINCT rel_path FROM file_errors WHERE resolved_at IS NULL"
        if args.transient:
            query += " AND transient = 1"
        targets = [row["rel_path"] for row in conn.execute(query) if row["rel_path"]]
    finally:
        conn.close()

    if not targets:
        print("Нечего повторять")
        return EXIT_OK

    print(f"Повторная обработка: {len(targets)} файлов")
    if args.dry_run:
        for path in targets[:50]:
            print(f"  {path}")
        if len(targets) > 50:
            print(f"  … ещё {len(targets) - 50}")
        return EXIT_OK

    lock = locking.WriterLock(config.storage.lock_file, purpose="errors retry")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        result = scanner.scan(config, conn, mode="retry", restart=True, only=targets,
                              progress=_progress_printer(args.quiet))
    finally:
        conn.close()
        lock.release()

    print()
    print_counters(result)
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


# --- dups -------------------------------------------------------------------

def cmd_dups_scan(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="dups scan")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        if args.near and not args.quiet:
            pending = conn.execute(
                "SELECT COUNT(*) AS n FROM media_files WHERE state = 'indexed' "
                "AND phash_algo IS NULL").fetchone()["n"]
            if pending or args.restart:
                print("Близкие копии требуют перцептивного хеша, а он невычислим "
                      "без пикселей: будет прочитано файлов — "
                      f"{pending if not args.restart else 'все'}, "
                      "это примерно 26 файлов в секунду. Хеши сохраняются, "
                      "повторный запуск дешёвый.")
        result = dedup.scan(config, conn, near=args.near,
                            near_distance=args.near_distance, restart=args.restart,
                            progress=_progress_printer(args.quiet))
        report = dedup.write_report(config, conn, result)
        exported = dedup.export_csv(config, conn)
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    counters = result.counters
    print(f"Прогон #{result.run_id}: {result.status}, {counters.seconds} с")
    rows = [
        ("прочитано кандидатов", counters.hashed_candidates),
        ("посчитано перцептивных хешей", counters.signatures),
        ("кадров без структуры", counters.flat),
        ("ошибок чтения", counters.errors),
        ("точных групп", counters.exact_groups),
        ("файлов в точных группах", counters.exact_files),
        ("близких групп", counters.near_groups),
        ("файлов в близких группах", counters.near_files),
        ("жёстких ссылок исключено", counters.hardlinks_collapsed),
    ]
    rows += [(f"  из них «{dedup.CLASS_TITLES[name]}»", counters.by_class[name])
             for name in dedup.CLASS_ORDER if name in counters.by_class]
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value:>8}")
    print(f"  {'освободится'.ljust(width)}  "
          f"{counters.reclaimable_bytes / 1024 / 1024:>7.1f} МБ")
    if counters.by_class.get(dedup.CLASS_SERIES) or counters.by_class.get(
            dedup.CLASS_DIFFERENT):
        print("Удалять можно только класс «копия»: остальные группы — разные "
              "кадры, снятые подряд.")
    print(f"Отчёт: {report}")
    print(f"Экспорт: {exported}")
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


def cmd_dups_list(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    kind = dedup.KIND_EXACT if args.exact else dedup.KIND_NEAR if args.near else None
    # По умолчанию показываются только настоящие копии: остальные классы — это
    # разные кадры, и выдавать их наравне значит повторить ошибку, ради которой
    # класс и заведён.
    group_class = None if args.all else dedup.CLASS_COPY
    conn = db.connect(config.storage.database, read_only=True)
    try:
        found = dedup.list_groups(conn, kind=kind, group_class=group_class,
                                  limit=args.limit)
        hidden = 0 if args.all else conn.execute(
            "SELECT COUNT(*) AS n FROM duplicate_groups WHERE group_class <> ?",
            (dedup.CLASS_COPY,)).fetchone()["n"]
    finally:
        conn.close()

    if not found:
        print("Групп нет — запустите photoorg dups scan")
        return EXIT_OK

    for group in found:
        print(f"\nГруппа {group['id']} — {group['kind']}, "
              f"{dedup.CLASS_TITLES[group['group_class']]}, "
              f"{group['member_count']} файлов"
              + (f", жёстких ссылок исключено {group['hardlinks_collapsed']}"
                 if group["hardlinks_collapsed"] else ""))
        for member in group["members"]:
            keep = member["media_id"] == group["preferred_media_id"]
            mark = f"оставить ({group['preferred_reason']})" if keep \
                else f"дубликат, {member['distance']} бит"
            print(f"  [{'K' if keep else ' '}] {member['rel_path']}  — {mark}")
    if hidden:
        print(f"\nСкрыто групп других классов: {hidden}. Показать все — "
              "photoorg dups list --all")
    return EXIT_OK


# --- thumbnails -------------------------------------------------------------

def cmd_thumbnails_repair(config: Config, args: argparse.Namespace) -> int:
    import sqlite3  # noqa: PLC0415

    from .media import repair  # noqa: PLC0415 — точечный путь не запускает этап целиком

    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    lock = locking.WriterLock(config.storage.lock_file, purpose="thumbnails repair")
    if args.apply:
        try:
            lock.acquire()
        except locking.LockBusy as exc:
            print(f"Отказ: {exc}", file=sys.stderr)
            return EXIT_BUSY
    conn = None
    try:
        conn = db.connect(config.storage.database, read_only=not args.apply)
        items = repair.plan(config, conn, args.media_id)
        print("План ремонта (оригиналы пока не читались):")
        for item in items:
            print(f"  #{item.media_id} {item.rel_path}: "
                  f"thumbnail={item.thumbnail}, preview={item.preview}"
                  + (f"; {item.detail}" if item.detail else ""))
        if not args.apply:
            print("Применить этот выбор: повторите команду с --apply.")
            return EXIT_ERROR if any(item.status == "unavailable" for item in items) else EXIT_OK
        repair.apply(config, conn, items)
        for item in items:
            print(f"  #{item.media_id}: {item.status}"
                  + (f" — {item.detail}" if item.detail else ""))
        return EXIT_ERROR if any(item.status in ("failed", "unavailable")
                                 for item in items) else EXIT_OK
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        if conn is not None:
            conn.close()
        if args.apply:
            lock.release()


def cmd_thumbnails_build(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="thumbnails build")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        result = media.build(config, conn, restart=args.restart,
                             progress=_progress_printer(args.quiet))
        report = media.write_report(config, conn, result)
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    counters = result.counters
    print(f"Прогон #{result.run_id}: {result.status}, {counters.seconds} с")
    megabyte = 1024 * 1024
    rows = [
        ("отобрано файлов", counters.pending),
        ("декодировано", counters.rendered),
        ("миниатюр", counters.thumbnails),
        ("превью", counters.previews),
        ("превью отложено", counters.deferred),
        ("крупных кадров", counters.oversized),
        ("повреждённых", counters.corrupt),
        ("пропущено с прежней ошибкой", counters.skipped_permanent),
        ("контрольных сумм попутно", counters.hashed),
        ("перцептивных хешей попутно", counters.signatures),
        ("ошибок", counters.errors),
    ]
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value:>8}")
    print(f"  {'миниатюры'.ljust(width)}  "
          f"{counters.thumbnail_bytes / megabyte:>7.1f} МБ")
    print(f"  {'превью'.ljust(width)}  {counters.preview_bytes / megabyte:>7.1f} МБ")
    if counters.deferred:
        print(f"Каталог превью недоступен полностью или частично: {counters.deferred} "
              "файлов ждут повторного запуска той же команды.")
    print(f"Отчёт: {report}")
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


# --- quality ----------------------------------------------------------------

def cmd_quality_analyze(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="quality analyze")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        result = quality.analyze(config, conn, restart=args.restart,
                                 progress=_progress_printer(args.quiet))
        report = quality.write_report(config, conn, result)
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    counters = result.counters
    print(f"Прогон #{result.run_id}: {result.status}, {counters.seconds} с")
    rows = [
        ("отобрано кадров", counters.pending),
        ("проанализировано", counters.analyzed),
        ("из превью", counters.from_preview),
        ("из оригинала", counters.from_original),
        ("пропущено с прежней ошибкой", counters.skipped_permanent),
        ("посчитан сводный порядок", counters.scored),
        ("ошибок", counters.errors),
    ]
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value:>8}")
    print("Оценка относительная: она упорядочивает кадры, но не объявляет их "
          "размытыми.")
    print(f"Отчёт: {report}")
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


def cmd_quality_faces(config: Config, args: argparse.Namespace) -> int:
    """Этап 4в: резкость областей лиц и уточнение сводной оценки."""
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="quality faces")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        result = quality.analyze_faces(config, conn, restart=args.restart,
                                       progress=_progress_printer(args.quiet))
        report = quality.write_face_report(config, conn, result)
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    counters = result.counters
    print(f"Прогон #{result.run_id}: {result.status}, {counters.seconds} с")
    rows = [
        ("отобрано кадров с лицами", counters.pending),
        ("проанализировано", counters.analyzed),
        ("лиц в них", counters.faces),
        ("лиц измерено", counters.measured),
        ("кадров без измеримых лиц", counters.without_measurable),
        ("из превью", counters.from_preview),
        ("из оригинала", counters.from_original),
        ("пропущено с прежней ошибкой", counters.skipped_permanent),
        ("уточнено оценок", counters.scored),
        ("ошибок", counters.errors),
    ]
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value:>8}")
    print("Уточнение сдвигает оценку кадра резкостью главного лица; кадры без "
          "лиц остаются с оценкой 4a.")
    print(f"Отчёт: {report}")
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


def cmd_quality_series(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="quality series")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        result = quality.build_series(config, conn, window=args.window)
        report = quality.write_report(config, conn, result)
    finally:
        conn.close()
        lock.release()

    counters = result.counters
    print(f"Прогон #{result.run_id}: {result.status}, {counters.seconds} с")
    print(f"  серий                {counters.series:>8}")
    print(f"  кадров в сериях      {counters.series_frames:>8}")
    print("Лучший кадр выбран по сводной оценке; сменить его можно в интерфейсе.")
    print(f"Отчёт: {report}")
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


def cmd_export_candidates(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    try:
        target = _output_target(
            config, "--output", args.output,
            Path(config.storage.exports) / "candidates-to-drop.csv",
            marker=quality.CANDIDATES_MARKER)
    except ConfigError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    conn = db.connect(config.storage.database, read_only=True)
    try:
        target = quality.export_candidates(config, conn, target)
        rows = conn.execute(
            "SELECT COUNT(*) AS n FROM series_members m JOIN series s "
            "ON s.id = m.series_id WHERE m.media_id <> s.best_media_id").fetchone()["n"]
    finally:
        conn.close()
    print(f"Худших кадров серий: {rows}")
    print(f"Файл: {target}")
    print("Это список для просмотра. Приложение ничего не удаляет.")
    return EXIT_OK


# --- faces ------------------------------------------------------------------

def cmd_faces_selftest(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    try:
        result, report = faces.selftest.run(
            config, frames=args.frames, seed=args.seed,
            progress=_progress_printer(args.quiet))
    except faces.ModelError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if not args.quiet:
        print()
    passport = result["passport"]
    print(f"Конвейер: {passport['pipeline']}, provider {passport['provider']}")
    print(f"  детектор  {passport['detector']}  sha256:{passport['detector_sha256'][:12]}…")
    print(f"  эмбеддер  {passport['embedder']}  sha256:{passport['embedder_sha256'][:12]}…")
    print(f"  препроцессинг {passport['preprocessing_id']}")
    rows = [
        ("кадров обработано", result["processed"]),
        ("найдено лиц", result["faces"]),
        ("кадров без лиц", len(result["empty"])),
        ("ошибок", len(result["errors"])),
    ]
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value:>8}")
    print(f"  {'секунд на кадр'.ljust(width)}  {result['per_frame']:>8.2f}")
    print(f"    из них детекция {result['detect_seconds'] / max(1, result['processed']):.2f} с, "
          f"эмбеддинги {result['embed_seconds'] / max(1, result['processed']):.2f} с, "
          f"чтение и декодирование "
          f"{(result['read_seconds'] + result['decode_seconds']) / max(1, result['processed']):.2f} с")
    print(f"Отчёт: {report}")
    return EXIT_OK


def cmd_faces_detect(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="faces detect")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        if not args.quiet:
            print("Лица ищутся в оригиналах, а не в превью: эмбеддер с входом "
                  "112 px не должен считать лицо по достроенным пикселям. "
                  "Это полное чтение архива.")
        result = faces.detect_faces(config, conn, restart=args.restart,
                                    limit=args.limit, sample=args.sample,
                                    seed=args.seed,
                                    progress=_progress_printer(args.quiet))
        report = faces.runner.write_report(config, conn, result)
    except faces.ModelError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    counters = result.counters
    print(f"Прогон #{result.run_id}: {result.status}, {counters.seconds} с")
    rows = [
        ("отобрано кадров", counters.pending),
        ("обработано", counters.processed),
        ("найдено лиц", counters.faces),
        ("кадров без лиц", counters.frames_without_faces),
        ("вырезок сохранено", counters.crops),
        ("вырезок не получилось", counters.crops_missing),
        ("ручных меток переприсоединено", counters.relinked),
        ("ручных меток осиротело", counters.orphaned),
        ("пропущено с прежней ошибкой", counters.skipped_permanent),
        ("ошибок", counters.errors),
    ]
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value:>8}")
    for name in ("high", "mid", "low"):
        if counters.by_bin.get(name):
            print(f"  {('лиц бина ' + name).ljust(width)}  "
                  f"{counters.by_bin[name]:>8}")
    if counters.orphaned:
        print("Часть ручных меток не нашла соответствующей рамки в новой детекции: "
              "они сохранены, но ни к какому лицу сейчас не привязаны.")
    if counters.crops_missing:
        print("Часть вырезок не получилась — лица без них видны в очереди как "
              "пустые ячейки. Достроить точечно: photoorg faces crops.")
    print("Имён этот этап не присваивает. Дальше — photoorg faces suggest.")
    print(f"Отчёт: {report}")
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


def cmd_faces_crops(config: Config, args: argparse.Namespace) -> int:
    """Достройка вырезок, пропавших при детекции. Ни одного лица не пересчитывает."""
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="faces crops")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        counters = faces.runner.backfill_crops(
            config, conn, limit=args.limit,
            progress=_progress_printer(args.quiet))
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    _print_rows([
        ("лиц без вырезки", counters.faces),
        ("кадров прочитано", counters.media),
        ("вырезок достроено", counters.restored),
        ("осталось пустыми", counters.still_empty),
        ("ошибок чтения и записи", counters.errors),
        ("секунд", counters.seconds),
    ])
    print("Лица, по которым уже принято решение, сюда не входят: их вырезка "
          "удалена намеренно, и восстанавливать её нельзя.")
    if counters.still_empty:
        print("Часть рамок пуста и после повтора — это вырожденная геометрия, "
              "а не сбой записи.")
    return EXIT_OK


def cmd_faces_attrs(config: Config, args: argparse.Namespace) -> int:
    """Оценка возраста и пола по всем найденным лицам (этап 6в)."""
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="faces attrs")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        if not args.quiet:
            print("Возраст и пол считаются по оригиналам: в превью медианное лицо "
                  "архива меньше входа модели, и оценка описывала бы работу "
                  "ресемплера. Это полное чтение кадров с лицами.")
        result = faces.attr_runner.estimate_attributes(
            config, conn, restart=args.restart, limit=args.limit,
            progress=_progress_printer(args.quiet))
        report = faces.attr_runner.write_report(config, conn, result)
    except faces.ModelError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    counters = result.counters
    print(f"Прогон #{result.run_id}: {result.status}, {counters.seconds} с")
    _print_rows([
        ("отобрано кадров", counters.pending),
        ("обработано", counters.analyzed),
        ("лиц рассмотрено", counters.faces),
        ("с оценкой", counters.estimated),
        ("рамка мельче порога", counters.too_small),
        ("мужчин", counters.by_gender.get(faces.attrs.GENDER_MALE, 0)),
        ("женщин", counters.by_gender.get(faces.attrs.GENDER_FEMALE, 0)),
        ("пропущено с прежней ошибкой", counters.skipped_permanent),
        ("ошибок", counters.errors),
    ])
    print("Возраст и пол — оценка модели, а не факт о человеке: в интерфейсе они "
          "сортируют список кандидатов и никого из него не удаляют.")
    print(f"Отчёт: {report}")
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


def cmd_faces_suggest(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="faces suggest")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        result = faces.suggest.run(config, conn,
                                   progress=_progress_printer(args.quiet))
        report = faces.suggest.write_report(config, conn, result)
        waiting = conn.execute(
            "SELECT COUNT(*) AS n FROM face_detections").fetchone()["n"]
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    counters = result.counters
    print(f"Прогон #{result.run_id}: {result.status}, {counters.seconds} с")
    rows = [
        ("людей в справочнике", counters.people),
        ("возрастных интервалов", counters.intervals),
        ("прототипов", counters.prototypes),
        ("пробелов покрытия", counters.gaps),
        ("лиц рассмотрено", counters.candidates),
        ("зона пакетного подтверждения", counters.batch),
        ("предложено к просмотру", counters.suggested),
        ("не опознано", counters.unknown),
        ("подавлено отрицаниями", counters.suppressed),
    ]
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value:>8}")
    if not counters.prototypes:
        print(f"Прототипов нет, поэтому ни одно из {waiting} найденных лиц не "
              "рассматривалось. Заведите людей (photoorg person add) и отметьте "
              "эталонные лица в интерфейсе: без ручных эталонов интервал остаётся "
              "пробелом покрытия — сам себя система не подтверждает.")
        print("Если разметка велась названиями кластеров, эталонов у неё нет по "
              "устройству: такие подтверждения считаются догадками системы. "
              "Разрешить брать их в эталоны — photoorg person prototype --all.")
    print("Предложение — это предположение. Имя становится фактом только после "
          "подтверждения человеком.")
    print(f"Отчёт: {report}")
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


def cmd_faces_cluster(config: Config, args: argparse.Namespace) -> int:
    """Группировка похожих лиц: развёртка порогов либо полный прогон.

    Развёртка ничего не пишет в базу, кроме записи о прогоне, и потому может
    запускаться сколько угодно раз. Полный прогон переписывает кластеры целиком
    и не трогает ни одного подтверждения: у кластера нет собственного
    человеческого состояния.
    """
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    if not args.sweep and args.eps is None:
        print("Отказ: укажите --eps из отчёта развёртки либо запустите --sweep. "
              "Порог кластеризации — свойство архива, а не константа: выбранный "
              "на глаз даёт либо сорок тысяч одиночек, либо три кома, в которых "
              "интерфейс бесполезен.", file=sys.stderr)
        return EXIT_ERROR

    eps_values = faces.cluster.SWEEP_EPS
    if args.eps_list:
        try:
            eps_values = tuple(float(item) for item in args.eps_list.split(","))
        except ValueError:
            print(f"Отказ: --eps-list ждёт числа через запятую, получено "
                  f"{args.eps_list!r}", file=sys.stderr)
            return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="faces cluster")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        if args.sweep:
            result = faces.cluster.sweep(
                config, conn, eps_values=eps_values, sample=args.sample,
                min_samples=args.min_samples, rebuild_cache=args.rebuild_cache,
                progress=_progress_printer(args.quiet))
            report = faces.cluster.write_sweep_report(config, result)
        else:
            result = faces.cluster.run(
                config, conn, eps=args.eps, min_samples=args.min_samples,
                rebuild_cache=args.rebuild_cache,
                progress=_progress_printer(args.quiet))
            report = faces.cluster.write_report(config, result)
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    if args.sweep:
        print(f"Развёртка #{result.run_id}: лиц {result.faces}, в выборке "
              f"{result.sample}, {result.seconds} с")
        print("   eps  кластеров  в кластерах    шум  одиночек  крупнейший  чистота")
        for point in result.points:
            purity = point.quality.get("purity")
            print(f"  {point.eps:>4}  {point.clusters:>9}  {point.clustered:>11}  "
                  f"{point.noise:>5}  {point.singletons:>8}  {point.largest:>10}  "
                  + (f"{purity:>7.3f}" if purity is not None else "      —"))
        if not result.labelled:
            print("Ручных меток нет, поэтому чистота не измерена: распределения "
                  "показывают только крайние режимы. Разметьте десяток крупнейших "
                  "кластеров и повторите развёртку — пересчёт не отменяет "
                  "подтверждений.")
        print(f"Отчёт: {report}")
        return EXIT_OK

    counters = result.counters
    print(f"Прогон #{result.run_id}: {result.status}, eps {result.eps}, "
          f"{counters.seconds} с")
    _print_rows([
        ("лиц рассмотрено", counters.faces),
        ("кластеров", counters.clusters),
        ("лиц в кластерах", counters.clustered),
        ("вне кластеров", counters.noise),
        ("крупнейший кластер", counters.largest),
    ])
    print("Кластер — предположение, а не имя. Подтверждайте пачками в интерфейсе: "
          "/faces/clusters.")
    print(f"Отчёт: {report}")
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


def cmd_faces_validation_freeze(config: Config, args: argparse.Namespace) -> int:
    """Фиксирует разделение на калибровку и проверку до начала разметки."""
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="validation freeze")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        # Пересечение считается до открытия записи: чтение чужих баз идёт
        # отдельными соединениями, и держать на это время транзакцию своей
        # незачем.
        space = workspace.of_config(config)
        shared = crossref.shared_with_others(conn, space, config.archive_id)
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = faces.validation.freeze(conn, shared=shared)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    except (review.ReviewError, crossref.ArchiveUnreadable) as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()
        lock.release()

    print(f"Манифест зафиксирован {result.frozen_at}")
    _print_rows([
        ("кадров в манифесте", result.media),
        ("групп разделения", result.groups),
        ("отложено групп", result.held_groups),
        ("отложено кадров", result.held_media),
        ("групп слито сериями", result.merged_by_series),
    ])
    print(f"Отпечаток: {result.manifest_hash}")
    print("Разделение идёт по событию (папке архива), расширенному сериями: кадры "
          "одной серии не могут оказаться по разные стороны, иначе проверочное "
          "лицо оказалось бы копией обучающего.")
    if len(space.archives) > 1:
        print(f"Архивов в пространстве {len(space.archives)}, общего содержимого "
              "между ними нет — разбиение верно для пространства целиком.")
    return EXIT_OK


def cmd_faces_validation_status(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        data = faces.validation.summary(conn)
    finally:
        conn.close()

    if not data["media"]:
        print("Проверочная выборка не зафиксирована. Метрики распознавания "
              "считаться не будут: photoorg faces validation freeze.")
        return EXIT_OK
    print(f"Манифест от {data['frozen_at']}, отпечаток {data['manifest_hash']}")
    _print_rows([
        ("кадров в манифесте", data["media"]),
        ("групп разделения", data["groups"]),
        ("отложено кадров", data["held"]),
    ])
    return EXIT_OK


def cmd_faces_validate(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        result = faces.suggest.SuggestResult(
            run_id=None, status="completed",
            counters=faces.suggest.SuggestCounters(),
            validation=faces.suggest.validate(conn))
        report = faces.suggest.write_report(config, conn, result)
    finally:
        conn.close()

    data = result.validation
    if data.get("refused"):
        print(f"Отказ: {data['refused']}", file=sys.stderr)
        print(f"Отчёт: {report}")
        return EXIT_ERROR
    print(f"Манифест проверочной выборки: {data['manifest_hash']}")
    print(f"Прототипов: {data['prototypes']}, отложено для проверки: "
          f"{data['holdout']}, дистракторов: {data['distractors']}")
    if not data["distractors"]:
        print("Дистракторов нет — ложное принятие чужого не оценивается вовсе.")
    print("Отрицаний, попадающих в зону пакетного подтверждения: "
          f"{data['rejections_in_batch']}")
    print("Автоматическое подтверждение: "
          + ("измерений достаточно, чтобы его рассматривать"
             if data["auto_confirm_allowed"] else "не разрешено"))
    print(f"Отчёт: {report}")
    return EXIT_OK


# --- person -----------------------------------------------------------------

def _person_write(config: Config, operation):
    with locking.WriterLock(config.storage.lock_file, purpose="person"):
        conn = db.connect(config.storage.database)
        try:
            conn.execute("BEGIN IMMEDIATE")
            value = operation(conn)
            conn.commit()
        finally:
            conn.close()
    return value


def cmd_person_add(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    space = workspace.of_config(config)
    try:
        person_id = _person_write(config, lambda conn: faces.people.add_person(
            conn, args.name, alias=args.alias, birth_year=args.birth_year,
            directory=space.directory))
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Добавлен человек #{person_id}")
    print(f"Справочник общий: {space.directory}")
    print("Эталонные лица отмечаются в интерфейсе: photoorg serve → Люди.")
    return EXIT_OK


def cmd_person_list(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        rows = faces.people.list_people(conn)
    finally:
        conn.close()

    if not rows:
        print("Справочник пуст — photoorg person add «Имя»")
        return EXIT_OK
    print(f"{'id':>4}  {'псевдоним':<10} {'подтв.':>7} {'откл.':>6} "
          f"{'прототипов':>10} {'предложений':>12}  имя")
    for row in rows:
        print(f"{row['id']:>4}  {row['alias']:<10} {row['confirmed']:>7} "
              f"{row['rejected']:>6} {row['prototypes']:>10} {row['suggested']:>12}  "
              f"{row['name']}")
    return EXIT_OK


def cmd_person_forget(config: Config, args: argparse.Namespace) -> int:
    """Удаление человека из всех мест хранения рабочего пространства.

    Транзакция одной базы не может ничего гарантировать про остальные, поэтому
    команда идёт журналом: список целей составляется до первого удаления, каждая
    закрывается отдельно, и успех объявляется только когда закрыты все. Пока
    хотя бы одна цель осталась открытой, команда возвращает отказ и перечисляет
    незакрытые места — «удалено» без перечня мест проверить нечем.
    """
    if not args.purge:
        print("Отказ: удаление человека без --purge оставило бы его эмбеддинги и "
              "вырезки лиц на диске. Эмбеддинг — биометрия, а не кэш: из него "
              "частично восстановимо изображение лица. Повторите с --purge.",
              file=sys.stderr)
        return EXIT_ERROR

    space = workspace.of_config(config)
    try:
        with locking.WriterLock(space.directory.with_name("person-forget.lock"),
                                purpose="person forget"):
            return _forget_person(config, space, args.id)
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY


def _forget_person(config: Config, space, person_id: int) -> int:
    replicas = []
    archive_configs = {}
    for entry in space.archives:
        try:
            archive_config = entry.load(space.root)
        except (ConfigError, OSError, ValueError) as exc:
            archive_configs[entry.id] = exc
            replicas.append(f"архив {entry.id}: состав внешних копий неизвестен")
            continue
        archive_configs[entry.id] = archive_config
        notices = purge.replica_notices(archive_config)
        if any(str(item).strip() for item in archive_config.privacy.get("replicas", ())):
            replicas.extend(notices)
        else:
            replicas.extend(f"архив {entry.id}: {notice}" for notice in notices)

    totals = dict.fromkeys(("assignments", "prototypes", "embeddings", "crops",
                            "attributes", "cached_prototypes"), 0)
    identities = {}
    handle = directory.connect(space.directory)
    try:
        try:
            state = directory.plan_forget(handle, person_id, archive_ids=list(space.ids),
                                          replicas=replicas)
        except directory.DirectoryError as exc:
            print(f"Отказ: {exc}", file=sys.stderr)
            return EXIT_ERROR
        handle.commit()
        saved = next((item.detail for item in state.targets if item.target == "directory"),
                     None)
        binding = json.loads(saved) if saved else None

        progress = {}
        for target in state.targets:
            if not target.target.startswith("archive:"):
                continue
            archive_id = target.target.split(":", 1)[1]
            metadata = {"removed": {}}
            if target.detail and target.detail.startswith("{"):
                try:
                    metadata = json.loads(target.detail)
                    removed = metadata["removed"]
                    if (not isinstance(removed, dict)
                            or any(type(value) is not int or value < 0
                                   for value in removed.values())):
                        raise ValueError("счётчики удаления должны быть неотрицательными целыми")
                except (ValueError, KeyError, TypeError) as exc:
                    print(f"Отказ: повреждены счётчики цели {target.target}: {exc}",
                          file=sys.stderr)
                    return EXIT_ERROR
            progress[archive_id] = metadata

        done = {item.target for item in state.targets if item.state == "done"}
        for archive_id, metadata in progress.items():
            archive_target, cache_target = f"archive:{archive_id}", f"cache:{archive_id}"
            archive_config = archive_configs.get(archive_id)
            removed = metadata["removed"]
            try:
                if archive_config is None:
                    raise ConfigError("архив отсутствует в конфигурации рабочего пространства")
                if isinstance(archive_config, Exception):
                    raise archive_config
                identity = privacy.archive_identity(archive_config)
                if metadata.get("identity", identity) != identity:
                    raise ConfigError("изменились пути архива, каталога или кэша")
                metadata["identity"] = identity
                identities[archive_id] = identity
                if privacy.person_catalog_exists(archive_config):
                    if {archive_target, cache_target} <= done:
                        if not privacy.archive_person_remains(archive_config, person_id):
                            continue
                        # Реплика вернула данные. Открываем обе цели до записи в
                        # каталог, сохраняя счётчики предыдущих проходов.
                        for target in (archive_target, cache_target):
                            directory.mark_forgotten(handle, person_id, target, state="pending")
                        handle.commit()
                    result = _person_write(archive_config, lambda conn: _forget_catalog_person(
                        conn, archive_config, person_id, binding))
                    if result is not None:
                        for key in totals:
                            removed[key] = removed.get(key, 0) + getattr(result, key)
                metadata.pop("error", None)
                directory.mark_forgotten(handle, person_id, archive_target,
                                         detail=json.dumps(metadata, ensure_ascii=False))
                directory.mark_forgotten(handle, person_id, cache_target,
                                         detail=f"{removed.get('cached_prototypes', 0)} векторов")
            except (ConfigError, ValueError, locking.LockBusy, review.ReviewError,
                    directory.DirectoryError, cache_packstore.PackError,
                    OSError, sqlite3.Error) as exc:
                print(f"Отказ архива {archive_id}: {exc}", file=sys.stderr)
                metadata["error"] = type(exc).__name__
                directory.mark_forgotten(handle, person_id, archive_target, state="failed",
                                         detail=json.dumps(metadata, ensure_ascii=False))
                directory.mark_forgotten(handle, person_id, cache_target, state="pending")
            finally:
                handle.commit()
        for metadata in progress.values():
            for key in totals:
                totals[key] += metadata["removed"].get(key, 0)

        handle.execute("BEGIN IMMEDIATE")
        current = directory.person(handle, person_id)
        if current is not None and (binding is None or
                directory.identity(handle) != binding["directory"] or
                current["created_at"] != binding["created_at"]):
            print("Отказ справочника: за время удаления изменилась исходная запись",
                  file=sys.stderr)
            directory.mark_forgotten(handle, person_id, "directory", state="failed")
        else:
            directory.drop_person(handle, person_id)
            directory.mark_forgotten(handle, person_id, "directory")
        handle.commit()
        state = directory.forget_state(handle, person_id)
    finally:
        handle.close()

    print(f"Человек #{person_id}, псевдоним {state.alias or '—'}")
    print(f"  присвоений       {totals['assignments']:>6}")
    print(f"  прототипов       {totals['prototypes']:>6}")
    print(f"  эмбеддингов      {totals['embeddings']:>6}")
    print(f"  вырезок лиц      {totals['crops']:>6}")
    print(f"  оценок возраста  {totals['attributes']:>6}")
    print(f"  векторов в кэше  {totals['cached_prototypes']:>6}")

    print("\nМеста хранения:")
    for target in state.targets:
        mark = {"done": "закрыто", "failed": "ОТКАЗ"}.get(target.state, "открыто")
        note = f" — {target.detail}" if target.detail and target.target != "directory" else ""
        print(f"  [{mark:>8}] {target.target}{note}")

    print("\nЭти артефакты операция затронуть не может — уничтожьте их вручную:")
    for item in faces.people.EXTERNAL_ARTIFACTS:
        print(f"  — {item}")

    # Квитанция выпускается всегда, включая незавершённое удаление: документ,
    # существующий только при успехе, доказывает успех фактом своего наличия и
    # ничего не говорит о том, что осталось.
    previous = privacy.latest_receipt(config, person_id)
    payload = privacy.receipt(person_id=person_id, alias=state.alias or f"#{person_id}",
                              totals=totals, targets=state.targets,
                              external=list(faces.people.EXTERNAL_ARTIFACTS), archives=identities,
                              previous=previous)
    receipt_path = privacy.write_receipt(config, payload)
    print(f"\nКвитанция: {receipt_path}")
    print(f"  отпечаток {payload['fingerprint']}")
    print("  ни лиц, ни координат, ни настоящего имени в ней нет — счётчики, "
          "места и отпечаток")
    print(f"  перепроверить позже: photoorg privacy verify {receipt_path}")

    if state.complete:
        return EXIT_OK
    print("\nОтказ: удаление НЕ завершено. Незакрытые места перечислены выше. "
          "Внешняя реплика закрывается человеком — командой "
          f"photoorg person confirm-forget {person_id} <цель>; пометка означает "
          "«подтверждено человеком», а не «проверено приложением».",
          file=sys.stderr)
    return EXIT_ERROR


def _forget_catalog_person(conn, config: Config, person_id: int, binding: dict | None):
    directory.check_forget_target(conn, person_id, binding)
    if faces.people.person(conn, person_id) is None:
        faces.people.forget_history(conn, person_id)
        return None
    crops = media.cache.face_crops_root(config.storage.cache)
    attached = (cache_packstore.attach(config) if media.cache.store(crops) is None
                else None)
    try:
        return faces.people.forget(conn, person_id, purge=True,
                                   crops_root=crops, cache_root=config.storage.cache)
    finally:
        if attached is not None:
            media.cache.forget_store(attached)
            attached.close()


def cmd_person_confirm_forget(config: Config, args: argparse.Namespace) -> int:
    """Ручное закрытие цели удаления, до которой приложение не дотягивается."""
    space = workspace.of_config(config)
    try:
        with locking.WriterLock(space.directory.with_name("person-forget.lock"),
                                purpose="person confirm-forget"):
            return _confirm_forget(config, space, args)
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY


def _confirm_forget(config: Config, space, args: argparse.Namespace) -> int:
    handle = directory.connect(space.directory)
    try:
        state = directory.forget_state(handle, args.id)
        if not state.targets:
            print(f"Отказ: удаление человека #{args.id} не начиналось",
                  file=sys.stderr)
            return EXIT_ERROR
        known = {item.target for item in state.targets}
        if args.target not in known:
            print(f"Отказ: цели {args.target!r} нет. Известны: "
                  f"{', '.join(sorted(known))}", file=sys.stderr)
            return EXIT_ERROR
        target = next(item for item in state.targets if item.target == args.target)
        if target.kind != "human":
            print("Отказ: техническую цель закрывает приложение после проверки. "
                  f"Повторите photoorg person forget {args.id} --purge.",
                  file=sys.stderr)
            return EXIT_ERROR
        directory.mark_forgotten(handle, args.id, args.target)
        handle.commit()
        state = directory.forget_state(handle, args.id)
    finally:
        handle.close()

    for target in state.targets:
        mark = {"done": "закрыто", "failed": "ОТКАЗ"}.get(target.state, "открыто")
        print(f"  [{mark:>8}] {target.target}"
              + (f" — {target.detail}" if target.detail else ""))

    if not state.complete:
        return EXIT_ERROR

    # Закрылась последняя цель — квитанция перевыпускается: та, что выпущена
    # `person forget`, перечисляет ещё открытые места и доказательством
    # завершённого удаления не является. Счётчики берутся из неё же: измерение
    # было одно, и повторять его нечем — удалять уже нечего.
    previous = privacy.latest_receipt(config, args.id)
    if not previous or not previous.get("removed"):
        print("Предупреждение: счётчики удаления недоступны. Квитанция "
              "подтверждает закрытие целей без счётчиков.", file=sys.stderr)
    payload = privacy.receipt(
        person_id=args.id, alias=state.alias or f"#{args.id}",
        totals=dict(previous.get("removed") or {}) if previous else {},
        targets=state.targets,
        external=list(faces.people.EXTERNAL_ARTIFACTS),
        measured_at=previous.get("measured_at") if previous else None,
        archives=previous.get("archives") if previous else None)
    path = privacy.write_receipt(config, payload)
    print(f"\nКвитанция перевыпущена: {path}")
    print(f"  отпечаток {payload['fingerprint']}")
    return EXIT_OK


def cmd_person_prototype(config: Config, args: argparse.Namespace) -> int:
    """Разрешает брать подтверждения человека в эталоны — или отзывает разрешение.

    Команда ничего не считает сама: она записывает решение, а прототипы строит
    по-прежнему один `faces suggest`. Второе место, где рождаются эталоны, — это
    второй ответ на вопрос «откуда взялся этот прототип», и через месяц они
    разойдутся.
    """
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    if not args.all and args.id is None:
        print("Отказ: назовите человека (photoorg person prototype <id>) или "
              "--all", file=sys.stderr)
        return EXIT_ERROR
    value = 0 if args.off else 1

    def operation(conn):
        if args.all:
            return conn.execute(
                "UPDATE people SET prototypes_from_confirmed = ? WHERE active = 1",
                (value,)).rowcount
        if conn.execute("SELECT 1 FROM people WHERE id = ?",
                        (args.id,)).fetchone() is None:
            raise review.ReviewError(f"человека #{args.id} нет в этом архиве")
        return conn.execute(
            "UPDATE people SET prototypes_from_confirmed = ? WHERE id = ?",
            (value, args.id)).rowcount

    try:
        changed = _person_write(config, operation)
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if value:
        print(f"Разрешено брать подтверждения в эталоны: людей {changed}.")
        print("Годятся не все подтверждения: лицо, непохожее на медоид своей "
              f"группы (сходство ниже {faces.identity.SIMILARITY_LOW}), эталоном "
              "не станет — кластер, названный целиком, обычно содержит и чужие "
              "лица.")
    else:
        print(f"Разрешение снято: людей {changed}. Эталонами снова считаются "
              "только подтверждения, сделанные по одному лицу.")
    print("Само построение — за photoorg faces suggest: решение записано, "
          "прототипы пересчитаются там.")
    return EXIT_OK


def cmd_person_circle(config: Config, args: argparse.Namespace) -> int:
    """Отметка «близкий круг»: единственное, что делает кадр защищённым от удаления."""
    space = workspace.of_config(config)
    handle = directory.connect(space.directory)
    try:
        row = directory.person(handle, args.id)
        if row is None:
            print(f"Отказ: человека #{args.id} нет в справочнике", file=sys.stderr)
            return EXIT_ERROR
        value = 0 if args.out else 1
        directory.update_person(handle, args.id, inner_circle=value)
        handle.commit()
        # Проекция во все архивы пространства: круг общий, и «свой» в одном
        # архиве обязан быть своим и во втором.
        for entry in space.archives:
            try:
                archive_config = entry.load(space.root)
            except ConfigError as exc:
                print(f"Архив {entry.id} пропущен: {exc}", file=sys.stderr)
                continue
            if not archive_config.storage.database.is_file():
                continue
            try:
                _person_write(archive_config, lambda conn: directory.project(handle, conn))
            except (locking.LockBusy, review.ReviewError) as exc:
                print(f"Архив {entry.id} пропущен: {exc}", file=sys.stderr)
    finally:
        handle.close()
    print(f'{row["name"]}: {"в близком круге" if value else "снят с близкого круга"}')
    print("Признак влияет ровно на одно — значимость кадра (photoorg significance). "
          "Ни на пороги, ни на распознавание он не действует.")
    return EXIT_OK


def cmd_deps(config: Config, args: argparse.Namespace) -> int:
    """Реестр зависимостей: что от чего зависит и что устарело (раздел 12.2)."""
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    conn = db.connect(config.storage.database, read_only=True)
    try:
        seen: dict[str, str] = {}
        nodes = dependencies.state(conn, seen)
        inputs = {name: dependencies.input_fingerprint(conn, name, seen)
                  for name in dependencies.INPUT_QUERIES}
    finally:
        conn.close()

    titles = {"stale": "устарело", "fresh": "соответствует", "unknown": "не отмечено"}
    print(f"{'результат':<32} {'строк':>8}  {'состояние':<14} зависит от")
    for item in nodes:
        depends = ", ".join(dependencies.INPUT_TITLES[name]
                            for name in item.node.inputs)
        print(f"{item.node.title:<32} {item.rows:>8}  "
              f"{titles[item.status]:<14} {depends}")
    stale = [item for item in nodes if item.status == "stale"]
    if stale:
        print("\nУстаревшее не пересчитывается само:")
        for item in stale:
            mark = "" if item.node.safe else "  ← трогает решения человека"
            print(f"  {item.node.title}: {item.node.command}{mark}")
    print("\nОтпечатки входов:")
    for name, value in inputs.items():
        print(f"  {dependencies.INPUT_TITLES[name]:<28} {value}")
    print("\n«Не отмечено» — результат, посчитанный до появления реестра: сказать "
          "про него «соответствует входам» было бы догадкой.")
    return EXIT_OK


def cmd_faces_lab(config: Config, args: argparse.Namespace) -> int:
    """Развёртка по порогу на замороженной выборке (раздел 12.5).

    Команда только считает и печатает: пороги меняются решением человека в
    интерфейсе, где рядом видны лица, на которых система ошибается. Числа без
    этих лиц выбирать порог не помогают — они не говорят, кого именно путают.
    """
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        current = faces.lab.measure(conn, worst=0)
        rows = [] if current.get("refused") else faces.lab.sweep(conn)
        past = faces.lab.history(conn, limit=5)
    finally:
        conn.close()

    if current.get("refused"):
        print(f'Не измерено: {current["refused"]}')
        return EXIT_OK

    thresholds = current["active"]
    source = "умолчания кода" if thresholds.default \
        else f'решение #{thresholds.decision_id} от {(thresholds.created_at or "")[:10]}'
    print(f'Манифест {current["manifest_hash"][:16]}, проверочных лиц '
          f'{current["holdout"]}, дистракторов {current["distractors"]}')
    print(f'Действующие пороги: сходство {thresholds.similarity_high:.2f}, '
          f'отрыв {thresholds.margin_min:.2f} ({source})\n')
    print(f"{'порог':>6}  {'в пакете':>8}  {'верных':>6}  {'точность':>8}  "
          f"{'нижняя':>7}  {'полнота':>7}  {'чужих':>6}")
    for row in rows:
        precision = "—" if row["precision"] is None else f'{row["precision"]:.1%}'
        recall = "—" if row["recall"] is None else f'{row["recall"]:.1%}'
        far = "—" if row["far"] is None else f'{row["far"]:.1%}'
        print(f'{row["similarity_high"]:>6.2f}  {row["batch"]:>8}  '
              f'{row["correct"]:>6}  {precision:>8}  {row["precision_low"]:>7.1%}  '
              f'{recall:>7}  {far:>6}')
    if past:
        print("\nПоследние решения о порогах:")
        for row in past:
            mark = " (действует)" if row["active"] else ""
            print(f'  {row["created_at"][:10]}  сходство '
                  f'{row["similarity_high"]:.2f}, отрыв {row["margin_min"]:.2f}'
                  f'{mark}  {row["note"] or ""}')
    print("\nПороги меняются в интерфейсе: /faces/lab — там рядом с числами видны "
          "лица, на которых система ошибается.")
    return EXIT_OK


# --- значимость (этап 5) -----------------------------------------------------

def cmd_significance_status(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    conn = db.connect(config.storage.database, read_only=True)
    try:
        counts = significance.summary(conn)
        circle = significance.circle(conn)
        freeable = counts["freeable"]
    finally:
        conn.close()

    names = significance.titles(counts["circle"])
    _print_rows([(names[name], counts[name]) for name in significance.VERDICTS]
                + [("людей в близком круге", counts["circle"])])
    if not circle:
        print("\nБлизкий круг пуст, поэтому кандидатов нет и быть не может: "
              "утверждение «никого из круга» бессмысленно, пока круг не назван. "
              "Отметьте своих: photoorg person circle <id>")
        return EXIT_OK
    print("\nВ круге: " + ", ".join(row["name"] for row in circle))
    print(f'Кандидаты весят {_human_bytes(freeable)} — число справочное, в решение '
          "оно не входит.")
    print("Кадры с нерешёнными лицами в кандидаты не попадают: предположение "
          "системы основанием для удаления не становится.")
    return EXIT_OK


def cmd_significance_list(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    conn = db.connect(config.storage.database, read_only=True)
    try:
        try:
            rows = significance.media(conn, verdict=args.verdict, limit=args.limit)
        except review.ReviewError as exc:
            print(f"Отказ: {exc}", file=sys.stderr)
            return EXIT_ERROR
    finally:
        conn.close()

    if not rows:
        print(f"Кадров в состоянии «{significance.VERDICT_TITLES[args.verdict]}» нет")
        return EXIT_OK
    for row in rows:
        print(f'{row["id"]:>7}  {(row["taken_at"] or "дата неизвестна")[:10]}  '
              f'лиц {row["faces"]:>2}, решено {row["decided_faces"]:>2}  '
              f'{row["rel_path"]}')
    print(f"\nПоказано {len(rows)}. Удаление — только через корзину и только "
          "через интерфейс: страница подтверждения называет, что произойдёт с "
          "файлом и с репликами синхронизации.")
    return EXIT_OK


# --- geo --------------------------------------------------------------------

def cmd_geo_extract(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="geo extract")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        if not args.quiet:
            print("Читаются только файлы, у которых координаты уже видел этап 2: "
                  "вопрос этого прохода не «есть ли координата», а чем она "
                  "является — показаниями приёмника или дописанной в 2018 году.")
        result = geo.extract(config, conn, restart=args.restart,
                             progress=_progress_printer(args.quiet))
        report = geo.write_extract_report(config, conn, result)
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    counters = result.counters
    print(f"Прогон #{result.run_id}: {result.status}, {counters.seconds} с")
    rows = [
        ("отобрано файлов", counters.pending),
        ("прочитано", counters.read),
        ("импортировано координат", counters.imported),
        ("родной GPS", counters.exif),
        ("геотегированы постфактум (2018)", counters.legacy),
        ("высот отброшено", counters.altitude_dropped),
        ("со временем GPS", counters.with_gps_datetime),
        ("координат уже нет в файле", counters.without_gps),
        ("непригодных координат", counters.invalid),
        ("ручных значений сохранено", counters.manual_kept),
        ("ошибок", counters.errors),
    ]
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value:>8}")
    if counters.altitude_dropped:
        # Знак «минус» (U+2212) здесь недопустим: консоль Windows в cp1251 его
        # не кодирует и команда падает на печати итогов уже после работы.
        print("Высота файлов кампании 2018 не импортирована: измерено "
              "-9879…+10711 м. Очистка её в оригиналах — этап 7б.4.")
    print(f"Отчёт: {report}")
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


def cmd_geo_cluster(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="geo cluster")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        result = geo.cluster(config, conn, eps_m=args.eps,
                             min_samples=args.min_samples,
                             progress=_progress_printer(args.quiet))
        report = geo.write_cluster_report(config, conn, result)
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    counters = result.counters
    print(f"Прогон #{result.run_id}: {result.status}, {counters.seconds} с")
    rows = [
        ("точек с координатами", counters.points),
        ("ручных мест", counters.manual_places),
        ("попало в ручные места", counters.in_manual_place),
        ("попало в прежние места", counters.in_existing_place),
        ("кластеризовано", counters.clustered),
        ("шум (места нет)", counters.noise),
        ("новых мест", counters.new_places),
        ("прежних мест переиспользовано", counters.reused_places),
        ("мест закрыто (без фотографий)", counters.retired_places),
        ("сменило место", counters.moved),
        ("геокодировано мест", counters.geocoded),
        ("ручных привязок сохранено", counters.manual_memberships),
    ]
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value:>8}")
    for note in result.notes:
        print(note)
    print("Привязка к вычисленному месту — предположение; подтверждены только "
          "ручные места и ручные привязки.")
    print(f"Отчёт: {report}")
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


def cmd_geo_build_index(config: Config, args: argparse.Namespace) -> int:
    """Индекс географических названий из справочника GeoNames.

    Индекс общий на рабочее пространство и лежит рядом со справочником, а не в
    базе архива: он производен от файлов дампа, и копия в каждой архивной базе
    означала бы несколько состояний одного факта.
    """
    from .geo import gazetteer  # noqa: PLC0415 — нужен только этой команде

    try:
        result = gazetteer.build(config.storage.geodata, force=args.force)
    except gazetteer.IndexMissing as exc:
        print(f"Индекс не собран: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if not result["built"]:
        print(f"Индекс уже собран по этому дампу: {result['features']} мест, "
              f"{result['names']} названий. Пересобрать — --force.")
        return EXIT_OK
    print(f"Индекс собран: {result['features']} мест, {result['names']} названий "
          f"на кириллице и латинице.")
    print(f"Набор данных: {result['dataset']}")
    print("Улиц и домов в нём нет — GeoNames содержит населённые пункты.")
    return EXIT_OK


def cmd_geo_status(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        summary = geo.status_summary(conn)
        rows = geo.coverage(conn)
        stale = geo.candidates.summary(conn)
    finally:
        conn.close()

    print(f"Файлов проиндексировано: {summary['files']}")
    print(f"  с координатами         {summary['points']:>8}")
    print(f"  из них 2018 (по треку) {summary['legacy']:>8}")
    print(f"  без координат          {summary['files'] - summary['points']:>8}")
    print(f"Мест: {summary['places']} (ручных {summary['manual']}), "
          f"привязано фотографий {summary['memberships']}")

    if stale["date_stale"]:
        print(f"\nУстарело после коррекции даты: {stale['date_stale']} кандидатов, "
              f"из них подтверждённых {stale['date_stale_confirmed']}.")
        print("Координата и GPS-время у них вычислены из прежней даты кадра. "
              "Запись в оригиналы заблокирована: photoorg geo revoke-stale, "
              "затем geo candidates и подтверждение заново.")
    print("\nПокрытие по годам:")
    print(f"  {'год':<6} {'файлов':>8} {'с GPS':>8} {'доля':>7} {'из них 2018':>12}")
    for row in rows:
        total = row["total"] or 0
        with_gps = row["with_gps"] or 0
        share = f"{with_gps / total * 100:.0f}%" if total else "—"
        print(f"  {(row['year'] or '—'):<6} {total:>8} {with_gps:>8} {share:>7} "
              f"{row['legacy'] or 0:>12}")
    return EXIT_OK


# --- geo: внешние треки (этап 7б) -------------------------------------------

def _print_rows(rows: list[tuple[str, object]]) -> None:
    width = max((len(name) for name, _ in rows), default=0)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value:>8}")


def cmd_geo_import_tracks(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    only = None
    if args.only is not None:
        only = [name for part in args.only.split(",") if (name := part.strip())]
        if not only:
            print("Отказ: --only требует хотя бы один тип источника", file=sys.stderr)
            return EXIT_CONFIG

    try:
        with (locking.WriterLock(config.storage.lock_file, purpose="geo import-tracks"),
              closing(db.connect(config.storage.database)) as conn):
            result = geo.import_tracks(config, conn, only=only,
                                       progress=_progress_printer(args.quiet))
            report = geo.write_tracks_report(config, conn, result)
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    if not args.quiet:
        print()
    counters = result.counters
    print(f"Прогон #{result.run_id}: {result.status}, {counters.seconds} с")
    _print_rows([
        ("источников", counters.sources),
        ("прочитано записей", counters.read),
        ("принято точек", counters.accepted),
        ("отброшено", counters.rejected),
        ("сдвинуто поправкой импорта", counters.shifted),
        ("помечено дубликатами", counters.duplicates),
        ("точек в базе (без дублей)", counters.points_total),
        ("источников с отказом", counters.failed_sources),
        ("источников выключено", counters.deactivated),
        ("работают на прежних точках", counters.stale_sources),
    ])
    for note in result.notes:
        print(note)
    if counters.shifted:
        print("Поправка времени применена на импорте: точки хранятся в настоящем "
              "UTC, и сопоставление о дефекте источника знать не обязано. "
              "Какому источнику и почему — в отчёте.")
    print(f"Отчёт: {report}")

    if result.status == "partial":
        if not args.allow_stale:
            print("\nОтказ: прогон частичный — часть источников не обновилась, и "
                  "подбор пойдёт по устаревшему срезу трека. Устраните причину "
                  "либо повторите с --allow-stale, если прежние точки заведомо "
                  "годятся.", file=sys.stderr)
            return EXIT_ERROR
        print("\nПрогон частичный, но принят флагом --allow-stale: перечисленные "
              "источники работают на прежних точках.")
        return EXIT_OK
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


def cmd_geo_offsets(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="geo offsets")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        result = geo.build_offsets(config, conn, solve=not args.no_solve,
                                   progress=_progress_printer(args.quiet))
        report = geo.write_offsets_report(config, conn, result)
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    counters = result.counters
    print(f"Прогон #{result.run_id}: {result.status}, {counters.seconds} с")
    _print_rows([
        ("файлов со временем GPS", counters.legacy_files),
        ("групп рассмотрено", counters.groups),
        ("сдвигов восстановлено из EXIF", counters.recovered),
        ("групп с родным GPS (не поправка)", counters.native_gps),
        ("групп подобрано численно", counters.solved_groups),
        ("из них принято", counters.solved),
        ("отклонено: минимум плоский", counters.flat_minimum),
        ("групп без трека", counters.no_track),
    ])
    if counters.flat_minimum:
        print("Съёмка, простоявшая на месте, даёт одинаковую медиану при любом "
              "сдвиге: для неё сдвиг не назначен, а неопределённость кандидатов "
              "увеличена.")
    print(f"Отчёт: {report}")
    print("Сдвиги кампании 2018 сохранены вне файлов — до этого они существовали "
          "в единственном экземпляре внутри самих оригиналов.")
    return EXIT_OK


def cmd_geo_offsets_set(config: Config, args: argparse.Namespace) -> int:
    """Ручная поправка часов на съёмку (7б.2, способ `manual`).

    Нужна там, где численный подбор бессилен: у камеры нет ни GPS-модуля, ни
    записанного пояса, и ни один кадр съёмки координаты не имеет — подбирать не
    от чего. Человек при этом видит ответ на гистограмме: съёмка в 09–11 по
    часам камеры против точек трека в 06–08 UTC — это часовой пояс.
    """
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    try:
        seconds = review.parse_offset(args.offset)
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="geo offsets set")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        conn.execute("BEGIN IMMEDIATE")
        frames = geo.offsets.frames_in_scope(conn, args.scope)
        if not frames:
            print(f"Отказ: съёмки «{args.scope}» нет среди проиндексированных "
                  "кадров. Ключ берётся из отчёта кандидатов или из «photoorg geo "
                  "groups» целиком, вместе с обоими разделителями.", file=sys.stderr)
            return EXIT_ERROR
        _, day, camera = geo.offsets.parts_of(args.scope)
        geo.offsets.save(conn, scope_value=args.scope, seconds=seconds,
                         method=geo.offsets.METHOD_MANUAL, run_id=None,
                         camera=camera, day=day, samples=frames)
        conn.commit()
    finally:
        conn.close()
        lock.release()

    print(f"Поправка {review.format_offset(seconds)} сохранена на {frames} кадров съёмки "
          f"«{args.scope}»")
    print("Дата съёмки не изменилась: поправка применяется только ко времени "
          "сопоставления с треком. Пересчитайте кандидатов: photoorg geo candidates")
    return EXIT_OK


def cmd_geo_zone(config: Config, args: argparse.Namespace) -> int:
    """Чувствительные геозоны: перечень, добавление, удаление.

    Зона правит только то, что выходит наружу, — выгрузки и карточку. Записи в
    оригиналы она не касается: правка файлов архива идёт отдельной командой с
    копией и откатом, и делать необратимое побочным следствием настройки показа
    нельзя.
    """
    from .geo import zones as zones_mod  # noqa: PLC0415

    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    if args.remove is not None:
        conn = db.connect(config.storage.database)
        try:
            conn.execute("BEGIN IMMEDIATE")
            gone = zones_mod.remove(conn, args.remove)
            conn.commit()
        finally:
            conn.close()
        print(f"Зона {args.remove} удалена" if gone
              else f"Зоны {args.remove} нет")
        return EXIT_OK if gone else EXIT_ERROR

    if args.name:
        if args.at is None or args.radius is None:
            print("Нужны --at «широта,долгота» и --radius в метрах",
                  file=sys.stderr)
            return EXIT_ERROR
        try:
            latitude, _, longitude = args.at.partition(",")
            values = (float(latitude), float(longitude))
        except ValueError:
            print("--at пишется как 55.75,37.60", file=sys.stderr)
            return EXIT_ERROR
        conn = db.connect(config.storage.database)
        try:
            conn.execute("BEGIN IMMEDIATE")
            zone_id = zones_mod.add(conn, name=args.name, latitude=values[0],
                                    longitude=values[1], radius_m=args.radius,
                                    policy=args.policy, precision=args.precision,
                                    note=args.note)
            conn.commit()
        except zones_mod.ZoneError as exc:
            conn.rollback()
            print(f"Отказ: {exc}", file=sys.stderr)
            return EXIT_ERROR
        finally:
            conn.close()
        print(f"Зона {zone_id} заведена: {args.name}, политика {args.policy}")
        return EXIT_OK

    conn = db.connect(config.storage.database, read_only=True)
    try:
        rules = zones_mod.load(conn)
    finally:
        conn.close()
    if not rules:
        print("Чувствительных геозон нет. Завести: photoorg geo zone "
              "--name «Дом» --at 55.75,37.60 --radius 300 --policy hide")
        return EXIT_OK
    print(f"{'id':>4} {'политика':<9} {'радиус':>9}  название")
    for zone in rules:
        print(f"{zone.id:>4} {zone.policy:<9} {zone.radius_m:>8.0f}м  {zone.name}")
    print("\nЗона правит выгрузки и карточку. Оригинальный EXIF не меняется "
          "никогда: для этого есть photoorg exif write с копией и откатом.")
    return EXIT_OK


def _hms(seconds: int) -> str:
    """Сдвиг часов человеку: `+3:00:00`, а не 10800."""
    sign = "-" if seconds < 0 else "+"
    value = abs(int(seconds))
    return f"{sign}{value // 3600}:{value % 3600 // 60:02d}:{value % 60:02d}"


def cmd_geo_calibration(config: Config, args: argparse.Namespace) -> int:
    """Кусочная шкала поправок часов одной камеры. Ничего не применяет.

    Отчёт, а не команда: граница отрезка меняет координаты кадров, и принимать
    её молча нельзя. Здесь видно, из чего шкала получена и что изменится, —
    решение остаётся за человеком.
    """
    from .geo import calibration  # noqa: PLC0415

    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        if not args.camera:
            rows = calibration.cameras(conn)
            if not rows:
                print("Подневных поправок часов нет — выполните photoorg geo offsets")
                return EXIT_OK
            print(f"{'камера':<28} {'дней':>6} {'кадров':>8}  период")
            for row in rows:
                print(f"{row['camera']:<28} {row['days']:>6} "
                      f"{row['samples'] or 0:>8}  {row['first_day']}…{row['last_day']}")
            print("\nОтчёт по одной: photoorg geo calibration --camera «модель»")
            return EXIT_OK
        found = calibration.report(conn, args.camera, limit=args.segments,
                                   shown=args.limit)
    finally:
        conn.close()

    if not found.observations:
        print(f"У камеры «{args.camera}» подневных поправок нет — сравнивать нечего")
        return EXIT_OK

    print(f"Камера: {found.camera}")
    print(f"Наблюдений (день × папка): {len(found.observations)}")
    print(f"Единый сдвиг сейчас: {_hms(found.single)}\n")

    if not found.segments:
        print("Отрезков со стабильным сдвигом не набралось: наблюдений мало "
              "либо они разрознены. Единый сдвиг остаётся лучшим описанием.")
        return EXIT_OK

    print(f"{'период':<25} {'сдвиг':>10} {'дней':>6} {'кадров':>8} {'разброс':>9}")
    for item in found.segments:
        print(f"{item.first_day + '…' + item.last_day:<25} "
              f"{_hms(item.seconds):>10} {item.observations:>6} "
              f"{item.samples:>8} {_hms(item.spread):>9}")

    if not found.worth_it:
        print("\nОтрезок один: кусочная шкала здесь — тот же единый сдвиг, "
              "записанный длиннее.")
        return EXIT_OK

    print(f"\nИзменится кадров: {found.changed_total}, останутся как были: "
          f"{found.unchanged}")
    if found.uncovered:
        print(f"Наблюдений вне отрезков: {found.uncovered} — одиночные дни, о "
              "которых шкала молчит; для них действует прежний единый сдвиг.")
    for item in found.changed[:args.limit]:
        print(f"  {item['day']}  {_hms(item['was'])} → {_hms(item['becomes'])}  "
              f"{item['rel_path']}")
    if found.changed_total > len(found.changed):
        print(f"  … и ещё {found.changed_total - len(found.changed)}")
    print("\nНичего не применено: команда только показывает. Поправку на съёмку "
          "ставит photoorg geo offsets-set.")
    return EXIT_OK


def cmd_geo_candidates(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="geo candidates")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        result = geo.build_candidates(config, conn,
                                      progress=_progress_printer(args.quiet))
        report = geo.write_candidates_report(config, conn, result)
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    counters = result.counters
    print(f"Прогон #{result.run_id}: {result.status}, {counters.seconds} с")
    _print_rows([
        ("кадров без координат", counters.pending),
        ("съёмок рассмотрено", counters.groups),
        ("предложено координат", counters.suggested),
        ("из них интерполяцией", counters.interpolated),
        ("из них ближайшей точкой", counters.nearest),
        ("статичных съёмок", counters.static_groups),
        ("отказ: далеко по времени", counters.too_far_in_time),
        ("отказ: неопределённость велика", counters.too_uncertain),
        ("отказ: трека нет", counters.no_track),
        ("кадров старше любого трека", counters.before_tracks_exist),
        ("решений человека сохранено", counters.kept_decided),
        ("изменилось во время расчёта", counters.retry_frames),
        ("снято устаревших предложений", counters.dropped_stale),
    ])
    if counters.before_tracks_exist:
        print(f"{counters.before_tracks_exist} кадров сняты раньше самого раннего "
              "доступного трека: текущие источники не дают кандидатов. Можно "
              "проверить другой источник либо привязать событие вручную — "
              "photoorg geo place-event.")
    for note in result.notes:
        print(note)
    print("Кандидат — предположение. Подтверждайте съёмками: photoorg serve → "
          "Координаты, либо photoorg geo confirm <ключ>.")
    print(f"Отчёт: {report}")
    return EXIT_OK if result.status == "completed" else EXIT_ERROR


def cmd_geo_groups(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        rows = geo.candidates.groups(conn, status=args.status, limit=args.limit)
    finally:
        conn.close()

    if not rows:
        print(f"Съёмок со статусом {args.status} нет")
        return EXIT_OK
    print(f"{'кадров':>7} {'неопределённость':>18} {'сдвиг часов':<28} съёмка")
    for row in rows:
        print(f"{row['frames']:>7} {row['best_m']:>7.0f}…{row['worst_m']:<10.0f} "
              f"{row['offset_method'] or '—':<28} {row['group_key']}")
    print("\nПодтвердить: photoorg geo confirm \"<ключ съёмки>\"")
    return EXIT_OK


def cmd_next(config: Config, args: argparse.Namespace) -> int:
    """Очередь «лучший следующий час» в терминале.

    То же, что показывает страница `/next`, и теми же числами: интерфейс и
    командная строка обязаны отвечать на вопрос «с чего начать» одинаково,
    иначе одна из двух версий начнёт врать первой.
    """
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        chosen = worklist.plan(conn, minutes=args.minutes, focus=args.focus)
    finally:
        conn.close()

    for text in chosen["blocked"]:
        print(f"Пропущено: {text}\n")

    if not chosen["tasks"]:
        print("Предлагать нечего: работа этого вида либо закончилась, либо ещё "
              "не собрана (faces cluster, geo candidates, dups scan).")
    else:
        print(f"На {chosen['minutes']} минут — {len(chosen['tasks'])} дел, "
              f"{chosen['frames']} кадров, "
              f"оценка {worklist.human_seconds(chosen['seconds'])}:\n")
        for number, task in enumerate(chosen["tasks"], start=1):
            print(f"{number:>3}. {task.title}  "
                  f"[{worklist.KIND_TITLES[task.kind]}]")
            print(f"     {task.frames} кадров за "
                  f"{worklist.human_seconds(task.seconds)} — "
                  f"{task.priority:.2f} кадра/с")
            for reason in task.reasons:
                print(f"     · {reason}")
            print(f"     /a/{config.archive_id}{task.url}")

    print("\nОсталось всего:")
    for kind, values in chosen["totals"].items():
        extra = ""
        if values.get("bytes_freed"):
            extra = f", {worklist.human_bytes(values['bytes_freed'])} места"
        print(f"  {worklist.KIND_TITLES[kind]:<28} {values['items']:>6} шт, "
              f"{values['frames']:>7} кадров{extra}")
    return EXIT_OK


def cmd_geo_decide(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    action = geo.candidates.confirm_group if args.geo_command == "confirm" \
        else geo.candidates.reject_group
    try:
        count = _places_write(config, lambda conn: action(conn, args.key))
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if args.geo_command == "confirm":
        print(f"Подтверждено кадров: {count}")
        print("Координаты записаны в базу с источником inferred-track. В оригиналы "
              "ничего не записано: это отдельная команда geo export-write-job.")
    else:
        print(f"Отклонено кадров: {count}")
    return EXIT_OK


def cmd_geo_revoke_stale(config: Config, args: argparse.Namespace) -> int:
    """Снимает подтверждения, устаревшие после коррекции даты кадра."""
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    try:
        count = _places_write(config, geo.candidates.revoke_stale)
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if not count:
        print("Устаревших по дате подтверждений нет.")
        return EXIT_OK
    print(f"Снято подтверждений: {count}")
    print("Координаты с источником inferred-track у этих кадров удалены; родной "
          "GPS и ручная привязка события не затронуты.")
    print("Дальше: photoorg geo candidates — подбор по действующей дате, затем "
          "подтвердите съёмки заново.")
    return EXIT_OK


def cmd_geo_place_event(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    try:
        result = _places_write(config, lambda conn: geo.candidates.place_event(
            conn, args.dir, args.lat, args.lon, accuracy_m=args.radius,
            only_without_gps=not args.overwrite, detailed=True))
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Новых привязок: {result['new']}, замен: {result['replaced']}, "
          f"пропусков: {result['skipped']}.")
    print(f"Проверить возможность отмены: photoorg geo undo-place {result['id']}")
    print(f"Источник — ручная привязка, заявленная точность {args.radius:.0f} м: это "
          "радиус места съёмки, а не точка, где стоял фотограф.")
    return EXIT_OK


def cmd_geo_undo_place(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    try:
        if args.apply:
            result = _places_write(
                config, lambda conn: geo.candidates.undo_placement(conn, args.batch))
        else:
            conn = db.connect(config.storage.database, read_only=True)
            try:
                conn.execute("BEGIN")
                result = geo.candidates.placement_plan(conn, args.batch)
            finally:
                conn.close()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if result["undone_at"]:
        print(f"Пакет отменён. Прежние координаты восстановлены для {result['placed']} кадров.")
        return EXIT_OK
    if result["conflicts"] or result["missing"]:
        print(f"Пакет сохранился без изменений. Нет в журнале: {result['missing']}, "
              f"изменились: {len(result['conflicts'])}.", file=sys.stderr)
        for frame in result["conflicts"]:
            print(f"  #{frame['id']} {frame['name']}: {frame['reason']}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Можно отменить привязку {result['placed']} кадров. "
          "Для применения повторите команду с --apply.")
    return EXIT_OK


def cmd_geo_export_write_job(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    kind = geo.writejob.KIND_ALTITUDE if args.altitude else geo.writejob.KIND_WRITE
    conn = db.connect(config.storage.database, read_only=True)
    try:
        if not args.quiet:
            print("Считаются контрольные суммы затрагиваемых файлов: манифест "
                  "обязан фиксировать, какой именно файл будет изменён.")
        job = geo.writejob.export(config, conn, backup=args.backup, kind=kind,
                                  progress=_progress_printer(args.quiet))
    except review.ReviewError as exc:
        print(f"\nОтказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()

    if not args.quiet:
        print()
    print(f"Задание: {job.args_path}")
    print(f"Манифест: {job.manifest_path}")
    print()
    for line in geo.writejob.instructions(job, config.exiftool_path):
        print(line)
    return EXIT_OK


def cmd_geo_verify_write(config: Config, args: argparse.Namespace) -> int:
    try:
        job = geo.writejob.load_manifest(args.manifest)
    except (OSError, ValueError, KeyError) as exc:
        print(f"Манифест не прочитан: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if args.before:
        try:
            result = geo.writejob.verify_before(job)
        except (OSError, review.ReviewError) as exc:
            print(f"Отказ: {exc}", file=sys.stderr)
            return EXIT_ERROR
        print(f"Проверено файлов: {result.checked}, совпало {result.matched}")
        if result.changed_before_write:
            print(f"Изменились после формирования задания: "
                  f"{len(result.changed_before_write)} — исключены из задания")
            for path in result.changed_before_write[:20]:
                print(f"  {path}")
        if result.missing:
            print(f"Недоступны: {len(result.missing)}")
            for path in result.missing[:20]:
                print(f"  {path}")
        if result.invalid_backup:
            print(f"Нет отдельной проверенной копии: {len(result.invalid_backup)}")
            for path in result.invalid_backup[:20]:
                print(f"  {path}")
        if not result.matched:
            print("Нет файлов, допущенных к записи. ExifTool запускать не нужно.",
                  file=sys.stderr)
            return EXIT_ERROR
        if result.excluded:
            print(f"\nЗадание перезаписано без выбывших: {job.args_path}")
        print("\nТеперь запустите ExifTool:")
        print(f'  "{config.exiftool_path}" -@ "{job.args_path}"')
        return EXIT_OK

    try:
        result = geo.writejob.verify_after(config, job)
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Проверено файлов: {result.checked}, координаты совпали {result.matched}")
    if result.mismatched:
        print(f"Расхождения: {len(result.mismatched)}")
        for item in result.mismatched[:20]:
            print(f"  {item['path']}\n    ожидалось {item['expected']}, "
                  f"фактически {item['actual']}")
    if result.missing:
        print(f"Не прочитаны: {len(result.missing)}")
    print("Сверка сравнивает файлы с манифестом; база координат не менялась.")
    return EXIT_OK if result.ok else EXIT_ERROR


# --- places -----------------------------------------------------------------

def _places_write(config: Config, operation):
    if not config.storage.database.is_file():
        raise review.ReviewError("База не создана — запустите photoorg init")
    with (locking.WriterLock(config.storage.lock_file, purpose="places"),
          closing(db.connect(config.storage.database)) as conn, conn):
        conn.execute("BEGIN IMMEDIATE")
        return operation(conn)


def cmd_places_list(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        rows = geo.places.list_places(conn, include_merged=args.all)
    finally:
        conn.close()

    if not rows:
        print("Мест нет — задайте ручные (photoorg places add) и запустите "
              "photoorg geo cluster")
        return EXIT_OK

    print(f"{'id':>5} {'тип':<8} {'фото':>7} {'радиус':>8}  место")
    for row in rows:
        kind = "ручное" if row["kind"] == geo.places.KIND_MANUAL else "кластер"
        if not row["active"]:
            kind = f"слито→{row['merged_into']}"
        print(f"{row['id']:>5} {kind:<8} {row['member_count']:>7} "
              f"{row['radius_m']:>7.0f}м  {row['name']}")
    return EXIT_OK


def cmd_places_add(config: Config, args: argparse.Namespace) -> int:
    try:
        place_id = _places_write(config, lambda conn: geo.places.add_place(
            conn, args.name, args.lat, args.lon, args.radius,
            exclude_from_clustering=not args.include_in_clustering))
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Добавлено место #{place_id}: {args.name}")
    print("Ручное место участвует в привязке первым и не изменяется "
          "кластеризацией.")
    return EXIT_OK


def cmd_places_rename(config: Config, args: argparse.Namespace) -> int:
    try:
        _places_write(config, lambda conn: geo.places.rename(conn, args.id, args.name))
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Место #{args.id}: {args.name}")
    print("Ручное название пересчёт кластеров не затирает.")
    return EXIT_OK


def cmd_places_radius(config: Config, args: argparse.Namespace) -> int:
    try:
        _places_write(config,
                      lambda conn: geo.places.set_radius(conn, args.id, args.radius))
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Место #{args.id}: радиус {args.radius:.0f} м")
    return EXIT_OK


def cmd_places_merge(config: Config, args: argparse.Namespace) -> int:
    try:
        moved = _places_write(
            config, lambda conn: geo.places.merge(conn, args.source, args.target))
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Место #{args.source} слито в #{args.target}: перенесено {moved} фотографий")
    return EXIT_OK


def cmd_places_split(config: Config, args: argparse.Namespace) -> int:
    try:
        created = _places_write(config, lambda conn: geo.places.split(
            conn, args.id, eps_m=args.eps, min_samples=args.min_samples))
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Место #{args.id} разделено, создано: "
          + ", ".join(f"#{item}" for item in created))
    return EXIT_OK


# --- архивы рабочего пространства -------------------------------------------

def cmd_archives(config: Config, args: argparse.Namespace) -> int:
    """Что вообще есть в рабочем пространстве и в каком оно состоянии."""
    space = workspace.of_config(config)
    print(f"Справочник людей: {space.directory}"
          + ("" if space.directory.is_file() else "  (ещё не создан)"))
    print(f"Файл пространства: {space.path or 'нет — один архив из config.toml'}")
    print()
    print(f"{'id':<14} {'файлов':>9}  {'база':>9}  архив")
    for entry in space.archives:
        try:
            archive_config = entry.load(space.root)
        except ConfigError as exc:
            print(f"{entry.id:<14} {'—':>9}  {'—':>9}  ОТКАЗ: {exc}")
            continue
        database = archive_config.storage.database
        if not database.is_file():
            print(f"{entry.id:<14} {'—':>9}  {'нет':>9}  "
                  f"{archive_config.archive.path}")
            continue
        conn = db.connect(database, read_only=True)
        try:
            files = conn.execute(
                "SELECT COUNT(*) AS n FROM media_files").fetchone()["n"]
        finally:
            conn.close()
        size = database.stat().st_size / 1e6
        print(f"{entry.id:<14} {files:>9}  {size:>8.0f}М  {archive_config.archive.path}")
    return EXIT_OK


# --- serve ------------------------------------------------------------------

def cmd_serve(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    # Схема проверяется до старта, а не при первом запросе. `serve` миграций не
    # применяет намеренно — это делает `init` под `catalog.lock`, — но и молча
    # подниматься на устаревшей схеме нельзя: новый код на старой базе отвечает
    # пятисоткой на странице, а не понятным отказом (FINDINGS, 2026-08-12).
    conn = db.connect(config.storage.database, read_only=True)
    try:
        pending = db.pending(conn)
    finally:
        conn.close()
    if pending:
        print("Отказ: база отстала по схеме. Не применены миграции: "
              + ", ".join(f"{m.version:03d}-{m.name}" for m in pending)
              + ".\nПрименить: photoorg init (остановив службу).", file=sys.stderr)
        return EXIT_ERROR

    socket_path = args.socket or config.web.socket
    if socket_path:
        if args.host or args.port is not None:
            print("--socket несовместим с --host/--port: это два "
                  "взаимоисключающих способа слушать.", file=sys.stderr)
            return EXIT_ERROR
        # Требование стоит в конфигурации в ветке `[web].socket`, и флаг,
        # перекрывающий отсутствующий ключ, его обходил. С пустым списком
        # проверка `Host` отвергает и собственный адрес сервера: 403 на каждой
        # странице через прокси. Правило то же, что в `config.load`, и отказ
        # тот же — служба, которая никому не отвечает, хуже неподнявшейся.
        if not config.web.allowed_hosts:
            raise ConfigError(
                "--socket, как и [web].socket, требует [web].allowed_hosts — "
                "списка имён, допустимых в заголовке Host. При TCP список "
                "брался из адреса привязки, у сокета адреса нет, и узнать его "
                "неоткуда.")
        space = workspace.of_config(config)
        # Сокет отдаёт наружу только Apache, и с 2026-10-21 он отдаёт его по TLS
        # (photos.example.org, deploy/apache-vhost.conf). Схема `http://` печатала бы
        # адрес открытого порта, на котором имя только уводит на https.
        public = f"https://{config.web.allowed_hosts[0]}{config.web.root_path}/"
        server = web.create(space, socket_path=socket_path,
                            root_path=config.web.root_path,
                            allowed_hosts=config.web.allowed_hosts,
                            token=config.web.token,
                            password_hash=config.web.password_hash,
                            public_url=public)
        print(f"Интерфейс: {web.address_of(server)}")
        print(f"Слушает сокет {socket_path}. Наружу отдаёт обратный прокси; "
              "прямого TCP-порта у интерфейса нет намеренно.")
    else:
        # Умолчания берутся из `[web]`, флаги их перекрывают. Значение `None`
        # означает «флаг не задан»: `--port 0` — осмысленная величина, и отличить
        # её от отсутствия флага по самому числу нельзя.
        host = config.web.host if args.host is None else args.host
        port = config.web.port if args.port is None else args.port
        allow_non_loopback = args.allow_non_loopback or config.web.allow_non_loopback

        if not web.is_loopback(host) and not allow_non_loopback:
            print(f"Отказ: {host} — не loopback. Интерфейс отдаёт личные "
                  "фотографии, координаты и в дальнейшем биометрию; выставлять его в "
                  "сеть можно только осознанно — флагом --allow-non-loopback или "
                  "[web].allow_non_loopback в конфигурации.",
                  file=sys.stderr)
            return EXIT_ERROR

        space = workspace.of_config(config)
        server = web.create(space, host=host, port=port, token=config.web.token,
                            password_hash=config.web.password_hash)
        # Постоянный токен в stdout — это постоянный ключ в файле журнала:
        # автозапуск перенаправляет вывод в `serve-task.log`, а журналы тайлят,
        # пересылают и реплицируют. Одноразовый жил там до перезапуска,
        # постоянный лежал бы вечно. Пароль не печатается по той же причине,
        # усиленной вдвое: его знает человек.
        print("Интерфейс: "
              f"{web.url_of(server) if server.app.session.ephemeral else web.address_of(server)}")

    if len(space.archives) > 1:
        print("Архивы: " + ", ".join(f"{entry.id} ({entry.title})"
                                     for entry in space.archives))
    if config.web.password_hash:
        print("Вход по паролю — в конфигурации только его scrypt-запись, сам "
              "пароль не хранится нигде. Форма отправляет его телом запроса, "
              "поэтому он не попадает ни в историю браузера, ни в журнал "
              "обращений обратного прокси. Дальше неделю работает cookie, "
              "продлеваясь на каждом заходе. Ctrl+C — остановить.")
    elif config.web.token:
        print("Токен постоянный — он в [web].token конфигурации, и в вывод не "
              "печатается. Откройте адрес и введите его в форму входа: она "
              "отправляет токен телом запроса, поэтому он не попадает ни в "
              "историю браузера, ни в журнал обращений обратного прокси. "
              "Дальше работает cookie. Ctrl+C — остановить.")
    else:
        print("Токен действует до завершения команды. Ctrl+C — остановить.")
    if not socket_path and not web.is_loopback(host):
        print(f"ВНИМАНИЕ: сервер слушает {host} — не loopback-адрес. Архив "
              "доступен всей сети по открытому http.", file=sys.stderr)

    try:
        web.run(server)
    except KeyboardInterrupt:
        print("\nОстановлено")
    return EXIT_OK


# --- web --------------------------------------------------------------------

def cmd_web_password(config: Config, args: argparse.Namespace) -> int:
    """Создаёт scrypt-запись пароля интерфейса для `[web].password_hash`.

    Пароль спрашивается, а не берётся ключом командной строки: аргумент осел бы
    в истории оболочки и был бы виден в списке процессов всем на машине.

    Готовая строка печатается, а не вписывается в `config.toml` сама. Писателя
    TOML у проекта нет, и заводить его ради одной строки значило бы, что
    комментарии и порядок ключей в конфигурации переживают команду по
    случайности, а не по устройству. Правка руками стоит одной вставки и делает
    очевидным, какой файл изменился.
    """
    try:
        first = getpass.getpass("Пароль интерфейса: ")
        second = getpass.getpass("Ещё раз: ")
    except (EOFError, KeyboardInterrupt):
        print("\nОтменено", file=sys.stderr)
        return EXIT_ERROR

    if first != second:
        print("Пароли не совпали — запись не создана.", file=sys.stderr)
        return EXIT_ERROR
    if len(passwords.normalize(first)) < passwords.MIN_LENGTH:
        print(f"Пароль короче {passwords.MIN_LENGTH} символов. Это не "
              "формальность: интерфейс отвечает всей локальной сети через "
              "обратный прокси.", file=sys.stderr)
        return EXIT_ERROR

    print()
    print("Впишите строку в config.toml, секция [web]:")
    print()
    print(f'password_hash = "{passwords.hash_password(first)}"')
    print()
    if config.web.token:
        print("И уберите оттуда token: два входа в один архив закрывают его по "
              "слабейшему, конфигурация с обоими не принимается.")
    print("Затем перезапустите интерфейс. Прежние сессии переживут перезапуск "
          "только если пароль не менялся: cookie — производное от этой записи.")
    return EXIT_OK


# --- export -----------------------------------------------------------------

def cmd_export_duplicates(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    try:
        target = _output_target(config, "--output", args.output,
                                Path(config.storage.exports) / "duplicates.csv",
                                marker=dedup.DUPLICATES_MARKER)
    except ConfigError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    conn = db.connect(config.storage.database, read_only=True)
    try:
        target = dedup.export_csv(config, conn, target)
        groups = conn.execute("SELECT COUNT(*) AS n FROM duplicate_groups").fetchone()["n"]
    finally:
        conn.close()
    print(f"Групп: {groups}")
    print(f"Файл: {target}")
    return EXIT_OK


def _gps_precision(args: argparse.Namespace) -> int:
    return (exports.EXACT_GPS_PRECISION if getattr(args, "include_exact_gps", False)
            else int(getattr(args, "gps_precision", exports.DEFAULT_GPS_PRECISION)))


def cmd_export_timeline(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    sharing = getattr(args, "profile", "standard") == "share"
    date_detail = getattr(args, "date_detail", None)
    place_detail = getattr(args, "place_detail", None)
    if (sharing and getattr(args, "include_exact_gps", False)) or (
            not sharing and (date_detail or place_detail)):
        print("Отказ: детализация даты и места доступна для --profile share; "
              "этот профиль исключает --include-exact-gps.", file=sys.stderr)
        return EXIT_CONFIG
    precision = _gps_precision(args)
    name = exports.SHARE_NAME if sharing else "timeline.csv"
    marker = exports.SHARE_MARKER if sharing else exports.TIMELINE_MARKER
    try:
        target = _output_target(config, "--output", args.output,
                                Path(config.storage.exports) / name, marker=marker)
    except ConfigError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    conn = db.connect(config.storage.database, read_only=True)
    try:
        if sharing:
            precision = min(precision, exports.DEFAULT_GPS_PRECISION)
            target = exports.timeline_share(config, conn, target, gps_precision=precision,
                                            date_detail=date_detail or "month",
                                            place_detail=place_detail or "omit")
        else:
            target = exports.timeline(config, conn, target, gps_precision=precision)
        totals = exports.counts(conn)
    finally:
        conn.close()
    print(f"Файлов в ленте: {totals['files']}")
    print(f"Файл: {target}")
    if not sharing or place_detail == "grid":
        _print_gps_notice(precision)
    return EXIT_OK


def cmd_export_labels(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    precision = _gps_precision(args)
    try:
        target = _output_target(config, "--output", args.output,
                                Path(config.storage.exports) / "labels.json",
                                marker=exports.LABELS_MARKER)
    except ConfigError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    conn = db.connect(config.storage.database, read_only=True)
    try:
        target = exports.labels(config, conn, target, gps_precision=precision)
        totals = exports.counts(conn)
    finally:
        conn.close()
    print(f"Подтверждённых лиц: {totals['confirmed_faces']}, мест: {totals['places']}, "
          f"тегов: {totals['tags']}, коррекций дат: {totals['overrides']}")
    print(f"Файл: {target}")
    print("В выгрузку идёт только ручной труд: производные результаты "
          "пересчитываются, ручные решения восстановить нечем.")
    _print_gps_notice(precision)
    return EXIT_OK


def cmd_export_places(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    precision = _gps_precision(args)
    try:
        target = _output_target(config, "--output", args.output,
                                Path(config.storage.exports) / "places.csv",
                                marker=exports.PLACES_MARKER)
    except ConfigError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    conn = db.connect(config.storage.database, read_only=True)
    try:
        target = exports.places(config, conn, target, gps_precision=precision)
        totals = exports.counts(conn)
    finally:
        conn.close()
    print(f"Мест: {totals['places']}")
    print(f"Файл: {target}")
    _print_gps_notice(precision)
    return EXIT_OK


def _print_gps_notice(precision: int) -> None:
    if precision >= exports.EXACT_GPS_PRECISION:
        print("ВНИМАНИЕ: выгрузка содержит точные координаты. Это чувствительный "
              "артефакт: он указывает на дом и на места, где бывают дети.")
    else:
        print(f"Координаты округлены до {precision} знаков после запятой. "
              "Точные — только с --include-exact-gps.")


# --- purge -------------------------------------------------------------------

# Полный список остатков может быть длиной в тысячи путей; в консоль идут первые,
# остальные считаются. Полный перечень остаётся в файловой системе.
PURGE_FAILURES_SHOWN = 20

def cmd_purge_derived(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    if not args.deleted and not args.all:
        print("Отказ: укажите --deleted (производные удалённых файлов) или --all "
              "(весь кэш). Молчаливого умолчания здесь нет: разница между ними — "
              "это разница между уборкой и полной очисткой.", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="purge derived")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            space = workspace.of_config(config)
            configs = privacy.archive_configs(space)
            protected_roots = [item.archive.path for item in configs]
            protected_roots.extend(item.trash.path for item in configs if item.trash.enabled)
            protected_roots.extend(item.storage.database for item in configs)
            protected_roots.append(space.directory)
            if args.all:
                result = purge.everything(config, conn, dry_run=args.dry_run,
                                          embeddings=args.embeddings,
                                          protected_roots=protected_roots)
            else:
                # У удалённой фотографии биометрия удаляется всегда: раздел 2.5
                # плана требует, чтобы удаление оригинала удаляло и производные,
                # а эмбеддинг — не кэш, а биометрические данные.
                result = purge.deleted(config, conn, dry_run=args.dry_run,
                                       protected_roots=protected_roots)
            if args.dry_run:
                conn.rollback()
            else:
                conn.commit()
                purge.finalize(config, conn, result)
        except Exception:
            conn.rollback()
            raise
    except purge.PurgeError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()
        lock.release()

    print(f"Очистка «{result.scope}»" + (" — пробный прогон" if result.dry_run else ""))
    _print_rows([
        ("файлов в состоянии deleted", result.media),
        ("файлов к удалению", result.requested),
        ("миниатюр удалено", result.thumbnails),
        ("превью удалено (сетевой каталог)", result.previews),
        ("вырезок лиц удалено", result.face_crops),
        ("контейнеров удалено", result.packed_files),
        ("объектов в контейнерах", result.packed_objects),
        ("байт контейнеров", result.packed_bytes),
        ("файлов матрицы эмбеддингов", result.embedding_cache),
        ("не удалено", len(result.failed)),
        ("записей о производных", result.derivative_rows),
        ("лиц удалено", result.faces),
        ("эмбеддингов удалено", result.embeddings),
        ("координат удалено", result.geo_points),
        ("предложений по треку удалено", result.geo_candidates),
        ("снимков отмены геопривязки", result.geo_undo),
        ("привязок к местам", result.memberships),
        ("оценок резкости", result.quality_rows),
    ])
    if result.external:
        print("\nЭти артефакты команда затронуть не может — уничтожьте их вручную:")
        for item in result.external:
            print(f"  — {item}")
    if result.dry_run:
        print("\nНичего не удалено: это был --dry-run.")
    if result.failed:
        # Свидетельство очистки выдавать нельзя: файлы остались на месте, а
        # ссылки на них в базе сохранены намеренно — по ним остаток и ищут.
        print(f"\nОчистка не выполнена: осталось файлов — {len(result.failed)}.",
              file=sys.stderr)
        for path, reason in result.failed[:PURGE_FAILURES_SHOWN]:
            print(f"  — {path}: {reason}", file=sys.stderr)
        if len(result.failed) > PURGE_FAILURES_SHOWN:
            print(f"  … и ещё {len(result.failed) - PURGE_FAILURES_SHOWN}",
                  file=sys.stderr)
        print("Записи в базе об этих файлах сохранены: без них остаток нельзя "
              "будет найти. Устраните причину и повторите команду.", file=sys.stderr)
        return EXIT_ERROR
    return EXIT_OK


# --- корзина ------------------------------------------------------------------

TRASH_ITEMS_SHOWN = 40


def cmd_trash_status(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    conn = db.connect(config.storage.database, read_only=True)
    try:
        state = trash.status(config, conn)
    finally:
        conn.close()

    if not state["enabled"]:
        print("Корзина не настроена: в config.toml нет [trash].path.")
        print("Удаления без корзины в приложении не существует — путь обязан "
              "лежать на том же томе, что и архив.")
        return EXIT_OK
    _print_rows([
        ("каталог", state["root"]),
        ("создан", "да" if state["exists"] else "нет — появится при первом удалении"),
        ("файлов в корзине", state["files"]),
        ("объём", _human_bytes(state["bytes"])),
        ("незакрытых пакетов", state["batches"]),
        ("срок хранения, дней", state["keep_days"]),
        ("потолок пакета, файлов", state["batch_max"]),
        ("просрочено пакетов", len(state["expired"])),
    ])
    if state["expired"]:
        print("\nПросроченные пакеты не удаляются сами: автоматической очистки "
              "здесь нет. Уничтожить их окончательно — photoorg trash purge --expired")
    return EXIT_OK


def cmd_trash_list(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    conn = db.connect(config.storage.database, read_only=True)
    try:
        if args.batch:
            batch = trash.batch_of(conn, args.batch)
            if batch is None:
                print(f"Пакета {args.batch} нет", file=sys.stderr)
                return EXIT_ERROR
            failures = getattr(args, "failures", False)
            limit = -1 if getattr(args, "all_items", False) else TRASH_ITEMS_SHOWN
            total = trash.count_items(conn, args.batch, failures=failures)
            items = trash.items_of(conn, args.batch, limit=limit, failures=failures)
        else:
            rows = trash.batches(conn, limit=args.limit)
    finally:
        conn.close()

    if args.batch:
        print(f"Пакет {args.batch}: {batch['reason']}, {batch['created_at']}")
        print(f"Каталог: {batch['root']}")
        for item in items:
            mark = {trash.STATUS_MOVED: "в корзине",
                    trash.STATUS_RESTORED: "возвращён",
                    trash.STATUS_PURGED: "уничтожен"}.get(item["status"],
                                                          item["status"])
            detail = f" — {item['detail']}" if item["detail"] else ""
            print(f"  {mark:<12} {item['rel_path']}{detail}")
        if len(items) < total:
            print(f"  … и ещё {total - len(items)}. Полный список: --all-items")
        return EXIT_OK

    if not rows:
        print("Корзина пуста: пакетов удаления не было.")
        return EXIT_OK
    for row in rows:
        state = ("уничтожен" if row["purged_at"] else
                 "возвращён" if row["restored_at"] else
                 f"в корзине {row['in_trash']} файлов, {_human_bytes(row['bytes'])}")
        print(f"{row['batch_id']}  {row['created_at']}  {row['reason']:<10} "
              f"{row['moved']}/{row['requested']}  {state}")
    return EXIT_OK


def cmd_trash_restore(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    lock = locking.WriterLock(config.storage.lock_file, purpose="trash restore")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        result = trash.restore(config, conn, args.batch)
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()
        lock.release()

    print(f"Возвращено файлов: {len(result.restored)}")
    print("Каждый сверен по SHA-256 после возврата: содержимое побайтно то же.")
    if result.failed:
        print(f"\nНе возвращено: {len(result.failed)}", file=sys.stderr)
        for rel_path, reason in result.failed[:TRASH_ITEMS_SHOWN]:
            print(f"  — {rel_path}: {reason}", file=sys.stderr)
    if result.unresolved:
        _print_unresolved(args.batch, result.unresolved)
    if result.failed or result.unresolved:
        return EXIT_ERROR
    print("Пересчитайте индекс: photoorg scan — иначе состояние файлов в базе "
          "останется прежним лишь до следующего обхода.")
    return EXIT_OK


def cmd_trash_restore_plan(_config: Config | None, args: argparse.Namespace) -> int:
    try:
        plan = trash.restore_plan(args.manifest, args.archive_root)
    except (OSError, ValueError, review.ReviewError) as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("\nПрервано пользователем", file=sys.stderr)
        return EXIT_INTERRUPTED

    for item in plan:
        print(f"{item.rel_path} — корзина: {item.verification}, "
              f"назначение: {item.destination_status}")
        if item.source:
            print(f"  откуда: {item.source}")
        if item.destination:
            print(f"  куда: {item.destination}")
    print(f"Готовы к возврату: {sum(item.ready for item in plan)} из {len(plan)}. "
          "Файлы остались на месте.")
    return EXIT_OK


def cmd_trash_purge(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    chosen = sum(1 for value in (args.batch, args.expired, args.all) if value)
    if chosen != 1:
        print("Отказ: укажите ровно одно из --batch <id>, --expired или --all. "
              "Уничтожение необратимо, и умолчания у него нет.", file=sys.stderr)
        return EXIT_ERROR
    if not args.yes:
        print("Отказ: уничтожение файлов корзины необратимо. Повторите с --yes.",
              file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="trash purge")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        if args.batch:
            targets = [args.batch]
        elif args.expired:
            targets = trash.expired(conn, keep_days=config.trash.keep_days)
        else:
            targets = trash.open_batch_ids(conn)
        if not targets:
            print("Уничтожать нечего.")
            return EXIT_OK
        result = trash.purge(config, conn, targets)
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()
        lock.release()

    _print_rows([
        ("пакетов закрыто", len(result.batches)),
        ("файлов уничтожено", result.purged),
        ("освобождено", _human_bytes(result.bytes)),
        ("не удалось удалить", len(result.failed)),
    ])
    print("\nПроизводные уничтоженных кадров удалены вместе с ними, включая "
          "матрицу эмбеддингов на диске: она пересобирается командой "
          "photoorg faces cluster --rebuild-cache.")
    if result.failed:
        for path, reason in result.failed[:TRASH_ITEMS_SHOWN]:
            print(f"  — {path}: {reason}", file=sys.stderr)
    for batch_id, items in result.unresolved.items():
        _print_unresolved(batch_id, items)
    if result.failed or result.unresolved:
        return EXIT_ERROR
    return EXIT_OK


def _print_unresolved(batch_id: str, items: list) -> None:
    """Почему пакет остался открытым. Терминальная отметка ему не ставится, и
    человек обязан узнать об этом здесь, а не по строке, которая никуда не
    делась из списка корзины."""
    print(f"\nПакет {batch_id} не закрыт: незавершённых элементов "
          f"{len(items)}", file=sys.stderr)
    for item in items[:TRASH_ITEMS_SHOWN]:
        print(f"  — [{item['status']}] {item['rel_path']}"
              + (f": {item['detail']}" if item.get("detail") else ""),
              file=sys.stderr)


# --- семейные истории (этап 8) -------------------------------------------------

def _story_scope(args: argparse.Namespace) -> tuple[str, str] | None:
    given = [(kind, value) for kind, value in
             ((stories.SCOPE_EVENT, args.event), (stories.SCOPE_DAY, args.day),
              (stories.SCOPE_PLACE, args.place)) if value]
    if len(given) != 1:
        print("Отказ: укажите ровно одну область — --event, --day или --place",
              file=sys.stderr)
        return None
    kind, value = given[0]
    return kind, str(value)


def cmd_story_build(config: Config, args: argparse.Namespace) -> int:
    """Собирает подборку события и сохраняет манифест."""
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    scope = _story_scope(args)
    if scope is None:
        return EXIT_ERROR

    try:
        story = _person_write(config, lambda conn: stories.build(
            conn, scope[0], scope[1], title=args.title, limit=args.limit))
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

    print(f"{story.title}: выбрано {len(story.picks)} из {story.considered} "
          f"кадров области ({story.total} до свёртки серий)")
    for position, pick in enumerate(story.picks, start=1):
        mark = "рука" if pick.source == "manual" else "авто"
        print(f"  {position:>3}. [{mark}] #{pick.media_id} — {pick.reason}")
    print("\nНевыбранные кадры остались на месте и ничем не помечены: подборка "
          "ничего не удаляет и приговором остальным не является.")
    return EXIT_OK


def cmd_story_list(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    conn = db.connect(config.storage.database, read_only=True)
    try:
        rows = stories.manifests(conn)
    finally:
        conn.close()
    if not rows:
        print("Подборок нет. Соберите первую: photoorg story build --event <папка>")
        return EXIT_OK
    for row in rows:
        print(f"#{row['id']:<4} {row['title']}")
        print(f"       {row['scope_type']} {row['scope_value']}, кадров "
              f"{row['frames']}, из них вручную {row['manual']}, обновлена "
              f"{(row['updated_at'] or '')[:19]}")
    return EXIT_OK


def cmd_story_export(config: Config, args: argparse.Namespace) -> int:
    if args.previews and (args.pdf or args.captions is None or args.budget_mb is None):
        print("Отказ: --previews требует HTML, явные --captions и --budget-mb", file=sys.stderr)
        return EXIT_ERROR
    if not args.previews and (args.captions is not None or args.budget_mb is not None
                              or args.dry_run):
        print("Отказ: --captions, --budget-mb и --dry-run относятся к --previews", file=sys.stderr)
        return EXIT_ERROR
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    conn = db.connect(config.storage.database, read_only=True)
    try:
        found = stories.manifest(conn, args.id)
        if found is None:
            print(f"Отказ: подборки #{args.id} нет", file=sys.stderr)
            return EXIT_ERROR
        rows = stories.items(conn, args.id)
    finally:
        conn.close()

    try:
        if args.previews:
            captions = tuple(args.captions.split(","))
            budget = args.budget_mb * 1024 * 1024
            if not 0 < budget < float("inf"):
                raise review.ReviewError("--budget-mb должен быть положительным числом")
            plan = storyexport.preview_plan(config, found, rows, captions=captions)
            print(f"Размер HTML: {plan.size_bytes} байт; бюджет {int(budget)} байт.")
            if plan.missing:
                print("Нет исправных превью кадров: " + ", ".join(map(str, plan.missing)))
            if plan.missing or plan.size_bytes > budget:
                if plan.missing:
                    raise review.ReviewError("сначала выполните thumbnails repair для перечисленных кадров")
                raise review.ReviewError("HTML превышает бюджет; измените --budget-mb или подборку")
            if args.dry_run:
                print("Проверка завершена; файл не создавался.")
                return EXIT_OK
            target = storyexport.publish_previews(config, found, plan, max_bytes=int(budget))
        elif args.pdf:
            target = storyexport.contact_sheet(config, found, rows)
        else:
            target = storyexport.html(config, found, rows)
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Выпущено: {target}")
    print("Файл самодостаточен: кадры внутри него, сеть для показа не нужна.")
    return EXIT_OK


# --- privacy ------------------------------------------------------------------

def _human_bytes(value: int) -> str:
    if value < 1024:
        return f"{value} Б"
    for unit in ("КБ", "МБ", "ГБ"):
        value /= 1024
        if value < 1024:
            return f"{value:.1f} {unit}"
    return f"{value / 1024:.1f} ТБ"


def cmd_privacy_audit(config: Config, args: argparse.Namespace) -> int:
    """Карта мест хранения. Ничего не удаляет — годится и до, и после очистки.

    Карта строится от пространства, а не от одного архива: вопрос «где вообще
    лежат личные данные» задаётся про машину, и ответ, умалчивающий об общем
    справочнике людей и о втором архиве, отвечает не на него.
    """
    space = workspace.of_config(config)
    try:
        locations = privacy.space_inventory(space)
    except purge.PurgeError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

    print("Где сейчас лежат личные данные\n")
    print(f"{'место':<40} {'файлов':>8} {'объём':>10}  содержимое")
    total_files = 0
    incomplete = False
    for location in locations:
        total_files += location.files
        state = f"{location.files:>8} {_human_bytes(location.bytes):>10}" \
            if location.exists else f"{'—':>8} {'—':>10}"
        print(f"{location.name:<40} {state}  {location.contains}")
        print(f"{'':<40} {location.path}")
        for path, reason in location.failures:
            print(f"  Не удалось проверить {path}: {reason}", file=sys.stderr)
            incomplete = True
    print(f"\nВсего файлов с личными данными на этой машине: {total_files}")

    print("\nЭто проверить отсюда невозможно — подтверждает человек:")
    for item in purge.replica_notices(config):
        print(f"  — {item}")
    return EXIT_ERROR if incomplete else EXIT_OK


def _print_person_map(found: privacy.PersonMap) -> None:
    """Печать карты. Нулевые места показываются наравне с непустыми: «нигде нет»
    — это утверждение, и оно должно быть видно перечнем, а не пустым экраном."""
    for place in found.places:
        mark = " (биометрия)" if place.biometric else ""
        mark += " [журнал]" if not place.residue else ""
        print(f"  {place.count:>6}  {place.where}: {place.what}{mark}")
        if place.note and place.count:
            print(f"          {place.note}")
    print(f"\nВсего записей: {found.total}, из них биометрических: "
          f"{found.biometric}; обязано опустеть после удаления: {found.residue}")

    if found.unreadable:
        print("\nПрочитать не удалось — это не «ноль», а «не смотрели»:")
        for item in found.unreadable:
            print(f"  — {item}")

    print("\nЗдесь он тоже есть, но адресовать его нечем:")
    for item in found.unaddressable:
        print(f"  — {item}")


def cmd_privacy_exports(config: Config, args: argparse.Namespace) -> int:
    """Какие выпущенные выгрузки устарели по нынешним правилам геозон.

    Изменение зоны действует только на будущие файлы: выпущенные лежат в
    `data/exports` такими, какими вышли. Команда перечисляет их и на этом
    останавливается — пересобрать выгрузку значит перечитать базу, а удалить
    чужой файл она права не имеет.

    Два независимых источника, и это главное. Журнал говорит, по каким правилам
    файл выпущен; каталог выгрузок говорит, что файл существует. Пока
    спрашивался только журнал, отсутствующий `releases.jsonl` давал ответ
    «выгрузок ещё не делали» и код 0 при лежащем рядом `timeline.csv`, а битая
    строка журнала пропускалась молча (воспроизведение 2026-08-09). Теперь
    отсутствующий, повреждённый или неполный журнал — это состояние «неизвестно»
    с ненулевым кодом, а не «чисто».
    """
    from .geo import zones as zones_mod  # noqa: PLC0415 — geo тянет геометрию

    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    conn = db.connect(config.storage.database, read_only=True)
    try:
        current = zones_mod.policy_version(zones_mod.load(conn))
    finally:
        conn.close()

    manifest = exports.manifest_path(config)
    on_disk = exports.released_files(config)
    report_markers = {"duplicates.csv": dedup.DUPLICATES_MARKER,
                      "candidates-to-drop.csv": quality.CANDIDATES_MARKER}
    no_geo = []
    for path in on_disk:
        marker = report_markers.get(path.name)
        if marker is None:
            continue
        try:
            with path.open(encoding="utf-8-sig") as handle:
                if handle.read(len(marker) + 1) == marker + "\n":
                    no_geo.append(path)
        except (OSError, UnicodeError):
            continue

    # Последняя запись о каждом файле: выгрузка пересобирается поверх себя, и
    # устаревшей её делает последний выпуск, а не первый.
    latest: dict[str, dict] = {}
    damaged = 0
    if manifest.is_file():
        for line in manifest.read_text(encoding="utf-8",
                                       errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                damaged += 1
                continue
            if (not isinstance(record, dict)
                    or any(not isinstance(record.get(key), str) or not record[key]
                           for key in ("path", "kind", "released_at", "zones_version"))
                    or type(record.get("gps_precision")) is not int):
                damaged += 1
                continue
            latest[paths.path_key(record["path"])] = record

    known_without_geo = {paths.path_key(path) for path in no_geo}
    known = latest.keys() | known_without_geo
    unknown = [path for path in on_disk if paths.path_key(path) not in known]

    stale, gone, unverified, fresh = [], [], [], 0
    for key, record in sorted(latest.items()):
        path = record["path"]
        if key in known_without_geo:
            continue
        if not Path(path).is_file():
            gone.append(record)
        elif record.get("zones_version") != current:
            stale.append(record)
        else:
            digest = None
            if (record.get("state") == "complete" and record.get("sha256")
                    and record.get("archive_id") == config.archive_id):
                try:
                    digest, _ = fileops.sha256_of(path)
                except OSError:
                    pass
            if digest is not None and digest == record["sha256"]:
                fresh += 1
            else:
                unverified.append(record)

    print(f"Действующая версия геозон: {current[:16]}…")
    print(f"Выгрузок на диске: {len(on_disk)}; выпусков в журнале: "
          f"{len(latest)}, соответствуют правилам: {fresh}\n")
    for path in no_geo:
        print(f"Без географических полей (содержит персональные данные): {path}")
    if stale:
        print("Выпущены по прежним правилам — пересобрать:")
        for record in stale:
            print(f"  {record['kind']:<10} {record['path']}")
            print(f"{'':<12} выпущен {record['released_at']}, точность "
                  f"{record['gps_precision']} знаков")
    if gone:
        print("\nВ журнале есть, а файла нет (перемещён или удалён):")
        for record in gone:
            print(f"  {record['kind']:<10} {record['path']}")
    if unknown:
        print("\nФайл есть, а в журнале о нём ничего — по каким правилам "
              "приватности он выпущен, неизвестно:")
        for path in unknown:
            print(f"  {exports.DEFAULT_OUTPUTS.get(path.name, '?'):<10} {path}")
        print("  Пересоберите их (photoorg export …) либо уничтожьте: "
              "«не знаем» здесь равносильно «может содержать точные координаты».")
    if unverified:
        print("Нельзя подтвердить завершённый выпуск для этих файлов — пересобрать:")
        for record in unverified:
            print(f"  {record['kind']:<10} {record['path']}")
    if damaged:
        print(f"\nВ журнале {damaged} нечитаемых строк ({manifest}). Он больше "
              "не описывает выпуски полностью.", file=sys.stderr)
    if not manifest.is_file() and unknown:
        print(f"\nЖурнала выпусков нет вовсе ({manifest}), а выгрузки на диске "
              "лежат.", file=sys.stderr)
    if not latest and not on_disk:
        print("Выгрузок нет ни на диске, ни в журнале: с этой конфигурацией их "
              f"ещё не делали ({manifest})")
    elif not (stale or gone or unknown or unverified or damaged):
        print("Все выпущенные выгрузки соответствуют нынешним геозонам.")
    print("\nНичего не изменено и не удалено: пересборку и судьбу копий, "
          "ушедших с этой машины, решает человек.")
    return EXIT_OK if not (stale or unknown or unverified or damaged) else EXIT_ERROR


def cmd_privacy_person(config: Config, args: argparse.Namespace) -> int:
    """Карта хранения по человеку. Ничего не удаляет."""
    space = workspace.of_config(config)
    found = privacy.person_map(space, args.id)
    if found.known:
        print(f"Человек #{found.person_id}, псевдоним {found.alias}\n")
    else:
        print(f"Человека #{found.person_id} в справочнике нет — показаны "
              "остатки, если они есть\n")
    _print_person_map(found)
    return EXIT_OK


def cmd_privacy_verify(config: Config, args: argparse.Namespace) -> int:
    """Повторная проверка квитанции: не вернулось ли удалённое с реплики."""
    try:
        payload = privacy.read_receipt(args.receipt)
        found = privacy.verify_receipt(workspace.of_config(config), payload)
    except (OSError, ValueError, purge.PurgeError) as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

    print(f"Квитанция {payload['fingerprint'][:16]}… от {payload['created_at']}")
    print(f"Человек #{payload['person_id']}, псевдоним {payload['alias']}\n")
    _print_person_map(found)

    if found.unreadable:
        print("\nОтказ: проверка неполна — часть мест прочитать не удалось.",
              file=sys.stderr)
        return EXIT_ERROR
    if found.residue:
        print("\nОтказ: данные вернулись. Архив и каталог data живут под "
              "синхронизаторами, и реплика, поднявшаяся после удаления, "
              "возвращает файлы молча. Остановите синхронизацию этих папок и "
              "повторите удаление.", file=sys.stderr)
        return EXIT_ERROR
    print("\nОстатков нет: перечисленные места пусты на этой машине. Внешние "
          "реплики из квитанции проверкой не закрываются — их подтверждает "
          "человек.")
    return EXIT_OK


def cmd_privacy_wipe(config: Config, args: argparse.Namespace) -> int:
    if not args.machine:
        print("Отказ: укажите область явно — сейчас поддержана одна, --machine "
              "(эта машина). Умолчания у необратимой операции быть не может.",
              file=sys.stderr)
        return EXIT_ERROR
    if not args.yes and not args.dry_run:
        print("Отказ: операция уничтожает индекс, кэш, выгрузки, отчёты, журналы, "
              "резервные копии и активную базу без возможности восстановления. "
              "Сначала выполните --dry-run, затем повторите с --yes.",
              file=sys.stderr)
        return EXIT_ERROR

    # Область названа `--machine`, поэтому и работа идёт от пространства: общий
    # справочник людей и второй архив живут на той же машине, и уничтожение
    # одного архива не делает её пригодной к передаче.
    space = workspace.of_config(config)
    try:
        configs = privacy.archive_configs(space)
    except purge.PurgeError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

    # Lock каждого архива, а не только текущего: удалять базу, в которую пишет
    # соседняя команда, бессмысленно.
    locks = []
    try:
        people_lock = locking.WriterLock(space.directory.with_name("person-forget.lock"),
                                         purpose="privacy wipe")
        people_lock.acquire()
        locks.append(people_lock)
        for item in configs:
            lock = locking.WriterLock(item.storage.lock_file,
                                      purpose="privacy wipe")
            lock.acquire()
            locks.append(lock)
    except locking.LockBusy as exc:
        for lock in reversed(locks):
            lock.release()
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    try:
        result = privacy.wipe_machine(space, dry_run=args.dry_run)
    except purge.PurgeError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        for lock in reversed(locks):
            lock.release()

    if not args.dry_run and result.complete:
        for archive_id in result.scratch_ids:
            try:
                scratch.close(space.root, archive_id)
            except (OSError, locking.LockBusy, scratch.ScratchError) as exc:
                result.failed.append((f"scratch/{archive_id}", str(exc)))

    if args.dry_run:
        print(f"Пробный прогон: к уничтожению файлов — {result.requested}")
    else:
        print(f"Уничтожено файлов: {result.removed} из {result.requested}")

    if result.failed or result.leftovers:
        print("\nУничтожение не выполнено.", file=sys.stderr)
        for path, reason in result.failed[:PURGE_FAILURES_SHOWN]:
            print(f"  — {path}: {reason}", file=sys.stderr)
        for name, path, files in result.leftovers:
            print(f"  — {name}: осталось файлов {files} в {path}", file=sys.stderr)
        print("Устраните причину и повторите: пока остаток существует, машину "
              "передавать нельзя.", file=sys.stderr)
        return EXIT_ERROR

    print("\nОстаётся сделать вручную — команда до этого не достаёт:")
    for item in result.checklist:
        print(f"  — {item} (подтверждается человеком, а не проверкой)")
    if not args.dry_run:
        print("\nПроверка выполнена повторным обходом: перечисленных мест "
              "хранения на этой машине больше нет.")
        print("Каталог моделей и справочник GeoNames не тронуты: это публичные "
              "данные, их удаление ничего не защищает.")
    return EXIT_OK


# --- inventory --------------------------------------------------------------

def cmd_inventory(config: Config, args: argparse.Namespace) -> int:
    try:
        bench_workers = [int(value) for value in args.bench_workers.split(",")]
    except ValueError:
        bench_workers = []
    if not bench_workers or any(workers < 1 for workers in bench_workers):
        print("Отказ: --bench-workers требует положительные целые числа через запятую",
              file=sys.stderr)
        return EXIT_CONFIG
    report_path, json_path = inventory.run(
        config,
        sample_size=args.sample_size,
        bench_files=args.bench_files,
        bench_workers=bench_workers,
        skip_bench=args.skip_bench,
        seed=args.seed,
    )
    print(f"Отчёт: {report_path}")
    print(f"Данные: {json_path}")
    return EXIT_OK


# --- jobs -------------------------------------------------------------------

def cmd_jobs_status(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        version = db.schema_version(conn)
        jobs = list(conn.execute(
            "SELECT stage, status, COUNT(*) AS n FROM job_results "
            "GROUP BY stage, status ORDER BY stage, status"
        )) if version >= 1 else []
        media = list(conn.execute(
            "SELECT state, COUNT(*) AS n FROM media_files GROUP BY state ORDER BY state"
        )) if version >= 2 else []
        errors = list(conn.execute(
            "SELECT category, transient, COUNT(*) AS n FROM file_errors "
            "WHERE resolved_at IS NULL GROUP BY category, transient ORDER BY category"
        )) if version >= 2 else []
        runs = list(conn.execute(
            "SELECT id, mode, status, started_at, finished_at FROM scan_runs "
            "ORDER BY id DESC LIMIT 5"
        )) if version >= 2 else []
    finally:
        conn.close()

    print(f"Схема: {version}")

    print("\nФайлы по состояниям:")
    if media:
        for row in media:
            print(f"  {row['state']:<20} {row['n']:>8}")
    else:
        print("  0")

    print("\nЗадания по этапам:")
    if jobs:
        for row in jobs:
            print(f"  {row['stage']:<16} {row['status']:<10} {row['n']:>8}")
    else:
        print("  0")

    print("\nОткрытые ошибки:")
    if errors:
        for row in errors:
            kind = "временная" if row["transient"] else "постоянная"
            print(f"  {row['category']:<20} {kind:<11} {row['n']:>8}")
    else:
        print("  0")

    print("\nПоследние проходы:")
    if runs:
        for row in runs:
            print(f"  #{row['id']} {row['mode']:<16} {row['status']:<12} "
                  f"{row['started_at']} → {row['finished_at'] or '—'}")
    else:
        print("  0")
    return EXIT_OK


# --- backup -----------------------------------------------------------------

def cmd_backup_create(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    try:
        # Проверка выполняется внутри `create` до публикации копии: иначе
        # ретенция успевала удалить прежнюю проверенную копию раньше, чем
        # выяснится, годится ли новая.
        info = backup_mod.create(config.storage.database, config.backup.path,
                                 keep=config.backup.keep,
                                 directory_database=workspace.of_config(config).directory)
    except (backup_mod.BackupError, sqlite3.Error, OSError) as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Создана копия: {info.path} ({info.size / 1024 / 1024:.1f} МБ)")
    print(f"Справочник людей: {backup_mod.companion_of(info.path)}")

    result = info.verified
    print("integrity_check и foreign_key_check пройдены до публикации копии")
    if result.mismatched:
        print("Счётчики разошлись с источником (источник менялся во время копии):")
        for table, (src, dst) in result.mismatched.items():
            print(f"  {table}: источник {src}, копия {dst}")
    else:
        print("Счётчики таблиц совпадают с источником")
    return EXIT_OK


def cmd_backup_drill(config: Config, args: argparse.Namespace) -> int:
    """Разворачивает последнюю копию и проверяет, что из неё поднимается база."""
    target = Path(args.path) if args.path else backup_mod.latest(
        config.backup.path, database=config.storage.database)
    if target is None:
        print(f"Копий нет в {config.backup.path}", file=sys.stderr)
        return EXIT_ERROR
    if not target.is_file():
        print(f"Файл не найден: {target}", file=sys.stderr)
        return EXIT_ERROR

    source = config.storage.database if config.storage.database.is_file() else None
    result = backup_mod.drill(target, source, workdir=config.storage.root / "drill")

    print(f"Копия: {target}")
    print(f"Развёртывание и проверка: {result['seconds']} с")
    print(f"Схема: {result['schema_version']}, кадров в копии: {result['rows']}")
    for note in result["notes"]:
        print(f"  замечание: {note}")
    for problem in result["problems"]:
        print(f"  ОТКАЗ: {problem}")
    print("Развёрнутый файл удалён: это вторая полная копия биометрии")

    if source is not None:
        try:
            with (locking.WriterLock(config.storage.lock_file, purpose="backup:drill"),
                  closing(db.connect(source)) as conn, conn):
                health.save_drill(conn, result)
            print("Результат записан — виден на странице «Здоровье»")
        except locking.LockBusy as exc:
            print(f"Результат не записан: {exc}", file=sys.stderr)
            return EXIT_BUSY if result["ok"] else EXIT_ERROR
        except (OSError, sqlite3.Error) as exc:
            print(f"Результат не записан: {exc}", file=sys.stderr)
            return EXIT_ERROR
    return EXIT_OK if result["ok"] else EXIT_ERROR


def cmd_cache_status(config: Config, args: argparse.Namespace) -> int:
    """Что лежит в контейнерах кэша и сколько в них мусора."""
    from .media import packstore  # noqa: PLC0415

    index = packstore.index_path(config)
    print(f"Кэш: {config.storage.cache}")
    print(f"Индекс контейнеров: {index}")
    if not index.is_file():
        print("Контейнеров нет — кэш лежит россыпью. Собрать: "
              "photoorg cache pack build")
        return EXIT_OK

    store = packstore.PackStore(config.storage.cache, index, read_only=True)
    try:
        rows = store.stats()
        if not rows:
            print("Индекс есть, контейнеров пока нет")
            return EXIT_OK
        for row in rows:
            share = (row.live / row.bytes * 100) if row.bytes else 100.0
            print(f"  {row.kind:<12} пакетов {row.packs:>3}, объектов "
                  f"{row.objects:>7}, объём {_human_bytes(row.bytes):>10}, "
                  f"живого {share:.0f}% (мусора {_human_bytes(row.waste)})")
    finally:
        store.close()
    return EXIT_OK


def cmd_cache_fsck(config: Config, args: argparse.Namespace) -> int:
    """Согласованность индекса и контейнеров. Только чтение, ничего не чинит.

    Отдельно от `cache status`: тот показывает объём и мусор, а этот отвечает на
    вопрос «а согласован ли кэш» — тот самый, ответ на который до сих пор
    получался только следствием, серым прямоугольником вместо миниатюры.
    """
    from .media import packstore  # noqa: PLC0415

    index = packstore.index_path(config)
    if not index.is_file():
        print("Контейнеров нет — кэш лежит россыпью, проверять нечего")
        return EXIT_OK

    store = packstore.PackStore(config.storage.cache, index, read_only=True)
    try:
        found = store.fsck(args.kind)
    finally:
        store.close()

    print(f"Индекс контейнеров: {index}\n")
    for row in found["kinds"]:
        print(f"  {row['kind']:<12} пакетов {row['packs']:>3}, объектов "
              f"{row['objects']:>7}, объём {_human_bytes(row['bytes']):>10}, "
              f"мусора {_human_bytes(row['waste']):>10} "
              f"(разрежённых пакетов {row['compactable']})")
    print(f"\nВернёт компактирование: {_human_bytes(found['reclaim'])}")
    if found["problems"]:
        print(f"\nРасхождений: {len(found['problems'])}")
        for problem in found["problems"][:50]:
            print(f"  — {problem}")
        print("\nНичего не исправлено: это отчёт. Разрежённый контейнер заменит "
              "новым photoorg cache pack compact; контейнер, у которого файл "
              "длиннее, чем помнит индекс, — photoorg cache pack compact "
              "--diverged (хвост без строк индекса при этом пропадает). Файл "
              "без строки в индексе и объект за концом контейнера не лечит ни "
              "одна команда; cache pack build расхождений не устраняет, а в "
              "контейнер с разошедшейся длиной не дописывает.")
        return EXIT_ERROR
    print("\nРасхождений нет: диапазоны в границах, наложений нет, "
          "у каждой строки индекса есть контейнер и наоборот.")
    return EXIT_OK


def cmd_cache_pack(config: Config, args: argparse.Namespace) -> int:
    """Упаковка накопленного кэша и компактирование разрежённых контейнеров.

    Отдельная команда, а не поведение этапов: этап миниатюр пишет параллельно, а
    дописывание в конец одного файла требует монопольного доступа. Кэш
    восстановим целиком, поэтому «сначала россыпью, потом упаковать» ничем не
    рискует.
    """
    from .media import cache as cache_mod  # noqa: PLC0415
    from .media import packstore  # noqa: PLC0415

    if args.diverged and args.cache_action != "compact":
        # Молча принятый флаг выглядел бы как выполненное восстановление: человек
        # дал его после отказа упаковки и ждёт, что контейнер заменён.
        print("Отказ: --diverged относится только к photoorg cache pack compact "
              "— упаковка контейнеры не переписывает.", file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="cache:pack")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    store = None
    try:
        # Открытие хранилища — внутри try: иначе его отказ уносил бы функцию
        # мимо `finally`, и `catalog.lock` остался бы удерживаемым до перезапуска.
        store = packstore.attach(config, writable=True)
        roots = {
            packstore.KIND_THUMBNAILS:
                cache_mod.thumbnails_root(config.storage.cache),
            packstore.KIND_FACE_CROPS:
                cache_mod.face_crops_root(config.storage.cache),
        }
        kinds = [args.kind] if args.kind else list(roots)
        if args.cache_action == "compact":
            # Неудалённый контейнер — это невозвращённое место и расхождение
            # индекса с диском. Прежде команда всё равно возвращала успех, и
            # ночной запуск об этом не сообщал ничем.
            troubled = False
            for kind in kinds:
                result = store.compact(kind, progress=_progress_printer(args.quiet),
                                       diverged=args.diverged)
                if not args.quiet:
                    print()
                print(f"{kind}: переписано пакетов {result['packs']}, объектов "
                      f"{result['moved']}, освобождено "
                      f"{_human_bytes(result['freed'])}")
                if args.diverged or result["diverged"]:
                    # Отдельной строкой и в байтах, а не в общем «освобождено»:
                    # хвоста индекс не знал, и это единственное место, где
                    # человек видит, что вместе с контейнером исчезло не только
                    # перенесённое. Мегабайты оборванную запись в сотни байт
                    # показали бы нулём.
                    print(f"  разошедшихся контейнеров: {result['diverged']}, "
                          f"вместе с ними удалено {result['tail']} байт хвоста "
                          "без строк индекса")
                if result.get("dropped"):
                    print(f"  удалено во время переноса: {result['dropped']} "
                          "— эти объекты не восстанавливаются")
                for trouble in result.get("failed", []):
                    troubled = True
                    print(f"  не удалён прежний контейнер: {trouble}",
                          file=sys.stderr)
            if troubled:
                print("Строки этих контейнеров оставлены в индексе: они помнят, "
                      "что удалять, и следующий compact повторит попытку. "
                      "Проверить состояние: photoorg cache fsck", file=sys.stderr)
                return EXIT_ERROR
            return EXIT_OK

        for kind in kinds:
            started = time.perf_counter()
            result = store.pack_loose(kind, roots[kind], limit=args.limit,
                                      progress=_progress_printer(args.quiet))
            if not args.quiet:
                print()
            print(f"{kind}: упаковано {result['packed']} объектов "
                  f"({_human_bytes(result['bytes'])}), удалено файлов "
                  f"{result['removed']}, пропущено {result['skipped']}, "
                  f"{time.perf_counter() - started:.1f} с")
    except packstore.PackError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except OSError as exc:
        # Обрыв шары или кончившееся место посреди дописки — не `PackError`, и
        # прежде он уходил трассировкой: ночной запуск получал код возврата
        # интерпретатора, а человек — стек вместо объяснения (воспроизведение
        # 2026-10-12). В контейнере при этом мог остаться хвост без строк
        # индекса — его называет fsck, а убирает только `compact --diverged`.
        print(f"Отказ: ввод-вывод при работе с контейнерами кэша не удался: "
              f"{exc}. Проверьте шару и место на ней. Что осталось в "
              "контейнерах, покажет photoorg cache fsck; если в контейнер "
              "успела уйти часть байтов, дописывать в него нельзя, и заменит "
              "его photoorg cache pack compact --diverged.", file=sys.stderr)
        return EXIT_ERROR
    finally:
        if store is not None:
            store.close()
        lock.release()
    print("Индекс лежит рядом с базой, на локальном диске: SQLite на сетевой "
          "файловой системе теряет блокировки и повреждается")
    return EXIT_OK


def cmd_map_status(config: Config, args: argparse.Namespace) -> int:
    """Откуда берётся подложка карты и что лежит в офлайн-пакете."""
    from .config import pack_index  # noqa: PLC0415
    from .geo import tilepack, tiles as tiles_mod  # noqa: PLC0415

    settings = config.map
    print(f"Режим: [map].tiles = {settings.tiles!r}")
    print(f"Кэш тайлов: {settings.cache or 'не задан'}")
    counters = tiles_mod.stats(settings.cache)
    print(f"  в кэше {counters['tiles']} тайлов, {counters['bytes'] / 1048576:.1f} МБ")

    index = pack_index(config)
    print(f"Контейнер пакета: {settings.pack or 'не задан'}")
    print(f"Индекс пакета: {index}")
    if not settings.pack:
        print("Пакета нет. Собрать из накопленного кэша: photoorg map pack build")
        return EXIT_OK
    try:
        pack = tilepack.Pack(settings.pack, index)
    except tilepack.PackError as exc:
        print(f"Пакет непригоден: {exc}", file=sys.stderr)
        return EXIT_ERROR
    try:
        print(f"  тайлов {len(pack)}, зумы {', '.join(str(z) for z in pack.zooms)}")
    finally:
        pack.close()
    return EXIT_OK


def cmd_map_pack(config: Config, args: argparse.Namespace) -> int:
    """Собирает офлайн-пакет из уже накопленного кэша тайлов.

    Массовой загрузки с публичного тайл-сервера здесь нет намеренно: usage
    policy OSM её запрещает прямо, и называть её «подготовкой офлайн-пакета»
    значило бы нарушать правило медленнее. В пакет попадает ровно то, что
    человек уже просмотрел.
    """
    from .config import pack_index  # noqa: PLC0415
    from .geo import tilepack  # noqa: PLC0415

    if config.map.cache is None:
        print("[map].cache не задан — собирать пакет не из чего", file=sys.stderr)
        return EXIT_ERROR
    target = Path(args.container) if args.container else config.map.pack
    if target is None:
        print("Укажите путь контейнера аргументом или в [map].pack",
              file=sys.stderr)
        return EXIT_ERROR
    # Путь из аргумента проходит тот же реестр, что и пути конфигурации: сборка
    # заменяет цель целиком, и опечатка в `--container` иначе стирала бы кадр
    # архива четырьмя байтами тайла.
    if args.container:
        try:
            check_writable_target(config, "--container", target)
        except ConfigError as exc:
            print(f"Отказ: {exc}", file=sys.stderr)
            return EXIT_CONFIG

    zooms = None
    if args.zoom:
        head, dash, tail = args.zoom.partition("-")
        # Хвост проверяется наравне с головой, а перевёрнутый диапазон
        # отвергается: «5-abc» молча читалось как одиночный зум 5, а «12-5»
        # давало пустой range и пакет без единого тайла — и то и другое выглядело
        # как успешная сборка (FINDINGS, 2026-08-15).
        # `isascii` рядом с `isdigit`: «²» для `isdigit` цифра, а `int` её не
        # берёт, и `--zoom ²` выходил сырым `ValueError`.
        if not (head.isascii() and head.isdigit()) or (
                dash and not (tail.isascii() and tail.isdigit())):
            print("Диапазон зумов пишется как 5-12 или 12", file=sys.stderr)
            return EXIT_CONFIG
        last = int(tail) if dash else int(head)
        if last < int(head):
            print(f"Диапазон зумов пуст: {args.zoom}", file=sys.stderr)
            return EXIT_CONFIG
        zooms = tuple(range(int(head), last + 1))

    # Блокировка писателя: два одновременных прогона писали бы в один контейнер
    # и один индекс, и смещения второго указывали бы в чужие байты.
    lock = locking.WriterLock(config.storage.lock_file, purpose="map:pack")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    try:
        info = tilepack.build(config.map.cache, target, pack_index(config),
                              zooms=zooms, replace=args.replace,
                              progress=_progress_printer(args.quiet))
    except tilepack.PackError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        lock.release()

    if not args.quiet:
        print()
    print(f"Контейнер: {info.container} ({info.bytes / 1048576:.1f} МБ)")
    print(f"Индекс: {info.index}")
    print(f"Тайлов: {info.tiles}, зумы: "
          f"{', '.join(str(z) for z in info.zooms)}")
    print("Индекс лежит рядом с базой, на локальном диске: SQLite на сетевой "
          "файловой системе теряет блокировки и повреждается")
    if config.map.tiles != "pack":
        print('Чтобы карта перестала ходить в сеть вовсе: [map].tiles = "pack"')
    return EXIT_OK


def _recovery_apply(config: Config, args: argparse.Namespace, recovery,
                    default: Path) -> int:
    """Перенос выбранных классов решений из пакета. По умолчанию — вхолостую.

    Отдельной функцией, потому что здесь появляется то, чего у `export` и `plan`
    нет вовсе: право записи, справочник людей и блокировка писателя.
    """
    target = Path(args.file) if args.file else default
    space = workspace.of_config(config)
    classes = tuple(part.strip() for part in args.classes.split(",")) \
        if args.classes is not None else recovery.APPLIABLE
    if not classes or any(not part for part in classes):
        print("Отказ: --classes требует непустые имена классов через запятую.",
              file=sys.stderr)
        return EXIT_CONFIG

    lock = locking.WriterLock(config.storage.lock_file, purpose="recovery:apply")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    try:
        with (closing(db.connect(config.storage.database)) as conn,
              closing(directory.connect(space.directory)) as handle):
            found = recovery.apply(conn, handle, target, classes=classes,
                                   dry_run=not args.write)
    except (OSError, sqlite3.Error, recovery.BundleError) as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        lock.release()

    print(f"Пакет: {target}")
    print(f"Отпечаток пакета: {found.bundle_sha256[:16]}…")
    print(f"Классы: {', '.join(classes)}\n")
    for kind in recovery.APPLIABLE:
        print(f"  {kind:<14} перенесено {found.applied.get(kind, 0):>5}, "
              f"пропущено {found.skipped.get(kind, 0):>5}")
    if found.ambiguous:
        print(f"\nНеоднозначных записей: {len(found.ambiguous)} — они не "
              "разрешаются автоматически:")
        for item in found.ambiguous[:20]:
            print(f"  — {item.get('kind')} {item.get('name') or item.get('person')}"
                  f": {item.get('why')}")
    if found.dry_run:
        print("\nЭто холостой прогон: транзакция откачена, в базе ничего не "
              "изменилось. Применить по-настоящему: добавьте --write.")
    else:
        print(f"\nПеренесено записей: {found.total}.")
    return EXIT_OK


def cmd_recovery(config: Config, args: argparse.Namespace) -> int:
    """Пакет ручных решений: выпуск, read-only отчёт и перенос выбранного."""
    from . import recovery  # noqa: PLC0415

    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    default = Path(config.storage.exports) / recovery.BUNDLE_NAME

    if args.recovery_action == "plan":
        # План только читает: проверять цель записи здесь нечего, а требовать от
        # чужого пакета наш маркер значило бы отказаться его прочитать.
        target = Path(args.file) if args.file else default
        conn = db.connect(config.storage.database, read_only=True)
        try:
            found = recovery.plan(conn, target)
        except (OSError, ValueError, recovery.BundleError) as exc:
            print(f"Отказ: {exc}", file=sys.stderr)
            return EXIT_ERROR
        finally:
            conn.close()

        print(f"Пакет: {target}")
        print(f"Выпущен: {found.header.get('created_at')} "
              f"из архива {found.header.get('archive_id')}\n")
        print("Перенеслось бы (здесь такого решения нет):")
        for kind in recovery.ALL_CLASSES:
            count = found.new.get(kind, 0)
            if count:
                print(f"  {kind:<14} {count}")
        print("\nУже совпадает с принятым здесь:")
        for kind in recovery.ALL_CLASSES:
            count = found.matched.get(kind, 0)
            if count:
                print(f"  {kind:<14} {count}")
        if found.unsupported:
            print("\nПеренести нечем (класс объявлен, способа переноса нет):")
            for kind, count in sorted(found.unsupported.items()):
                print(f"  {kind:<14} {count}")
        print(f"\nКонфликтует с уже принятыми решениями: {len(found.conflict)}")
        for item in found.conflict[:20]:
            print(f"  — {item.get('kind')} "
                  f"{item.get('name') or item.get('person') or ''} "
                  f"{item.get('sha256', '')[:12]}: в пакете иначе, чем здесь")
        print(f"Потеряло исходный кадр: {len(found.lost)}")
        for item in found.lost[:20]:
            print(f"  — {item.get('kind')} {item.get('sha256', '')[:12]}…")
        ambiguous = sum(row["state"] == recovery.AMBIGUOUS for row in found.items)
        if ambiguous:
            print(f"Требуют выбора копии: {ambiguous}. Откройте «История решений → "
                  "Восстановить разметку из пакета» в принимающем архиве.")
        print("\nНичего не применено: это отчёт. Применение выбранных классов — "
              "отдельная команда photoorg recovery apply, и по умолчанию она "
              "тоже ничего не пишет.")
        return EXIT_OK

    if args.recovery_action == "apply":
        return _recovery_apply(config, args, recovery, default)

    try:
        target = _output_target(config, "--file", args.file, default,
                                marker=recovery.BUNDLE_MARKER)
    except ConfigError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    conn = db.connect(config.storage.database, read_only=True)
    try:
        counters = recovery.export(conn, target, archive_id=config.archive_id,
                                   prototypes=args.with_prototypes)
    finally:
        conn.close()

    print(f"Пакет: {target}")
    for kind, count in sorted(counters.written.items()):
        print(f"  {kind:<14} {count}")
    print(f"\nВсего записей: {counters.total}")
    if counters.unlinkable:
        # Именно `dups scan --near`: обычный scan строит только быстрый ключ и
        # может очистить устаревшую полную сумму, поэтому прежняя подсказка
        # причину отказа не устраняла.
        print(f"Не связано с кадром: {counters.unlinkable} — у этих кадров нет "
              "полной суммы в индексе. Выполните photoorg dups scan --near "
              "(он считает SHA-256 всему архиву) и повторите.")
    if args.with_prototypes:
        print("\nВ пакете биометрия: прототипы лиц — это векторы, по которым "
              "человек узнаётся. Каждая такая строка помечена sensitive.")
    return EXIT_OK


def _scrub_plan(config: Config, args: argparse.Namespace, scrub_mod) -> int:
    """План восстановления одного кадра по явно названным репликам.

    Только чтение и здесь: команда отвечает, откуда взять байты, и на этом
    останавливается. Копирование в архив расходится по девяти узлам синхронизации
    и делается руками — предлагать его готовой строкой значило бы приглашать
    выполнить не глядя.
    """
    if not args.replica:
        print("Укажите хотя бы одну реплику: --replica «путь». Автоматический "
              "поиск копий нашёл бы и корзину, и чужую папку с тем же именем — "
              "доверие к источнику выбирает человек.", file=sys.stderr)
        return EXIT_ERROR

    default = Path(config.storage.reports) / f"recover-{args.plan:08d}.json"
    try:
        target = _output_target(config, "--output", args.output, default,
                                marker=scrub_mod.PLAN_MARKER)
    except ConfigError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    conn = db.connect(config.storage.database, read_only=True)
    try:
        plan = scrub_mod.recovery_plan(config, conn, args.plan, args.replica)
    except ValueError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()

    print(f"Кадр {plan['media_id']}: {plan['rel_path']}")
    if not plan["expected_sha256"]:
        print("Полной суммы в индексе нет — сравнивать реплики не с чем. "
              "Выполните photoorg dups scan --near и повторите.", file=sys.stderr)
        return EXIT_ERROR
    print(f"Ожидаемая сумма: {plan['expected_sha256'][:16]}…\n")
    for item in [plan["archive"], *plan["replicas"]]:
        print(f"  [{item['state']:<8}] {item['path']}"
              + (f" — {item['detail']}" if item["detail"] else ""))
    print(f"\nИсточников с теми же байтами: {len(plan['sources'])} "
          f"(уверенность: {plan['confidence']})")
    scrub_mod.write_plan(target, plan)
    print(f"План: {target}")
    print("Ничего не скопировано: команда только читает. Перенос байтов в архив "
          "расходится по репликам синхронизации и делается отдельно, руками.")
    return EXIT_OK if plan["sources"] else EXIT_ERROR


def cmd_scrub(config: Config, args: argparse.Namespace) -> int:
    """Проверка целостности оригиналов и контейнеров кэша. Ничего не чинит."""
    from . import scrub as scrub_mod  # noqa: PLC0415

    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    if args.plan:
        return _scrub_plan(config, args, scrub_mod)
    if args.sample is not None and args.sample < 1:
        # `--sample -1` доходил до раннера, давал нулевой остаток объёма и
        # заканчивался успехом, не прочитав ни одного файла.
        print(f"--sample = {args.sample}: объём выборки — целое число больше "
              "нуля.", file=sys.stderr)
        return EXIT_ERROR
    if not args.full and not args.sample:
        print("Укажите объём: --sample N или --full. Умолчания у обхода, "
              "который читает архив часами, быть не должно.", file=sys.stderr)
        return EXIT_ERROR

    # Writer-lock: команда сохраняет checkpoint, то есть пишет в базу.
    lock = locking.WriterLock(config.storage.lock_file, purpose="scrub")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        if args.restart:
            conn.execute("BEGIN IMMEDIATE")
            scrub_mod.clear_checkpoint(conn)
            conn.commit()
        found = scrub_mod.originals(
            config, conn, limit=None if args.full else args.sample,
            resume=not args.restart, progress=_progress_printer(args.quiet))
        containers = scrub_mod.packs(config) if not args.no_packs else None
    finally:
        conn.close()
        lock.release()

    if not args.quiet:
        print()
    print(f"Проверено кадров: {found.checked}")
    print(f"  исправны        : {found.ok}")
    print(f"  повреждены      : {found.corrupt}")
    print(f"  пропали         : {found.missing}")
    print(f"  сверить нечем   : {found.unverified} "
          "(полной суммы в индексе нет)")
    for item in found.findings:
        print(f"  — [{item.verdict}] {item.rel_path}: {item.detail}")

    if containers is not None:
        if containers["index"] is None:
            print("\nКонтейнеров кэша нет: индекс не создан.")
        else:
            print(f"\nКонтейнеры кэша: объектов {containers['objects']}, "
                  f"нечитаемых {containers['unreadable']}, "
                  f"пропавших файлов {containers['missing_files']}")
            for item in containers["bad"][:20]:
                print(f"  — {item}")

    if found.unverified:
        print("\nПрогон неполный: у кадров выше нет полной суммы, и сравнивать "
              "их было не с чем. «Не проверено» — это не «исправно»: выполните "
              "photoorg dups scan --near (обычный dups scan считает сумму "
              "только кандидатам) и повторите.")

    print("\nНичего не исправлено: команда только читает. План восстановления "
          "составляется по этому списку, и источник каждого байта выбирает "
          "человек.")
    return EXIT_OK if found.clean and found.complete else EXIT_ERROR


def cmd_reconcile(config: Config, args: argparse.Namespace) -> int:
    """Сверка внешней папки с архивом за период календарного пропуска.

    Ничего не импортирует и пропуск закрытым не объявляет: раскладывает кадры
    внешней папки по очередям и, если попросили, оставляет в календаре отметку
    «этот источник проверен».
    """
    from . import completeness, reconcile, scratch  # noqa: PLC0415

    if (args.mark or args.session) and not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    space = workspace.of_config(config)
    try:
        external = scratch.config_of(config.project_root, args.source)
    except ConfigError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if external is None:
        opened = ", ".join(item.id for item in scratch.entries(config.project_root))
        print(f"Временного архива {args.source!r} нет. Открытые: "
              f"{opened or 'ни одного'}. Открыть: photoorg scratch open «путь»",
              file=sys.stderr)
        return EXIT_ERROR
    if not external.storage.database.is_file():
        print(f"Индекса у {args.source} нет — выполните photoorg --archive "
              f"{args.source} init и scan", file=sys.stderr)
        return EXIT_ERROR

    known: set[str] = set()
    unhashed: list[tuple[str, int]] = []
    for entry in space.archives:
        if entry.scratch:
            continue
        item = entry.load(space.root)
        if not item.storage.database.is_file():
            continue
        conn = db.connect(item.storage.database, read_only=True)
        try:
            known |= reconcile.own_hashes(conn)
            coverage = reconcile.own_coverage(conn)
        finally:
            conn.close()
        if coverage["hashed"] < coverage["indexed"]:
            unhashed.append((entry.id, coverage["indexed"] - coverage["hashed"]))

    if args.hash:
        # Достроение сумм — запись в базу временного архива, и писатель у неё
        # такой же один, как у основного.
        try:
            with (locking.WriterLock(external.storage.lock_file, purpose="reconcile:hash"),
                  closing(db.connect(external.storage.database)) as writer):
                filled = reconcile.fill_digests(
                    external, writer, progress=_progress_printer(args.quiet))
        except locking.LockBusy as exc:
            print(f"Отказ: {exc}", file=sys.stderr)
            return EXIT_BUSY
        except (OSError, sqlite3.Error) as exc:
            print(f"Отказ: {exc}", file=sys.stderr)
            return EXIT_ERROR
        if not args.quiet:
            print()
        print(f"Достроено полных сумм: {filled['hashed']} из {filled['total']}")
        for rel_path, detail in filled["failed"][:10]:
            print(f"  — {rel_path}: {detail}", file=sys.stderr)

    conn = db.connect(external.storage.database, read_only=True)
    try:
        found = reconcile.compare(conn, known, first_day=args.since,
                                  last_day=args.until, camera=args.camera,
                                  source=external.archive.path)
        stamp, _ = reconcile.fingerprint(conn)
    except reconcile.RangeError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    finally:
        conn.close()

    print(f"Источник: {found.source}")
    for archive_id, missing in unhashed:
        print(f"ВНИМАНИЕ: у архива {archive_id} нет полной суммы у {missing} "
              "кадров — сравнивать с ними нечем, и они попадут в «нового». "
              f"Достроить: photoorg --archive {archive_id} dups scan --near "
              "(обычный dups scan считает сумму только кандидатам)")
    if args.since or args.until:
        print(f"Период: {args.since or '…'} — {args.until or '…'}")
    print(f"Кадров в периоде: {found.total}, вне периода: {found.outside}\n")
    print(f"  уже есть точной копией : {len(found.exact)}")
    print(f"  нового                 : {len(found.new)}")
    print(f"  сверить нечем          : {len(found.unverifiable)} "
          "(нет полной суммы — повторите с --hash)")
    if found.undated:
        print(f"  без действующей даты   : {len(found.undated)} "
              "(в период не отнести — смотреть отдельно)")
    print(f"  вероятно отредактировано: {len(found.near)} "
          "(очередь появится после калибровки порогов)")

    for item in found.new[:args.limit]:
        print(f"  + {(item['taken_at'] or '')[:10]}  {item['rel_path']}")
    if len(found.new) > args.limit:
        print(f"  … и ещё {len(found.new) - args.limit}")

    if args.output:
        try:
            target = _output_target(config, "--output", args.output, None,
                                    marker=reconcile.LIST_MARKER)
            fileops.publish_text(target, "\n".join(reconcile.as_lines(found)) + "\n")
        except (ConfigError, OSError) as exc:
            print(f"Отказ: {exc}", file=sys.stderr)
            return EXIT_CONFIG
        print(f"\nСписок нового: {target}")

    if args.mark:
        # Тот же строгий разбор, что и у --session: проверка длины принимала
        # «2026-1x» и «xx-yyy» и уводила такую строку в календарь как месяц
        # (FINDINGS, 2026-08-15).
        try:
            month = reconcile.check_month(args.mark)
            # Короткая ручная отметка сериализуется транзакцией SQLite.
            with closing(db.connect(config.storage.database)) as target_conn, target_conn:
                target_conn.execute("BEGIN IMMEDIATE")
                completeness.add_note(target_conn, start_month=month, end_month=month,
                                      note=reconcile.note_text(found), author=review.AUTHOR)
        except (reconcile.RangeError, review.ReviewError, OSError, sqlite3.Error) as exc:
            print(f"Отказ: {exc}", file=sys.stderr)
            return EXIT_ERROR
        print(f"\nВ календаре за {month} оставлена отметка о проверке "
              "источника. Пропуск при этом остаётся пропуском: сверка "
              "объясняет его, а не закрывает.")

    if args.session:
        code = _reconcile_session(config, args, reconcile, found, stamp)
        if code != EXIT_OK:
            return code

    print("\nНичего не импортировано: перенос в архив расходится по репликам "
          "синхронизации и делается отдельно, руками.")
    return EXIT_OK


def _reconcile_session(config: Config, args: argparse.Namespace, reconcile,
                       found, stamp: str) -> int:
    """Сеанс сверки: месяц пропуска, носитель и решение человека о нём.

    Пишется в базу основного архива, а не временного: вопрос «этот пропуск
    объяснён?» задаёт календарь архива, и жить ответ обязан там же.

    Месяц разбирается до первой файловой операции, и в имя манифеста уходит
    разобранное значение, а не сырое: `--session x/../../victim` иначе успевал
    записать файл вне каталога отчётов и лишь потом получал отказ. Итоговый путь
    сверяется с каталогом отчётов вторым доводом — на случай, если имя источника
    когда-нибудь перестанет быть идентификатором временного архива.
    """
    try:
        month = reconcile.check_month(args.session)
    except reconcile.RangeError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    reports = Path(config.storage.reports)
    manifest = reports / f"reconcile-{month}-{args.source}.txt"
    if not paths.is_within(manifest, reports):
        print(f"Отказ: отчёт сеанса {manifest} оказался бы вне каталога отчётов "
              f"{reports}", file=sys.stderr)
        return EXIT_CONFIG
    lock = locking.WriterLock(config.storage.lock_file, purpose="reconcile:session")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    import sqlite3  # noqa: PLC0415 — штатные отказы чтения и фиксации сеанса

    conn = None
    published = False
    previous_content = None
    try:
        conn = db.connect(config.storage.database)
        previous = reconcile.session_of(conn, month, args.source)
        previous_content = manifest.read_bytes() if manifest.exists() else None
        conn.execute("BEGIN IMMEDIATE")
        session = reconcile.open_session(
            conn, found, month=month, scratch_id=args.source, stamp=stamp,
            manifest=str(manifest), verdict=args.verdict, note=args.note,
            author=review.AUTHOR)
        fileops.publish_text(
            manifest, "\n".join(reconcile.manifest_lines(found)) + "\n")
        published = True
        conn.commit()
    except (reconcile.RangeError, OSError, sqlite3.Error) as exc:
        if conn is not None:
            conn.rollback()
        if published:
            try:
                if previous_content is None:
                    manifest.unlink()
                else:
                    with fileops.publishing(manifest, binary=True) as handle:
                        handle.write(previous_content)
            except OSError as cleanup_error:
                exc.add_note(f"Не удалось восстановить манифест {manifest}: {cleanup_error}")
                print(f"Не удалось восстановить манифест {manifest}: {cleanup_error}",
                      file=sys.stderr)
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    finally:
        if conn is not None:
            conn.close()
        lock.release()

    print(f"\nСеанс сверки за {month}: источник {args.source}, "
          f"решение {session['verdict'] or 'не принято'}")
    if previous is None:
        print("  сеанс открыт впервые")
    elif reconcile.changed_since(previous, stamp):
        print("  источник изменился со времени прошлой сверки — числа выше "
              "относятся к его текущему состоянию")
    else:
        print("  источник тот же, что и в прошлый раз")
    print(f"  состав источника: {manifest}")
    return EXIT_OK


def cmd_together(config: Config, args: argparse.Namespace) -> int:
    """Кто попадал в кадр вместе. Счётчик разметки, а не вывод о людях."""
    from . import cooccurrence  # noqa: PLC0415

    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        found = cooccurrence.coverage(conn)
        if args.person:
            rows = [row for row in cooccurrence.pairs(conn, min_media=args.min)
                    if args.person in (row["first_id"], row["second_id"])]
        else:
            rows = cooccurrence.pairs(conn, min_media=args.min)
        names = cooccurrence.names(
            conn, [value for row in rows
                   for value in (row["first_id"], row["second_id"])])
    finally:
        conn.close()

    # Покрытие печатается первым, а не в конце: пустая таблица ниже говорит о
    # разметке, и увидеть это нужно до того, как её примут за факт о людях.
    print(f"Размечено кадров: {found['marked']} из {found['indexed']} "
          f"({found['share'] * 100:.1f}%), людей с подтверждениями: "
          f"{found['people']}\n")
    if not rows:
        print("Пар с таким числом общих кадров нет.")
        return EXIT_OK
    print(f"{'кто':<20} {'с кем':<20} {'кадров':>7} {'событий':>8}  годы")
    for row in rows:
        span = row["first_year"]
        if row["last_year"] != row["first_year"]:
            span += f"—{row['last_year']}"
        print(f"{names[row['first_id']]:<20} {names[row['second_id']]:<20} "
              f"{row['media']:>7} {row['events']:>8}  {span}")
    return EXIT_OK


def cmd_calendar(config: Config, args: argparse.Namespace) -> int:
    """Полнота архива по месяцам и список пропусков — то же, что на странице."""
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    from . import reconcile  # noqa: PLC0415 — нужен только за сеансами

    conn = db.connect(config.storage.database, read_only=True)
    try:
        found = completeness.matrix(conn, camera=args.camera,
                                    person_id=args.person, place_id=args.place)
        holes = completeness.gaps(conn, found)
        # Сеансы сверки: без них календарь не отличает непроверенный пропуск от
        # проверенного и объяснённого — а это и есть разница между «надо искать»
        # и «искали, там ничего нет».
        checked: dict[str, list[dict]] = {}
        for session in reconcile.sessions(conn):
            checked.setdefault(session["month"], []).append(session)
    finally:
        conn.close()

    header = "  год  " + "".join(f"{completeness.MONTHS[m]:>7}" for m in range(1, 13))
    print(header + f"{'за год':>9}")
    for year in found.years:
        cells = "".join(f"{found.cell(year, month) or '·':>7}"
                        for month in range(1, 13))
        print(f"  {year}{cells}{found.year_total(year):>9}")
    print(f"\nВсего {found.total} кадров, без действующей даты {found.undated}")

    if not holes:
        print("\nПропусков по правилу нет")
        return EXIT_OK
    print(f"\nПропусков: {len(holes)} (пусто при снимавшихся соседних годах либо "
          f"меньше {int(completeness.LOW_SHARE * 100)}% медианы соседей)")
    for gap in holes:
        what = "пусто" if gap.kind == "empty" else f"мало ({gap.count})"
        # Дата рядом с папкой обязательна: имя папки — это название съёмки, а не
        # её дата, и «до: 2008\...» перед пропуском 2007 года выглядит ошибкой,
        # пока не видно, что действующая дата тех кадров — январь 2007.
        where = ""
        if gap.before:
            where = f"; до: {gap.before['folder'] or 'корень'} ({gap.before['at']})"
        if gap.after:
            where += f"; после: {gap.after['folder'] or 'корень'} ({gap.after['at']})"
        note = f"  [известно: {gap.note}]" if gap.note else ""
        print(f"  {gap.key}  {what:<12} обычно {gap.expected:.0f}{where}{note}")
        for session in checked.get(gap.key, []):
            print(f"      сверка {session['scratch_id']}: "
                  f"{session['verdict'] or 'решение не принято'}, нового "
                  f"{session['new_count']}, проверено {session['updated_at'][:10]}"
                  + (f" — {session['note']}" if session["note"] else ""))
    return EXIT_OK


def cmd_health(config: Config, args: argparse.Namespace) -> int:
    """Готовность системы четырьмя группами — то же, что показывает страница."""
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        items = health.cards(config, conn)
    finally:
        conn.close()

    if args.json:
        print(json.dumps([{
            "key": c.key, "group": c.group, "title": c.title, "status": c.status,
            "summary": c.summary, "action": c.action, "checked_at": c.checked_at,
            "source": c.source} for c in items],
            ensure_ascii=False, indent=2, default=str))
        return EXIT_OK if health.worst(items) != health.FAIL else EXIT_ERROR

    mark = {health.OK: "OK  ", health.WARN: "ВНИМ", health.FAIL: "ОТКАЗ",
            health.UNKNOWN: "?   "}
    for _key, title, group in health.grouped(items):
        if not group:
            continue
        print(f"\n{title}")
        for card in group:
            when = f" · проверено {card.checked_at[:16]}" if card.checked_at else ""
            source = " (снимок doctor)" if card.source == "snapshot" else ""
            print(f"  [{mark[card.status]:5}] {card.title}{when}{source}")
            print(f"          {card.summary}")
            if card.action:
                # Стрелка «→» здесь не годится: консоль Windows в cp1251 её не
                # кодирует, и команда падала бы UnicodeEncodeError на выводе.
                print(f"          Действие: {card.action}")

    counts = health.summary(items)
    print(f"\nИтог: {counts[health.OK]} ok, {counts[health.WARN]} внимание, "
          f"{counts[health.FAIL]} отказ, {counts[health.UNKNOWN]} не проверялось")
    return EXIT_OK if health.worst(items) != health.FAIL else EXIT_ERROR


def cmd_backup_verify(config: Config, args: argparse.Namespace) -> int:
    target = Path(args.path) if args.path else backup_mod.latest(
        config.backup.path, database=config.storage.database)
    if target is None:
        print(f"Копий нет в {config.backup.path}", file=sys.stderr)
        return EXIT_ERROR
    if not target.is_file():
        print(f"Файл не найден: {target}", file=sys.stderr)
        return EXIT_ERROR

    source = config.storage.database if config.storage.database.is_file() else None
    result = backup_mod.verify(target, source)
    print(f"Копия: {target}")
    print(f"integrity_check: {'ок' if result.ok else 'ОТКАЗ'}")
    for note in result.notes:
        print(f"  {note}")
    for problem in result.problems:
        print(f"  {problem}")
    if result.backup_counts:
        print("Строк в копии:")
        for table, count in result.backup_counts.items():
            print(f"  {table:<24} {count:>8}")
    if result.mismatched:
        print("Расхождение с текущей базой:")
        for table, (src, dst) in result.mismatched.items():
            print(f"  {table}: база {src}, копия {dst}")
    return EXIT_OK if result.ok else EXIT_ERROR


# --- приёмка необратимых операций -------------------------------------------

def cmd_accept(config: Config, args: argparse.Namespace) -> int:
    """Отметка о выполненной ручной приёмке — предохранитель корзины и записи EXIF."""
    from . import preflight  # noqa: PLC0415

    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    read_only = args.note is None and not args.revoke
    conn = db.connect(config.storage.database, read_only=read_only)
    try:
        if read_only:
            value = preflight.accepted(conn)
            trouble = preflight.backup_problem(config.backup.path,
                                               database=config.storage.database)
            print(f"Приёмка: {value}" if value else "Приёмка не отмечена")
            print(f"Копия базы: {trouble}" if trouble
                  else "Копия базы: свежая и проверенная")
            return EXIT_OK if value and not trouble else EXIT_ERROR

        lock = locking.WriterLock(config.storage.lock_file, purpose="accept")
        try:
            lock.acquire()
        except locking.LockBusy as exc:
            print(f"Отказ: {exc}", file=sys.stderr)
            return EXIT_BUSY
        try:
            conn.execute("BEGIN IMMEDIATE")
            if args.revoke:
                preflight.revoke(conn)
                conn.commit()
                print("Отметка приёмки снята: корзина и запись EXIF снова закрыты")
                return EXIT_OK
            value = preflight.accept(conn, args.note)
            conn.commit()
        except review.ReviewError as exc:
            conn.rollback()
            print(f"Отказ: {exc}", file=sys.stderr)
            return EXIT_ERROR
        finally:
            lock.release()
    finally:
        conn.close()
    print(f"Приёмка отмечена: {value}")
    return EXIT_OK


# --- произвольная папка (этап 6) --------------------------------------------

def cmd_scratch_open(config: Config, args: argparse.Namespace) -> int:
    """Открывает папку как временный архив и сразу создаёт его базу."""
    space = workspace.of_config(config)
    try:
        entry = scratch.open_folder(config, space, args.path, archive_id=args.id)
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

    scratch_config = load(entry.config_path, project_root=config.project_root,
                          archive_id=entry.id, archive_title=entry.title)
    code = cmd_init(scratch_config, args)
    if code != EXIT_OK:
        return code
    print()
    print(f"Временный архив «{entry.id}»: {entry.folder}")
    print(f"Индекс: {scratch_config.storage.database}")
    print("Дальше:")
    print(f"  photoorg --archive {entry.id} scan")
    print(f"  photoorg scratch check --id {entry.id}   # чего из этого уже нет в архиве")
    print(f"  photoorg scratch close --id {entry.id}   # убрать индекс, папку не трогая")
    return EXIT_OK


def cmd_scratch_list(config: Config, args: argparse.Namespace) -> int:
    rows = scratch.entries(config.project_root)
    if not rows:
        print("Временных архивов нет. Открыть: photoorg scratch open <папка>")
        return EXIT_OK
    print(f"{'id':<26} {'создан':<20} папка")
    for row in rows:
        print(f"{row.id:<26} {row.created_at[:19]:<20} {row.folder}")
    return EXIT_OK


def cmd_scratch_close(config: Config, args: argparse.Namespace) -> int:
    try:
        removed = scratch.close(config.project_root, args.id)
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Временный архив «{removed['id']}» закрыт: удалено "
          f"{worklist.human_bytes(removed['bytes'])} индекса и кэша.")
    print(f"Папка {removed['folder']} не тронута — приложение её только читало.")
    return EXIT_OK


def cmd_scratch_check(config: Config, args: argparse.Namespace) -> int:
    """Чего из временного архива в основном ещё нет."""
    space = workspace.load(project_root=config.project_root)
    try:
        result = crossref.compare(space, args.id, args.against)
    except ConfigError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except crossref.ArchiveUnreadable as exc:
        # Отказ, а не «всё новое»: по этому ответу решают, что забирать с
        # носителя, и непрочитанный архив обязан быть назван.
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

    print(f"Сравнение «{result.source}» с «{result.target}» по содержимому:")
    print(f"  файлов в источнике      {result.files}")
    print(f"  уже есть в «{result.target}»  {result.known} "
          f"({result.share:.0%}, {worklist.human_bytes(result.bytes_known)})")
    print(f"  нового                  {result.unknown} "
          f"({worklist.human_bytes(result.bytes_unknown)})")
    if result.without_hash:
        print(f"  нечем проверить         {result.without_hash} — полной суммы "
              "нет. Выполните photoorg --archive "
              f"{result.source} dups scan --near")
    if result.samples:
        print("\nНового, первые:")
        for row in result.samples:
            print(f"  {row['rel_path']}")
    return EXIT_OK


def cmd_copies(config: Config, args: argparse.Namespace) -> int:
    """Одно содержимое, лежащее в разных архивах. Ничего не меняет."""
    space = workspace.load(project_root=config.project_root)
    if len(space.archives) < 2:
        print("В рабочем пространстве один архив — сравнивать не с чем.")
        return EXIT_OK
    rows = crossref.groups(space, limit=args.limit)
    if not rows:
        print("Общего содержимого между архивами не найдено.")
        return EXIT_OK
    total = sum(group.wasted for group in rows)
    print(f"Групп общего содержимого: {len(rows)}, лишнего места "
          f"{worklist.human_bytes(total)}\n")
    for group in rows:
        print(f"{worklist.human_bytes(group.size)}  {group.content_hash[:12]}…")
        for place in group.places:
            mark = "" if place.state == "indexed" else f" [{place.state}]"
            print(f"    {place.archive_id:<12} {place.rel_path}{mark}")
    return EXIT_OK


# --- запись в оригиналы (этап 4) --------------------------------------------

def _exif_targets(conn, args: argparse.Namespace) -> list[int]:
    """Кадры задания: явный список или папка целиком. Пусто — отказ."""
    if args.media:
        tokens = args.media.replace(",", " ").split()
        # Нецифровой токен — это отказ, а не пропуск: «--media 12,abc,34» молча
        # давал [12, 34], и опечатка в идентификаторе означала запись EXIF не в
        # те кадры, о которых человек думал (FINDINGS, 2026-08-15).
        # `isascii()` — потому что голый `isdigit()` истинен и для «²»: `int()`
        # его не берёт, и вместо отказа выходил сырой `ValueError`. То же
        # правило, что `_digits` в `web/routes/common.py`.
        broken = [value for value in tokens
                  if not (value.isascii() and value.isdigit())]
        if broken:
            raise review.ReviewError(
                "В --media не идентификаторы: " + ", ".join(repr(v) for v in broken))
        return [int(value) for value in tokens]
    if args.folder:
        key = review.folder_key(args.folder)
        if not key:
            raise review.ReviewError("В --folder укажите относительную папку архива")
        return [row["id"] for row in conn.execute(
            "SELECT id FROM media_files WHERE state = 'indexed' "
            "AND substr(rel_path_key, 1, ?) = ? ORDER BY id LIMIT ?",
            (len(key), key, args.limit))]
    return []


def _exif_plan(config: Config, conn, args: argparse.Namespace):
    targets = _exif_targets(conn, args)
    if not targets:
        raise review.ReviewError(
            "Не выбрано ни одного кадра: укажите --media <id,id> или --folder <папка>")
    values = {}
    for pair in args.tag or []:
        name, separator, value = pair.partition("=")
        if not separator or not name.strip():
            raise exifwrite.ExifWriteError(
                "Укажите тег в формате --tag ИМЯ=ЗНАЧЕНИЕ. "
                "Для осознанного удаления оставьте значение после '=' пустым.")
        values[name.strip()] = value or None
    kind = exifwrite.KIND_DATES if args.dates else (
        exifwrite.KIND_FILE_DATE if args.file_date else exifwrite.KIND_TAGS)
    return exifwrite.plan(config, conn, targets, kind=kind, values=values,
                          allow_authoritative=args.allow_authoritative)


def _print_plan(plan) -> None:
    print(f"Вид записи: {exifwrite.KIND_TITLES[plan.kind]}")
    print(f"Файлов к записи: {len(plan.items)}, "
          f"копия оригиналов займёт {worklist.human_bytes(plan.bytes)}")
    for item in plan.items[:20]:
        print(f"  {item.rel_path}")
        if plan.kind == exifwrite.KIND_FILE_DATE:
            print("     время изменения файла ← дата съёмки")
        for tag, before, after in item.changes:
            print(f"     {tag}: {before or '—'} → {after or 'удалить'}")
    if len(plan.items) > 20:
        print(f"  … и ещё {len(plan.items) - 20}")
    if plan.refused:
        print(f"\nПропущено: {len(plan.refused)}")
        for refusal in plan.refused[:10]:
            print(f"  {refusal.rel_path}: {refusal.reason}")


def cmd_exif_preview(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    conn = db.connect(config.storage.database, read_only=True)
    try:
        plan = _exif_plan(config, conn, args)
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()

    _print_plan(plan)
    if not plan.items:
        return EXIT_OK
    if args.sidecar:
        target = exifwrite.sidecars(config, plan)
        print(f"\nПредпросмотр в XMP: {target}")
        print("Оригиналы не открывались на запись: значения лежат рядом, "
              "отдельными файлами.")
    print("\nНичего не записано. Запись: та же команда с `write` и --yes.")
    return EXIT_OK


def cmd_exif_write(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    if not args.yes:
        print("Отказ: запись меняет содержимое файлов внутри синхронизируемого "
              "архива. Посмотрите photoorg exif preview и повторите с --yes.",
              file=sys.stderr)
        return EXIT_ERROR

    lock = locking.WriterLock(config.storage.lock_file, purpose="exif write")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        plan = _exif_plan(config, conn, args)
        _print_plan(plan)
        result = exifwrite.apply(config, conn, plan, force_large=args.large,
                                 progress=_progress_printer(args.quiet))
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()
        lock.release()

    print(f"\nПакет {result.batch_id[:8]}: записано {result.written}, "
          f"пропущено {result.skipped}, отказов {result.failed}")
    print(f"Копии оригиналов: {result.root}")
    for item in result.items:
        if item["status"] != exifwrite.STATUS_WRITTEN:
            print(f"  {item['rel_path']}: {item['status']} — {item['detail'] or ''}")
    if result.output:
        print(f"\nExifTool: {result.output.splitlines()[-1]}")
    if result.kind == exifwrite.KIND_FILE_DATE:
        manifest = Path(result.root) / exifwrite.MANIFEST_NAME
        print(f"\nПрежнее время каждого файла (mtime_ns_before) в {manifest}. "
              "Сверьте текущую версию с пакетом и восстановите mtime вручную.")
    else:
        print(f"\nОтменить: photoorg exif rollback --batch {result.batch_id}")
    return EXIT_OK if result.ok else EXIT_ERROR


def cmd_exif_rollback(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    lock = locking.WriterLock(config.storage.lock_file, purpose="exif rollback")
    try:
        lock.acquire()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY

    conn = db.connect(config.storage.database)
    try:
        result = exifwrite.rollback(config, conn, args.batch)
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()
        lock.release()

    print(f"Возвращено прежних значений: {result.restored}")
    for row in result.refused:
        print(f"  не тронут {row['rel_path']}: {row['reason']}")
    if result.mismatched:
        print(f"Откат не подтверждён: {len(result.mismatched)} — пакет остаётся "
              "открытым, команду можно повторить", file=sys.stderr)
        for row in result.mismatched[:20]:
            print(f"  {row['rel_path']}: {row['reason']}", file=sys.stderr)
    if result.output:
        print(result.output, file=sys.stderr)
    return EXIT_OK if result.ok else EXIT_ERROR


def cmd_exif_list(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    conn = db.connect(config.storage.database, read_only=True)
    try:
        if args.batch:
            if exifwrite.batch_of(conn, args.batch) is None:
                raise exifwrite.ExifWriteError(f"Пакета {args.batch} нет")
            failures = getattr(args, "failures", False)
            limit = -1 if getattr(args, "all_items", False) else 500
            rows = exifwrite.items_of(conn, args.batch, limit=limit, failures=failures)
            total = exifwrite.count_items(conn, args.batch, failures=failures)
            for row in rows:
                detail = f" — {row['detail']}" if row["detail"] else ""
                print(f"{row['status']:<22} {row['rel_path']}{detail}")
                for tag in sorted(row["after"]):
                    print(f"    {tag}: {row['before'].get(tag) or '—'} → "
                          f"{row['after'].get(tag) or '—'}")
            if len(rows) < total:
                print(f"  … и ещё {total - len(rows)}. Полный список: --all-items")
            return EXIT_OK
        batches = exifwrite.batches(conn)
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()

    if not batches:
        print("Записей в оригиналы не было.")
        return EXIT_OK
    print(f"{'пакет':<32} {'когда':<20} {'что':<26} {'записано':>9} {'состояние'}")
    for row in batches:
        print(f"{row['batch_id']:<32} {row['created_at'][:19]:<20} "
              f"{exifwrite.KIND_TITLES[row['kind']]:<26} "
              f"{row['written']:>4}/{row['requested']:<4} {row['status']}")
    return EXIT_OK


def cmd_exif_restore_plan(_config: Config | None, args: argparse.Namespace) -> int:
    bundled = Path(__file__).resolve().parents[2] / "data/tools/exiftool/exiftool.exe"
    executable = args.exiftool or (str(bundled) if bundled.is_file() else
                                     shutil.which("exiftool"))
    if not executable:
        print("Укажите путь к ExifTool через --exiftool.", file=sys.stderr)
        return EXIT_ERROR
    try:
        rows = exifwrite.restore_plan(args.manifest, args.archive_root,
                                      args.copies_root, executable)
    except (OSError, ValueError, review.ReviewError) as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    states = {"unchanged": "исходный", "matches-job": "совпадает с заданием",
              "diverged": "расхождение", "unreadable": "не проверен"}
    for row in rows:
        copy = "копия проверена" if row.backup_verified else "нет проверенной копии"
        print(f"  {row.rel_path}: {states[row.state]}; {copy}. {row.detail}")
    print(f"Проверено файлов: {len(rows)}. Файлы не изменены.")
    return EXIT_OK if all(row.backup_verified and row.state in ("unchanged", "matches-job")
                         for row in rows) else EXIT_ERROR


def cmd_dates_from_mtime(config: Config, args: argparse.Namespace) -> int:
    """Первый из двух шагов: дата файла становится действующей датой в базе."""
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR

    conn = db.connect(config.storage.database, read_only=True)
    try:
        rows = review.mtime_candidates(conn, folder=args.folder, limit=args.limit)
    finally:
        conn.close()

    if not rows:
        print("Кадров, которым время файла может дать дату, нет.")
        return EXIT_OK
    if not args.apply:
        print(f"Кадров: {len(rows)}. Ничего не изменено.\n")
        for row in rows[:20]:
            print(f"  {row['rel_path']}")
            print(f"     сейчас {row['effective_at'] or '—'} "
                  f"({row['datetime_source'] or 'даты нет'}) → {row['proposed']}")
        if len(rows) > 20:
            print(f"  … и ещё {len(rows) - 20}")
        print("\nУ файлов, прошедших через Syncthing и Resilio, время изменения "
              "часто равно времени синхронизации: это дата переноса, а не "
              "съёмки. Проверьте список глазами.")
        print("Применить: та же команда с --apply. Дата ляжет коррекцией в базу "
              "и будет обратима; в файлы она не попадёт, пока не выполнено "
              "photoorg exif write --dates.")
        return EXIT_OK

    try:
        targets = [row["id"] for row in rows]
        snapshot = review.mtime_snapshot(rows, media_ids=targets)
        applied = _places_write(
            config, lambda handle: review.dates_from_mtime(
                handle, targets, snapshot=snapshot))
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

    print(f"Коррекций поставлено: {applied}")
    print("Это база, а не файлы. Отменить — photoorg (страница файла) или "
          "revoke коррекции; записать в оригиналы — photoorg exif write --dates.")
    return EXIT_OK


# --- разбор аргументов ------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="photoorg",
        description="Локальная индексация и организация личного фотоархива",
    )
    parser.add_argument("--version", action="version", version=f"photoorg {__version__}")
    parser.add_argument("--config", default=None, help="путь к config.toml")
    parser.add_argument("--archive", default=None, metavar="ID",
                        help="архив рабочего пространства (см. photoorg archives); "
                             "по умолчанию — первый из photoorg.toml")
    parser.add_argument("--debug", action="store_true",
                        help="уровень DEBUG: в журнал попадают полные пути")
    parser.add_argument("--quiet", action="store_true", help="только предупреждения")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="создать каталоги, БД и применить миграции")
    sub.add_parser("archives", help="архивы рабочего пространства и их состояние")

    next_parser = sub.add_parser(
        "next", help="с чего начать: очередь по отдаче за минуту просмотра")
    next_parser.add_argument("--minutes", type=int, default=worklist.DEFAULT_MINUTES,
                             choices=worklist.MINUTES,
                             help="бюджет сеанса ручной работы")
    next_parser.add_argument("--focus", default=worklist.FOCUS_ALL,
                             choices=sorted(worklist.FOCUS_KINDS),
                             help="ограничить вид работы")

    doctor_parser = sub.add_parser("doctor", help="диагностика окружения")
    doctor_output = doctor_parser.add_mutually_exclusive_group()
    doctor_output.add_argument("--json", action="store_true")
    doctor_output.add_argument("--json-output", type=Path, metavar="ФАЙЛ",
                               help="атомарно сохранить отчёт в JSON")
    doctor_parser.add_argument("--require-snapshot", action="store_true",
                               help="вернуть ошибку, если снимок не сохранён")

    scan_parser = sub.add_parser("scan", help="обход архива и индексация метаданных")
    scan_parser.add_argument("--metadata-only", action="store_true",
                             help="режим по умолчанию: без чтения пикселей")
    scan_parser.add_argument("--rehash", action="store_true",
                             help="пересчитать ключи содержимого даже у неизменившихся")
    scan_parser.add_argument("--restart", action="store_true",
                             help="начать новый run, пометив прежний прерванным")

    dups_parser = sub.add_parser("dups", help="точные и близкие дубликаты")
    dups_sub = dups_parser.add_subparsers(dest="dups_command", required=True)
    dups_scan = dups_sub.add_parser("scan", help="найти группы копий")
    dups_scan.add_argument("--near", action="store_true",
                           help="искать и близкие копии: требует полного прохода "
                                "по архиву ради перцептивного хеша")
    dups_scan.add_argument("--near-distance", type=int,
                           default=dedup.DEFAULT_NEAR_DISTANCE,
                           help="порог различия в битах (по умолчанию "
                                f"{dedup.DEFAULT_NEAR_DISTANCE})")
    dups_scan.add_argument("--restart", action="store_true",
                           help="пересчитать перцептивные хеши заново")
    dups_list = dups_sub.add_parser("list", help="показать группы")
    dups_kind = dups_list.add_mutually_exclusive_group()
    dups_kind.add_argument("--exact", action="store_true")
    dups_kind.add_argument("--near", action="store_true")
    dups_list.add_argument("--all", action="store_true",
                           help="показать все классы, а не только настоящие копии")
    dups_list.add_argument("--limit", type=int, default=20)

    thumbs_parser = sub.add_parser("thumbnails", help="миниатюры и превью")
    thumbs_sub = thumbs_parser.add_subparsers(dest="thumbnails_command", required=True)
    thumbs_build = thumbs_sub.add_parser(
        "build", help="построить недостающие производные изображения")
    thumbs_build.add_argument("--restart", action="store_true",
                              help="перестроить кэш целиком, а не только "
                                   "недостающее")
    thumbs_repair = thumbs_sub.add_parser(
        "repair", help="план и точечный ремонт потерянных или битых производных")
    thumbs_repair.add_argument("media_id", type=int, nargs="+",
                               help="идентификаторы выбранных кадров")
    thumbs_repair.add_argument("--apply", action="store_true",
                               help="выполнить ремонт; без ключа только план")

    quality_parser = sub.add_parser("quality", help="резкость и серии кадров")
    quality_sub = quality_parser.add_subparsers(dest="quality_command", required=True)
    quality_analyze = quality_sub.add_parser(
        "analyze", help="признаки резкости и сводный порядок")
    quality_analyze.add_argument("--restart", action="store_true",
                                 help="пересчитать признаки заново")
    quality_faces = quality_sub.add_parser(
        "faces", help="резкость областей лиц и уточнение оценки (после faces detect)")
    quality_faces.add_argument("--restart", action="store_true",
                               help="пересчитать уточнение заново")
    quality_series = quality_sub.add_parser("series", help="серии кадров одной съёмки")
    quality_series.add_argument("--window", type=int,
                                default=quality.SERIES_WINDOW_SECONDS,
                                help="интервал между соседними кадрами серии, с")

    faces_parser = sub.add_parser("faces", help="конвейер распознавания лиц")
    faces_sub = faces_parser.add_subparsers(dest="faces_command", required=True)
    faces_check = faces_sub.add_parser(
        "selftest", help="проверка запуска и замер скорости на реальных кадрах")
    faces_check.add_argument("--frames", type=int, default=500)
    faces_check.add_argument("--seed", type=int, default=20260803)
    faces_detect = faces_sub.add_parser(
        "detect", help="найти лица и посчитать эмбеддинги по всему архиву")
    faces_detect.add_argument("--restart", action="store_true",
                              help="переанализировать всё, а не только новое")
    faces_detect.add_argument("--limit", type=int, default=None,
                              help="ограничить число кадров (для пробного прогона)")
    faces_detect.add_argument("--sample", type=int, default=None,
                              help="пилотный прогон на N кадрах вразброс по "
                                   "десятилетиям, а не на первых N по порядку")
    faces_detect.add_argument("--seed", type=int, default=faces.runner.SAMPLE_SEED,
                              help="seed выборки: тот же, что у faces selftest")
    faces_crops = faces_sub.add_parser(
        "crops", help="достроить пропавшие вырезки лиц, ничего не пересчитывая")
    faces_crops.add_argument("--limit", type=int, default=None,
                             help="ограничить число читаемых кадров")
    faces_attrs = faces_sub.add_parser(
        "attrs", help="оценить возраст и пол по найденным лицам (после faces detect)")
    faces_attrs.add_argument("--restart", action="store_true",
                             help="пересчитать оценки заново")
    faces_attrs.add_argument("--limit", type=int, default=None,
                             help="ограничить число кадров (для пробного прогона)")
    faces_suggest = faces_sub.add_parser(
        "suggest", help="пересчитать прототипы людей и предложения")
    faces_suggest.add_argument("--restart", action="store_true",
                               help="принимается для единообразия: пересчёт "
                                    "всегда полный")
    faces_cluster = faces_sub.add_parser(
        "cluster", help="сгруппировать похожие лица (готовые группы для разметки)")
    faces_cluster.add_argument("--eps", type=float, default=None,
                               help="порог сходства: берётся из отчёта развёртки, "
                                    "а не из статьи")
    faces_cluster.add_argument("--min-samples", type=int,
                               default=faces.cluster.MIN_SAMPLES,
                               help="размер окрестности ядра вместе с самим лицом")
    faces_cluster.add_argument("--sweep", action="store_true",
                               help="измерить несколько порогов и написать отчёт")
    faces_cluster.add_argument("--eps-list", default=None,
                               help="значения развёртки через запятую")
    faces_cluster.add_argument("--sample", type=int, default=None,
                               help="считать развёртку на выборке лиц "
                                    "(равномерной по face_id)")
    faces_cluster.add_argument("--rebuild-cache", action="store_true",
                               help="пересобрать матрицу эмбеддингов на диске")
    faces_sub.add_parser("validate", help="метрики распознавания по отложенной выборке")
    faces_validation = faces_sub.add_parser(
        "validation", help="замороженная проверочная выборка (раздел 12.4)")
    faces_validation_sub = faces_validation.add_subparsers(
        dest="validation_command", required=True)
    faces_validation_sub.add_parser(
        "freeze", help="зафиксировать разделение по событиям до начала разметки")
    faces_validation_sub.add_parser("status", help="состав и отпечаток манифеста")

    faces_sub.add_parser(
        "lab", help="развёртка по порогу распознавания на проверочной выборке")

    person_parser = sub.add_parser("person", help="справочник людей")
    person_sub = person_parser.add_subparsers(dest="person_command", required=True)
    person_add = person_sub.add_parser("add", help="завести человека")
    person_add.add_argument("name")
    person_add.add_argument("--alias", default=None,
                            help="псевдоним для отчётов (по умолчанию следующий P##)")
    person_add.add_argument("--birth-year", type=int, default=None,
                            help="год рождения: нужен только для длины возрастного "
                                 "интервала прототипов")
    person_sub.add_parser("list", help="показать справочник")
    person_forget = person_sub.add_parser(
        "forget", help="полностью удалить человека вместе с его биометрией")
    person_forget.add_argument("id", type=int)
    person_forget.add_argument("--purge", action="store_true",
                               help="обязателен: удаляет эмбеддинги и вырезки лиц")
    person_confirm = person_sub.add_parser(
        "confirm-forget",
        help="закрыть цель удаления, до которой приложение не дотягивается")
    person_confirm.add_argument("id", type=int)
    person_confirm.add_argument("target",
                                help="имя цели из отчёта person forget, например "
                                     "replica:1")
    person_prototype = person_sub.add_parser(
        "prototype",
        help="разрешить брать подтверждения человека в эталоны распознавания")
    person_prototype.add_argument("id", type=int, nargs="?", default=None)
    person_prototype.add_argument("--all", action="store_true",
                                  help="всем действующим людям справочника")
    person_prototype.add_argument("--off", action="store_true",
                                  help="снять разрешение")
    person_circle = person_sub.add_parser(
        "circle", help="отметить человека как «своего» — признак значимости кадра")
    person_circle.add_argument("id", type=int)
    person_circle.add_argument("--out", action="store_true",
                               help="снять отметку близкого круга")

    sub.add_parser("deps",
                   help="реестр зависимостей: что от чего зависит и что устарело")

    significance_parser = sub.add_parser(
        "significance", help="малозначимые кадры: где нет никого из близкого круга")
    significance_sub = significance_parser.add_subparsers(
        dest="significance_command", required=True)
    significance_sub.add_parser("status", help="счётчики по состояниям значимости")
    significance_list = significance_sub.add_parser(
        "list", help="кадры одного состояния")
    significance_list.add_argument(
        "--verdict", default=significance.NO_CIRCLE,
        choices=list(significance.VERDICTS),
        help="какое состояние показать (по умолчанию кандидаты)")
    significance_list.add_argument("--limit", type=int, default=50)

    geo_parser = sub.add_parser("geo", help="координаты и места")
    geo_sub = geo_parser.add_subparsers(dest="geo_command", required=True)
    geo_extract = geo_sub.add_parser(
        "extract", help="прочитать GPS-теги и определить происхождение координаты")
    geo_extract.add_argument("--restart", action="store_true",
                             help="перечитать все файлы с координатами")
    geo_cluster = geo_sub.add_parser(
        "cluster", help="привязать точки к местам и пересобрать автоматические места")
    geo_cluster.add_argument("--eps", type=float, default=geo.DEFAULT_EPS_M,
                             help=f"радиус соседства DBSCAN, м (по умолчанию "
                                  f"{geo.DEFAULT_EPS_M:.0f})")
    geo_cluster.add_argument("--min-samples", type=int, default=geo.DEFAULT_MIN_SAMPLES,
                             help="минимум точек в кластере (по умолчанию "
                                  f"{geo.DEFAULT_MIN_SAMPLES})")
    geo_sub.add_parser("status", help="покрытие координатами по годам")

    geo_index = geo_sub.add_parser(
        "build-index", help="индекс географических названий для поиска по карте")
    geo_index.add_argument("--force", action="store_true",
                           help="пересобрать, даже если дамп справочника не менялся")

    geo_import = geo_sub.add_parser(
        "import-tracks", help="загрузить внешние треки (этап 7б.1)")
    geo_import.add_argument("--only", default=None,
                            help="только эти источники через запятую: "
                                 "gpx,opengts,phonetrack,photo-exif")
    geo_import.add_argument("--allow-stale", action="store_true",
                            help="принять частичный прогон: часть источников "
                                 "останется на прежних точках")
    geo_offsets = geo_sub.add_parser(
        "offsets", help="восстановить и подобрать поправки часов камер (7б.2)")
    geo_offsets.add_argument("--no-solve", action="store_true",
                             help="только восстановление из файлов кампании 2018, "
                                  "без численного подбора")
    geo_offset_set = geo_sub.add_parser(
        "offsets-set", help="ручная поправка часов на съёмку: там, где подбирать не от чего")
    geo_offset_set.add_argument("scope", help="ключ съёмки из geo groups целиком")
    geo_offset_set.add_argument("offset", help="сдвиг часов камеры, например +3:00:00")
    geo_zone = geo_sub.add_parser(
        "zone", help="чувствительные геозоны: показ и выгрузка, не запись в файлы")
    geo_zone.add_argument("--name", default=None, help="локальное название зоны")
    geo_zone.add_argument("--at", default=None, metavar="ШИР,ДОЛ",
                          help="центр зоны, например 55.75,37.60")
    geo_zone.add_argument("--radius", type=float, default=None, metavar="М",
                          help="радиус зоны в метрах")
    geo_zone.add_argument("--policy", default="hide",
                          choices=["hide", "coarsen", "allow"],
                          help="что делать с координатой внутри зоны")
    geo_zone.add_argument("--precision", type=int, default=None, metavar="N",
                          help="знаков после запятой при policy=coarsen")
    geo_zone.add_argument("--note", default=None, help="пояснение для себя")
    geo_zone.add_argument("--remove", type=int, default=None, metavar="ID",
                          help="удалить зону по идентификатору")

    geo_calibration = geo_sub.add_parser(
        "calibration",
        help="кусочная шкала поправок часов камеры: отчёт, ничего не меняет")
    geo_calibration.add_argument("--camera", default=None,
                                 help="модель камеры; без неё — список камер")
    geo_calibration.add_argument("--segments", type=int, default=3, metavar="N",
                                 help="сколько отрезков показать (по умолчанию 3)")
    geo_calibration.add_argument("--limit", type=int, default=20, metavar="N",
                                 help="сколько изменяемых кадров перечислить")

    geo_sub.add_parser("candidates", help="подобрать координаты по трекам (7б.3)")
    geo_groups = geo_sub.add_parser("groups", help="съёмки, ждущие решения")
    geo_groups.add_argument("--status", default="suggested",
                            choices=["suggested", "confirmed", "rejected"])
    geo_groups.add_argument("--limit", type=int, default=50)
    geo_confirm = geo_sub.add_parser("confirm", help="принять координаты съёмки")
    geo_confirm.add_argument("key", help="ключ съёмки из geo groups")
    geo_reject = geo_sub.add_parser("reject", help="отклонить координаты съёмки")
    geo_reject.add_argument("key")
    geo_sub.add_parser("revoke-stale",
                       help="снять подтверждения, устаревшие после коррекции даты")
    geo_event = geo_sub.add_parser(
        "place-event", help="ручная координата на всю папку (7б.5)")
    geo_event.add_argument("--dir", required=True, help="папка относительно архива")
    geo_event.add_argument("--lat", type=float, required=True)
    geo_event.add_argument("--lon", type=float, required=True)
    geo_event.add_argument("--radius", type=float, default=500.0,
                           help="заявленная точность, м (по умолчанию 500)")
    geo_event.add_argument("--overwrite", action="store_true",
                           help="перезаписать и там, где координата уже есть")
    geo_undo_place = geo_sub.add_parser(
        "undo-place", help="проверить или отменить пакет ручных привязок")
    geo_undo_place.add_argument("batch", help="номер пакета из geo place-event или истории")
    geo_undo_place.add_argument("--apply", action="store_true",
                                help="восстановить прежние координаты после повторной сверки")
    geo_write = geo_sub.add_parser(
        "export-write-job",
        help="сформировать задание для ExifTool (7б.4): приложение само не пишет")
    geo_write.add_argument("--backup", default=None,
                           help="каталог с резервной копией затрагиваемых файлов")
    geo_write.add_argument("--altitude", action="store_true",
                           help="задание на очистку недостоверной высоты "
                                "у файлов кампании 2018")
    geo_verify = geo_sub.add_parser("verify-write", help="сверка задания с файлами")
    geo_verify.add_argument("--manifest", required=True)
    geo_verify.add_argument("--before", action="store_true",
                            help="перед запуском ExifTool: исключить файлы, "
                                 "изменившиеся после формирования задания")

    places_parser = sub.add_parser("places", help="места: ручные и вычисленные")
    places_sub = places_parser.add_subparsers(dest="places_command", required=True)
    places_list = places_sub.add_parser("list", help="показать места")
    places_list.add_argument("--all", action="store_true",
                             help="включая слитые")
    places_add = places_sub.add_parser(
        "add", help="ручное место: «Дом», «Дача», «Работа»")
    places_add.add_argument("name")
    places_add.add_argument("lat", type=float)
    places_add.add_argument("lon", type=float)
    places_add.add_argument("--radius", type=float, default=300.0,
                            help="радиус места, м (по умолчанию 300)")
    places_add.add_argument("--include-in-clustering", action="store_true",
                            help="не исключать место из кластеризации: по "
                                 "умолчанию жилые места из неё выведены")
    places_rename = places_sub.add_parser("rename", help="переименовать место")
    places_rename.add_argument("id", type=int)
    places_rename.add_argument("name")
    places_radius = places_sub.add_parser("radius", help="изменить радиус места")
    places_radius.add_argument("id", type=int)
    places_radius.add_argument("radius", type=float)
    places_merge = places_sub.add_parser("merge", help="слить одно место в другое")
    places_merge.add_argument("source", type=int)
    places_merge.add_argument("target", type=int)
    places_split = places_sub.add_parser(
        "split", help="разделить место более тонкой кластеризацией")
    places_split.add_argument("id", type=int)
    places_split.add_argument("--eps", type=float, default=50.0,
                              help="радиус соседства, м (по умолчанию 50)")
    places_split.add_argument("--min-samples", type=int, default=2)

    serve_parser = sub.add_parser("serve", help="локальный интерфейс просмотра")
    serve_parser.add_argument("--host", default=None,
                              help="по умолчанию [web].host (127.0.0.1)")
    serve_parser.add_argument("--port", type=int, default=None,
                              help="по умолчанию [web].port (8765); 0 — свободный порт")
    serve_parser.add_argument("--allow-non-loopback", action="store_true",
                              help="осознанно выставить интерфейс за пределы машины")
    serve_parser.add_argument(
        "--socket", default=None,
        help="слушать unix-сокет вместо TCP (за обратным прокси); "
             "перекрывает [web].socket")

    web_parser = sub.add_parser("web", help="настройка интерфейса")
    web_sub = web_parser.add_subparsers(dest="web_command", required=True)
    web_sub.add_parser("password",
                       help="создать запись пароля для [web].password_hash")

    export_parser = sub.add_parser("export", help="выгрузка результатов")
    export_sub = export_parser.add_subparsers(dest="export_command", required=True)
    export_dups = export_sub.add_parser("duplicates", help="duplicates.csv")
    export_dups.add_argument("--format", default="csv", choices=["csv"])
    export_dups.add_argument("--output", default=None, help="путь к файлу")
    export_candidates = export_sub.add_parser(
        "candidates", help="candidates-to-drop.csv: нулевые, битые, копии, худшие в сериях")
    export_candidates.add_argument("--output", default=None, help="путь к файлу")

    for name, help_text in (("timeline", "timeline.csv: дата, событие, люди, место"),
                            ("labels", "labels.json: подтверждённые ручные решения"),
                            ("places", "places.csv: места и число фотографий")):
        parser_ = export_sub.add_parser(name, help=help_text)
        parser_.add_argument("--output", default=None, help="путь к файлу")
        gps = parser_.add_mutually_exclusive_group()
        gps.add_argument("--gps-precision", type=int, choices=range(exports.EXACT_GPS_PRECISION),
                             default=exports.DEFAULT_GPS_PRECISION,
                             help="знаков после запятой в координатах "
                                  f"(по умолчанию {exports.DEFAULT_GPS_PRECISION}, "
                                  "около километра)")
        gps.add_argument("--include-exact-gps", action="store_true",
                             help="выгрузить точные координаты: чувствительный "
                                  "артефакт, указывающий на дом")
        if name == "timeline":
            parser_.add_argument("--profile", choices=("standard", "share"), default="standard",
                                 help="share: хронология для передачи без имён и путей")
            parser_.add_argument("--date-detail", choices=exports.DATE_DETAIL,
                                 help="точность даты в профиле share (по умолчанию month)")
            parser_.add_argument("--place-detail", choices=("omit", "grid"),
                                 help="география в профиле share (по умолчанию omit)")

    purge_parser = sub.add_parser("purge", help="удаление производных данных")
    purge_sub = purge_parser.add_subparsers(dest="purge_command", required=True)
    purge_derived = purge_sub.add_parser(
        "derived", help="миниатюры, превью, вырезки лиц и записи о них")
    purge_scope = purge_derived.add_mutually_exclusive_group()
    purge_scope.add_argument("--deleted", action="store_true",
                             help="только производные файлов, которых больше нет")
    purge_scope.add_argument("--all", action="store_true",
                             help="весь кэш, включая сетевые превью")
    purge_derived.add_argument("--embeddings", action="store_true",
                               help="удалить и эмбеддинги лиц: это биометрия, "
                                    "восстановимая только полным прогоном детектора")
    purge_derived.add_argument("--dry-run", action="store_true",
                               help="показать, что будет удалено")

    trash_parser = sub.add_parser(
        "trash", help="корзина: пакеты удалённых файлов, возврат и уничтожение")
    trash_sub = trash_parser.add_subparsers(dest="trash_command", required=True)
    trash_sub.add_parser("status", help="что лежит в корзине и сколько это весит")
    trash_list = trash_sub.add_parser("list", help="пакеты удаления")
    trash_list.add_argument("--batch", default=None,
                            help="показать файлы одного пакета")
    trash_list.add_argument("--limit", type=int, default=50)
    trash_list.add_argument("--all-items", action="store_true",
                            help="показать все файлы выбранного пакета")
    trash_list.add_argument("--failures", action="store_true",
                            help="показать только отказы выбранного пакета")
    trash_restore = trash_sub.add_parser(
        "restore", help="вернуть файлы пакета в архив со сверкой SHA-256")
    trash_restore.add_argument("--batch", required=True)
    trash_restore_plan = trash_sub.add_parser(
        "restore-plan", help="проверить возврат по манифесту без базы")
    trash_restore_plan.add_argument("--manifest", required=True, type=Path,
                                    help="путь к manifest.jsonl пакета")
    trash_restore_plan.add_argument("--archive-root", required=True, type=Path,
                                    help="корень архива для проверки назначения")
    trash_purge = trash_sub.add_parser(
        "purge", help="уничтожить файлы корзины навсегда вместе с производными")
    trash_purge.add_argument("--batch", default=None)
    trash_purge.add_argument("--expired", action="store_true",
                             help="пакеты старше [trash].keep_days")
    trash_purge.add_argument("--all", action="store_true",
                             help="все незакрытые пакеты")
    trash_purge.add_argument("--yes", action="store_true",
                             help="подтверждение: уничтожение необратимо")

    scratch_parser = sub.add_parser(
        "scratch", help="произвольная папка как временный архив")
    scratch_sub = scratch_parser.add_subparsers(dest="scratch_command",
                                                required=True)
    scratch_open = scratch_sub.add_parser(
        "open", help="открыть папку: свой индекс, свой lock, весь конвейер")
    scratch_open.add_argument("path")
    scratch_open.add_argument("--id", default=None,
                              help="идентификатор архива (по умолчанию из имени папки)")
    scratch_sub.add_parser("list", help="открытые временные архивы")
    scratch_close = scratch_sub.add_parser(
        "close", help="убрать индекс временного архива; папка не трогается")
    scratch_close.add_argument("--id", required=True)
    scratch_check = scratch_sub.add_parser(
        "check", help="чего из временного архива ещё нет в основном")
    scratch_check.add_argument("--id", required=True)
    scratch_check.add_argument("--against", default="main",
                               help="с каким архивом сравнивать")

    copies_parser = sub.add_parser(
        "copies", help="одно содержимое в разных архивах (только чтение)")
    copies_parser.add_argument("--limit", type=int, default=100)

    exif_parser = sub.add_parser(
        "exif", help="запись метаданных в оригиналы: план, запись, откат")
    exif_sub = exif_parser.add_subparsers(dest="exif_command", required=True)
    for name, help_text in (("preview", "показать, что будет записано"),
                            ("write", "записать в оригиналы (нужен --yes)")):
        target = exif_sub.add_parser(name, help=help_text)
        selection = target.add_mutually_exclusive_group()
        selection.add_argument("--media", default=None,
                               help="идентификаторы кадров через запятую")
        selection.add_argument("--folder", default=None,
                               help="папка архива целиком")
        target.add_argument("--limit", type=int, default=500,
                            help="потолок выборки по папке")
        what = target.add_mutually_exclusive_group()
        what.add_argument("--dates", action="store_true",
                          help="записать действующую дату съёмки в EXIF")
        what.add_argument("--file-date", action="store_true",
                          help="поставить время изменения файла по дате съёмки")
        target.add_argument("--tag", action="append", default=None,
                            metavar="ИМЯ=ЗНАЧЕНИЕ",
                            help="разрешённый тег: "
                                 + ", ".join(sorted(exifwrite.WRITABLE_TAGS)))
        target.add_argument("--allow-authoritative", action="store_true",
                            help="переписать и те даты, что пришли из EXIF или "
                                 "XMP: там уже есть показание камеры")
        if name == "preview":
            target.add_argument("--sidecar", action="store_true",
                                help="выпустить XMP-предпросмотр рядом с отчётом")
        else:
            target.add_argument("--yes", action="store_true",
                                help="подтверждение: файлы будут изменены")
            target.add_argument("--large", action="store_true",
                                help="снять потолок размера пакета")
    exif_rollback = exif_sub.add_parser(
        "rollback", help="вернуть прежние значения тегов пакета")
    exif_rollback.add_argument("--batch", required=True)
    exif_list = exif_sub.add_parser("list", help="пакеты записи и их состав")
    exif_list.add_argument("--batch", default=None)
    exif_list.add_argument("--all-items", action="store_true",
                           help="показать все файлы выбранного пакета")
    exif_list.add_argument("--failures", action="store_true",
                           help="показать только отказы выбранного пакета")
    exif_restore_plan = exif_sub.add_parser(
        "restore-plan", help="проверить оригиналы и копии EXIF по манифесту без базы")
    exif_restore_plan.add_argument("--manifest", required=True, type=Path)
    exif_restore_plan.add_argument("--archive-root", required=True, type=Path)
    exif_restore_plan.add_argument("--copies-root", required=True, type=Path,
                                   help="каталог files внутри пакета копий EXIF")
    exif_restore_plan.add_argument("--exiftool", default=None)

    dates_parser = sub.add_parser("dates", help="действующая дата съёмки")
    dates_sub = dates_parser.add_subparsers(dest="dates_command", required=True)
    dates_mtime = dates_sub.add_parser(
        "from-mtime", help="дата файла как действующая дата съёмки (в базу)")
    dates_mtime.add_argument("--folder", default=None)
    dates_mtime.add_argument("--limit", type=int, default=500)
    dates_mtime.add_argument("--apply", action="store_true",
                             help="поставить коррекции; без него — предпросмотр")

    story_parser = sub.add_parser(
        "story", help="семейные истории: компактная подборка кадров события")
    story_sub = story_parser.add_subparsers(dest="story_command", required=True)
    story_build = story_sub.add_parser(
        "build", help="собрать подборку области и сохранить манифест")
    story_build.add_argument("--event", help="папка события относительно архива")
    story_build.add_argument("--day", help="день в формате ГГГГ-ММ-ДД")
    story_build.add_argument("--place", type=int, help="идентификатор места")
    story_build.add_argument("--title", help="название подборки")
    story_build.add_argument("--limit", type=int, default=stories.DEFAULT_LIMIT,
                             help=f"сколько кадров отобрать "
                                  f"(по умолчанию {stories.DEFAULT_LIMIT})")
    story_sub.add_parser("list", help="какие подборки уже собраны")
    story_export = story_sub.add_parser(
        "export", help="выпустить подборку файлом: HTML-галерея или PDF")
    story_export.add_argument("id", type=int)
    story_export.add_argument("--pdf", action="store_true",
                              help="контактный лист PDF вместо HTML-галереи")
    story_export.add_argument("--previews", action="store_true",
                              help="HTML из готовых превью с увеличением кадров")
    story_export.add_argument("--captions",
                              help="явно выбрать подписи: none либо date,name,reason,manual через запятую")
    story_export.add_argument("--budget-mb", type=float,
                              help="максимальный размер HTML из превью в МиБ")
    story_export.add_argument("--dry-run", action="store_true",
                              help="проверить превью и размер, не создавая файл")

    privacy_parser = sub.add_parser(
        "privacy", help="карта мест хранения личных данных и подготовка к передаче")
    privacy_sub = privacy_parser.add_subparsers(dest="privacy_command", required=True)
    privacy_sub.add_parser(
        "audit", help="где сейчас лежат личные данные и сколько их (ничего не удаляет)")
    privacy_sub.add_parser(
        "exports", help="какие выпущенные выгрузки устарели по нынешним геозонам")
    privacy_person = privacy_sub.add_parser(
        "person", help="где лежат данные одного человека (ничего не удаляет)")
    privacy_person.add_argument("id", type=int, help="идентификатор справочника")
    privacy_verify = privacy_sub.add_parser(
        "verify", help="перепроверить квитанцию удаления: не вернулись ли остатки")
    privacy_verify.add_argument("receipt", help="путь к файлу квитанции")
    privacy_wipe = privacy_sub.add_parser(
        "wipe", help="уничтожение личных данных этой машины, включая активную базу")
    privacy_wipe.add_argument("--machine", action="store_true",
                              help="обязательный явный выбор области: эта машина")
    privacy_wipe.add_argument("--dry-run", action="store_true",
                              help="показать, что будет уничтожено")
    privacy_wipe.add_argument("--yes", action="store_true",
                              help="подтверждение: операция необратима")

    errors_parser = sub.add_parser("errors", help="ошибки обработки файлов")
    errors_sub = errors_parser.add_subparsers(dest="errors_command", required=True)
    errors_list = errors_sub.add_parser("list", help="открытые ошибки")
    errors_list.add_argument("--limit", type=int, default=20)
    errors_list.add_argument("--verbose", action="store_true")
    errors_retry = errors_sub.add_parser("retry", help="повторить обработку")
    errors_retry.add_argument("--transient", action="store_true",
                              help="только временные ошибки")
    errors_retry.add_argument("--dry-run", action="store_true")

    inventory_parser = sub.add_parser("inventory", help="инвентаризация архива и замеры")
    inventory_parser.add_argument("--sample-size", type=int, default=300)
    inventory_parser.add_argument("--bench-files", type=int, default=60)
    inventory_parser.add_argument("--bench-workers", default="1,2,4,8,16")
    inventory_parser.add_argument("--skip-bench", action="store_true")
    inventory_parser.add_argument("--seed", type=int, default=20260802)

    jobs_parser = sub.add_parser("jobs", help="состояние заданий")
    jobs_sub = jobs_parser.add_subparsers(dest="jobs_command", required=True)
    status_parser = jobs_sub.add_parser("status", help="счётчики по этапам")
    status_parser.add_argument("--refresh", action="store_true",
                               help="пересчитать признак stale (этап 2)")

    backup_parser = sub.add_parser("backup", help="резервные копии БД")
    backup_sub = backup_parser.add_subparsers(dest="backup_command", required=True)
    backup_sub.add_parser("create", help="создать копию через backup API")
    verify_parser = backup_sub.add_parser("verify", help="проверить копию")
    verify_parser.add_argument("path", nargs="?", default=None,
                               help="файл копии (по умолчанию последняя)")
    drill_parser = backup_sub.add_parser(
        "drill", help="развернуть копию и убедиться, что из неё поднимается база")
    drill_parser.add_argument("path", nargs="?", default=None,
                              help="файл копии (по умолчанию последняя)")

    health_parser = sub.add_parser(
        "health", help="готовность системы: данные, приватность, хранилища, расчёты")
    health_parser.add_argument("--json", action="store_true")

    cache_parser = sub.add_parser("cache", help="контейнеры производного кэша")
    cache_sub = cache_parser.add_subparsers(dest="cache_command", required=True)
    cache_sub.add_parser("status", help="что лежит в контейнерах и сколько мусора")
    cache_fsck = cache_sub.add_parser(
        "fsck", help="согласованность индекса и контейнеров (ничего не чинит)")
    cache_fsck.add_argument("--kind", choices=["thumbnails", "face-crops"],
                            default=None)
    cache_pack = cache_sub.add_parser(
        "pack", help="упаковать накопленный кэш или компактировать контейнеры")
    cache_pack.add_argument("cache_action", choices=["build", "compact"],
                            nargs="?", default="build")
    cache_pack.add_argument("--kind", choices=["thumbnails", "face-crops"],
                            default=None)
    cache_pack.add_argument("--limit", type=int, default=None,
                            help="не больше стольких объектов за прогон")
    cache_pack.add_argument(
        "--diverged", action="store_true",
        help="только для compact: взять и контейнеры, у которых файл длиннее, "
             "чем помнит индекс (след оборванной записи), при любой доле "
             "живого. Объекты, известные индексу, переносятся в новый "
             "контейнер и сохраняются; хвост без строк индекса пропадает "
             "вместе с прежним файлом. Файлы без строки в индексе и "
             "контейнеры короче индекса флаг не берёт")

    map_parser = sub.add_parser("map", help="подложка карты и офлайн-пакет")
    map_sub = map_parser.add_subparsers(dest="map_command", required=True)
    map_sub.add_parser("status", help="откуда берётся подложка и что в пакете")
    pack_parser = map_sub.add_parser(
        "pack", help="собрать офлайн-пакет из накопленного кэша тайлов")
    pack_parser.add_argument("pack_command", choices=["build"], nargs="?",
                             default="build")
    pack_parser.add_argument("--container", default=None,
                             help="путь контейнера (по умолчанию [map].pack)")
    pack_parser.add_argument("--zoom", default=None,
                             help="диапазон зумов, например 5-12")
    pack_parser.add_argument("--replace", action="store_true",
                             help="пересобрать существующий пакет поверх прежнего")

    recovery_parser = sub.add_parser(
        "recovery", help="переносимый пакет ручных решений: выпуск и отчёт")
    recovery_parser.add_argument("recovery_action",
                                 choices=["export", "plan", "apply"],
                                 nargs="?", default="export")
    recovery_parser.add_argument("--file", default=None, metavar="ФАЙЛ",
                                 help="путь пакета (по умолчанию в exports)")
    recovery_parser.add_argument("--with-prototypes", action="store_true",
                                 help="включить эталоны лиц — это биометрия")
    recovery_parser.add_argument("--classes", default=None, metavar="СПИСОК",
                                 help="что применять через запятую "
                                      "(apply; по умолчанию person,assignment)")
    recovery_parser.add_argument("--write", action="store_true",
                                 help="apply: применить по-настоящему "
                                      "(без флага — холостой прогон)")

    scrub_parser = sub.add_parser(
        "scrub", help="проверка целостности оригиналов и контейнеров кэша")
    scrub_parser.add_argument("--sample", type=int, default=None, metavar="N",
                              help="проверить N кадров детерминированной выборки")
    scrub_parser.add_argument("--full", action="store_true",
                              help="обойти архив целиком")
    scrub_parser.add_argument("--restart", action="store_true",
                              help="начать обход сначала, забыв checkpoint")
    scrub_parser.add_argument("--no-packs", action="store_true",
                              help="не трогать контейнеры производного кэша")
    scrub_parser.add_argument("--plan", type=int, default=None, metavar="КАДР",
                              help="план восстановления одного кадра по репликам")
    scrub_parser.add_argument("--replica", action="append", default=None,
                              metavar="ПУТЬ",
                              help="корень реплики для --plan (можно повторять)")
    scrub_parser.add_argument("--output", default=None, metavar="ФАЙЛ",
                              help="куда записать план (по умолчанию в reports)")

    reconcile_parser = sub.add_parser(
        "reconcile",
        help="сверить внешнюю папку с архивом за период: что есть, чего нет")
    reconcile_parser.add_argument("source", help="идентификатор временного "
                                                 "архива из photoorg archives")
    reconcile_parser.add_argument("--since", default=None, metavar="ГГГГ-ММ-ДД")
    reconcile_parser.add_argument("--until", default=None, metavar="ГГГГ-ММ-ДД")
    reconcile_parser.add_argument("--camera", default=None,
                                  help="только кадры этой модели камеры")
    reconcile_parser.add_argument("--limit", type=int, default=20, metavar="N",
                                  help="сколько новых кадров перечислить")
    reconcile_parser.add_argument("--hash", action="store_true",
                                  help="достроить недостающие SHA-256 у внешней "
                                       "папки: без них сверять нечем")
    reconcile_parser.add_argument("--output", default=None, metavar="ФАЙЛ",
                                  help="записать список нового построчно")
    reconcile_parser.add_argument("--mark", default=None, metavar="ГГГГ-ММ",
                                  help="оставить в календаре отметку о проверке "
                                       "источника за этот месяц")
    reconcile_parser.add_argument("--session", default=None, metavar="ГГГГ-ММ",
                                  help="открыть или обновить сеанс сверки "
                                       "этого месяца с этим источником")
    reconcile_parser.add_argument("--verdict", default=None,
                                  choices=["checked", "needs-import"],
                                  help="решение о сеансе: источник проверен "
                                       "либо нужен перенос вне photoorg")
    reconcile_parser.add_argument("--note", default=None,
                                  help="пояснение к решению сеанса")

    together_parser = sub.add_parser(
        "together", help="кто попадал в кадр вместе: пары по кадрам и годам")
    together_parser.add_argument("--min", type=int, default=1, metavar="N",
                                 help="не меньше N общих кадров")
    together_parser.add_argument("--person", type=int, default=None,
                                 help="только пары с этим человеком")

    calendar_parser = sub.add_parser(
        "calendar", help="полнота архива по месяцам и список пропусков")
    calendar_parser.add_argument("--camera", default=None,
                                 help="только кадры этой модели камеры")
    calendar_parser.add_argument("--person", type=int, default=None,
                                 help="только кадры с подтверждённым человеком")
    calendar_parser.add_argument("--place", type=int, default=None,
                                 help="только кадры этого места")

    accept_parser = sub.add_parser(
        "accept", help="отметка о выполненной приёмке необратимых операций")
    accept_action = accept_parser.add_mutually_exclusive_group()
    accept_action.add_argument("--note", default=None,
                               help="что именно проверено на копиях архива")
    accept_action.add_argument("--revoke", action="store_true",
                               help="снять отметку — корзина и запись EXIF закроются")

    return parser


# Таблица команд вместо каскада `if`. Ключ — (команда, подкоманда), где `None`
# означает «любая остальная подкоманда этой команды», то есть прежнее поведение
# по умолчанию. Каскад из ста строк рос вместе с числом команд и был тем местом,
# куда добавляемая команда попадала последней и незаметно.
COMMANDS: dict[tuple[str, str | None], object] = {
    ("init", None): cmd_init,
    ("archives", None): cmd_archives,
    ("next", None): cmd_next,
    ("doctor", None): cmd_doctor,
    ("scan", None): cmd_scan,
    ("serve", None): cmd_serve,
    ("web", "password"): cmd_web_password,
    ("thumbnails", None): cmd_thumbnails_build,
    ("thumbnails", "repair"): cmd_thumbnails_repair,
    ("inventory", None): cmd_inventory,
    ("jobs", None): cmd_jobs_status,
    ("purge", None): cmd_purge_derived,

    ("dups", "scan"): cmd_dups_scan,
    ("dups", None): cmd_dups_list,

    ("quality", "analyze"): cmd_quality_analyze,
    ("quality", "faces"): cmd_quality_faces,
    ("quality", None): cmd_quality_series,

    ("faces", "detect"): cmd_faces_detect,
    ("faces", "crops"): cmd_faces_crops,
    ("faces", "attrs"): cmd_faces_attrs,
    ("faces", "suggest"): cmd_faces_suggest,
    ("faces", "cluster"): cmd_faces_cluster,
    ("faces", "validate"): cmd_faces_validate,
    ("faces", "lab"): cmd_faces_lab,
    ("faces", "validation"): lambda config, args: (
        cmd_faces_validation_freeze(config, args)
        if args.validation_command == "freeze"
        else cmd_faces_validation_status(config, args)),
    ("faces", None): cmd_faces_selftest,

    ("person", "add"): cmd_person_add,
    ("person", "list"): cmd_person_list,
    ("person", "circle"): cmd_person_circle,
    ("person", "prototype"): cmd_person_prototype,
    ("person", "confirm-forget"): cmd_person_confirm_forget,
    ("person", None): cmd_person_forget,

    ("deps", None): cmd_deps,

    ("significance", "status"): cmd_significance_status,
    ("significance", "list"): cmd_significance_list,

    ("geo", "extract"): cmd_geo_extract,
    ("geo", "cluster"): cmd_geo_cluster,
    ("geo", "import-tracks"): cmd_geo_import_tracks,
    ("geo", "offsets"): cmd_geo_offsets,
    ("geo", "offsets-set"): cmd_geo_offsets_set,
    ("geo", "zone"): cmd_geo_zone,
    ("geo", "calibration"): cmd_geo_calibration,
    ("geo", "candidates"): cmd_geo_candidates,
    ("geo", "groups"): cmd_geo_groups,
    ("geo", "confirm"): cmd_geo_decide,
    ("geo", "reject"): cmd_geo_decide,
    ("geo", "revoke-stale"): cmd_geo_revoke_stale,
    ("geo", "place-event"): cmd_geo_place_event,
    ("geo", "undo-place"): cmd_geo_undo_place,
    ("geo", "export-write-job"): cmd_geo_export_write_job,
    ("geo", "verify-write"): cmd_geo_verify_write,
    ("geo", "build-index"): cmd_geo_build_index,
    ("geo", None): cmd_geo_status,

    ("places", "add"): cmd_places_add,
    ("places", "rename"): cmd_places_rename,
    ("places", "radius"): cmd_places_radius,
    ("places", "merge"): cmd_places_merge,
    ("places", "split"): cmd_places_split,
    ("places", None): cmd_places_list,

    ("export", "candidates"): cmd_export_candidates,
    ("export", "timeline"): cmd_export_timeline,
    ("export", "labels"): cmd_export_labels,
    ("export", "places"): cmd_export_places,
    ("export", None): cmd_export_duplicates,

    ("trash", "list"): cmd_trash_list,
    ("trash", "restore"): cmd_trash_restore,
    ("trash", "restore-plan"): cmd_trash_restore_plan,
    ("trash", "purge"): cmd_trash_purge,
    ("trash", None): cmd_trash_status,

    ("scratch", "open"): cmd_scratch_open,
    ("scratch", "close"): cmd_scratch_close,
    ("scratch", "check"): cmd_scratch_check,
    ("scratch", None): cmd_scratch_list,

    ("copies", None): cmd_copies,

    ("exif", "preview"): cmd_exif_preview,
    ("exif", "write"): cmd_exif_write,
    ("exif", "rollback"): cmd_exif_rollback,
    ("exif", "restore-plan"): cmd_exif_restore_plan,
    ("exif", None): cmd_exif_list,

    ("dates", None): cmd_dates_from_mtime,

    ("story", "build"): cmd_story_build,
    ("story", "list"): cmd_story_list,
    ("story", "export"): cmd_story_export,

    ("privacy", "audit"): cmd_privacy_audit,
    ("privacy", "exports"): cmd_privacy_exports,
    ("privacy", "person"): cmd_privacy_person,
    ("privacy", "verify"): cmd_privacy_verify,
    ("privacy", None): cmd_privacy_wipe,

    ("errors", "list"): cmd_errors_list,
    ("errors", None): cmd_errors_retry,

    ("backup", "create"): cmd_backup_create,
    ("backup", "drill"): cmd_backup_drill,
    ("backup", None): cmd_backup_verify,
    ("health", None): cmd_health,
    ("calendar", None): cmd_calendar,
    ("together", None): cmd_together,
    ("reconcile", None): cmd_reconcile,
    ("scrub", None): cmd_scrub,
    # Подкоманд у `recovery` нет: там позиционный `recovery_action`, поэтому
    # `getattr(args, "recovery_command")` всегда None и ключи вида
    # ("recovery", "export") не читались никогда (IDEAS, 2026-08-09).
    ("recovery", None): cmd_recovery,

    ("map", "pack"): cmd_map_pack,
    ("map", None): cmd_map_status,

    ("cache", "fsck"): cmd_cache_fsck,
    ("cache", "pack"): cmd_cache_pack,
    ("cache", None): cmd_cache_status,
    ("accept", None): cmd_accept,
}


def dispatch(config: Config | None, args: argparse.Namespace) -> int:
    command = args.command
    sub = getattr(args, f"{command}_command", None)
    handler = COMMANDS.get((command, sub)) or COMMANDS.get((command, None))
    if handler is None:
        raise SystemExit(f"Неизвестная команда: {command}")
    return handler(config, args)


def _select_config(args: argparse.Namespace) -> Config:
    """Какой архив обслуживает эта команда.

    Явный `--config` продолжает означать ровно то, что означал: этот файл и
    никакой другой. Рабочее пространство подключается там, где файл не назван, —
    тогда `--archive` выбирает архив, а без него берётся первый из
    `photoorg.toml`. Если файла пространства нет вовсе, поведение прежнее.
    """
    if args.config:
        if args.archive:
            raise ConfigError(
                "--config и --archive вместе не имеют смысла: первый называет "
                "конкретный файл конфигурации, второй выбирает архив из "
                "photoorg.toml. Оставьте один.")
        return load(args.config)
    space = workspace.load()
    return space.config(args.archive)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # План аварийного возврата доступен и после потери конфигурации или БД.
    if args.command == "trash" and args.trash_command == "restore-plan":
        return dispatch(None, args)
    if args.command == "exif" and args.exif_command == "restore-plan":
        return dispatch(None, args)

    try:
        config = _select_config(args)
    except ConfigError as exc:
        print(f"Конфигурация: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    # Контейнеры кэша подключаются один раз на процесс и только если заведены:
    # без индекса всё работает как раньше, кэш лежит россыпью.
    if (args.command != "cache"
            and not (args.command == "privacy" and args.privacy_command == "wipe")
            and not (args.command == "person" and args.person_command == "forget")
            and not (args.command == "purge" and args.all)):
        cache_packstore.attach(config)

    log = applog.setup(config.storage.logs if config.storage.logs.parent.exists() else None,
                       debug=args.debug, quiet=args.quiet)
    applog.event(log, logging.INFO, "start",
                 command=args.command, archive=config.archive_id,
                 pid=os.getpid(), host=socket.gethostname(),
                 versions=runtime.versions(),
                 telemetry=[s.runtime for s in runtime.disable_telemetry() if s.disabled],
                 offline=config.processing.offline)

    try:
        return dispatch(config, args)
    except KeyboardInterrupt:
        print("\nПрервано пользователем", file=sys.stderr)
        applog.event(log, logging.WARNING, "interrupted", command=args.command)
        return EXIT_INTERRUPTED
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except ConfigError as exc:
        print(f"Конфигурация: {exc}", file=sys.stderr)
        return EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main())
