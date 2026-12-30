"""Командная строка photoorg.

Длительные команды продолжают незавершённый run того же этапа; `--restart`
начинает новый, помечая прежний прерванным. Отдельного `--resume` нет
(раздел 11 плана).
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import shutil
import socket
import sqlite3
import sys
import time
import uuid
from contextlib import closing, contextmanager, redirect_stdout
from pathlib import Path

from . import ageio, backup as backup_mod, db, dedup, directory, doctor
from . import health
from . import exifwrite, exports, faces, fileops, inventory, locking, media, paths
from . import geo as geo
from . import privacy, purge
from . import completeness, crossref, dependencies, quality, review, runtime
from . import scanner, scratch
from . import significance
from . import stories, storyexport
from . import trash
from . import web as web
from . import worklist, workspace
from .media import packstore as cache_packstore
from . import logging as applog
from .cli_parser import build_parser as build_parser
from .cli_faces import (
    cmd_faces_selftest,
    cmd_faces_detect,
    cmd_faces_crops,
    cmd_faces_attrs,
    cmd_faces_suggest,
    cmd_faces_cluster,
    cmd_faces_validation_freeze,
    cmd_faces_validation_status,
    cmd_faces_validate,
)
from .cli_geo import (
    cmd_geo_extract,
    cmd_geo_cluster,
    cmd_geo_build_index,
    cmd_geo_status,
    cmd_geo_import_tracks,
    cmd_geo_offsets,
    cmd_geo_offsets_set,
    cmd_geo_zone,
    cmd_geo_calibration,
    cmd_geo_candidates,
    cmd_geo_groups,
    cmd_geo_decide,
    cmd_geo_revoke_stale,
    cmd_geo_place_event,
    cmd_geo_undo_place,
    cmd_geo_export_write_job,
    cmd_geo_verify_write,
    cmd_places_list,
    cmd_places_add,
    cmd_places_rename,
    cmd_places_radius,
    cmd_places_merge,
    cmd_places_split,
    _places_write,
)
from .cli_support import (EXIT_BUSY, EXIT_CONFIG, EXIT_ERROR, EXIT_INTERRUPTED, EXIT_OK,
                          _print_rows, _progress_printer)
from .cli_workspace import (cmd_config_check, cmd_archive_rebind, cmd_archives,
                            cmd_serve, cmd_web_password, _select_config)
from .config import (Config, ConfigError, check_output_target,
                     check_writable_target, load, writable_dirs)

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
    if volume.get("filesystem") == "autofs":
        raise ConfigError(f"Automount ещё не подключил файловую систему архива {archive}.")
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
        scanner.runner.check_new_archive_root(conn, archive)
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
DOCTOR_MARKER = '[\n  {\n    "format": "photoorg-doctor-v1",'
DOCTOR_LEGACY_MARKER = '[\n  {\n    "name": "Платформа",'


def cmd_doctor(config: Config, args: argparse.Namespace) -> int:
    target = args.json_output
    if target is not None:
        try:
            for entry in workspace.of_config(config).archives:
                scope = config if entry.id == config.archive_id else entry.load(
                    config.project_root)
                check_output_target(scope, "--json-output", target,
                                    marker=(DOCTOR_MARKER, DOCTOR_LEGACY_MARKER))
        except (ConfigError, OSError, ValueError) as exc:
            print(f"Отчёт doctor не сохранён: {exc}", file=sys.stderr)
            return EXIT_CONFIG
    checks = doctor.run(config)
    stored = _store_doctor_snapshot(config, checks)
    if getattr(args, "redacted", False):
        checks = doctor.redacted_checks(checks)

    if args.json or args.json_output is not None:
        payload = [{"name": c.name, "status": c.status, "message": c.message,
                    "details": c.details} for c in checks]
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        else:
            try:
                if payload:
                    payload[0] = {"format": "photoorg-doctor-v1", **payload[0]}
                report = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
                fileops.publish_text(target, report + "\n")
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
        if result.status == "completed":
            conn.execute("PRAGMA optimize")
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
        if result.status == "completed":
            conn.execute("PRAGMA optimize")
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
        configs = privacy.archive_configs(space, current=config)
        handle = directory.connect(space.directory)
        try:
            with directory.write_transaction(handle):
                person_id = directory.add_person(handle, args.name, alias=args.alias,
                                                 birth_year=args.birth_year)

            def project(conn):
                directory.project(handle, conn)
                faces.people.note_added(conn, person_id)

            for archive_config in configs:
                if privacy.person_catalog_exists(archive_config):
                    _person_write(archive_config, project)
        finally:
            handle.close()
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except (review.ReviewError, purge.PurgeError, sqlite3.Error) as exc:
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
        with directory.write_lock(space.directory, purpose="person forget"):
            return _forget_person(config, space, args.id)
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY


_FORGET_COUNT_FIELDS = ("assignments", "prototypes", "embeddings", "crops",
                        "attributes", "cached_prototypes")


def _read_forget_counts(value) -> dict[str, int]:
    if (not isinstance(value, dict) or set(value).difference(_FORGET_COUNT_FIELDS)
            or any(type(count) is not int or count < 0 for count in value.values())):
        raise ValueError("счётчики удаления должны быть неотрицательными целыми")
    return value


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

    totals = dict.fromkeys(_FORGET_COUNT_FIELDS, 0)
    identities = {}
    handle = directory.connect(space.directory)
    try:
        try:
            handle.execute("BEGIN IMMEDIATE")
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
                    _read_forget_counts(metadata["removed"])
                    if "operation" in metadata:
                        operation = metadata["operation"]
                        if not isinstance(operation, str) or uuid.UUID(hex=operation).hex != operation:
                            raise ValueError("недопустимый идентификатор операции удаления")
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
                    operation = metadata.get("operation")
                    if operation is None:
                        operation = metadata["operation"] = uuid.uuid4().hex
                        # Место назначения должно знать ключ до коммита удаления
                        # в другой базе. После аварии оно прочитает тот же итог.
                        directory.mark_forgotten(
                            handle, person_id, archive_target, state="pending",
                            detail=json.dumps(metadata, ensure_ascii=False))
                        handle.commit()
                    result = _person_write(archive_config, lambda conn: _forget_catalog_person(
                        conn, archive_config, person_id, binding, operation))
                    for key, count in result.items():
                        removed[key] = removed.get(key, 0) + count
                    del metadata["operation"]
                    _forget_archive_cache(archive_config)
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
            handle.commit()
            try:
                _scrub_forget_pages(handle)
            except (sqlite3.Error, review.ReviewError) as exc:
                print(f"Отказ справочника: {exc}", file=sys.stderr)
                directory.mark_forgotten(handle, person_id, "directory", state="failed")
            else:
                directory.mark_forgotten(handle, person_id, "directory")
        handle.commit()
        for archive_id in progress:
            archive_target, cache_target = f"archive:{archive_id}", f"cache:{archive_id}"
            checked = directory.forget_state(handle, person_id)
            if not {archive_target, cache_target} <= {
                target.target for target in checked.targets if target.state == "done"
            }:
                continue
            archive_config = archive_configs[archive_id]
            try:
                if (privacy.person_catalog_exists(archive_config)
                        and privacy.archive_person_remains(archive_config, person_id)):
                    raise review.ReviewError("в архиве ещё есть данные человека")
            except (OSError, sqlite3.Error, review.ReviewError) as exc:
                print(f"Отказ архива {archive_id}: {exc}", file=sys.stderr)
                directory.mark_forgotten(handle, person_id, archive_target, state="pending")
                directory.mark_forgotten(handle, person_id, cache_target, state="pending")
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


def _forget_catalog_person(conn, config: Config, person_id: int, binding: dict | None,
                           operation: str) -> dict[str, int]:
    directory.check_forget_target(conn, person_id, binding)
    ledger = f"forget-counts:{operation}"
    saved = db.get_state(conn, ledger)
    counts = _read_forget_counts(json.loads(saved)) if saved is not None else {}
    if faces.people.person(conn, person_id) is None:
        faces.people.forget_history(conn, person_id)
        return counts
    crops = media.cache.face_crops_root(config.storage.cache)
    attached = (cache_packstore.attach(config) if media.cache.store(crops) is None
                else None)
    try:
        forgotten = faces.people.forget(conn, person_id, purge=True,
                                        crops_root=crops, cache_root=config.storage.cache)
        for field in _FORGET_COUNT_FIELDS:
            counts[field] = counts.get(field, 0) + getattr(forgotten, field)
        db.set_state(conn, ledger, json.dumps(counts))
        return counts
    finally:
        if attached is not None:
            media.cache.forget_store(attached)
            attached.close()


def _scrub_forget_pages(conn) -> None:
    # `secure_delete` действует на новые операции. VACUUM также убирает байты,
    # которые попали в свободные страницы до его включения.
    conn.execute("VACUUM")
    if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        raise review.ReviewError("WAL занят читающей транзакцией")


def _forget_archive_cache(config: Config) -> None:
    """Проверяет отложенные физические удаления под тем же замком каталога."""
    with locking.WriterLock(config.storage.lock_file, purpose="person"):
        conn = db.connect(config.storage.database)
        crops = media.cache.face_crops_root(config.storage.cache)
        previous = media.cache.store(crops)
        attached = None
        try:
            index = cache_packstore.index_path(config)
            try:
                index.stat()
            except FileNotFoundError:
                blind = media.cache.blind_kinds(config.storage.cache, {media.cache.KIND_FACE_CROPS})
                if blind:
                    raise review.ReviewError(blind[media.cache.KIND_FACE_CROPS]) from None
            else:
                attached = cache_packstore.attach(config, writable=True)
            media.cache.sweep_deletions(conn, config.storage.cache,
                                        previews_root=config.storage.previews,
                                        kind=media.cache.KIND_FACE_CROPS)
            if privacy.pending_face_crops(conn):
                raise review.ReviewError("в очереди остались удаления вырезок лиц")
            if attached is not None and attached.has_dead_space(media.cache.KIND_FACE_CROPS):
                compacted = attached.compact(media.cache.KIND_FACE_CROPS, all_waste=True)
                if compacted["failed"] or attached.has_dead_space(media.cache.KIND_FACE_CROPS):
                    raise review.ReviewError("в контейнерах остались удалённые вырезки лиц")
            if privacy.crop_pack_residue(config):
                raise review.ReviewError("найдены контейнеры с непроверенными остатками вырезок")
            faces.embcache.clear(config.storage.cache)
            _scrub_forget_pages(conn)
        finally:
            conn.close()
            if attached is not None:
                media.cache.forget_store(attached)
                attached.close()
                if previous is not None:
                    media.cache.set_store(previous)


def cmd_person_confirm_forget(config: Config, args: argparse.Namespace) -> int:
    """Ручное закрытие цели удаления, до которой приложение не дотягивается."""
    space = workspace.of_config(config)
    try:
        with directory.write_lock(space.directory, purpose="person confirm-forget"):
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
        handle.execute("BEGIN IMMEDIATE")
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
        samples = faces.lab.score_samples(conn)
        current = faces.lab.measure(conn, worst=0, samples=samples, compute_curve=False)
        rows = [] if current.get("refused") else faces.lab.sweep(conn, samples=samples)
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
        conn.execute("BEGIN")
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
        conn.execute("BEGIN")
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
    from .media import packstore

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
    attached = None
    previous_store = media.cache.store(media.cache.face_crops_root(config.storage.cache))
    try:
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
                if (previous_store is None or not args.dry_run) and packstore.index_path(config).is_file():
                    attached = packstore.attach(config, writable=not args.dry_run)
                conn.execute("BEGIN IMMEDIATE")
                result = purge.deleted(config, conn, dry_run=args.dry_run,
                                       protected_roots=protected_roots)
            if args.dry_run:
                conn.rollback()
            else:
                conn.commit()
                purge.finalize(config, conn, result)
                if not args.all:
                    swept = media.cache.sweep_deletions(
                        conn, config.storage.cache, previews_root=config.storage.previews,
                        kind=media.cache.KIND_FACE_CROPS)
                    if swept["failed"]:
                        result.failed.append(("face-crops", "очередь вырезок очищена не полностью"))
                if attached is not None:
                    packed = attached.compact(packstore.KIND_FACE_CROPS, all_waste=True)
                    result.failed.extend(("face-crops", problem) for problem in packed["failed"])
                    if attached.has_dead_space(packstore.KIND_FACE_CROPS):
                        result.failed.append(("face-crops", "остались байты удалённых вырезок"))
                if args.deleted or args.embeddings:
                    conn.execute("VACUUM")
                busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
                if busy:
                    result.failed.append((str(config.storage.database),
                                          "WAL занят читателями, очистку нужно повторить"))
        except Exception:
            conn.rollback()
            raise
    except (purge.PurgeError, packstore.PackError, sqlite3.Error, OSError) as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        if attached is not None:
            media.cache.forget_store(attached)
            attached.close()
            if previous_store is not None:
                media.cache.set_store(previous_store)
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
              (stories.SCOPE_PLACE, args.place),
              (stories.SCOPE_CURATED, getattr(args, "curated", None))) if value]
    if len(given) != 1:
        print("Отказ: укажите одну область: --event, --day, --place или --curated",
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
        conn.execute("BEGIN")
        found = stories.manifest(conn, args.id)
        if found is None:
            print(f"Отказ: подборки #{args.id} нет", file=sys.stderr)
            return EXIT_ERROR
        rows = stories.items(conn, args.id)
        policy = exports.release_policy(conn)
        if args.for_sharing:
            found, rows = storyexport.sharing_view(conn, found, rows)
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
            target = storyexport.publish_previews(config, found, plan, max_bytes=int(budget),
                                                  policy=policy)
        elif args.pdf:
            target = storyexport.contact_sheet(config, found, rows, policy=policy)
        else:
            target = storyexport.html(config, found, rows, policy=policy)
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

    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    conn = db.connect(config.storage.database, read_only=True)
    try:
        conn.execute("BEGIN")
        policy = exports.release_policy(conn)
        current = policy["zones_version"]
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
        elif (record.get("zones_version") != current
              or ("people_revision" in record
                  and record["people_revision"] != policy["people_revision"])):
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
            print(f"  {exports.release_kind(path):<10} {path}")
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
        people_lock = directory.write_lock(space.directory, purpose="privacy wipe")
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

def _backup_decode_options(config: Config, target: Path, identity: str | None) -> dict:
    if identity is None:
        return {}
    if not backup_mod.is_encrypted(target):
        raise ageio.AgeError("--decrypt применяется к копиям .age.")
    return {"decrypt_with": (ageio.executable(config.age_path), Path(identity)),
            "workdir": config.storage.database.parent}


def cmd_backup_create(config: Config, args: argparse.Namespace) -> int:
    if not config.storage.database.is_file():
        print("База не создана — запустите photoorg init", file=sys.stderr)
        return EXIT_ERROR
    try:
        # Проверка выполняется внутри `create` до публикации копии: иначе
        # ретенция успевала удалить прежнюю проверенную копию раньше, чем
        # выяснится, годится ли новая.
        options = {}
        if getattr(args, "encrypt", False):
            options["encrypt"] = ageio.Encrypt(ageio.executable(config.age_path),
                                              config.backup.encrypt_recipient)
        info = backup_mod.create(config.storage.database, config.backup.path,
                                 keep=config.backup.keep,
                                 directory_database=workspace.of_config(config).directory,
                                 **options)
    except (ageio.AgeError, backup_mod.BackupError, sqlite3.Error, OSError) as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Создана копия: {info.path} ({info.size / 1024 / 1024:.1f} МБ)")
    print(f"Справочник людей: {backup_mod.companion_of(info.path)}")

    result = info.verified
    print("integrity_check и foreign_key_check пройдены до публикации копии")
    if backup_mod.is_encrypted(info.path):
        print("Файлы зашифрованы age. Для учений укажите --decrypt <файл ключа>.")
    if result.mismatched:
        print("Счётчики разошлись с источником (источник менялся во время копии):")
        for table, (src, dst) in result.mismatched.items():
            print(f"  {table}: источник {src}, копия {dst}")
    else:
        print("Счётчики таблиц совпадают с источником")
    return EXIT_OK


def cmd_backup_gc(config: Config, args: argparse.Namespace) -> int:
    try:
        found = backup_mod.gc(config.backup.path, config.storage.database, apply=args.apply)
    except (backup_mod.BackupError, OSError) as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    title = "Удалено незавершённых копий" if args.apply else "Незавершённых копий к удалению"
    print(f"{title}: {len(found)}")
    for path in found:
        print(path)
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
    try:
        options = _backup_decode_options(config, target, getattr(args, "decrypt", None))
        options.setdefault("workdir", config.storage.root / "drill")
        result = backup_mod.drill(target, source, **options)
    except (ageio.AgeError, OSError) as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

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


@contextmanager
def _recovery_input(config: Config, target: Path, identity: str | None):
    if target.suffix.lower() != ageio.SUFFIX:
        if identity is not None:
            raise ageio.AgeError("--decrypt применяется к пакетам .age.")
        yield target
        return
    if identity is None:
        raise ageio.AgeError("Для чтения пакета .age укажите --decrypt <файл ключа>.")
    tool = ageio.executable(config.age_path)
    with ageio.private_stage(config.storage.database.parent) as local:
        source = local / "recovery-bundle.jsonl"
        ageio.decrypt(tool, target, source, Path(identity))
        yield source


def _encrypted_recovery_export(config: Config, recovery, conn, target: Path, *, prototypes: bool):
    encryption = ageio.Encrypt(ageio.executable(config.age_path), config.backup.encrypt_recipient)
    with ageio.private_stage(config.storage.database.parent) as local:
        source, sealed = local / recovery.BUNDLE_NAME, local / target.name
        counters = recovery.export(conn, source, archive_id=config.archive_id,
                                   prototypes=prototypes)
        policy = exports.release_policy(conn)
        conn.rollback()
        encryption.seal(source, sealed)
        expected = backup_mod.digest_of(sealed)

        def verify(arrived):
            if backup_mod.digest_of(Path(arrived)) != expected:
                raise ageio.AgeError("Зашифрованный пакет изменился при переносе.")

        exports.record_release(config, target, kind="recovery-encrypted", **policy)
        with (fileops.publishing(target, binary=True, durable=True, before_replace=verify,
                                 publish=lambda temporary: fileops.rename_noreplace(temporary, target)) as output,
              sealed.open("rb") as handle):
            shutil.copyfileobj(handle, output)
        exports.record_release(config, target, kind="recovery-encrypted", sha256=expected, **policy)
        return counters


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

    try:
        with (_recovery_input(config, target, getattr(args, "decrypt", None)) as bundle,
              directory.write_lock(space.directory, purpose="recovery:apply"),
              locking.WriterLock(config.storage.lock_file, purpose="recovery:apply"),
              closing(db.connect(config.storage.database)) as conn,
              closing(directory.connect(space.directory)) as handle):
            found = recovery.apply(conn, handle, bundle, classes=classes,
                                   dry_run=not args.write)
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except (ageio.AgeError, OSError, sqlite3.Error, recovery.BundleError) as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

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
    encrypt = getattr(args, "encrypt", False)
    decrypt = getattr(args, "decrypt", None)
    if (encrypt and args.recovery_action != "export") or (decrypt and args.recovery_action == "export"):
        print("Отказ: --encrypt применяется к export, --decrypt к plan и apply.", file=sys.stderr)
        return EXIT_CONFIG
    if encrypt or decrypt:
        default = default.with_suffix(default.suffix + ageio.SUFFIX)

    if args.recovery_action == "plan":
        # План только читает: проверять цель записи здесь нечего, а требовать от
        # чужого пакета наш маркер значило бы отказаться его прочитать.
        target = Path(args.file) if args.file else default
        try:
            with (_recovery_input(config, target, decrypt) as bundle,
                  closing(db.connect(config.storage.database, read_only=True)) as conn):
                found = recovery.plan(conn, bundle)
        except (ageio.AgeError, OSError, ValueError, recovery.BundleError) as exc:
            print(f"Отказ: {exc}", file=sys.stderr)
            return EXIT_ERROR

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
                                marker=ageio.HEADER.decode("ascii") if encrypt else recovery.BUNDLE_MARKER)
        if encrypt != (target.suffix.lower() == ageio.SUFFIX):
            raise ConfigError("Расширение .age используется только вместе с --encrypt.")
        if encrypt and os.path.lexists(target):
            raise ConfigError("Укажите новое имя зашифрованного пакета.")
    except ConfigError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    try:
        with closing(db.connect(config.storage.database, read_only=True)) as conn:
            conn.execute("BEGIN")
            if encrypt:
                counters = _encrypted_recovery_export(config, recovery, conn, target,
                                                      prototypes=args.with_prototypes)
            else:
                counters = recovery.export(conn, target, archive_id=config.archive_id,
                                           prototypes=args.with_prototypes, config=config)
    except (ageio.AgeError, fileops.FileOpError, OSError, recovery.BundleError, sqlite3.Error) as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR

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
    try:
        options = _backup_decode_options(config, target, getattr(args, "decrypt", None))
        result = backup_mod.verify(target, source, **options)
    except (ageio.AgeError, OSError) as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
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
    print("Это база, а не файлы. Отменить — со страницы файла или "
          "photoorg dates revoke <id>; записать в оригиналы — photoorg exif write --dates.")
    return EXIT_OK


def cmd_dates_revoke(config: Config, args: argparse.Namespace) -> int:
    try:
        count = _places_write(config, lambda conn: review.revoke_override(conn, args.id))
    except locking.LockBusy as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except review.ReviewError as exc:
        print(f"Отказ: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"Коррекция {args.id} отменена. Даты пересчитаны у {count} кадров.")
    return EXIT_OK


# Таблица команд вместо каскада `if`. Ключ — (команда, подкоманда), где `None`
# означает «любая остальная подкоманда этой команды», то есть прежнее поведение
# по умолчанию. Каскад из ста строк рос вместе с числом команд и был тем местом,
# куда добавляемая команда попадала последней и незаметно.
COMMANDS: dict[tuple[str, str | None], object] = {
    ("init", None): cmd_init,
    ("archives", None): cmd_archives,
    ("config", "check"): cmd_config_check,
    ("archive", "rebind"): cmd_archive_rebind,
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

    ("dates", "revoke"): cmd_dates_revoke,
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
    ("backup", "gc"): cmd_backup_gc,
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


def _run_all_archives(args: argparse.Namespace) -> int:
    if args.config or args.archive:
        raise ConfigError("--all несовместим с --config и --archive.")
    space = workspace.load()
    entries = [entry for entry in space.archives if args.include_scratch or not entry.scratch]
    as_json = args.command == "doctor" and (args.json or args.json_output is not None)
    target = args.json_output if as_json else None
    collection_marker = '{"format": "photoorg-doctor-workspace-v1",'
    if target is not None:
        for entry in space.archives:
            check_output_target(entry.load(space.root), "--json-output", target,
                                marker=collection_marker)
    reports = {}
    status = EXIT_OK
    for entry in entries:
        try:
            config = entry.load(space.root)
            if as_json:
                options = argparse.Namespace(**vars(args))
                options.json, options.json_output = True, None
                with redirect_stdout(io.StringIO()) as buffer:
                    code = cmd_doctor(config, options)
                reports[entry.id] = {"exit": code, "checks": json.loads(buffer.getvalue())}
            else:
                print(f"Архив {entry.id}")
                code = dispatch(config, args)
                print(f"{entry.id}: {'готово' if code == EXIT_OK else f'код {code}'}")
            status = max(status, code)
        except (ConfigError, locking.LockBusy, OSError, ValueError, sqlite3.Error) as exc:
            print(f"{entry.id}: {exc}", file=sys.stderr)
            status = max(status, EXIT_ERROR)
            reports[entry.id] = {"exit": EXIT_ERROR}
    if as_json:
        report = {"format": "photoorg-doctor-workspace-v1", "archives": reports}
        payload = json.dumps(report, ensure_ascii=False) + "\n"
        if target is None:
            print(payload, end="")
        else:
            fileops.publish_text(target, payload)
    return status


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # План аварийного возврата доступен и после потери конфигурации или БД.
    if args.command == "trash" and args.trash_command == "restore-plan":
        return dispatch(None, args)
    if args.command == "exif" and args.exif_command == "restore-plan":
        return dispatch(None, args)

    try:
        if args.command == "config":
            return dispatch(None, args)
        if getattr(args, "all_archives", False):
            return _run_all_archives(args)
        if getattr(args, "include_scratch", False):
            raise ConfigError("--include-scratch требует --all.")
        config = _select_config(args)
    except (ConfigError, OSError, ValueError) as exc:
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
