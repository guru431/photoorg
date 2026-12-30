"""Face analysis and validation commands."""

from __future__ import annotations

import argparse
import sys
from contextlib import closing

from . import crossref, db, directory, faces, locking, review, workspace
from .cli_support import (EXIT_BUSY, EXIT_ERROR, EXIT_OK, _print_rows, _progress_printer)
from .config import Config
from .faces import selftest as faces_selftest  # noqa: F401 — подмодуль для faces.selftest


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
        with closing(directory.connect(workspace.of_config(config).directory)) as directory_conn:
            result = faces.suggest.run(config, conn, directory=directory_conn,
                                       progress=_progress_printer(args.quiet))
        report = faces.suggest.write_report(config, conn, result)
        if result.status == "completed":
            conn.execute("PRAGMA optimize")
        waiting = conn.execute(
            "SELECT COUNT(*) AS n FROM face_detections").fetchone()["n"]
    except directory.DirectoryError as exc:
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
