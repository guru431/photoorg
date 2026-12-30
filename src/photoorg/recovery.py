r"""Переносимый пакет ручного труда: то, что нельзя пересчитать.

Полная копия базы сохраняет текущую SQLite целиком, и это верно ровно до
вопроса «а если схема сменится» или «а если перестроить каталог с нуля». 780
мегабайт жёстко связаны с версией схемы и с внутренними `media_id`; самая же
дорогая часть архива — не эмбеддинги, которые пересчитываются за ночь, а имена
людей, подтверждения лиц, места, поправки времени и объяснения решений.

Три решения, каждое против очевидной альтернативы.

**Связь с кадром — по содержимому, а не по `media_id`.** Внутренний
идентификатор не переживает пересоздание базы, а `rel_path` не переживает
переименование папки. SHA-256 переживает и то и другое; кадр без полной суммы
в пакет не идёт вовсе и считается отдельно — «не смогли связать» здесь честнее,
чем ссылка, которая завтра укажет не туда.

**Импорт первого слоя ничего не пишет.** Он строит отчёт сопоставления: что
нашлось однозначно, что конфликтует с уже имеющимся решением, что потеряло
исходный кадр. Применение выбранных классов решений — отдельная работа, и
делать её побочным следствием чтения файла нельзя.

**Биометрия отдельным флагом.** Прототипы лиц — это векторы, по которым человек
узнаётся; они не «ещё одна таблица», а тот самый чувствительный материал, ради
которого репозиторий приватный. По умолчанию их в пакете нет, а с флагом каждая
строка помечена, чтобы принимающая сторона видела, что получила.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import archivegate, fileops
from .db import utcnow

VERSION = 1

KIND_PERSON = "person"
KIND_ASSIGNMENT = "assignment"
KIND_PLACE = "place"
KIND_MEMBERSHIP = "membership"
KIND_EVENT = "event"
KIND_NOTE = "calendar-note"
KIND_OVERRIDE = "date-override"
KIND_SERIES_BEST = "series-best"
KIND_PROTOTYPE = "prototype"

#: Классы решений, которые пакет переносит. Порядок — от решений человека к
#: тому, что из них выведено: так его читает и человек, и импорт.
CLASSES = (KIND_PERSON, KIND_PLACE, KIND_EVENT, KIND_ASSIGNMENT,
           KIND_MEMBERSHIP, KIND_OVERRIDE, KIND_NOTE, KIND_SERIES_BEST)

#: Всё, что пакет умеет нести, включая биометрию. `CLASSES` — то, что идёт в
#: пакет всегда; прототипы добавляются флагом, но классом от этого быть не
#: перестают: пока их не было в списке, они не проверялись при чтении и не
#: перечислялись в отчёте.
ALL_CLASSES = (*CLASSES, KIND_PROTOTYPE)

#: Ручные решения о лице — все три, включая «не из справочника». Список один на
#: экспорт и на снимок текущего состояния: разойдись они, и половина решений
#: считалась бы новой при каждом плане.
MANUAL_STATUSES = ("confirmed", "rejected", "not-in-directory")
MANUAL_STATUSES_SQL = ", ".join(f"'{value}'" for value in MANUAL_STATUSES)

#: Статусы, которых у одной рамки не может быть двух. `rejected` сюда не входит:
#: «это не Аня» и «это не Борис» — независимые решения об одном лице, и они
#: сосуществуют в базе законно. А вот `confirmed` другого человека и «нет в
#: справочнике» друг друга вытесняют (`faces/people._drop_conflicting`), поэтому
#: пакет, несущий такое решение поверх чужого, — конфликт, а не новая запись.
EXCLUSIVE_STATUSES = ("confirmed", "not-in-directory")

#: Начало первой строки пакета: записи пишутся с сортировкой ключей, поэтому у
#: заголовка первым всегда идёт `archive_id`. По этой строке `--file` отличает
#: свой прежний пакет от чужого файла, который замена стёрла бы целиком;
#: неизменность закреплена тестом `test_bundle_starts_with_marker`.
BUNDLE_MARKER = '{"archive_id":'
BUNDLE_NAME = "recovery-bundle.jsonl"

#: Для каждого класса: чем запись опознаётся (natural key) и что в ней считается
#: содержанием решения. Без этой таблицы «совпало» означало лишь «нашёлся
#: человек с таким же именем»: изменённые год рождения, псевдоним и заметка
#: молча объявлялись совпадением (воспроизведение 2026-08-09 — год рождения
#: сменили с 1990 на 2000, план ответил `matched=1, conflicts=0`).
KEYS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    KIND_PERSON: (("name",), ("alias", "birth_year", "notes", "inner_circle")),
    KIND_PLACE: (("name",), ("place_kind", "center_lat", "center_lon",
                             "radius_m", "city", "region", "country")),
    KIND_EVENT: (("rel_dir",), ("name",)),
    # Человек — часть ключа, а не содержания. База различает решения по
    # `(media_id, geom_key, person_key)`, и пока пакет различал их по паре без
    # человека, два `rejected` об одной рамке и разных людях схлопывались в одну
    # запись: собственный export → plan уже отвечал `conflict` (воспроизведение
    # 2026-08-09). `None` здесь — законное значение ключа: так выглядит
    # `not-in-directory`, у которого человека нет вовсе.
    KIND_ASSIGNMENT: (("sha256", "geom_key", "person"), ("status",)),
    KIND_MEMBERSHIP: (("sha256", "place"), ("status",)),
    KIND_OVERRIDE: (("scope_type", "scope_value", "override_kind"),
                    ("seconds", "value")),
    KIND_NOTE: (("start_month", "end_month"), ("note",)),
    KIND_SERIES_BEST: (("members",), ("sha256",)),
}


@dataclass
class Counters:
    written: dict = field(default_factory=dict)
    #: Решения, которые не удалось связать с кадром: у него нет полной суммы.
    unlinkable: int = 0

    def add(self, kind: str) -> None:
        self.written[kind] = self.written.get(kind, 0) + 1

    @property
    def total(self) -> int:
        return sum(self.written.values())


def _digests(conn) -> dict[int, str]:
    """`media_id` → полная сумма. Кадры без неё в пакет не попадают."""
    return {int(row["id"]): row["content_hash"] for row in conn.execute(
        "SELECT id, content_hash FROM media_files "
        "WHERE content_hash IS NOT NULL AND content_hash_algo = 'sha256'")}


def export(conn, path: Path, *, archive_id: str = "main",
           prototypes: bool = False, config=None) -> Counters:
    """Пишет пакет ручных решений. Ничего не меняет в базе.

    Формат — JSONL: одна запись на строку, первая строка заголовок, последняя
    манифест с SHA-256 тела. Строчный формат выбран не из вкуса: пакет читают
    построчно и частично, а битая строка не уносит с собой весь файл, как это
    делает единый JSON-документ.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    known = _digests(conn)
    counters = Counters()
    body = hashlib.sha256()

    if config is None:
        publication = fileops.publishing(path, encoding="utf-8", newline="\n", durable=True)
    else:
        from . import exports  # noqa: PLC0415

        publication = exports.publishing_release(config, path, kind="recovery", encoding="utf-8",
                                                 **exports.release_policy(conn))
    with publication as handle:
        def write(record: dict) -> None:
            line = json.dumps(record, ensure_ascii=False, sort_keys=True)
            body.update(line.encode("utf-8"))
            handle.write(line + "\n")

        write({"kind": "header", "version": VERSION, "archive_id": archive_id,
               "created_at": datetime.now().isoformat(timespec="seconds"),
               # Перечисляется то, что в пакете и есть: заявленные классы —
               # обещание принимающей стороне, и биометрия не должна оказаться
               # в файле, заголовок которого о ней молчит.
               "classes": list(ALL_CLASSES if prototypes else CLASSES),
               "prototypes": bool(prototypes)})

        for row in conn.execute(
                "SELECT name, alias, birth_year, notes, inner_circle "
                "FROM people ORDER BY name"):
            write({"kind": KIND_PERSON, **dict(row)})
            counters.add(KIND_PERSON)

        # `kind AS place_kind`: своё поле `kind` есть у каждой записи пакета, и
        # столбец с тем же именем молча перекрыл бы его — запись перестала бы
        # быть местом и стала бы «manual».
        for row in conn.execute(
                "SELECT name, kind AS place_kind, center_lat, center_lon, "
                "radius_m, city, region, country FROM places "
                "WHERE active = 1 ORDER BY name"):
            write({"kind": KIND_PLACE, **dict(row)})
            counters.add(KIND_PLACE)

        for row in conn.execute(
                "SELECT rel_dir, name, author, updated_at FROM events "
                "ORDER BY rel_dir_key"):
            write({"kind": KIND_EVENT, **dict(row)})
            counters.add(KIND_EVENT)

        # LEFT JOIN и все три ручных статуса: `not-in-directory` — решение
        # человека «этот человек не из справочника», и человека у него нет по
        # устройству. Внутреннее соединение выбрасывало его из пакета молча, то
        # есть теряло ровно тот ручной труд, ради переноса которого пакет и
        # существует (воспроизведение 2026-08-09).
        for row in conn.execute(
                "SELECT a.media_id, a.geom_key, a.status, a.source, a.author, "
                "a.created_at, p.name AS person FROM face_assignments a "
                "LEFT JOIN people p ON p.id = a.person_id "
                f"WHERE a.status IN ({MANUAL_STATUSES_SQL}) ORDER BY a.id"):
            digest = known.get(int(row["media_id"]))
            if digest is None:
                counters.unlinkable += 1
                continue
            item = dict(row)
            item.pop("media_id")
            write({"kind": KIND_ASSIGNMENT, "sha256": digest, **item})
            counters.add(KIND_ASSIGNMENT)

        for row in conn.execute(
                "SELECT m.media_id, p.name AS place, m.source, m.status "
                "FROM place_memberships m JOIN places p ON p.id = m.place_id "
                "WHERE m.source LIKE 'manual%' ORDER BY m.media_id"):
            digest = known.get(int(row["media_id"]))
            if digest is None:
                counters.unlinkable += 1
                continue
            item = dict(row)
            item.pop("media_id")
            write({"kind": KIND_MEMBERSHIP, "sha256": digest, **item})
            counters.add(KIND_MEMBERSHIP)

        for row in conn.execute(
                "SELECT scope_type, scope_value, kind AS override_kind, seconds, "
                "value, reason, author, created_at FROM date_overrides "
                "WHERE revoked_at IS NULL ORDER BY id"):
            item = dict(row)
            if item["scope_type"] == "media":
                digest = known.get(int(item["scope_value"]))
                if digest is None:
                    counters.unlinkable += 1
                    continue
                item["scope_value"] = digest
            write({"kind": KIND_OVERRIDE, **item})
            counters.add(KIND_OVERRIDE)

        for row in conn.execute(
                "SELECT start_month, end_month, note, author, created_at "
                "FROM calendar_notes ORDER BY start_month"):
            write({"kind": KIND_NOTE, **dict(row)})
            counters.add(KIND_NOTE)

        for row in conn.execute(
                "SELECT id, best_media_id FROM series WHERE best_source = 'manual' "
                "ORDER BY id"):
            digest = known.get(int(row["best_media_id"]))
            # Состав серии — часть записи, а не украшение. Одна сумма лучшего
            # кадра не говорит, к какой серии он относится: серии производные и
            # пересобираются, а `series.id` не переживает пересоздание базы.
            # Пока состава не было, отчёт обещал переносимость, которой в пакете
            # не содержалось.
            members = [known.get(int(item["media_id"])) for item in conn.execute(
                "SELECT media_id FROM series_members WHERE series_id = ? "
                "ORDER BY media_id", (int(row["id"]),))]
            if digest is None or any(value is None for value in members):
                counters.unlinkable += 1
                continue
            write({"kind": KIND_SERIES_BEST, "sha256": digest,
                   "members": sorted(members)})
            counters.add(KIND_SERIES_BEST)

        if prototypes:
            for row in conn.execute(
                    "SELECT p.name AS person, t.interval_start, t.interval_end, "
                    "t.origin, d.media_id, d.ordinal FROM person_prototypes t "
                    "JOIN people p ON p.id = t.person_id "
                    "JOIN face_detections d ON d.id = t.face_id ORDER BY t.id"):
                digest = known.get(int(row["media_id"]))
                if digest is None:
                    counters.unlinkable += 1
                    continue
                item = dict(row)
                item.pop("media_id")
                # Пометка обязательна: принимающая сторона должна видеть, что
                # получила биометрию, а не «ещё одну таблицу».
                write({"kind": KIND_PROTOTYPE, "sensitive": "biometric",
                       "sha256": digest, **item})
                counters.add(KIND_PROTOTYPE)

        handle.write(json.dumps(
            {"kind": "manifest", "records": counters.total,
             "unlinkable": counters.unlinkable,
             "sha256": body.hexdigest()}, ensure_ascii=False) + "\n")
    return counters


class BundleError(Exception):
    """Пакет непригоден. Текст уходит человеку, а не в трассировку."""


def read(path: Path) -> tuple[dict, list[dict]]:
    """Читает пакет и проверяет манифест. Ничего не пишет.

    Проверяется всё, что манифест обещает: версия формата, число записей,
    заявленные классы и отпечаток тела. Пока проверялся только отпечаток,
    поддельный `record_count = 999999` принимался без возражений, а
    синтаксическая ошибка в строке выходила наружу сырой трассировкой.
    """
    header: dict = {}
    manifest: dict = {}
    records: list[dict] = []
    body = hashlib.sha256()
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BundleError(f"{path}: файл не читается как пакет решений: "
                          f"{exc}") from exc
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError as exc:
            raise BundleError(
                f"{path}, строка {number}: не разбирается как JSON ({exc}). "
                "Пакет повреждён — восстанавливать решения по нему нельзя"
            ) from exc
        if not isinstance(record, dict):
            raise BundleError(f"{path}, строка {number}: запись пакета обязана "
                              "быть объектом JSON")
        if record.get("kind") == "manifest":
            manifest = record
            continue
        body.update(line.encode("utf-8"))
        if record.get("kind") == "header":
            header = record
        else:
            records.append(record)
    if not header:
        raise BundleError(f"{path}: нет строки заголовка — это не пакет решений")
    if not manifest:
        raise BundleError(f"{path}: нет манифеста. Пакет оборван при записи, и "
                          "чего в нём не хватает, узнать нечем")
    if manifest.get("sha256") != body.hexdigest():
        raise BundleError(
            f"{path}: отпечаток не совпадает с содержимым. Пакет изменён после "
            "выпуска и доказательством ручного труда больше не является")

    version = header.get("version")
    if version != VERSION:
        raise BundleError(
            f"{path}: версия формата {version!r}, а это приложение читает "
            f"{VERSION}. Пакет чужой версии разбирать наугад нельзя")
    declared = manifest.get("records")
    if not isinstance(declared, int) or declared != len(records):
        raise BundleError(
            f"{path}: манифест обещает {declared!r} записей, в теле их "
            f"{len(records)}. Пакет неполон либо подделан")
    unknown = sorted(set(header.get("classes") or []) - set(ALL_CLASSES))
    if unknown:
        raise BundleError(
            f"{path}: заголовок объявляет неизвестные классы решений: "
            f"{', '.join(unknown)}. Пакет выпущен приложением новее этого")
    return header, records


#: Состояния записи в отчёте сопоставления не пересекаются:
#: «здесь то же самое», «здесь этого нет», «здесь принято другое», «кадра нет
#: вовсе», «класс перенести нечем».
MATCHED = "matched"
NEW = "new"
CONFLICT = "conflict"
LOST = "lost"
UNSUPPORTED = "unsupported"
AMBIGUOUS = "ambiguous"


@dataclass
class Plan:
    """Отчёт сопоставления: что совпало, что ново, что спорит, что потеряно."""
    header: dict = field(default_factory=dict)
    matched: dict = field(default_factory=dict)
    #: Решения, которых здесь нет: ровно они и переносимы.
    new: dict = field(default_factory=dict)
    conflict: list = field(default_factory=list)
    lost: list = field(default_factory=list)
    #: Классы, которые пакет несёт, а этот план истолковать не может.
    unsupported: dict = field(default_factory=dict)
    #: Разобранные записи с проставленным состоянием — то, из чего исходит
    #: применение выбранных классов.
    items: list = field(default_factory=list)

    @property
    def applicable(self) -> int:
        """Сколько решений импорт действительно добавил бы.

        Прежде здесь стояла сумма `matched`, то есть отчёт обещал перенести то,
        что и так уже есть, — и молчал о единственном, что импорту предстоит.
        """
        return sum(self.new.values())

    def count(self, state: str, kind: str) -> int:
        return sum(1 for item in self.items
                   if item["state"] == state and item["kind"] == kind)


def _payload(record: dict, names: tuple[str, ...]) -> dict:
    return {name: record.get(name) for name in names}


def _current(conn) -> dict[str, dict]:
    """Решения, уже принятые в этой базе, — по natural key каждого класса."""
    digests = _digests(conn)
    people = {(row["name"],): {"alias": row["alias"],
                               "birth_year": row["birth_year"],
                               "notes": row["notes"],
                               "inner_circle": row["inner_circle"]}
              for row in conn.execute(
                  "SELECT name, alias, birth_year, notes, inner_circle FROM people")}
    places = {(row["name"],): {"place_kind": row["kind"],
                               "center_lat": row["center_lat"],
                               "center_lon": row["center_lon"],
                               "radius_m": row["radius_m"], "city": row["city"],
                               "region": row["region"], "country": row["country"]}
              for row in conn.execute(
                  "SELECT name, kind, center_lat, center_lon, radius_m, city, "
                  "region, country FROM places WHERE active = 1")}
    events = {(row["rel_dir"],): {"name": row["name"]} for row in conn.execute(
        "SELECT rel_dir, name FROM events")}
    assignments = {
        (row["media_id"], row["geom_key"], row["name"]):
            {"status": row["status"]}
        for row in conn.execute(
            "SELECT a.media_id, a.geom_key, a.status, p.name FROM face_assignments a "
            "LEFT JOIN people p ON p.id = a.person_id "
            f"WHERE a.status IN ({MANUAL_STATUSES_SQL})")}
    memberships = {
        (digests.get(int(row["media_id"])), row["place"]): {"status": row["status"]}
        for row in conn.execute(
            "SELECT m.media_id, m.status, p.name AS place FROM place_memberships m "
            "JOIN places p ON p.id = m.place_id WHERE m.source LIKE 'manual%'")}
    overrides = {}
    for row in conn.execute(
            "SELECT scope_type, scope_value, kind, seconds, value FROM "
            "date_overrides WHERE revoked_at IS NULL"):
        value = row["scope_value"]
        if row["scope_type"] == "media":
            value = digests.get(int(value))
        overrides[(row["scope_type"], value, row["kind"])] = {
            "seconds": row["seconds"], "value": row["value"]}
    notes = {(row["start_month"], row["end_month"]): {"note": row["note"]}
             for row in conn.execute(
                 "SELECT start_month, end_month, note FROM calendar_notes")}
    series = {}
    for row in conn.execute("SELECT id, best_media_id FROM series"):
        members = [digests.get(int(item["media_id"])) for item in conn.execute(
            "SELECT media_id FROM series_members WHERE series_id = ?",
            (int(row["id"]),))]
        if any(value is None for value in members):
            continue
        series[(tuple(sorted(members)),)] = {
            "sha256": digests.get(int(row["best_media_id"]))}
    return {KIND_PERSON: people, KIND_PLACE: places, KIND_EVENT: events,
            KIND_ASSIGNMENT: assignments, KIND_MEMBERSHIP: memberships,
            KIND_OVERRIDE: overrides, KIND_NOTE: notes,
            KIND_SERIES_BEST: series}


def _exclusive_faces(conn) -> dict[tuple, dict]:
    """Решения, вытесняющие любое другое на той же рамке: рамка → чьё оно.

    Отдельно от `_current`, потому что отвечает на другой вопрос. Ключ решения
    содержит человека — иначе два `rejected` о разных людях схлопывались бы, — но
    из этого не следует, что все решения о рамке независимы: `confirmed` другого
    человека и `not-in-directory` снимают прежнее подтверждение молча. План
    обязан назвать это конфликтом, а не «новой записью».
    """
    marks = ", ".join(f"'{value}'" for value in EXCLUSIVE_STATUSES)
    return {
        (row["media_id"], row["geom_key"]):
            {"person": row["name"], "status": row["status"]}
        for row in conn.execute(
            "SELECT a.media_id, a.geom_key, a.status, p.name "
            "FROM face_assignments a LEFT JOIN people p ON p.id = a.person_id "
            f"WHERE a.status IN ({marks})")}


def _natural_key(record: dict, fields: tuple[str, ...]) -> tuple:
    """Ключ записи — всегда кортеж, даже из одного поля.

    Одна форма ключа на все классы: разные формы означали бы, что таблица
    `KEYS` описывает не всё, и половина классов сравнивалась бы по-своему.
    """
    return tuple(tuple(sorted(value)) if isinstance(value, list) else value
                 for value in (record.get(name) for name in fields))


def _assignment_key(record: dict) -> tuple:
    return _natural_key(record, KEYS[KIND_ASSIGNMENT][0])


def choice_key(record: dict) -> str:
    token = json.dumps([*_assignment_key(record), record.get("status")])
    return hashlib.sha256(token.encode()).hexdigest()


def _source_conflicts(records: list[dict]) -> set[tuple]:
    statuses: dict[tuple, set] = {}
    exclusive: dict[tuple, set] = {}
    for row in records:
        if row.get("kind") != KIND_ASSIGNMENT:
            continue
        key = _assignment_key(row)
        status = row.get("status")
        statuses.setdefault(key, set()).add(status)
        if status in EXCLUSIVE_STATUSES:
            exclusive.setdefault(key[:2], set()).add(key[2])
    return {key[:2] for key, values in statuses.items() if len(values) > 1} | {
        key for key, values in exclusive.items() if len(values) > 1}


def plan(conn, path: Path, *, shown: int = 50, choices: dict | None = None) -> Plan:
    """Что дал бы импорт этого пакета. Ничего не записывает.

    Именно отчёт: применить «всё» вслепую означало бы перезаписать решения,
    принятые здесь после выпуска пакета, — а это ровно тот ручной труд, ради
    сохранения которого пакет и существует.

    Сравнивается не факт существования, а содержание решения (`KEYS`). Пока
    сравнивалось существование, изменённый год рождения одноимённого человека
    объявлялся совпадением, и отчёт обещал перенос, которого не будет.
    """
    header, records = read(path)
    found = Plan(header=header)
    known = set(_digests(conn).values())
    current = _current(conn)
    exclusive = _exclusive_faces(conn)
    by_digest = _media_by_digest(conn)
    source_conflicts = _source_conflicts(records)
    seen_assignments = set()
    pending_choices = dict(choices or {})

    for record in records:
        kind = record.get("kind")
        digest = record.get("sha256")
        rule = KEYS.get(kind)
        if rule is None:
            # Прототипы и всё, что появится позже: класс объявлен, а как его
            # переносить — вопрос отдельной работы. Молчаливое `matched` здесь
            # обещало бы перенос биометрии, которого план не делает.
            found.unsupported[kind] = found.unsupported.get(kind, 0) + 1
            found.items.append({**record, "state": UNSUPPORTED})
            continue

        digests = [digest] if digest else []
        if kind == KIND_SERIES_BEST:
            digests = [digest, *(record.get("members") or [])]
        if record.get("scope_type") == "media":
            digests = [record.get("scope_value")]
        # Для переноса лица нужен индексированный кадр, на котором можно
        # восстановить привязку к детекции. Для сверки остальных записей
        # достаточно сохранённой в каталоге контрольной суммы кадра.
        present = by_digest if kind == KIND_ASSIGNMENT else known
        lost = [value for value in digests if value and value not in present]
        if lost:
            if len(found.lost) < shown:
                found.lost.append(record)
            found.items.append({**record, "state": LOST})
            continue

        key_fields, payload_fields = rule
        key = _natural_key(record, key_fields)
        if kind == KIND_ASSIGNMENT:
            signature = (*key, record.get("status"))
            if signature in seen_assignments:
                continue
            seen_assignments.add(signature)
            if key[:2] in source_conflicts:
                conflict = {**record, "existing": {"reason": "разные решения о рамке в пакете"}}
                if len(found.conflict) < shown:
                    found.conflict.append(conflict)
                found.items.append({**conflict, "state": CONFLICT})
                continue
            options = by_digest.get(digest, [])
            token = choice_key(record)
            if token in pending_choices:
                media_id = pending_choices.pop(token)
                if len(options) < 2 or media_id not in options:
                    raise BundleError("Выбранная копия больше не совпадает с пакетом")
                record = {**record, "verify_media": True}
            elif len(options) == 1:
                media_id = options[0]
            else:
                found.items.append({**record, "state": AMBIGUOUS, "copies": options,
                                    "choice": token, "why": f"кадров с такой суммой: {len(options)}"})
                continue
            key = (media_id, *key[1:])
            record = {**record, "target_media": media_id}
        existing = current.get(kind, {}).get(key)
        if existing is None and kind == KIND_ASSIGNMENT \
                and record.get("status") in EXCLUSIVE_STATUSES:
            # Рамка уже занята вытесняющим решением другого человека: перенос
            # снял бы его молча, а это ровно тот ручной труд, который пакет и
            # обязан сохранять.
            holder = exclusive.get(key[:2])
            if holder is not None:
                existing = holder
        if existing is None:
            found.new[kind] = found.new.get(kind, 0) + 1
            found.items.append({**record, "state": NEW})
        elif existing == _payload(record, payload_fields):
            found.matched[kind] = found.matched.get(kind, 0) + 1
            found.items.append({**record, "state": MATCHED})
        else:
            if len(found.conflict) < shown:
                found.conflict.append({**record, "existing": existing})
            found.items.append({**record, "state": CONFLICT, "existing": existing})
    if pending_choices:
        raise BundleError("Пакет больше не содержит выбранных записей")
    return found


# --- применение ---------------------------------------------------------------
#
# Первый слой применения намеренно узок: имена людей и подтверждённые лица. Это
# самая дорогая часть ручного труда и одновременно самая простая по связям —
# человек опознаётся именем, присвоение — суммой кадра и геометрией рамки. Всё
# остальное (места, события, коррекции дат) переносится следующим срезом, и
# пока честно отвечает `unsupported`, а не применяется наполовину.

#: Классы, которые умеет применять этот слой.
APPLIABLE = (KIND_PERSON, KIND_ASSIGNMENT)

#: Откуда взялось решение. Отдельное слово, а не `manual`: через год «кто это
#: подтвердил» обязано отличать человека от переноса пакетом.
SOURCE = "bundle"


@dataclass
class Applied:
    """Что сделало применение. `dry_run` — значит, ничего: транзакция откачена."""
    dry_run: bool = True
    applied: dict = field(default_factory=dict)
    #: Записи, которые применение не тронуло: уже совпадают либо неоднозначны.
    skipped: dict = field(default_factory=dict)
    #: Неоднозначные natural keys. Автоматически такие не разрешаются никогда.
    ambiguous: list = field(default_factory=list)
    bundle_sha256: str = ""

    @property
    def total(self) -> int:
        return sum(self.applied.values())


def bundle_digest(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _media_by_digest(conn) -> dict[str, list[int]]:
    """Сумма → кадры. Список, а не кадр: точные копии дают одну сумму на два id."""
    found: dict[str, list[int]] = {}
    for row in conn.execute(
            "SELECT id, content_hash FROM media_files WHERE state = 'indexed' "
            "AND content_hash IS NOT NULL AND content_hash_algo = 'sha256' ORDER BY id"):
        found.setdefault(row["content_hash"], []).append(row["id"])
    return found


def apply(conn, directory_conn, path: Path, *, classes=APPLIABLE,
          dry_run: bool = True, author: str = "bundle", choices: dict | None = None,
          expected_bundle: str | None = None, archive_root=None) -> Applied:
    """Переносит выбранные классы решений. Один конфликт — отказ целиком.

    Три правила, каждое против очевидной альтернативы.

    **Отказ целиком, а не «применим что получится».** Пакет — снимок чужого
    состояния; частично применённый снимок нельзя ни повторить, ни откатить, и
    через день никто не скажет, что из него взято.

    **Неоднозначное не разрешается автоматически.** Две точные копии кадра дают
    одну сумму: какому из них принадлежит подтверждение лица, пакет не знает, и
    выбрать за человека здесь — значит поставить его имя на чужую фотографию.

    **Справочник и архив — две базы.** Атомарной транзакции на обе не бывает,
    поэтому порядок выбран так, чтобы обрыв оставлял безобидное состояние:
    лишний человек в справочнике виден и удаляется, а подтверждение лица,
    ссылающееся на несуществующего человека, не появляется никогда.
    """
    from .directory import add_person, project  # noqa: PLC0415 — своя база
    from .faces.validation import is_held  # noqa: PLC0415

    wanted = tuple(classes)
    unknown = sorted(set(wanted) - set(APPLIABLE))
    if unknown:
        raise BundleError(
            f"этот слой умеет применять только {', '.join(APPLIABLE)}; "
            f"запрошено {', '.join(unknown)}. Остальные классы переносятся "
            "следующим срезом — план показывает их как unsupported")

    result = Applied(dry_run=dry_run, bundle_sha256=bundle_digest(path))
    if expected_bundle is not None and expected_bundle != result.bundle_sha256:
        raise BundleError("Пакет изменился. Откройте его для просмотра заново")
    ambiguous_people: set[str] = set()
    def count(where: dict, kind: str) -> None:
        where[kind] = where.get(kind, 0) + 1

    directory_conn.execute("BEGIN IMMEDIATE")
    try:
        # Внутри `try`: занятая архивная база оставляла открытой транзакцию
        # справочника вместе с его замком записи (FINDINGS, 2026-09-26). Откат
        # соединения без открытой транзакции ничего не делает, поэтому общий
        # обработчик ниже годится и для этого случая.
        conn.execute("BEGIN IMMEDIATE")
        found = plan(conn, path, choices=choices)
        if bundle_digest(path) != result.bundle_sha256:
            raise BundleError("Пакет изменился во время проверки")
        conflicts = [item for item in found.items
                     if item["state"] == CONFLICT and item.get("kind") in wanted]
        if conflicts:
            first = conflicts[0]
            raise BundleError(
                f"конфликтов среди выбранных классов: {len(conflicts)} (например, "
                f"{first['kind']} {first.get('name') or first.get('person') or ''}). "
                "Пакет не применён целиком: разберите конфликты вручную и повторите")
        people_ids = {row["name"]: int(row["id"]) for row in
                      conn.execute("SELECT id, name FROM people")}
        for item in found.items:
            kind = item.get("kind")
            if kind not in wanted or item["state"] != NEW:
                if kind in wanted:
                    count(result.skipped, kind)
                    if item["state"] == AMBIGUOUS:
                        result.ambiguous.append(item)
                continue

            if kind == KIND_PERSON:
                alias = item.get("alias")
                matches = directory_conn.execute(
                    "SELECT name, alias, birth_year, notes, inner_circle "
                    "FROM directory_people WHERE name = ? OR alias = ?",
                    (item["name"], alias)).fetchall()
                if matches:
                    existing = matches[0]
                    # После обрыва между коммитами повтор достраивает проекцию
                    # той же записи. Совпадение только имени или псевдонима
                    # недостаточно для переноса зависимых решений.
                    if (len(matches) != 1 or existing["name"] != item["name"]
                            or (alias is not None and existing["alias"] != alias)
                            or any(existing[key] != item.get(key)
                                   for key in ("birth_year", "notes"))
                            or bool(existing["inner_circle"]) != bool(item.get("inner_circle"))):
                        result.ambiguous.append(
                            {**item, "why": f"имя или псевдоним {alias} занят другой записью"})
                        ambiguous_people.add(item["name"])
                        count(result.skipped, kind)
                        continue
                else:
                    add_person(directory_conn, item["name"], alias=alias,
                               birth_year=item.get("birth_year"),
                               notes=item.get("notes"),
                               inner_circle=bool(item.get("inner_circle")))
                count(result.applied, kind)

        # Люди попадают в архив проекцией справочника: идентификаторы там его, и
        # присвоения обязаны ссылаться на них, а не на свои.
        if result.applied.get(KIND_PERSON):
            project(directory_conn, conn)
            people_ids = {row["name"]: int(row["id"]) for row in
                          conn.execute("SELECT id, name FROM people")}

        # UTC, как у остальных писателей `face_assignments` (`faces/people.py`):
        # местное наивное время клало перенесённые решения в другую шкалу, и
        # порядок по `created_at` смещался на пояс (ревью 2026-10-26).
        now = utcnow()
        for item in found.items:
            kind = item.get("kind")
            # Не новые записи уже посчитаны пропущенными в первом проходе:
            # второй счёт удваивал `skipped` присвоений (ревью 2026-10-03).
            if kind != KIND_ASSIGNMENT or KIND_ASSIGNMENT not in wanted \
                    or item["state"] != NEW:
                continue
            media_id = item["target_media"]
            name = item.get("person")
            # У `not-in-directory` человека нет вовсе, и это не «человека здесь
            # нет», а само решение. База различает их так же: `person_id` NULL,
            # `person_key` ноль.
            nobody = item.get("status") == "not-in-directory"
            person_id = None if nobody else people_ids.get(name)
            why = None
            if nobody and name:
                why = ("решение «не из справочника» названо человеком "
                       f"«{name}» — пакет противоречит сам себе")
            elif name in ambiguous_people:
                why = f"человек «{name}» требует согласования со справочником"
            elif not nobody and person_id is None:
                why = f"человека «{name}» здесь нет"
            if why is not None:
                result.ambiguous.append({**item, "why": why})
                count(result.skipped, kind)
                continue
            face_id = _verify_copy(conn, archive_root, media_id, item) if item.get("verify_media") else None
            conn.execute(
                "INSERT INTO face_assignments (media_id, geom_key, person_id, "
                "person_key, status, source, validation_hold, author, created_at, updated_at, face_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (media_id, item.get("geom_key"), person_id, person_id or 0,
                 item.get("status"), SOURCE, int(is_held(conn, media_id)), author, now, now, face_id))
            count(result.applied, kind)

        if dry_run:
            conn.rollback()
            directory_conn.rollback()
        else:
            # Справочник фиксируется первым: обрыв между двумя commit оставляет
            # человека без присвоений, а не присвоение без человека.
            directory_conn.commit()
            conn.commit()
    except BaseException:
        # Именно `BaseException`, как в остальных пишущих блоках проекта: Ctrl+C
        # посреди импорта проходил мимо отката, и обе транзакции оставались
        # открытыми вместе с замками записи (ревью 2026-10-26).
        conn.rollback()
        directory_conn.rollback()
        raise
    return result


def _verify_copy(conn, archive_root, media_id: int, item: dict) -> int | None:
    from .faces import identity  # noqa: PLC0415

    box = identity.box_of_key(item.get("geom_key") or "")
    if archive_root is None or box is None or identity.geom_key(*box) != item["geom_key"]:
        raise BundleError("Невозможно проверить архив и рамку выбранной копии")
    row = conn.execute("SELECT rel_path, size FROM media_files WHERE id = ?", (media_id,)).fetchone()
    try:
        digest, size, _, _ = archivegate.Gate(archive_root).digest(row["rel_path"])
    except (OSError, ValueError, archivegate.UnsafePath) as exc:
        raise BundleError(f"Не удалось проверить выбранный кадр {media_id}: {exc}") from exc
    if digest != item["sha256"] or size != row["size"]:
        raise BundleError(f"Содержимое выбранного кадра {media_id} изменилось")
    detections = [dict(row) for row in conn.execute(
        "SELECT id, bbox_x, bbox_y, bbox_w, bbox_h FROM face_detections WHERE media_id = ?",
        (media_id,))]
    fields = ("bbox_x", "bbox_y", "bbox_w", "bbox_h")
    for detection in detections:
        detection["geom_key"] = identity.geom_key(*(detection[name] for name in fields))
    anchor = {"id": 0, "geom_key": item["geom_key"], **dict(zip(fields, box))}
    linked = identity.relink([anchor], detections).get(0)
    if linked is None:
        return None
    existing = conn.execute(
        "SELECT a.status, p.name FROM face_assignments a LEFT JOIN people p ON p.id = a.person_id "
        "WHERE a.media_id = ? AND a.face_id = ?", (media_id, linked))
    for decision in existing:
        if (decision["status"] != item["status"] and decision["name"] == item.get("person")) or (
                decision["status"] in EXCLUSIVE_STATUSES and item["status"] in EXCLUSIVE_STATUSES
                and decision["name"] != item.get("person")):
            raise BundleError(f"Рамку выбранного кадра {media_id} занимает другое решение")
    return linked


def candidate_copies(conn, media_ids: list[int]) -> list[dict]:
    copies = []
    for media_id in media_ids:
        row = conn.execute("SELECT id, rel_path FROM media_files WHERE id = ?", (media_id,)).fetchone()
        if row is None:
            continue
        decisions = [dict(item) for item in conn.execute(
            "SELECT a.geom_key, a.status, p.name FROM face_assignments a "
            "LEFT JOIN people p ON p.id = a.person_id WHERE a.media_id = ? "
            f"AND a.status IN ({MANUAL_STATUSES_SQL}) ORDER BY a.geom_key, p.name", (media_id,))]
        copies.append({**dict(row), "decisions": decisions})
    return copies
