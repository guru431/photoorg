"""Geolocation, tracks, and places commands."""

from __future__ import annotations

import argparse
import sys
from contextlib import closing

from . import db, geo, locking, review
from .cli_support import (EXIT_BUSY, EXIT_CONFIG, EXIT_ERROR, EXIT_OK, _print_rows,
                          _progress_printer)
from .config import Config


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
        ("помечено скачков координат", counters.outliers),
        ("точек для сопоставления", counters.points_total),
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
            result = geo.writejob.verify_before(config, job)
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
