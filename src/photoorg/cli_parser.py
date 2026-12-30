"""Argument parser for the photoorg command-line interface."""

from __future__ import annotations

import argparse
from pathlib import Path

from . import __version__, dedup, exifwrite, exports, faces, geo, quality
from . import significance, stories, worklist


def _workspace_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--all", dest="all_archives", action="store_true",
                        help="выполнить команду для всех постоянных архивов")
    parser.add_argument("--include-scratch", action="store_true",
                        help="с --all включить также временные архивы")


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

    init_parser = sub.add_parser("init", help="создать каталоги, БД и применить миграции")
    _workspace_flags(init_parser)
    sub.add_parser("archives", help="архивы рабочего пространства и их состояние")
    archive_parser = sub.add_parser("archive", help="управление корнем архива")
    rebind_parser = archive_parser.add_subparsers(dest="archive_command", required=True).add_parser(
        "rebind", help="проверить и перепривязать корень существующего каталога")
    rebind_parser.add_argument("--new-path", required=True)
    rebind_parser.add_argument("--sample", type=int, default=50)
    rebind_parser.add_argument("--yes", action="store_true")
    config_parser = sub.add_parser("config", help="проверить конфигурацию")
    config_parser.add_subparsers(dest="config_command", required=True).add_parser(
        "check", help="проверить TOML и пути без запуска конвейера")

    next_parser = sub.add_parser(
        "next", help="с чего начать: очередь по отдаче за минуту просмотра")
    next_parser.add_argument("--minutes", type=int, default=worklist.DEFAULT_MINUTES,
                             choices=worklist.MINUTES,
                             help="бюджет сеанса ручной работы")
    next_parser.add_argument("--focus", default=worklist.FOCUS_ALL,
                             choices=sorted(worklist.FOCUS_KINDS),
                             help="ограничить вид работы")

    doctor_parser = sub.add_parser("doctor", help="диагностика окружения")
    _workspace_flags(doctor_parser)
    doctor_output = doctor_parser.add_mutually_exclusive_group()
    doctor_output.add_argument("--json", action="store_true")
    doctor_output.add_argument("--json-output", type=Path, metavar="ФАЙЛ",
                               help="атомарно сохранить отчёт в JSON")
    doctor_parser.add_argument("--require-snapshot", action="store_true",
                               help="вернуть ошибку, если снимок не сохранён")
    doctor_parser.add_argument("--redacted", action="store_true",
                               help="скрыть локальные пути и сведения об источниках")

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
    person_add.add_argument("--birth-year", default=None,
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
    dates_revoke = dates_sub.add_parser("revoke", help="отменить коррекцию даты")
    dates_revoke.add_argument("id", type=int)

    story_parser = sub.add_parser(
        "story", help="семейные истории: компактная подборка кадров события")
    story_sub = story_parser.add_subparsers(dest="story_command", required=True)
    story_build = story_sub.add_parser(
        "build", help="собрать подборку области и сохранить манифест")
    story_build.add_argument("--event", help="папка события относительно архива")
    story_build.add_argument("--day", help="день в формате ГГГГ-ММ-ДД")
    story_build.add_argument("--place", type=int, help="идентификатор места")
    story_build.add_argument("--curated", type=int, help="идентификатор курируемого события")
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
    story_export.add_argument("--for-sharing", action="store_true",
                              help="исключить скрытые кадры и идентифицирующие подписи")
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
    backup_create = backup_sub.add_parser("create", help="создать копию через backup API")
    _workspace_flags(backup_create)
    backup_create.add_argument("--encrypt", action="store_true", help="зашифровать копию с помощью age")
    backup_gc_parser = backup_sub.add_parser("gc", help="найти незавершённые копии старше суток")
    backup_gc_parser.add_argument("--apply", action="store_true", help="удалить найденные файлы")
    verify_parser = backup_sub.add_parser("verify", help="проверить копию")
    verify_parser.add_argument("path", nargs="?", default=None,
                               help="файл копии (по умолчанию последняя)")
    verify_parser.add_argument("--decrypt", metavar="КЛЮЧ", help="закрытый ключ age для проверки")
    drill_parser = backup_sub.add_parser(
        "drill", help="развернуть копию и убедиться, что из неё поднимается база")
    drill_parser.add_argument("path", nargs="?", default=None,
                              help="файл копии (по умолчанию последняя)")
    drill_parser.add_argument("--decrypt", metavar="КЛЮЧ", help="закрытый ключ age для учений")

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
    recovery_crypto = recovery_parser.add_mutually_exclusive_group()
    recovery_crypto.add_argument("--encrypt", action="store_true", help="зашифровать выпуск с помощью age")
    recovery_crypto.add_argument("--decrypt", metavar="КЛЮЧ", help="закрытый ключ age для чтения пакета")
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
