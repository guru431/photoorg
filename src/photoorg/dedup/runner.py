"""Оркестрация поиска дубликатов: чтение содержимого, группировка, экспорт.

Две фазы с разной ценой, и это различие принципиально:

* **exact** читает полностью только файлы-кандидаты — те, у кого совпал дешёвый
  ключ (размер и края). На архиве в 47 тысяч файлов это десятки файлов, а не
  59 ГБ (раздел 9.2 плана);
* **near** требует перцептивного хеша, а он невычислим без пикселей, поэтому
  включается явным флагом и означает полный проход по архиву (31 минута по
  замеру на 47 814 файлах). Хеш сохраняется в `media_files`, поэтому повторный
  запуск и этап 3 читают только то, чего ещё нет.

Полная контрольная сумма считается попутно с этим первым полным чтением — ради
неё отдельный проход по сети не делается.
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .. import __version__, db, dependencies, errors as err, fileops
from .. import logging as applog
from ..config import Config
from ..media.decode import MemoryBudgetExceeded
from ..scanner import Walker
from ..scanner.content import (ChangedDuringRead, FULL_HASH_ALGO,
                               MAX_IN_MEMORY_BYTES, full_hash, read_all)
from ..scanner.runner import record_error, utcnow
from . import groups as gr
from . import phash

STAGE = "dups"
BLOCK_SIZE = 400

# Файл читается в память целиком: одно сетевое чтение даёт и контрольную сумму,
# и перцептивный хеш. Предел общий (`scanner.content`) — файл сверх него
# получает только контрольную сумму, потоковым чтением, без перцептивного хеша.

log = applog.get("dups")


@dataclass
class DedupCounters:
    hashed_candidates: int = 0
    signatures: int = 0
    flat: int = 0
    oversized: int = 0
    errors: int = 0
    exact_groups: int = 0
    exact_files: int = 0
    near_groups: int = 0
    near_files: int = 0
    hardlinks_collapsed: int = 0
    reclaimable_bytes: int = 0
    seconds: float = 0.0
    # Групп по классу: копия / серия / разные кадры / дата недостоверна.
    by_class: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        plain = {name: value for name, value in self.__dict__.items()
                 if name != "by_class"}
        plain.update({f"near_{name}": count for name, count in self.by_class.items()})
        return plain


@dataclass
class DedupResult:
    run_id: int
    status: str
    counters: DedupCounters
    near: bool
    near_distance: int


# --- выборки ----------------------------------------------------------------

CANDIDATE_QUERY = """
SELECT f.id, f.rel_path, f.file_identity, f.size, f.quick_key, f.content_hash,
       f.phash, ed.effective_at AS datetime_original, ed.confidence AS datetime_confidence,
       COALESCE(m.width, 0) * COALESCE(m.height, 0) AS pixels,
       COALESCE((m.camera_make IS NOT NULL) + (m.camera_model IS NOT NULL)
                + (m.lens IS NOT NULL) + (m.iso IS NOT NULL)
                + (m.exposure_time IS NOT NULL) + (m.f_number IS NOT NULL)
                + (m.focal_length IS NOT NULL) + (m.datetime_original IS NOT NULL)
                + (m.orientation IS NOT NULL) + (m.gps_latitude IS NOT NULL), 0)
       AS exif_fields
FROM media_files f
LEFT JOIN media_metadata m ON m.media_id = f.id
JOIN media_effective_dates ed ON ed.media_id = f.id
WHERE f.state = 'indexed'
"""


# `override` — ручная коррекция даты. Она достовернее любой записи камеры, и
# отбор по сырому `datetime_original` раньше её просто не видел: дубликаты
# сравнивались по дате, которую человек уже исправил.
TRUSTED_DATE_CONFIDENCE = ("high", "medium", "override")


def _candidate(row) -> gr.Candidate:
    trusted = row["datetime_confidence"] in TRUSTED_DATE_CONFIDENCE
    return gr.Candidate(
        media_id=row["id"], rel_path=row["rel_path"], identity=row["file_identity"],
        pixels=row["pixels"] or 0, exif_fields=row["exif_fields"] or 0,
        phash=row["phash"], size=row["size"] or 0, content_hash=row["content_hash"],
        taken_at=row["datetime_original"] if trusted else None,
    )


def open_run(conn, *, near: bool, near_distance: int) -> int:
    # Прогон, оборванный вместе с процессом, остаётся в статусе `running`
    # навсегда — записать конец было некому. Писатель в базе один (lock-файл),
    # поэтому чужого работающего прогона тут быть не может: всё, что ещё числится
    # запущенным, на самом деле мертво.
    conn.execute(
        "UPDATE analysis_runs SET status = 'interrupted', finished_at = ? "
        "WHERE stage = ? AND status = 'running'", (utcnow(), STAGE))

    params = json.dumps({"near": near, "near_distance": near_distance,
                         "phash_algo": phash.PHASH_ALGO}, ensure_ascii=False)
    cursor = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, params_json, started_at, status) "
        "VALUES (?, ?, ?, ?, 'running')",
        (STAGE, __version__, params, utcnow()),
    )
    return int(cursor.lastrowid)


# --- чтение содержимого -----------------------------------------------------

@dataclass(frozen=True)
class Signature:
    content_hash: str
    phash: str | None


def read_signature(path: str, size: int) -> Signature:
    """Контрольная сумма и перцептивный хеш за одно чтение файла."""
    if size > MAX_IN_MEMORY_BYTES:
        digest, _, _ = full_hash(path)
        return Signature(content_hash=digest, phash=None)

    try:
        data = read_all(path)
    except MemoryBudgetExceeded:
        # Размер из индекса устарел — файл вырос после скана. `read_all` теперь
        # сам держит предел памяти (FINDINGS, 2026-09-26), и такой файл уходил
        # в ошибки, хотя сумму ему можно посчитать потоком, как крупному.
        digest, _, _ = full_hash(path)
        return Signature(content_hash=digest, phash=None)
    return Signature(content_hash=hashlib.sha256(data).hexdigest(),
                     phash=phash.hash_bytes(data))


def _read_block(walker: Walker, pool: ThreadPoolExecutor, block, *, with_phash: bool):
    def work(item):
        media_id, rel_path, size = item
        try:
            if with_phash:
                return media_id, rel_path, read_signature(walker.absolute(rel_path), size)
            digest, _, _ = full_hash(walker.absolute(rel_path))
            return media_id, rel_path, Signature(content_hash=digest, phash=None)
        except Exception as exc:  # noqa: BLE001 — ошибка одного файла не рушит блок
            return media_id, rel_path, exc

    return list(pool.map(work, block))


class Deduplicator:
    def __init__(self, config: Config, conn, *, progress=None) -> None:
        self.config = config
        self.conn = conn
        self.progress = progress
        self.counters = DedupCounters()
        self.walker = Walker(config.archive.path)

    # -- вычисление признаков ------------------------------------------------

    def _compute(self, run_id: int, items, *, with_phash: bool) -> None:
        """Читает файлы и сохраняет признаки блоками."""
        if not items:
            return

        total = len(items)
        done = 0
        with ThreadPoolExecutor(max_workers=self.config.processing.io_workers) as pool:
            for start in range(0, total, BLOCK_SIZE):
                block = items[start:start + BLOCK_SIZE]
                results = _read_block(self.walker, pool, block, with_phash=with_phash)
                self._write_signatures(run_id, results, with_phash=with_phash)
                done += len(block)
                if self.progress:
                    self.progress(done, total)

    def _write_signatures(self, run_id: int, results, *, with_phash: bool) -> None:
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            for media_id, rel_path, outcome in results:
                if isinstance(outcome, Exception):
                    classified = (err.Classified(err.CHANGED_DURING_READ, True, None,
                                                 str(outcome))
                                  if isinstance(outcome, ChangedDuringRead)
                                  else err.classify(outcome))
                    record_error(conn, media_id=media_id, run_id=None,
                                 rel_path=rel_path, stage=STAGE, classified=classified)
                    self.counters.errors += 1
                    continue

                if with_phash:
                    # phash_algo проставляется и у кадра без содержательного
                    # хеша: иначе однотонный кадр перечитывался бы при каждом
                    # запуске.
                    conn.execute(
                        "UPDATE media_files SET content_hash = ?, content_hash_algo = ?, "
                        "content_hash_at = ?, phash = ?, phash_algo = ? WHERE id = ?",
                        (outcome.content_hash, FULL_HASH_ALGO, utcnow(), outcome.phash,
                         phash.PHASH_ALGO, media_id),
                    )
                    self.counters.signatures += 1
                    if outcome.phash is None:
                        self.counters.flat += 1
                else:
                    conn.execute(
                        "UPDATE media_files SET content_hash = ?, content_hash_algo = ?, "
                        "content_hash_at = ? WHERE id = ?",
                        (outcome.content_hash, FULL_HASH_ALGO, utcnow(), media_id),
                    )
                    self.counters.hashed_candidates += 1
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    # -- фазы ----------------------------------------------------------------

    def exact_phase(self, run_id: int) -> list[gr.Group]:
        """Точные дубликаты: полное чтение только у файлов с совпавшим ключом."""
        conn = self.conn
        pending = list(conn.execute(
            "SELECT id, rel_path, size FROM media_files WHERE state = 'indexed' "
            "AND content_hash IS NULL AND quick_key IN ("
            "  SELECT quick_key FROM media_files WHERE state = 'indexed' "
            "  AND quick_key IS NOT NULL GROUP BY quick_key HAVING COUNT(*) > 1)"
            " ORDER BY id"
        ))
        applog.event(log, logging.INFO, "exact candidates", files=len(pending))
        self._compute(run_id, [(row["id"], row["rel_path"], row["size"])
                               for row in pending], with_phash=False)

        buckets: dict[str, list[gr.Candidate]] = {}
        for row in conn.execute(CANDIDATE_QUERY + " AND f.content_hash IS NOT NULL"):
            buckets.setdefault(row["content_hash"], []).append(_candidate(row))

        result = []
        for content_hash, members in buckets.items():
            if len(members) < 2:
                continue
            group = gr.make_group(gr.KIND_EXACT, content_hash, members)
            if group is not None:
                result.append(group)
        return result

    def near_phase(self, run_id: int, exact: list[gr.Group], *,
                   distance: int, restart: bool) -> list[gr.Group]:
        """Близкие копии: перцептивный хеш всего архива, затем поиск пар."""
        conn = self.conn
        condition = "" if restart else " AND phash_algo IS NULL"
        pending = list(conn.execute(
            "SELECT id, rel_path, size FROM media_files WHERE state = 'indexed'"
            + condition + " ORDER BY id"
        ))
        applog.event(log, logging.INFO, "signatures to compute", files=len(pending))
        self._compute(run_id, [(row["id"], row["rel_path"], row["size"])
                               for row in pending], with_phash=True)

        # Из каждой точной группы в поиск близких копий идёт только
        # предпочтительный файл: иначе точные дубликаты вернулись бы ещё раз, уже
        # как near-группа, и обе проверки этапа 2б противоречили бы друг другу.
        redundant = {member.media_id for group in exact for member in group.members
                     if member.media_id != group.preferred.media_id}

        candidates = [_candidate(row) for row
                      in conn.execute(CANDIDATE_QUERY + " AND f.phash IS NOT NULL")
                      if row["id"] not in redundant]
        if len(candidates) < 2:
            return []

        pairs = phash.near_pairs([item.phash for item in candidates], distance)

        result = []
        for found, component in gr.components_by_class(candidates, pairs):
            members = [candidates[index] for index in component]
            group = gr.make_group(gr.KIND_NEAR, members[0].phash, members, found)
            if group is not None:
                result.append(group)
                self.counters.by_class[found] = \
                    self.counters.by_class.get(found, 0) + 1
        return result

    # -- запись --------------------------------------------------------------

    def store(self, run_id: int, kind: str, found: list[gr.Group]) -> None:
        """Заменяет прежние группы этого типа: группы — производный результат."""
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "DELETE FROM duplicate_members WHERE group_id IN "
                "(SELECT id FROM duplicate_groups WHERE kind = ?)", (kind,))
            conn.execute("DELETE FROM duplicate_groups WHERE kind = ?", (kind,))

            for group in found:
                cursor = conn.execute(
                    "INSERT INTO duplicate_groups (analysis_run_id, kind, signature, "
                    "member_count, preferred_media_id, preferred_reason, "
                    "hardlinks_collapsed, group_class, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (run_id, kind, group.signature, len(group.members),
                     group.preferred.media_id, group.reason,
                     group.hardlinks_collapsed, group.group_class, utcnow()),
                )
                group_id = int(cursor.lastrowid)
                conn.executemany(
                    "INSERT INTO duplicate_members (group_id, media_id, distance) "
                    "VALUES (?,?,?)",
                    [(group_id, member.media_id, group.distances.get(member.media_id, 0))
                     for member in group.members],
                )

                self.counters.hardlinks_collapsed += group.hardlinks_collapsed
                # Освободить можно всё, кроме предпочтительной копии — но только
                # в группах настоящих копий. Серия — это разные кадры, и считать
                # их «освобождаемым местом» значит обещать то, чего нет.
                if group.group_class == gr.CLASS_COPY:
                    self.counters.reclaimable_bytes += sum(
                        member.size for member in group.members
                        if member.media_id != group.preferred.media_id)
            conn.commit()
        except BaseException:
            # Не `Exception`: Ctrl+C посреди замены шёл мимо отката, и `finally`
            # в `run()` коммитил вместе со статусом прогона прежние группы
            # удалёнными, а новые — записанными до места обрыва. По группам
            # корзина решает, не уходит ли в неё последняя копия
            # (`trash.problems`), и для недописанных групп этот отказ молча
            # исчезал до следующего полного прогона.
            conn.rollback()
            raise

    # -- основной проход -----------------------------------------------------

    def run(self, *, near: bool, near_distance: int, restart: bool) -> DedupResult:
        started = time.perf_counter()
        conn = self.conn
        run_id = open_run(conn, near=near, near_distance=near_distance)
        conn.commit()
        applog.event(log, logging.INFO, "dups started", run_id=run_id, near=near,
                     near_distance=near_distance)

        status = "completed"
        try:
            exact = self.exact_phase(run_id)
            self.store(run_id, gr.KIND_EXACT, exact)
            self.counters.exact_groups = len(exact)
            self.counters.exact_files = sum(len(group.members) for group in exact)

            if near:
                found = self.near_phase(run_id, exact, distance=near_distance,
                                        restart=restart)
                self.store(run_id, gr.KIND_NEAR, found)
                self.counters.near_groups = len(found)
                self.counters.near_files = sum(len(group.members) for group in found)
            # Класс группы зависит от действующей даты: копия отличается от
            # соседнего кадра съёмки именно ей. Отметка реестра (раздел 12.2)
            # запоминает, при каких датах группы посчитаны.
            dependencies.stamp(conn, "duplicates", run_id=run_id)
            conn.commit()
        except KeyboardInterrupt:
            status = "interrupted"
            raise
        except Exception:
            status = "failed"
            raise
        finally:
            self.counters.seconds = round(time.perf_counter() - started, 1)
            conn.execute(
                "UPDATE analysis_runs SET status = ?, finished_at = ? WHERE id = ?",
                (status, utcnow(), run_id))
            conn.commit()
            db.checkpoint(conn)

        applog.event(log, logging.INFO, "dups finished", run_id=run_id, status=status,
                     **self.counters.as_dict())
        return DedupResult(run_id=run_id, status=status, counters=self.counters,
                           near=near, near_distance=near_distance)


def scan(config: Config, conn, *, near: bool = False,
         near_distance: int = gr.DEFAULT_NEAR_DISTANCE, restart: bool = False,
         progress=None) -> DedupResult:
    return Deduplicator(config, conn, progress=progress).run(
        near=near, near_distance=near_distance, restart=restart)


# --- вывод ------------------------------------------------------------------

GROUP_QUERY = """
SELECT g.id, g.kind, g.member_count, g.preferred_media_id, g.preferred_reason,
       g.hardlinks_collapsed, g.signature, g.group_class
FROM duplicate_groups g
WHERE (? IS NULL OR g.kind = ?) AND (? IS NULL OR g.group_class = ?)
ORDER BY g.member_count DESC, g.id
"""

MEMBER_QUERY = """
SELECT d.group_id, d.media_id, d.distance, f.rel_path, f.size, f.content_hash,
       m.width, m.height, m.datetime_original
FROM duplicate_members d
JOIN media_files f ON f.id = d.media_id
LEFT JOIN media_metadata m ON m.media_id = d.media_id
WHERE d.group_id IN ({group_ids})
ORDER BY d.group_id, d.media_id
"""


def list_groups(conn, *, kind: str | None = None, group_class: str | None = None,
                limit: int | None = None) -> list[dict]:
    params = (kind, kind, group_class, group_class)
    if limit is not None and limit >= 0:
        rows = list(conn.execute(GROUP_QUERY + " LIMIT ?", (*params, limit)))
    else:
        rows = list(conn.execute(GROUP_QUERY, params))
    if limit is not None and limit < 0:
        rows = rows[:limit]
    members_by_group = {row["id"]: [] for row in rows}
    ids = list(members_by_group)
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]
        query = MEMBER_QUERY.format(group_ids=",".join("?" for _ in batch))
        for member in conn.execute(query, batch):
            item = dict(member)
            members_by_group[item.pop("group_id")].append(item)
    result = []
    for row in rows:
        members = members_by_group[row["id"]]
        # Копия, которую предлагается оставить, идёт в группе первой: по этому
        # списку человек удаляет файлы, и «оставить» должно быть видно сразу.
        members.sort(key=lambda member: member["media_id"] != row["preferred_media_id"])
        item = dict(row)
        item["members"] = members
        result.append(item)
    return result


#: Колонки выгрузки и её же признак: по этой строке приложение узнаёт свой
#: прежний `duplicates.csv`, когда путь назван человеком (`--output`).
DUPLICATES_COLUMNS = [
    "group_id", "kind", "class", "keep", "distance", "media_id",
    "rel_path", "size", "width", "height", "datetime_original",
    "content_hash", "preferred_reason"]
DUPLICATES_MARKER = ";".join(DUPLICATES_COLUMNS)


def export_csv(config: Config, conn, path: Path | None = None) -> Path:
    """`duplicates.csv` — материальный результат этапа (раздел 1.1 плана).

    Пишется через временный файл: по этому списку человек удаляет фотографии, и
    оборванная запись, потерявшая строку «оставить», стоила бы ему оригинала.
    Файл содержит реальные пути и в Git не попадает — он лежит в `data/exports`.

    Колонка `class` обязательна к чтению: удалять можно только строки класса
    «копия». «Серия» — это разные кадры, снятые подряд; их отбирают на этапе 4a
    по резкости, а не по перцептивному хешу.
    """
    target = Path(path) if path else Path(config.storage.exports) / "duplicates.csv"

    with fileops.publishing(target, encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(DUPLICATES_COLUMNS)
        # Копии идут первыми: по ним и работают, остальные классы — справочно.
        order = {name: index for index, name in enumerate(gr.CLASS_ORDER)}
        for group in sorted(list_groups(conn),
                            key=lambda item: order.get(item["group_class"], len(order))):
            for member in group["members"]:
                keep = member["media_id"] == group["preferred_media_id"]
                writer.writerow([
                    group["id"], group["kind"],
                    gr.CLASS_TITLES.get(group["group_class"], group["group_class"]),
                    "keep" if keep else "duplicate",
                    member["distance"], member["media_id"],
                    fileops.spreadsheet_text(member["rel_path"]),
                    member["size"], member["width"] or "", member["height"] or "",
                    member["datetime_original"] or "", member["content_hash"] or "",
                    group["preferred_reason"] if keep else "",
                ])
    return target


def write_report(config: Config, conn, result: DedupResult) -> Path:
    counters = result.counters
    totals = list(conn.execute(
        "SELECT kind, COUNT(*) AS groups, SUM(member_count) AS files "
        "FROM duplicate_groups GROUP BY kind ORDER BY kind"))
    largest = list_groups(conn, limit=15)

    lines = [
        f"# Дубликаты, прогон #{result.run_id} — "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        f"Источник: `{config.archive.path}`  ",
        f"Статус: **{result.status}**, длительность {counters.seconds} с  ",
        f"Близкие копии: {'да' if result.near else 'нет'}"
        + (f", порог {result.near_distance} бит" if result.near else ""),
        "",
        "## Счётчики",
        "",
        "| Величина | Значение |",
        "|---|---|",
    ]
    lines += [f"| {name} | {value} |" for name, value in counters.as_dict().items()]

    lines += ["", "## Группы", "", "| Тип | Групп | Файлов |", "|---|---|---|"]
    lines += [f"| {row['kind']} | {row['groups']} | {row['files']} |" for row in totals]

    by_class = list(conn.execute(
        "SELECT group_class, COUNT(*) AS groups, SUM(member_count) AS files "
        "FROM duplicate_groups WHERE kind = 'near' GROUP BY group_class"))
    if by_class:
        order = {name: index for index, name in enumerate(gr.CLASS_ORDER)}
        by_class.sort(key=lambda row: order.get(row["group_class"], 99))
        lines += ["", "### Близкие группы по классу", "",
                  "| Класс | Групп | Файлов |", "|---|---|---|"]
        lines += [f"| {gr.CLASS_TITLES.get(row['group_class'], row['group_class'])} "
                  f"| {row['groups']} | {row['files']} |" for row in by_class]
        lines += ["", "Удалять можно только класс «копия». «Серия» — разные кадры, "
                      "снятые подряд: их отбирают на этапе 4a по резкости. "
                      "«Дата недостоверна» — время съёмки выведено из имени папки "
                      "и о кадре не говорит ничего, нужен просмотр глазами.", ""]

    lines += ["", f"Освободится при удалении лишних копий: "
                  f"**{counters.reclaimable_bytes / 1024 / 1024:.1f} МБ** "
                  "(только класс «копия»). "
                  "Удаление выполняет человек — приложение только считает.", ""]

    lines += ["## Самые крупные группы", ""]
    for group in largest:
        lines.append(f"### Группа {group['id']} ({group['kind']}, "
                     f"{gr.CLASS_TITLES.get(group['group_class'], group['group_class'])}, "
                     f"{group['member_count']} файлов)")
        lines.append("")
        for member in group["members"]:
            mark = "оставить" if member["media_id"] == group["preferred_media_id"] \
                else f"дубликат, {member['distance']} бит"
            lines.append(f"- `{member['rel_path']}` — {mark}")
        lines.append("")

    lines += ["---", "", "Отчёт содержит реальные пути и в Git не попадает."]

    path = Path(config.storage.reports) / f"dups-{result.run_id:04d}.md"
    fileops.publish_text(path, "\n".join(lines) + "\n")
    return path
