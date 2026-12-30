r"""Материальные результаты: лента, метки и места (раздел 1.1 плана).

Индекс — промежуточный артефакт. Наружу проект обязан отдавать файлы, которыми
можно пользоваться без запуска приложения: `duplicates.csv` и
`candidates-to-drop.csv` формируют этапы 2б и 4a, здесь — `timeline.csv` и
экспорт подтверждённых меток.

Два правила, общие для всех выгрузок:

* **экспорт — чувствительный артефакт.** Он содержит реальные пути, имена людей
  и координаты, поэтому пишется только в `data/exports` и по умолчанию **без
  точных координат**: точность огрубляется до заданного числа знаков. Полные
  координаты выдаются только явным флагом;
* **факт и предположение не смешиваются.** В выгрузку идут подтверждённые люди и
  подтверждённые привязки; предположения либо не выводятся вовсе, либо помечены
  колонкой статуса. Иначе таблица, ушедшая наружу, превратит догадку в факт.
"""

from __future__ import annotations

from contextlib import contextmanager
import csv
import json
import os
from uuid import uuid4
from datetime import datetime
from pathlib import Path

from . import fileops

# Два знака — около километра: достаточно, чтобы отличить город от города, и
# недостаточно, чтобы указать на дом.
DEFAULT_GPS_PRECISION = 2
EXACT_GPS_PRECISION = 6

# Заголовки таблиц вынесены в константы не ради красоты: по ним же приложение
# узнаёт свой прежний выпуск, когда путь назван человеком (`--output`), и два
# списка колонок — заявленный и записанный — разошлись бы в первую же правку.
TIMELINE_COLUMNS = [
    "media_id", "rel_path", "taken_at", "date_source", "event", "people",
    "place", "place_status", "city", "region", "country",
    "latitude", "longitude", "gps_zone", "gps_source", "gps_accuracy_m",
    "camera", "width", "height", "sharpness", "series_id", "is_series_best",
    "size", "content_hash"]
SHARE_COLUMNS = ["date", "people", "latitude", "longitude", "gps_zone"]
SHARE_NAME = "timeline-share.csv"
DATE_DETAIL = {"year": 4, "month": 7, "day": 10}
PLACES_COLUMNS = [
    "id", "name", "name_source", "kind", "latitude", "longitude",
    "gps_zone", "radius_m", "photos", "city", "region", "country",
    "active", "merged_into"]
TIMELINE_MARKER = ";".join(TIMELINE_COLUMNS)
SHARE_MARKER = ";".join(SHARE_COLUMNS)
PLACES_MARKER = ";".join(PLACES_COLUMNS)
#: `labels.json` пишется с отступом в один пробел, и первый ключ у него всегда
#: `exported_at` — этого достаточно, чтобы отличить свой выпуск от чужого JSON.
LABELS_MARKER = '{\n "exported_at"'

TIMELINE_QUERY = """
SELECT f.id, f.rel_path, f.size, f.content_hash,
       ed.effective_at AS taken_at,
       COALESCE(d.source, 'metadata') AS date_source,
       mm.camera_make, mm.camera_model, mm.width, mm.height,
       COALESCE(qf.score, q.score) AS sharpness,
       g.latitude, g.longitude, g.source AS gps_source, g.accuracy_m,
       p.name AS place_name, p.city, p.region, p.country, p.center_lat, p.center_lon,
       pm.status AS place_status, pm.source AS place_source,
       s.id AS series_id, s.best_media_id
FROM media_files f
LEFT JOIN media_metadata mm ON mm.media_id = f.id
LEFT JOIN media_dates d ON d.media_id = f.id
JOIN media_effective_dates ed ON ed.media_id = f.id
LEFT JOIN quality_results q ON q.media_id = f.id
LEFT JOIN quality_face_results qf ON qf.media_id = f.id
LEFT JOIN geo_points g ON g.media_id = f.id
LEFT JOIN place_memberships pm ON pm.media_id = f.id
LEFT JOIN places p ON p.id = pm.place_id
LEFT JOIN series_members sm ON sm.media_id = f.id
LEFT JOIN series s ON s.id = sm.series_id
WHERE f.state = 'indexed'
ORDER BY taken_at, f.id
"""

PEOPLE_QUERY = """
SELECT a.media_id, pe.name, pe.id AS person_id
FROM face_assignments a
JOIN people pe ON pe.id = a.person_id
WHERE a.status = 'confirmed'
ORDER BY a.media_id, pe.name
"""

EVENTS_QUERY = "SELECT rel_dir_key, name FROM events"


def _round(value, precision: int):
    return "" if value is None else f"{round(float(value), precision):.{precision}f}"


def _text(value, precision: int) -> str:
    """Уже огрублённая зоной координата — в текст. `None` — пустая ячейка.

    Отдельно от `_round`, потому что величина сюда приходит посчитанной: второе
    округление подряд безвредно, но скрывало бы, что решение приняла зона.
    """
    return "" if value is None else f"{value:.{precision}f}"


def zone_rules(conn) -> list:
    """Чувствительные геозоны, действующие на эту выгрузку.

    Читаются здесь, а не в каждой функции: выгрузок четыре, и «в одной забыли»
    — это ровно тот способ, которым такие правила и обходятся.
    """
    from .geo import zones as zones_mod  # noqa: PLC0415 — geo тянет геометрию

    return zones_mod.load(conn)


def _event_name(rel_path: str, names: dict[str, str]) -> str:
    """Имя события: заданное человеком либо имя папки."""
    text = (rel_path or "").replace("/", "\\")
    folder = text.rsplit("\\", 1)[0] if "\\" in text else ""
    known = names.get(folder.lower() + "\\") if folder else None
    return known or (folder.rsplit("\\", 1)[-1] if folder else "")


#: Журнал выпусков: одна строка на выпущенный файл. Лежит рядом с выгрузками —
#: он их описывает и уничтожается вместе с ними.
MANIFEST_NAME = "releases.jsonl"

#: Имена, под которыми выгрузки выходят по умолчанию, и их вид. Нужны проверке
#: приватности: журнал — не единственный источник знания о том, что в
#: `data/exports` лежит чувствительный файл, и полагаться на него одного значит
#: отвечать «выгрузок не было» на существующий `timeline.csv`
#: (воспроизведение 2026-08-09).
DEFAULT_OUTPUTS = {
    "timeline.csv": "timeline",
    SHARE_NAME: "timeline-share",
    "places.csv": "places",
    "labels.json": "labels",
    "duplicates.csv": "duplicates",
    "candidates-to-drop.csv": "candidates",
    "recovery-bundle.jsonl": "recovery",
}
OUTPUT_PATTERNS = {
    "story-*.html": "story-html", "story-*.pdf": "story-pdf",
    "exif-sidecar-*": "exif-sidecar", "exiftool-*.args": "exiftool",
    "*.manifest.json": "manifest", "*.age": "recovery-encrypted",
}


def release_kind(path: Path) -> str:
    if path.name in DEFAULT_OUTPUTS:
        return DEFAULT_OUTPUTS[path.name]
    return next((kind for pattern, kind in OUTPUT_PATTERNS.items() if path.match(pattern)), "")


def manifest_path(config) -> Path:
    return Path(config.storage.exports) / MANIFEST_NAME


def released_files(config) -> list[Path]:
    """Файлы выгрузок, лежащие в `data/exports` сейчас. Журнал не читается.

    Второй, независимый довод о том, что выпущено: между публикацией файла и
    записью в журнал есть промежуток, а сам журнал может быть удалён, обрезан
    или потерян. «Файл на диске» — утверждение, которое от этого не зависит.
    """
    root = Path(config.storage.exports)
    if not root.is_dir():
        return []
    return sorted(path for path in root.iterdir()
                  if release_kind(path) and (path.is_file() or path.is_dir()))


def _append_release(config, record: dict) -> None:
    target = manifest_path(config)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def people_revision(conn) -> int:
    return conn.execute(
        "SELECT revision FROM dependency_input_revisions WHERE input = 'people'").fetchone()[0]


def release_policy(conn) -> dict:
    from .geo import zones  # noqa: PLC0415

    return {"zones_version": zones.policy_version(zone_rules(conn)),
            "people_revision": people_revision(conn)}


def record_release(config, target: Path, *, kind: str, zones_version: str,
                   gps_precision: int = 0, people_revision: int | None = None,
                   sha256: str | None = None) -> None:
    record = {"kind": kind, "path": str(target.resolve()), "archive_id": config.archive_id,
              "gps_precision": gps_precision, "zones_version": zones_version,
              "released_at": datetime.now().isoformat(timespec="seconds"),
              "state": "complete" if sha256 else "pending"}
    if people_revision is not None:
        record["people_revision"] = people_revision
    if sha256:
        record["sha256"] = sha256
    _append_release(config, record)


@contextmanager
def publishing_release(config, target: Path, *, kind: str, gps_precision: int = 0,
                       zones_version: str, people_revision: int | None = None,
                       encoding: str = "utf-8-sig"):
    policy = {"kind": kind, "gps_precision": gps_precision, "zones_version": zones_version,
              "people_revision": people_revision}
    # Намерение сохраняет путь даже при обрыве записи выпуска с нестандартным
    # именем. Контрольная сумма берётся у нашей временной копии: соседний выпуск
    # может заменить файл сразу после os.replace.
    record_release(config, target, **policy)
    digest = ""

    def checksum(temporary: str) -> None:
        nonlocal digest
        digest, _ = fileops.sha256_of(temporary)

    with fileops.publishing(target, encoding=encoding, newline="",
                            before_replace=checksum, durable=True) as handle:
        yield handle
    record_release(config, target, **policy, sha256=digest)


def _publish_release(config, target: Path, write, **policy) -> Path:
    with publishing_release(config, target, **policy) as handle:
        write(handle)
    return target


def timeline(config, conn, path: Path | None = None, *,
             gps_precision: int = DEFAULT_GPS_PRECISION) -> Path:
    """`timeline.csv` — дата, событие, люди, место для каждого файла."""
    from .geo import zones as zones_mod  # noqa: PLC0415 — geo тянет геометрию

    target = Path(path) if path else Path(config.storage.exports) / "timeline.csv"
    names = {row["rel_dir_key"]: row["name"] for row in conn.execute(EVENTS_QUERY)}
    rules = zone_rules(conn)
    people: dict[int, list[str]] = {}
    for row in conn.execute(PEOPLE_QUERY):
        people.setdefault(row["media_id"], []).append(row["name"])

    def write(handle) -> None:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(TIMELINE_COLUMNS)
        for row in conn.execute(TIMELINE_QUERY):
            camera = " ".join(value for value in (row["camera_make"],
                                                  row["camera_model"]) if value)
            # Зона решает раньше общего правила и только в сторону строгости.
            # Её название в файл не идёт: «Дача Ивановых» в CSV сообщает ровно
            # то, что зона и скрывает, — в колонке остаётся политика.
            latitude, longitude, zone = zones_mod.apply(
                rules, row["latitude"], row["longitude"], precision=gps_precision)
            place_zone = zones_mod.zone_for(rules, row["center_lat"], row["center_lon"])
            # Подписи места проходят ту же зону, что и координата: убранная
            # координата рядом с «Поликлиника №3» защищает ровно ничего.
            labels = zones_mod.visible_labels(zone, {
                "place": row["place_name"], "city": row["city"],
                "region": row["region"], "country": row["country"]})
            labels = zones_mod.visible_labels(place_zone, labels)
            precision = zones_mod.output_precision(zone, gps_precision)
            safe = fileops.spreadsheet_text
            writer.writerow([
                row["id"], safe(row["rel_path"]), row["taken_at"] or "", row["date_source"],
                safe(_event_name(row["rel_path"], names)),
                safe(", ".join(people.get(row["id"], []))),
                safe(labels["place"] or ""), row["place_status"] or "",
                safe(labels["city"] or ""), safe(labels["region"] or ""),
                safe(labels["country"] or ""),
                _text(latitude, precision),
                _text(longitude, precision),
                zone.policy if zone is not None else "",
                row["gps_source"] or "",
                f'{row["accuracy_m"]:.0f}' if row["accuracy_m"] is not None else "",
                safe(camera), row["width"] or "", row["height"] or "",
                f'{row["sharpness"]:.3f}' if row["sharpness"] is not None else "",
                row["series_id"] or "",
                "1" if row["series_id"] and row["id"] == row["best_media_id"] else "",
                row["size"] or "", row["content_hash"] or "",
            ])

    return _publish_release(config, target, write, kind="timeline",
                            gps_precision=gps_precision,
                            zones_version=zones_mod.policy_version(rules),
                            people_revision=people_revision(conn))


def timeline_share(config, conn, path: Path | None = None, *, date_detail: str = "month",
                   place_detail: str = "omit", gps_precision: int = DEFAULT_GPS_PRECISION) -> Path:
    """Хронология для передачи: псевдонимы действуют только внутри выгрузки."""
    from .geo import zones as zones_mod  # noqa: PLC0415

    target = Path(path) if path else Path(config.storage.exports) / SHARE_NAME
    rules = zone_rules(conn)
    gps_precision = min(gps_precision, DEFAULT_GPS_PRECISION)
    date_length = DATE_DETAIL[date_detail]
    people: dict[int, set[int]] = {}
    for row in conn.execute(PEOPLE_QUERY):
        people.setdefault(row["media_id"], set()).add(row["person_id"])
    aliases: dict[int, str] = {}

    def write(handle) -> None:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(SHARE_COLUMNS)
        # После округления даты порядок по исходному времени тоже раскрывал бы
        # сведения о последовательности кадров внутри периода.
        rows = []
        for row in conn.execute(TIMELINE_QUERY):
            members = people.get(row["id"], ())
            for person_id in sorted(members):
                if person_id not in aliases:
                    aliases[person_id] = f"P{uuid4().hex}"
            labels = sorted(aliases[person_id] for person_id in members)
            place = ("", "", "")
            if place_detail == "grid":
                place_zone = zones_mod.zone_for(rules, row["center_lat"], row["center_lon"])
                precision = zones_mod.output_precision(place_zone, gps_precision)
                lat, lon, zone = zones_mod.apply(rules, row["latitude"], row["longitude"],
                                                 precision=precision)
                if place_zone is not None and place_zone.policy == zones_mod.POLICY_HIDE:
                    place = ("", "", zones_mod.POLICY_HIDE)
                else:
                    precision = zones_mod.output_precision(zone, precision)
                    place = (_text(lat, precision), _text(lon, precision),
                             zone.policy if zone is not None else "")
            rows.append(((row["taken_at"] or "")[:date_length], ", ".join(labels), *place))
        writer.writerows(sorted(rows))

    return _publish_release(config, target, write, kind="timeline-share",
                            gps_precision=gps_precision,
                            zones_version=zones_mod.policy_version(rules),
                            people_revision=people_revision(conn))


def labels(config, conn, path: Path | None = None, *,
           gps_precision: int = DEFAULT_GPS_PRECISION) -> Path:
    """Экспорт ручных решений в независимый формат (раздел 11 плана).

    В файл идёт только то, что решил человек: решения о лицах (подтверждения и
    отказы — `face_decisions`, у каждой строки свой `status`), ручные места и
    привязки, теги, имена событий и действующие коррекции дат. Этого
    достаточно, чтобы восстановить ручной труд на пустой базе — производные
    результаты пересчитываются, ручные восстановить нечем.
    """
    from .geo import zones as zones_mod  # noqa: PLC0415 — geo тянет геометрию

    target = Path(path) if path else Path(config.storage.exports) / "labels.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    rules = zone_rules(conn)

    def guarded(latitude, longitude) -> dict:
        """Пара координат так, как она уходит наружу, плюс сработавшая политика."""
        lat, lon, zone = zones_mod.apply(rules, latitude, longitude,
                                         precision=gps_precision)
        return {"latitude": lat, "longitude": lon,
                "gps_zone": zone.policy if zone is not None else None}

    def place(row) -> dict:
        """Одно место так, как оно уходит наружу.

        Координата проходит зоны один раз на место, а не по разу на каждое поле:
        `guarded` гоняет пару через все правила зон целиком, и три вызова подряд
        стоили тройной работы на каждой строке справочника (FINDINGS, 2026-08-15).
        """
        point = guarded(row["center_lat"], row["center_lon"])
        return {
            **dict(row),
            **zones_mod.visible_labels(
                zones_mod.zone_for(rules, row["center_lat"], row["center_lon"]),
                {"name": row["name"], "city": row["city"],
                 "region": row["region"], "country": row["country"]}),
            "center_lat": point["latitude"], "center_lon": point["longitude"],
            "gps_zone": point["gps_zone"],
        }

    payload = {
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "gps_precision": gps_precision,
        # Число зон, но не их названия и не границы: перечень зон — это карта
        # чувствительных мест, и выгружать её вместе с выгрузкой бессмысленно.
        "gps_zones": len(rules),
        "people": [dict(row) for row in conn.execute(
            "SELECT id, name, alias, birth_year, notes, threshold_delta, active "
            "FROM people ORDER BY id")],
        # Не `confirmed_faces`: в списке и отказы, и потребитель, поверивший
        # имени ключа, принял бы отклонённое за подтверждённое (FINDINGS,
        # 2026-10-17).
        "face_decisions": [dict(row) for row in conn.execute(
            "SELECT a.person_id, pe.alias, a.media_id, f.rel_path, a.geom_key, "
            "a.status, a.source, a.author, a.created_at "
            "FROM face_assignments a LEFT JOIN people pe ON pe.id = a.person_id "
            "JOIN media_files f ON f.id = a.media_id "
            "WHERE a.status IN ('confirmed', 'rejected', 'not-in-directory') ORDER BY a.id")],
        "prototypes": [dict(row) for row in conn.execute(
            "SELECT t.person_id, t.interval_start, t.interval_end, t.origin, "
            "d.media_id, d.ordinal FROM person_prototypes t "
            "JOIN face_detections d ON d.id = t.face_id ORDER BY t.id")],
        "places": [
            place(row)
            for row in conn.execute(
                "SELECT id, name, name_source, kind, center_lat, center_lon, "
                "radius_m, exclude_from_clustering, country, region, city, active, "
                "merged_into FROM places ORDER BY id")],
        "manual_memberships": [dict(row) for row in conn.execute(
            "SELECT m.media_id, f.rel_path, m.place_id, m.source, m.status "
            "FROM place_memberships m JOIN media_files f ON f.id = m.media_id "
            "WHERE m.source = 'manual-assign' ORDER BY m.media_id")],
        "manual_points": [
            {"media_id": row["media_id"], "rel_path": row["rel_path"],
             **guarded(row["latitude"], row["longitude"]),
             "source": row["source"], "accuracy_m": row["accuracy_m"]}
            for row in conn.execute(
                "SELECT g.media_id, f.rel_path, g.latitude, g.longitude, g.source, "
                "g.accuracy_m FROM geo_points g JOIN media_files f ON f.id = g.media_id "
                "WHERE g.source IN ('manual', 'inferred-track') ORDER BY g.media_id")],
        "events": [dict(row) for row in conn.execute(
            "SELECT rel_dir, rel_dir_key, name, author, updated_at FROM events "
            "ORDER BY rel_dir_key")],
        "tags": [dict(row) for row in conn.execute(
            "SELECT t.media_id, f.rel_path, t.tag FROM media_tags t "
            "JOIN media_files f ON f.id = t.media_id ORDER BY t.media_id, t.tag")],
        "date_overrides": [dict(row) for row in conn.execute(
            "SELECT id, scope_type, scope_value, kind, seconds, value, reason, "
            "author, created_at FROM date_overrides WHERE revoked_at IS NULL "
            "ORDER BY id")],
        "series_manual_best": [dict(row) for row in conn.execute(
            "SELECT id, best_media_id FROM series WHERE best_source = 'manual' "
            "ORDER BY id")],
    }

    return _publish_release(
        config, target, lambda handle: json.dump(payload, handle, ensure_ascii=False, indent=1),
        kind="labels", gps_precision=gps_precision, zones_version=zones_mod.policy_version(rules),
        people_revision=people_revision(conn),
        encoding="utf-8")


def places(config, conn, path: Path | None = None, *,
           gps_precision: int = DEFAULT_GPS_PRECISION) -> Path:
    """`places.csv` — места вместе с числом фотографий."""
    from .geo import zones as zones_mod  # noqa: PLC0415 — geo тянет геометрию

    target = Path(path) if path else Path(config.storage.exports) / "places.csv"
    rules = zone_rules(conn)

    def write(handle) -> None:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(PLACES_COLUMNS)
        for row in conn.execute(
                "SELECT id, name, name_source, kind, center_lat, center_lon, radius_m, "
                "member_count, city, region, country, active, merged_into FROM places "
                "ORDER BY member_count DESC, id"):
            latitude, longitude, zone = zones_mod.apply(
                rules, row["center_lat"], row["center_lon"],
                precision=gps_precision)
            # Название места — тоже координата: «Дача» с точностью до района
            # указывает на дом не хуже, чем пять знаков после запятой.
            labels = zones_mod.visible_labels(zone, {
                "name": row["name"], "city": row["city"],
                "region": row["region"], "country": row["country"]})
            precision = zones_mod.output_precision(zone, gps_precision)
            safe = fileops.spreadsheet_text
            writer.writerow([
                row["id"], safe(labels["name"] or ""), row["name_source"], row["kind"],
                _text(latitude, precision),
                _text(longitude, precision),
                zone.policy if zone is not None else "",
                f'{row["radius_m"]:.0f}', row["member_count"],
                safe(labels["city"] or ""), safe(labels["region"] or ""),
                safe(labels["country"] or ""), row["active"],
                row["merged_into"] or ""])

    return _publish_release(config, target, write, kind="places",
                            gps_precision=gps_precision,
                            zones_version=zones_mod.policy_version(rules))


def counts(conn) -> dict:
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM media_files WHERE state = 'indexed') AS files, "
        "(SELECT COUNT(*) FROM face_assignments WHERE status = 'confirmed') "
        "  AS confirmed_faces, "
        "(SELECT COUNT(*) FROM places WHERE active = 1) AS places, "
        "(SELECT COUNT(*) FROM media_tags) AS tags, "
        "(SELECT COUNT(*) FROM date_overrides WHERE revoked_at IS NULL) AS overrides"
    ).fetchone()
    return dict(row)
