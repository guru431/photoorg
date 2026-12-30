r"""Корзина: удаление файлов из архива, которое можно отменить.

Решением пользователя 2026-08-04 приложение перестало быть строго читающим
(`PLAN-dashboard.md`, раздел 8.1). Обставлено это тем же, чем было обставлено
единственное прежнее исключение — запись координат: снимок SHA-256, проверка
непосредственно перед действием, журнал и явное подтверждение человека.

Четыре вещи, каждая из которых существует из-за конкретного риска.

* **Корзина на томе архива.** `os.replace` в пределах тома — переименование за
  миллисекунды; между томами он не работает вовсе. Отказ вместо копирования
  проверяется ещё в `config.validate()`, здесь — повторно и по факту.

* **Манифест на диске рядом с файлами.** `manifest.jsonl` содержит всё, что
  нужно для возврата: относительный путь, размер, сумму и время. База может быть
  потеряна, повреждена или уничтожена `privacy wipe`; файлы в корзине при этом
  остаются, и вернуть их обязано быть возможно без неё.

* **Повторная проверка суммы перед переносом.** Архив под управлением Syncthing
  и Resilio. Между тем, как человек отметил кадр, и тем, как файл двинулся,
  реплика могла его подменить. Изменившийся файл не переносится: удалить не тот
  файл хуже, чем не удалить ничего.

* **Опасность, которую надо назвать вслух.** Перенос наружу выглядит для обоих
  синхронизаторов как удаление и разойдётся по всем репликам за минуты.
  Версионирование на 2026-07-30 не подтверждено — оба каталога версий были
  пусты. Поэтому `doctor` проверяет версионирование, диалог подтверждения
  говорит именно это, а не общее «вы уверены?», и остаточный риск остаётся
  высоким. Это цена принятого решения, а не недосмотр.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import archivegate, fileops, paths, significance
from .db import utcnow
from .review import AUTHOR, ReviewError, audit

# Состояния кадра из `scanner.runner`. Здесь они строками, а не импортом: модуль
# сканера тянет за собой ExifTool и метаданные, а корзине нужны два слова.
STATE_INDEXED = "indexed"
STATE_DELETED = "deleted"

MANIFEST_NAME = "manifest.jsonl"
FILES_DIR = "files"

# Идентификатор пакета приходит из формы и попадает не только в SQL-параметр, но
# и в путь каталога. Проверяется формой, а не доверием к тому, что перед этим он
# нашёлся в базе: путь строится в нескольких местах, и порядок проверок в них
# менять никому нельзя незаметно.
BATCH_ID = re.compile(r"^[0-9a-f]{32}$")

#: Откуда пришло решение. Значение попадает в журнал и в отчёт: «удалено 300
#: файлов» без причины через год не объясняется ничем.
REASONS = ("manual", "duplicates", "series", "blur", "insignificant")

STATUS_MOVED = "moved"
STATUS_RESTORED = "restored"
STATUS_PURGED = "purged"
STATUS_CHANGED = "changed-before-delete"
STATUS_MISSING = "missing"
STATUS_FAILED = "failed"
PLAN_MATCHES = "SHA-256 совпадает"
PLAN_DEST_FREE = "свободно"

#: Состояния, при которых пакет закрывать нельзя. `moved` — файл ещё в корзине,
#: и это очевидно; `failed` — операция над файлом не удалась, и что с ним теперь,
#: знает только человек. Пока эти состояния не различались, завершённость
#: считалась по выборке `moved`, и остаточная строка `failed` не мешала пакету
#: получить `restored_at` или `purged_at` — то есть исчезнуть из списков ровно
#: тогда, когда на него и надо было смотреть.
OPEN_STATUSES = (STATUS_MOVED, STATUS_FAILED)


class TrashError(ReviewError):
    """Операция с корзиной невозможна. Частичного выполнения не бывает."""


@dataclass
class Outcome:
    """Итог одного файла: что с ним стало и почему."""
    media_id: int | None
    rel_path: str
    status: str
    detail: str | None = None
    size: int = 0
    sha256: str = ""
    trash_path: str = ""
    mtime_ns: int = 0


@dataclass
class BatchResult:
    batch_id: str
    root: str
    reason: str
    requested: int = 0
    items: list = field(default_factory=list)

    @property
    def moved(self) -> list:
        return [item for item in self.items if item.status == STATUS_MOVED]

    @property
    def skipped(self) -> list:
        return [item for item in self.items if item.status != STATUS_MOVED]

    @property
    def bytes(self) -> int:
        return sum(item.size for item in self.moved)


@dataclass
class RestoreResult:
    batch_id: str
    restored: list = field(default_factory=list)
    failed: list = field(default_factory=list)
    #: Элементы пакета, не пришедшие в успешное терминальное состояние, — по
    #: всему пакету, а не по выборке этого запуска. Пока пакет их держит,
    #: `restored_at` ему не ставится.
    unresolved: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not (self.failed or self.unresolved)


@dataclass
class PurgeResult:
    batches: list = field(default_factory=list)
    purged: int = 0
    bytes: int = 0
    failed: list = field(default_factory=list)
    #: То же, что у возврата, по каждому затронутому пакету: `batch_id` → список
    #: незакрытых элементов.
    unresolved: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not (self.failed or self.unresolved)


@dataclass(frozen=True)
class RestorePlanItem:
    rel_path: str
    source: str
    destination: str
    verification: str
    destination_status: str

    @property
    def ready(self) -> bool:
        return self.verification == PLAN_MATCHES and self.destination_status == PLAN_DEST_FREE


# --- расположение -----------------------------------------------------------

def root_for(config) -> Path:
    """Каталог корзины этого архива. Отсутствие настройки — отказ, а не удаление мимо."""
    if not config.trash.enabled:
        raise TrashError(
            "Корзина не настроена: в config.toml нет [trash].path. Удаления без "
            "корзины в приложении не существует — добавьте путь на том же томе, "
            "что и архив, и повторите.")
    return Path(config.trash.path) / config.archive_id


def batch_root(config, batch_id: str) -> Path:
    if not BATCH_ID.fullmatch(batch_id or ""):
        raise TrashError(f"Неверный идентификатор пакета: {batch_id!r}")
    return root_for(config) / batch_id


def _require_same_volume(config) -> None:
    """Проверка тома по факту, а не только при загрузке конфигурации.

    `config.validate()` проверяет её при запуске, но шара могла быть
    перемонтирована на другой хост между запуском сервера и удалением: имена
    `\\\\fileserver\\dd$` и `\\\\debian\\dd$` различаются только хостом.
    """
    if not fileops.same_volume(config.archive.path, config.trash.path):
        raise TrashError(
            f"Корзина {config.trash.path} сейчас не на том же томе, что архив "
            f"{config.archive.path}. Перенос стал бы копированием по сети — "
            "это отказ, а не повод копировать.")


# --- защиты -----------------------------------------------------------------

SELECTED_QUERY = """
SELECT f.id, f.rel_path, f.size, f.mtime_ns, f.state, f.content_hash,
       f.content_hash_algo
FROM media_files f
WHERE f.id IN ({placeholders})
"""


def _rows_for(conn, media_ids: list[int], *, preview: bool = False) -> list[dict]:
    placeholders = ",".join("?" * len(media_ids))
    rows = {row["id"]: dict(row) for row in conn.execute(
        SELECTED_QUERY.format(placeholders=placeholders), media_ids)}
    missing = [value for value in media_ids if value not in rows]
    if preview:
        return [rows.get(value) or {"id": value, "rel_path": f"кадр {value}", "state": None}
                for value in media_ids]
    if missing:
        raise TrashError(
            f"В индексе нет кадров: {', '.join(str(v) for v in missing[:10])}. "
            "Удаление идёт по индексу — файл, о котором приложение не знает, оно "
            "не трогает.")
    already = [row["rel_path"] for row in rows.values()
               if row["state"] == STATE_DELETED]
    if already:
        raise TrashError(
            f"{len(already)} из {len(media_ids)} кадров уже помечены удалёнными "
            f"(например, {already[0]}). Проверьте корзину: возможно, они лежат в "
            "другом пакете.")
    return [rows[value] for value in media_ids]


GROUP_MEMBERS_QUERY = """
SELECT m.group_id, m.media_id, g.kind, g.group_class, g.preferred_media_id
FROM duplicate_members m
JOIN duplicate_groups g ON g.id = m.group_id
JOIN media_files f ON f.id = m.media_id
WHERE f.state != 'deleted'
  AND m.group_id IN (SELECT group_id FROM duplicate_members
                     WHERE media_id IN ({placeholders}))
"""

SERIES_QUERY = """
SELECT s.id, s.best_media_id, s.best_source, s.member_count
FROM series s
WHERE s.best_media_id IN ({placeholders})
"""


#: Код препятствия и то, чем оно снимается. `emptied` не снимается ничем:
#: остальные два описывают выбор, который человек вправе переопределить, а этот
#: — потерю содержимого группы целиком, то есть не выбор, а промах.
WAIVER_LARGE = "large"
WAIVER_PREFERRED = "preferred"


@dataclass
class Problem:
    """Препятствие к удалению: код, текст для человека и чем оно снимается."""
    code: str
    text: str
    waiver: str | None = None

    @property
    def blocking(self) -> bool:
        return self.waiver is None


def problems(conn, media_ids: list[int], *, batch_max: int) -> list[Problem]:
    """Всё, что мешает удалить этот набор. Ничего не решает и не отказывает.

    Список, а не первое встреченное препятствие: человек, снимающий их по
    одному через повторные отказы, каждый раз видит только часть картины и
    соглашается вслепую.
    """
    found: list[Problem] = []
    if len(media_ids) > batch_max:
        found.append(Problem(
            "batch-max",
            f"В пакете {len(media_ids)} файлов при пределе {batch_max}. Большой "
            "пакет разойдётся по репликам синхронизации за минуты, и отменять "
            "придётся столько же файлов.", WAIVER_LARGE))

    placeholders = ",".join("?" * len(media_ids))
    chosen = set(media_ids)

    remaining: dict[int, int] = {}
    preferred: list[int] = []
    for row in conn.execute(
            GROUP_MEMBERS_QUERY.format(placeholders=placeholders), media_ids):
        group_id = row["group_id"]
        remaining.setdefault(group_id, 0)
        if row["media_id"] not in chosen:
            remaining[group_id] += 1
        elif row["preferred_media_id"] == row["media_id"]:
            preferred.append(row["media_id"])

    emptied = sorted(group for group, left in remaining.items() if left == 0)
    if emptied:
        found.append(Problem(
            "emptied-group",
            f"Группы копий {', '.join(str(v) for v in emptied[:10])} остались бы "
            "пустыми: выбраны все их файлы. Смысл группы — оставить одну копию, "
            "а не потерять содержимое целиком. Снимите отметку хотя бы с одного "
            "файла каждой такой группы."))

    if preferred:
        found.append(Problem(
            "preferred",
            f"Среди выбранных {len(preferred)} предпочтительных копий своих "
            "групп — именно их приложение предлагает сохранить.",
            WAIVER_PREFERRED))

    best = [dict(row) for row in conn.execute(
        SERIES_QUERY.format(placeholders=placeholders), media_ids)]
    if best:
        manual = sum(1 for row in best if row["best_source"] == "manual")
        found.append(Problem(
            "series-best",
            f"Среди выбранных {len(best)} лучших кадров серий"
            + (f", из них {manual} выбраны вручную" if manual else "") + ".",
            WAIVER_PREFERRED))
    return found


def guard(conn, media_ids: list[int], *, batch_max: int,
          force_large: bool = False, allow_preferred: bool = False) -> None:
    """Отказ, если осталось хоть одно неснятое препятствие."""
    waived = set()
    if force_large:
        waived.add(WAIVER_LARGE)
    if allow_preferred:
        waived.add(WAIVER_PREFERRED)
    left = [item for item in problems(conn, media_ids, batch_max=batch_max)
            if item.waiver not in waived]
    if left:
        raise TrashError("\n".join(item.text for item in left))


# --- перенос в корзину ------------------------------------------------------

def _verify_unchanged(row: dict, digest: str, size: int, mtime_ns: int) -> str | None:
    """Тот ли это файл, о котором принято решение. Возвращает причину отказа.

    Полная сумма есть не у всех файлов: она считается внутри групп совпавшего
    дешёвого ключа и попутно с первым полным чтением пикселей. Там, где её нет,
    сверяются размер и время изменения — слабее, но это всё, что известно
    индексу, и молчаливое «сойдёт» здесь недопустимо.
    """
    known = row.get("content_hash")
    if known and row.get("content_hash_algo") == "sha256":
        if known != digest:
            return f"содержимое изменилось: sha256 {known[:12]}… → {digest[:12]}…"
        return None
    if row.get("size") is None:
        # Ни суммы, ни размера — сверять нечем. Отказ, а не разрешение: «нечем
        # проверить» не является основанием удалить файл.
        return ("в индексе нет ни контрольной суммы, ни размера — сверить "
                "нечем. Выполните photoorg scan")
    if int(row["size"]) != size:
        return f"размер изменился: {row['size']} → {size}"
    if row.get("mtime_ns") and abs(int(row["mtime_ns"]) - mtime_ns) > 2_000_000_000:
        return "время изменения файла не совпадает с индексом"
    return None


def _manifest_header(config, batch_id: str, reason: str, count: int) -> dict:
    return {
        "kind": "batch", "batch_id": batch_id, "archive_id": config.archive_id,
        "archive_path": config.archive.path, "reason": reason,
        "requested": count, "created_at": utcnow(),
        "archive_volume": paths.volume_id(config.archive.path),
    }


def preview_versions(config, conn, media_ids: list[int]) -> dict[int, tuple]:
    """Состав и фактические версии кадров для двухшагового подтверждения."""
    gate = archivegate.Gate(config.archive.path)
    versions = {}
    for row in _rows_for(conn, media_ids, preview=True):
        if row["state"] in (None, STATE_DELETED):
            versions[row["id"]] = (row, None)
            continue
        try:
            digest, size, identity, info = gate.digest(row["rel_path"])
            version = (digest, size, identity.volume, identity.file_id, info.st_mtime_ns)
        except (OSError, archivegate.UnsafePath):
            version = None
        versions[row["id"]] = (row, version)
    return versions


def preview_problems(versions: dict[int, tuple]) -> list[Problem]:
    found = []
    for row, version in versions.values():
        if row["state"] is None:
            detail = "кадра больше нет в индексе"
        elif row["state"] == STATE_DELETED:
            detail = "кадр уже удалён"
        elif version is None:
            detail = "файл недоступен для проверки"
        else:
            digest, size, _, _, mtime_ns = version
            detail = _verify_unchanged(row, digest, size, mtime_ns)
        if detail is not None:
            found.append(Problem("archive-version", f"{row['rel_path']}: {detail}"))
    return found


def send(config, conn, media_ids, *, reason: str = "manual",
         author: str = AUTHOR, force_large: bool = False,
         allow_preferred: bool = False, progress=None,
         confirmed_versions: dict[int, tuple] | None = None) -> BatchResult:
    """Переносит выбранные кадры в корзину. Вызывающий обязан держать `WriterLock`.

    Транзакция базы держится ровно два коротких раза — до переноса и после.
    Файловая работа идёт между ними: перенос сотни файлов по сети занимает
    секунды, и держать всё это время монопольную запись в базу означало бы
    останавливать интерфейс и любую параллельную команду.

    Обрыв между этими двумя моментами оставляет файлы в корзине, строку пакета в
    базе и полный манифест на диске — то есть состояние, из которого возврат
    возможен. Обратный порядок (сначала база, потом файлы) оставлял бы записи о
    переносе, которого не было.
    """
    from . import preflight  # noqa: PLC0415 — тянет backup, нужен только здесь

    if reason not in REASONS:
        raise TrashError(f"Неизвестная причина удаления: {reason!r}")
    ordered = list(dict.fromkeys(int(value) for value in media_ids))
    if not ordered:
        raise TrashError("Не выбрано ни одного кадра")

    # До первого перенесённого файла: проверенная копия базы и отметка приёмки.
    # Строка в `media_files` переживает удаление, а разметка людей и координаты
    # живут только в базе — вернуть их из архива нечем.
    preflight.guard(config, conn, operation="Отправка в корзину")
    _require_same_volume(config)
    rows = _rows_for(conn, ordered)
    guard(conn, ordered, batch_max=config.trash.batch_max,
          force_large=force_large, allow_preferred=allow_preferred)
    if reason == significance.REASON:
        # Проверка стоит здесь, а не только в маршруте: у удаления по значимости
        # два входа — страница и CLI, — и правило «удаляются лишь кадры, где
        # человек высказался по каждому лицу» обязано быть общим для обоих.
        # Снимается оно, в отличие от препятствий выше, ничем.
        significance.guard(conn, ordered)

    batch_id = uuid.uuid4().hex
    root = batch_root(config, batch_id)
    files_root = root / FILES_DIR
    files_root.mkdir(parents=True, exist_ok=True)
    result = BatchResult(batch_id=batch_id, root=str(root), reason=reason,
                         requested=len(ordered))

    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "INSERT INTO trash_batches (batch_id, archive_id, reason, root, "
        "requested, author, created_at) VALUES (?,?,?,?,?,?,?)",
        (batch_id, config.archive_id, reason, str(root), len(ordered), author,
         utcnow()))
    conn.commit()

    gate = archivegate.Gate(config.archive.path)
    manifest = root / MANIFEST_NAME
    try:
        with open(manifest, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(
                _manifest_header(config, batch_id, reason, len(ordered)),
                ensure_ascii=False) + "\n")
            handle.flush()
            for position, row in enumerate(rows):
                if confirmed_versions is not None:
                    outcome = _move_one(gate, files_root, row, handle,
                                        confirmed=confirmed_versions[row["id"]])
                else:
                    outcome = _move_one(gate, files_root, row, handle)
                result.items.append(outcome)
                if outcome.status == STATUS_MOVED:
                    handle.write(json.dumps({
                        "kind": "item", "media_id": outcome.media_id,
                        "rel_path": outcome.rel_path,
                        "trash_path": outcome.trash_path,
                        "size": outcome.size, "sha256": outcome.sha256,
                        "mtime_ns": outcome.mtime_ns, "moved_at": utcnow(),
                    }, ensure_ascii=False) + "\n")
                    # Запись сбрасывается на диск после каждого файла: манифест —
                    # единственный источник возврата при обрыве, и «допишем в
                    # конце» означало бы, что обрыв оставляет файлы без описания.
                    handle.flush()
                    os.fsync(handle.fileno())
                if progress:
                    progress(position + 1, len(rows))
    except BaseException:
        # Неожиданный отказ на середине не должен оставить перенесённые файлы
        # без записи в базе: тогда «в корзине» и «в индексе» разошлись бы молча.
        # Ctrl+C сюда тоже попадает — прерывание останавливает работу, но не
        # отменяет того, что уже произошло с файлами.
        try:
            _record(conn, config, result, author=author)
        except Exception:
            # Вторичный отказ базы не должен скрыть причину остановки переноса.
            # Намерения уже сброшены в манифест, строки достроит reconcile.
            logging.getLogger(__name__).exception(
                "Не удалось записать исход прерванного переноса в корзину")
        raise

    _record(conn, config, result, author=author)
    return result


def _move_one(gate, files_root: Path, row: dict, manifest, *,
              confirmed: tuple | None = None) -> Outcome:
    outcome = Outcome(media_id=row["id"], rel_path=row["rel_path"],
                      status=STATUS_MOVED)
    try:
        # Сумма, размер, время и удостоверение — из одного открытия файла через
        # шлюз: путь строится не сложением строк, и подменённый junction'ом
        # каталог сюда не пропускается.
        digest, size, identity, st = gate.digest(row["rel_path"])
        mtime_ns = st.st_mtime_ns
        source = gate.path_of(row["rel_path"])
    except archivegate.UnsafePath as exc:
        outcome.status = STATUS_FAILED
        outcome.detail = str(exc)
        return outcome
    except FileNotFoundError:
        outcome.status = STATUS_MISSING
        outcome.detail = "файла нет в архиве"
        return outcome
    except OSError as exc:
        outcome.status = STATUS_FAILED
        outcome.detail = str(exc)
        return outcome

    if confirmed is not None and confirmed != (row, (
            digest, size, identity.volume, identity.file_id, mtime_ns)):
        outcome.status = STATUS_CHANGED
        outcome.detail = "файл изменился после показа подтверждения"
        return outcome

    problem = _verify_unchanged(row, digest, size, mtime_ns)
    if problem is not None:
        outcome.status = STATUS_CHANGED
        outcome.detail = problem
        return outcome

    # Корзина повторяет дерево архива, поэтому относительный путь базы здесь
    # снова встречается с файловой системой и снова обязан быть переведён:
    # иначе на Linux вместо дерева получился бы один файл с обратными слэшами
    # в имени, и возврат из корзины не нашёл бы, куда класть.
    target = files_root / archivegate.to_fs(row["rel_path"])
    # После обрыва именно эта сумма доказывает, какие байты ушли в корзину.
    # Запись должна пережить потерю питания между переносом и итогом.
    manifest.write(json.dumps({
        "kind": "planned", "media_id": row["id"], "rel_path": row["rel_path"],
        "trash_path": str(target), "size": size, "sha256": digest,
        "mtime_ns": mtime_ns, "planned_at": utcnow(),
    }, ensure_ascii=False) + "\n")
    manifest.flush()
    os.fsync(manifest.fileno())
    try:
        # Переименование принимает имя, а не дескриптор, поэтому между закрытием
        # файла и переименованием остаётся окно. Родитель и удостоверение
        # сверяются прямо перед переносом — окно сжимается до двух вызовов.
        gate.recheck_parent(row["rel_path"])
        current = os.stat(paths.extended(source), follow_symlinks=False)
        if (archivegate.Identity(current.st_dev, current.st_ino) != identity
                or current.st_size != size or current.st_mtime_ns != mtime_ns):
            outcome.status = STATUS_CHANGED
            outcome.detail = "файл подменён между проверкой и переносом"
            return outcome
        fileops.move(source, target)
    except archivegate.UnsafePath as exc:
        outcome.status = STATUS_FAILED
        outcome.detail = str(exc)
        return outcome
    except OSError as exc:
        outcome.status = STATUS_FAILED
        outcome.detail = str(exc)
        return outcome
    except fileops.FileOpError as exc:
        outcome.status = STATUS_FAILED
        outcome.detail = str(exc)
        return outcome

    fileops.remove_empty_parents(source, gate.root)
    outcome.sha256, outcome.size, outcome.mtime_ns = digest, size, mtime_ns
    outcome.trash_path = str(target)
    return outcome


def _record(conn, config, result: BatchResult, *, author: str) -> None:
    """Вторая короткая транзакция: что реально произошло с файлами."""
    now = utcnow()
    conn.execute("BEGIN IMMEDIATE")
    for item in result.items:
        conn.execute(
            "INSERT INTO trash_items (batch_id, media_id, rel_path, trash_path, "
            "size, sha256, mtime_ns, status, detail, created_at, resolved_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (result.batch_id, item.media_id, item.rel_path, item.trash_path,
             item.size, item.sha256, item.mtime_ns, item.status, item.detail,
             now, None if item.status == STATUS_MOVED else now))
    moved = [item.media_id for item in result.moved]
    if moved:
        placeholders = ",".join("?" * len(moved))
        # Строка кадра остаётся: без неё исчезает сам факт, что фотография
        # существовала, и счётчики «было / стало» перестают сходиться.
        conn.execute(
            f"UPDATE media_files SET state = ? WHERE id IN ({placeholders})",
            (STATE_DELETED, *moved))
    conn.execute(
        "UPDATE trash_batches SET moved = ?, skipped = ? WHERE batch_id = ?",
        (len(result.moved), len(result.skipped), result.batch_id))
    audit(conn, action="trash-send", object_type="trash_batch", object_id=None,
          old_value=result.reason,
          new_value=f"{len(result.moved)}/{result.requested}",
          batch_id=result.batch_id, author=author)
    conn.commit()


def unresolved(conn, batch_id: str) -> list[dict]:
    """Элементы пакета, из-за которых он ещё не закрыт. Пусто — можно закрывать.

    Один ответ на весь модуль: возврат и уничтожение задают один и тот же вопрос,
    и два разных условия «всё ли сделано» разошлись бы в первую же правку.
    """
    marks = ",".join("?" * len(OPEN_STATUSES))
    return [dict(row) for row in conn.execute(
        f"SELECT id, rel_path, status, detail FROM trash_items "
        f"WHERE batch_id = ? AND status IN ({marks}) ORDER BY id",
        (batch_id, *OPEN_STATUSES))]


# --- примирение манифеста с базой -------------------------------------------

def reconcile(config, conn, batch_id: str, *, author: str = AUTHOR) -> int:
    """Достраивает строки пакета по манифесту и фактическим путям.

    Нужно ровно в одном случае, зато необратимом без неё: процесс погиб между
    успешным `os.replace` и записью в базу. Обработчик исключений при SIGKILL
    или потере питания не исполняется, поэтому файл оказывался в
    `<batch>/files/…` и отсутствовал в `trash_items` — `trash restore`
    отвечал, что возвращать нечего (FINDINGS, 2026-08-12).

    Строка в item-части манифеста от этого не спасает: `_record` пишет базу
    одной транзакцией **после всего пакета**, а item-строка ложится сразу за
    каждым переносом. Гибель посреди пакета оставляет item-строки у всех уже
    перенесённых файлов, и строк в базе нет ни у одного. Пока такие файлы
    пропускались как «уже записанные», достраивался только последний — тот, что
    погиб между переносом и своей item-строкой (ревью 2026-10-25).

    Восстанавливается только то, что **проверяемо**: запись `planned` из
    манифеста, файл по её `trash_path` на диске и отсутствие строки в базе.
    Сумма, размер и время берутся из item-строки, если она есть: это ровно то,
    что записал бы `_record`, — сумма оригинала, сверенная до переноса. При
    обрыве до item-строки используем записанную сумму намерения. Для старых
    намерений подходит только независимо снятая исходная сумма каталога.
    """
    root = batch_root(config, batch_id)
    try:
        entries = _load_manifest(root / MANIFEST_NAME)
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as exc:
        raise TrashError(f"Не удалось прочитать манифест пакета {batch_id}: {exc}") from exc
    return _reconcile_entries(conn, batch_id, root / FILES_DIR, entries, author=author)


def _reconcile_entries(conn, batch_id: str, files_root: Path, entries: _Manifest, *,
                       author: str) -> int:
    known = {row["rel_path"] for row in conn.execute(
        "SELECT rel_path FROM trash_items WHERE batch_id = ?", (batch_id,))}
    gate = archivegate.Gate(files_root)
    restored = 0
    # Самые ранние манифесты ещё не записывали planned перед переносом.
    for rel_path, entry in (entries.planned | entries.items).items():
        if rel_path in known:
            continue
        try:
            target = gate.path_of(rel_path)
            info = os.stat(paths.extended(target))
        except FileNotFoundError:
            # Переноса не было: файл остался в архиве, база о нём и не должна
            # знать. Это не потеря, а просто невыполненное намерение.
            continue
        except (OSError, archivegate.UnsafePath) as exc:
            raise TrashError(f"Не удалось проверить {rel_path} в корзине: {exc}") from exc
        if not stat.S_ISREG(info.st_mode):
            raise TrashError(f"{target} не является обычным файлом корзины")
        item = entries.items.get(rel_path) or entry
        if item.get("sha256") and item.get("size") is not None:
            digest, size = item["sha256"], item["size"]
            mtime_ns = item.get("mtime_ns", info.st_mtime_ns)
        else:
            original = conn.execute(
                "SELECT content_hash, size, mtime_ns FROM media_files "
                "WHERE id = ? AND rel_path = ? AND content_hash_algo = 'sha256'",
                (entry.get("media_id"), rel_path)).fetchone()
            if original is None or not original["content_hash"] or original["size"] is None:
                raise TrashError(
                    f"{rel_path}: в старом намерении нет проверенной исходной "
                    "суммы. Файл оставлен в карантине.")
            digest, size = original["content_hash"], original["size"]
            mtime_ns = original["mtime_ns"] or info.st_mtime_ns
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO trash_items (batch_id, media_id, rel_path, trash_path, "
                "size, sha256, mtime_ns, status, detail, created_at, resolved_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                (batch_id, entry.get("media_id"), rel_path, target, size, digest,
                 mtime_ns, STATUS_MOVED,
                 "строка достроена по манифесту: процесс прервался между "
                 "переносом файла и записью в базу", utcnow()))
            if entry.get("media_id"):
                conn.execute("UPDATE media_files SET state = ? WHERE id = ?",
                             (STATE_DELETED, entry["media_id"]))
            conn.execute(
                "UPDATE trash_batches SET moved = moved + 1 WHERE batch_id = ?",
                (batch_id,))
            audit(conn, action="trash-reconcile", object_type="trash_batch",
                  object_id=None, old_value=None, new_value=rel_path,
                  batch_id=batch_id, author=author)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        restored += 1
    return restored


# --- возврат ----------------------------------------------------------------

def restore(config, conn, batch_id: str, *, author: str = AUTHOR) -> RestoreResult:
    """Возвращает файлы пакета в архив и сверяет каждый по SHA-256.

    Сверка не формальность: возврат обязан давать побайтно тот же файл, иначе
    «обратимо» — это обещание, которого никто не проверял.

    Пишется исход по файлу, а не пакетом в конце: см. `_commit_restored`. Отсюда
    же `_already_back` — повторный запуск обязан узнавать свою же прерванную
    работу, иначе выйти из состояния «файл в архиве, база помнит `moved`» нечем.
    """
    batch = batch_of(conn, batch_id)
    if batch is None:
        raise TrashError(f"Пакета {batch_id} нет ни в базе, ни в журнале")
    if batch["purged_at"]:
        raise TrashError(
            f"Пакет {batch_id} уничтожен {batch['purged_at']} — возвращать нечего.")

    # Сперва достраиваются строки, потерянные обрывом между переносом и записью
    # в базу: иначе возврат отвечает «возвращать нечего» о файлах, которые лежат
    # в корзине и видны глазами.
    if batch["restored_at"]:
        raise TrashError(f"Пакет {batch_id} уже возвращён {batch['restored_at']}.")
    try:
        files_root, source_identity, entries = _batch_source(config, conn, batch)
        _reconcile_entries(conn, batch_id, files_root, entries, author=author)
    except (OSError, ValueError, archivegate.UnsafePath) as exc:
        raise TrashError(f"Пакет не проверен: {exc}") from exc

    items = [dict(row) for row in conn.execute(
        "SELECT * FROM trash_items WHERE batch_id = ? AND status = ? ORDER BY id",
        (batch_id, STATUS_MOVED))]
    if not items:
        raise TrashError(f"В пакете {batch_id} нет файлов, ожидающих возврата")

    gate = archivegate.Gate(config.archive.path)
    source_gate = archivegate.Gate(files_root)
    result = RestoreResult(batch_id=batch_id)
    #: Файлы, которые физически уехали из корзины, но вернулись не такими, как
    #: уходили, и вернуть их в карантин не удалось. Их нельзя оставить со
    #: статусом `moved`: `trash purge` пошёл бы удалять уже несуществующий путь
    #: и посчитал бы файл уничтоженным.
    corrupted: list[tuple[dict, str]] = []
    for item in items:
        try:
            # Возврат кладёт файл обратно в архив, то есть тоже пишет по пути,
            # собранному из строки в базе. Проверка та же самая — иначе шлюз
            # закрывал бы только одну сторону обратимой операции.
            if archivegate.identity_of(files_root) != source_identity:
                raise TrashError("каталог пакета сменился или недоступен")
            target = gate.target_of(item["rel_path"])
            source = source_gate.target_of(item["rel_path"])
            if not paths.same_path(source, item["trash_path"]):
                raise TrashError("путь в базе не совпадает с путём файла в пакете")
        except (OSError, TrashError, archivegate.UnsafePath) as exc:
            result.failed.append((item["rel_path"], str(exc)))
            continue
        if os.path.exists(paths.extended(target)):
            if _already_back(item, target):
                # Файл в архиве, суммой совпадает со строкой, а в карантине его
                # нет: это возврат, прерванный после переноса и до записи в базу.
                _commit_restored(conn, item)
                result.restored.append(item)
                continue
            result.failed.append((item["rel_path"],
                                  "в архиве уже есть файл с этим путём"))
            continue

        # Сумма считается **до** переноса. Прежний порядок сперва клал файл в
        # архив и лишь потом сверял SHA-256: повреждённые байты уже лежали в
        # архиве, а единственная копия покидала карантин до проверки.
        try:
            source_gate.recheck_parent(item["rel_path"])
            digest, size = fileops.sha256_of(source)
        except (OSError, archivegate.UnsafePath) as exc:
            result.failed.append((item["rel_path"],
                                  f"файл в корзине не читается: {exc}"))
            continue
        if digest != item["sha256"] or size != item["size"]:
            detail = (f"в корзине sha256 {digest[:12]}… вместо "
                      f"{item['sha256'][:12]}…: файл изменился после переноса и "
                      "оставлен в карантине. Возвращать не тот файл хуже, чем "
                      "не возвращать ничего")
            result.failed.append((item["rel_path"], detail))
            continue

        try:
            # Между проверкой пути и переносом прошло чтение файла в карантине —
            # для гигабайтного пакета это минуты. Родитель проверяется ещё раз
            # прямо перед записью, как это делает `send`: подменённый junction'ом
            # каталог иначе увёл бы возвращаемый файл за пределы архива.
            gate.recheck_parent(item["rel_path"])
            source_gate.recheck_parent(item["rel_path"])
            if os.path.exists(paths.extended(target)):
                result.failed.append((item["rel_path"],
                                      "в архиве появился файл с этим путём, "
                                      "пока считалась сумма в корзине"))
                continue
            fileops.move(source, target)
        except archivegate.UnsafePath as exc:
            result.failed.append((item["rel_path"], str(exc)))
            continue
        except fileops.FileOpError as exc:
            result.failed.append((item["rel_path"], str(exc)))
            continue

        # Повторная проверка после переноса остаётся: `os.replace` по сети
        # может не довезти байты. Отказ здесь возвращает файл в карантин, а не
        # оставляет его в архиве.
        try:
            after, _ = fileops.sha256_of(target)
            detail = None if after == item["sha256"] else (
                f"после возврата sha256 {after[:12]}… вместо "
                f"{item['sha256'][:12]}…")
        except OSError as exc:
            # Файл уже в архиве, источника в корзине больше нет. Без обработки
            # это роняло команду трассировкой и оставляло строку `moved` на
            # несуществующий путь: повторный запуск отказывал «в архиве уже есть
            # файл с этим путём», и выйти из состояния было нечем. «Проверить не
            # смогли» приравнивается к «сумма не совпала» — файл возвращается в
            # карантин, а если и это не вышло, состояние записывается явно.
            detail = (f"после возврата файл в архиве не читается ({exc}) — "
                      "сверить нечем")
        if detail is not None:
            try:
                fileops.move(target, item["trash_path"])
            except (OSError, fileops.FileOpError) as exc:
                detail += (f"; вернуть файл в карантин не удалось ({exc}) — он "
                           "лежит в архиве по своему пути, состояние кадра в "
                           "индексе исправит photoorg scan")
                corrupted.append((item, detail))
            else:
                detail += "; файл возвращён в карантин"
            result.failed.append((item["rel_path"], detail))
            continue
        # Исход пишется сразу, по элементу, а не одной транзакцией в конце.
        # Обрыв посреди возврата большого пакета иначе оставлял в базе `moved` о
        # файлах, уже лежащих в архиве: повторный возврат отказывал «в архиве
        # уже есть файл с этим путём», а `trash purge` затем не находил их в
        # корзине, считал удаление успешным и объявлял в журнале уничтоженными
        # кадры, физически целые (FINDINGS, 2026-08-30). У `send` намерение и
        # исход пишутся по элементу ровно поэтому же.
        _commit_restored(conn, item)
        result.restored.append(item)

    now = utcnow()
    conn.execute("BEGIN IMMEDIATE")
    for item, detail in corrupted:
        conn.execute(
            "UPDATE trash_items SET status = ?, detail = ?, resolved_at = ? "
            "WHERE id = ?", (STATUS_FAILED, detail, now, item["id"]))
    conn.executemany(
        "UPDATE trash_items SET detail = ? WHERE batch_id = ? AND rel_path = ? "
        "AND status = ?",
        [(f"возврат не завершён: {detail}", batch_id, rel_path, STATUS_MOVED)
         for rel_path, detail in result.failed])
    # Завершённость считается по **всему** пакету, а не по выборке этого
    # запуска. Прежнее условие сравнивало возвращённое с числом строк `moved` и
    # потому не видело строк `failed`, оставшихся от прошлых попыток: пакет с
    # файлом, лежащим в архиве без подтверждённой суммы, получал `restored_at` и
    # уходил из поля зрения (воспроизведение 2026-08-09).
    result.unresolved = unresolved(conn, batch_id)
    done = not result.unresolved
    if done:
        conn.execute("UPDATE trash_batches SET restored_at = ? WHERE batch_id = ?",
                     (now, batch_id))
    audit(conn, action="trash-restore", object_type="trash_batch", object_id=None,
          old_value=str(len(items)), new_value=str(len(result.restored)),
          batch_id=batch_id, author=author)
    conn.commit()

    if done:
        _drop_empty_batch_dir(config, batch_id)
    return result


def _already_back(item: dict, target: str) -> bool:
    """Файл уже вернулся в архив, а база об этом не знает.

    Три условия сразу: в карантине файла нет, в архиве он есть и совпадает по
    SHA-256 со строкой. Одного лишь совпадения пути мало — под тем же именем
    может лежать чужой файл, и объявить его возвращённым значило бы потерять
    настоящий, оставшийся в корзине.
    """
    if os.path.lexists(paths.extended(item["trash_path"])):
        return False
    try:
        digest, size = fileops.sha256_of(target)
    except OSError:
        return False
    return digest == item["sha256"] and size == item["size"]


def _commit_restored(conn, item: dict) -> None:
    """Короткая транзакция на один вернувшийся файл."""
    now = utcnow()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE trash_items SET status = ?, resolved_at = ? WHERE id = ?",
            (STATUS_RESTORED, now, item["id"]))
        if item["media_id"] is not None:
            conn.execute(
                "UPDATE media_files SET state = ?, missing_streak = 0 WHERE id = ?",
                (STATE_INDEXED, item["media_id"]))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _drop_empty_batch_dir(config, batch_id: str) -> None:
    """Убирает каталог пакета, из которого ушли все файлы. Манифест остаётся.

    Манифест — свидетельство операции, и удалять его вместе с файлами значило бы
    стирать историю ровно в тот момент, когда она перестаёт дублироваться базой.
    """
    files_root = batch_root(config, batch_id) / FILES_DIR
    for directory, _, files in os.walk(paths.extended(files_root), topdown=False):
        # `continue`, а не `return`: первая же непустая ветвь (например, с
        # невосстановленным файлом) обрывала обход, и пустые каталоги остальных
        # ветвей оставались навсегда. Отказ `rmdir` — тоже не повод бросать
        # уборку: каталог непуст или занят, а соседние — нет (FINDINGS,
        # 2026-09-20).
        if files:
            continue
        try:
            os.rmdir(directory)
        except OSError:
            continue


# --- окончательное уничтожение ----------------------------------------------

def expired(conn, *, keep_days: int, now: datetime | None = None) -> list[str]:
    """Пакеты, пережившие срок хранения. Автоматической очистки нет — только список.

    Возвращённый пакет просроченным не бывает: его файлы снова в архиве, а
    `restored_at` ставится, только когда в нём не осталось ни `moved`, ни
    `failed`. Без этого условия он сидел в счётчике «просрочено» на странице
    корзины, хотя уничтожать в нём нечего и `purge` его пропускает (ревью
    2026-10-26). Условие то же, что у счётчика незакрытых пакетов в `status`.
    """
    moment = now or datetime.now(tz=timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    boundary = (moment.astimezone(timezone.utc) - timedelta(days=keep_days)).isoformat(
        timespec="seconds")
    return [row["batch_id"] for row in conn.execute(
        "SELECT batch_id FROM trash_batches WHERE purged_at IS NULL "
        "AND restored_at IS NULL AND created_at < ? ORDER BY created_at",
        (boundary,))]


def open_batch_ids(conn) -> list[str]:
    """Включает пакеты, чей перенос нужно достроить по манифесту."""
    return [row["batch_id"] for row in conn.execute(
        "SELECT batch_id FROM trash_batches WHERE purged_at IS NULL "
        "AND restored_at IS NULL ORDER BY created_at, batch_id")]


def _batch_source(config, conn, batch: dict) -> tuple[Path, archivegate.Identity, _Manifest]:
    """Проверяет принадлежность пакета и носитель перед файловой операцией."""
    root = batch_root(config, batch["batch_id"])
    if batch["archive_id"] != config.archive_id or not paths.same_path(batch["root"], root):
        raise TrashError("пакет относится к другому каталогу корзины")
    if not Path(paths.extended(config.archive.path)).is_dir():
        raise TrashError("корень архива недоступен")
    _require_same_volume(config)

    gate = archivegate.Gate(config.trash.path)
    rel = f"{config.archive_id}\\{batch['batch_id']}"
    files_root = Path(gate.path_of(f"{rel}\\{FILES_DIR}"))
    info = os.stat(paths.extended(files_root))
    if not stat.S_ISDIR(info.st_mode):
        raise TrashError("каталог файлов пакета недоступен")
    identity = archivegate.Identity(info.st_dev, info.st_ino)
    entries = _load_manifest(gate.path_of(f"{rel}\\{MANIFEST_NAME}"))
    header = entries.header
    archive_path = header.get("archive_path")
    if (header.get("archive_id") != config.archive_id
            or header.get("batch_id") != batch["batch_id"]
            or not isinstance(archive_path, str)
            or not paths.same_path(archive_path, config.archive.path)):
        raise TrashError("манифест не принадлежит ожидаемому пакету архива")

    volume = header.get("archive_volume")
    if volume is None:
        # Старые манифесты хранят только путь. Признаки исходного тома
        # берём из индекса, если этот архив уже проходил scan.
        stored = conn.execute("SELECT volume_serial, volume_label FROM archive_roots "
                              "WHERE unc_path = ?", (config.archive.path,)).fetchone()
        if stored is not None:
            volume = {"serial": stored["volume_serial"], "label": stored["volume_label"]}
    if volume is not None and (not isinstance(volume, dict) or not paths.same_source(
            volume, paths.volume_id(files_root))):
        raise TrashError("том пакета не совпадает с источником архива")
    return files_root, identity, entries


def purge(config, conn, batch_ids: list[str], *, author: str = AUTHOR,
          derived: bool = True) -> PurgeResult:
    """Уничтожает файлы пакетов навсегда и убирает их производные.

    Производные чистятся именно здесь, а не при переносе: пока пакет в корзине и
    восстановим, миниатюра и превью тоже обязаны быть восстановимы. Раньше
    `purge derived --deleted` был рассчитан на «файл исчез навсегда» — с
    появлением корзины это перестало совпадать с `state = 'deleted'`.
    """
    from . import purge as purge_mod  # noqa: PLC0415 — модуль тянет media.cache
    from .media import cache  # noqa: PLC0415 — по той же причине

    result = PurgeResult()
    now = utcnow()
    for batch_id in batch_ids:
        batch = batch_of(conn, batch_id)
        if batch is None:
            raise TrashError(f"Пакета {batch_id} нет")
        if batch["purged_at"] or batch["restored_at"]:
            continue
        # Та же достройка, что перед возвратом, и здесь она важнее: файл,
        # перенесённый процессом, погибшим до записи в базу, строки не имеет.
        # Без неё уничтожение закрывало пакет `purged_at`, а файл оставался в
        # `<batch>/files/…` вне всякого учёта — возврат такой пакет уже не берёт,
        # повторное уничтожение пропускает, а человек считает кадр стёртым
        # (ревью 2026-10-25). Уничтоженное она не воскрешает: у него есть строка
        # (`purged`), а файла по `trash_path` нет.
        try:
            files_root, identity, entries = _batch_source(config, conn, batch)
            _reconcile_entries(conn, batch_id, files_root, entries, author=author)
        except (OSError, ValueError, TrashError, archivegate.UnsafePath) as exc:
            result.failed.append((batch["root"], f"Пакет не проверен: {exc}"))
            result.unresolved[batch_id] = unresolved(conn, batch_id)
            continue
        items = [dict(row) for row in conn.execute(
            "SELECT * FROM trash_items WHERE batch_id = ? AND status = ?",
            (batch_id, STATUS_MOVED))]
        purged: list[dict] = []
        failures: list[tuple[str, str]] = []
        gate = archivegate.Gate(files_root)
        archive_gate = archivegate.Gate(config.archive.path)
        source_changed = False
        for item in items:
            try:
                if archivegate.identity_of(files_root) != identity:
                    source_changed = True
                    break
                target = gate.target_of(item["rel_path"])
                if not paths.same_path(target, item["trash_path"]):
                    raise TrashError("путь в базе не совпадает с путём файла в пакете")
                gate.recheck_parent(item["rel_path"])
                if not os.path.lexists(paths.extended(target)):
                    original = archive_gate.target_of(item["rel_path"])
                    try:
                        os.stat(paths.extended(original), follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        if _already_back(item, original):
                            _commit_restored(conn, item)
                            continue
                        raise TrashError(
                            "файла нет в корзине, но путь в архиве занят другой "
                            "или непроверенной версией; пакет оставлен открытым")
                reason = purge_mod.remove_file(paths.extended(target))
            except (OSError, TrashError, archivegate.UnsafePath) as exc:
                reason = str(exc)
            if reason is not None:
                result.failed.append((item["trash_path"], reason))
                failures.append((item["rel_path"], reason))
                continue
            purged.append(item)

        # ENOENT безопасен только на том же доступном носителе. Если том
        # ушёл во время удаления, оставляем строки до повторной проверки.
        try:
            source_changed |= archivegate.identity_of(files_root) != identity
        except (OSError, archivegate.UnsafePath):
            source_changed = True
        if source_changed:
            result.failed.append((str(files_root), "каталог пакета сменился или недоступен"))
            result.unresolved[batch_id] = unresolved(conn, batch_id)
            continue
        result.purged += len(purged)
        result.bytes += sum(int(item["size"] or 0) for item in purged)

        conn.execute("BEGIN IMMEDIATE")
        for item in purged:
            conn.execute(
                "UPDATE trash_items SET status = ?, resolved_at = ? WHERE id = ?",
                (STATUS_PURGED, now, item["id"]))
        conn.executemany(
            "UPDATE trash_items SET detail = ? WHERE batch_id = ? AND rel_path = ? "
            "AND status = ?",
            [(f"уничтожение не завершено: {reason}", batch_id, path, STATUS_MOVED)
             for path, reason in failures])
        media_ids = [item["media_id"] for item in purged if item["media_id"] is not None]
        if derived:
            # Намерение удалить производные — в той же транзакции, что и
            # терминальная отметка. Прежде оно не записывалось никуда вовсе:
            # `purged_at` коммитился, а производные чистились следующей
            # транзакцией, и SIGKILL между ними оставлял вырезки лиц без
            # единого пути к ним — повторный `purge` пакет пропускал по
            # `purged_at` (FINDINGS, 2026-08-30). Механизм для этого уже был.
            _enqueue_derived(conn, media_ids)
        # Условие закрытия — то же, что у возврата: пакет с элементом в `failed`
        # не уничтожен, а брошен, и терминальная отметка это скрывала бы.
        left = unresolved(conn, batch_id)
        if left:
            result.unresolved[batch_id] = left
        audit(conn, action="trash-purge", object_type="trash_batch", object_id=None,
              old_value=str(len(items)), new_value=str(len(purged)),
              batch_id=batch_id, author=author)
        conn.commit()

        if derived:
            # Пакет остаётся открыт до проверки производных. В повторном
            # прогоне оригиналов уже нет, но строки пакета всё ещё задают выборку.
            media_ids = [row["media_id"] for row in conn.execute(
                "SELECT DISTINCT media_id FROM trash_items WHERE batch_id = ? "
                "AND status = ? AND media_id IS NOT NULL", (batch_id, STATUS_PURGED))]
            if media_ids:
                # Без `BEGIN IMMEDIATE`: `deleted` сперва удаляет файлы по сети
                # и только потом трогает строки, а неявная транзакция начнётся
                # на первом же `DELETE` — то есть после файловой работы. Прежняя
                # обёртка держала монопольную запись каталога весь обход, и
                # решения человека в вебе ловили 503 минутами.
                try:
                    cleanup = purge_mod.deleted(config, conn, media_ids=media_ids)
                except (OSError, purge_mod.PurgeError) as exc:
                    conn.rollback()
                    result.failed.append((batch["root"], f"производные не проверены: {exc}"))
                    continue
                else:
                    conn.commit()
                    purge_mod.finalize(config, conn, cleanup)
                    result.failed.extend(cleanup.failed)
                    # Отказ физического удаления сохраняет задачу с `attempts`.
                    cache.sweep_deletions(conn, config.storage.cache,
                                          previews_root=config.storage.previews)
                    if cleanup.failed:
                        continue
        if not left:
            if conn.execute(
                    "SELECT 1 FROM trash_items WHERE batch_id = ? AND status = ? "
                    "AND NOT EXISTS (SELECT 1 FROM trash_items WHERE batch_id = ? AND status = ?) "
                    "LIMIT 1", (batch_id, STATUS_RESTORED, batch_id, STATUS_PURGED)).fetchone():
                conn.execute("UPDATE trash_batches SET restored_at = ? WHERE batch_id = ?",
                             (now, batch_id))
            else:
                conn.execute("UPDATE trash_batches SET purged_at = ? WHERE batch_id = ?",
                             (now, batch_id))
                result.batches.append(batch_id)
            conn.commit()
            _drop_empty_batch_dir(config, batch_id)
    return result


# --- чтение состояния -------------------------------------------------------

def _enqueue_derived(conn, media_ids: list[int]) -> None:
    """Ставит производные кадров в очередь удаления. Внутри чужой транзакции."""
    if not media_ids:
        return
    from .media import cache  # noqa: PLC0415 — модуль тянет за собой контейнеры

    marks = ",".join("?" * len(media_ids))
    removed = (
        f"SELECT f.id FROM media_files f WHERE f.id IN ({marks}) "
        "AND f.state = 'deleted' AND NOT EXISTS (SELECT 1 FROM trash_items t "
        "WHERE t.media_id = f.id AND t.status = 'moved')"
    )
    for row in conn.execute(
            f"SELECT cache_key FROM media_derivatives WHERE media_id IN ({removed}) "
            "AND cache_key IS NOT NULL", media_ids):
        cache.enqueue_deletion(conn, cache.KIND_THUMBNAILS, row["cache_key"],
                               reason="trash-purge")
    for row in conn.execute(
            f"SELECT crop_key FROM face_detections WHERE media_id IN ({removed}) "
            "AND crop_key IS NOT NULL", media_ids):
        cache.enqueue_deletion(conn, cache.KIND_FACE_CROPS, row["crop_key"],
                               reason="trash-purge")


def batch_of(conn, batch_id: str) -> dict | None:
    if not BATCH_ID.fullmatch(batch_id or ""):
        return None
    row = conn.execute("SELECT * FROM trash_batches WHERE batch_id = ?",
                       (batch_id,)).fetchone()
    return dict(row) if row else None


BATCHES_QUERY = """
SELECT b.*,
       (SELECT COUNT(*) FROM trash_items i
         WHERE i.batch_id = b.batch_id AND i.status = 'moved')      AS in_trash,
       (SELECT COALESCE(SUM(i.size), 0) FROM trash_items i
         WHERE i.batch_id = b.batch_id AND i.status = 'moved')      AS bytes
FROM trash_batches b
ORDER BY b.created_at DESC, b.rowid DESC
LIMIT ? OFFSET ?
"""


def batches(conn, *, limit: int = 50, offset: int = 0) -> list[dict]:
    return [dict(row) for row in conn.execute(BATCHES_QUERY, (limit, offset))]


ITEM_FAILURES = (
    " AND (status NOT IN ('moved', 'restored', 'purged') "
    "OR detail LIKE 'возврат не завершён:%' "
    "OR detail LIKE 'уничтожение не завершено:%')"
)


def count_items(conn, batch_id: str, *, failures: bool = False) -> int:
    condition = ITEM_FAILURES if failures else ""
    return conn.execute(
        "SELECT COUNT(*) FROM trash_items WHERE batch_id = ?" + condition,
        (batch_id,)).fetchone()[0]


def items_of(conn, batch_id: str, *, limit: int = 500, offset: int = 0,
             failures: bool = False) -> list[dict]:
    condition = ITEM_FAILURES if failures else ""
    return [dict(row) for row in conn.execute(
        "SELECT * FROM trash_items WHERE batch_id = ?" + condition
        + " ORDER BY id LIMIT ? OFFSET ?", (batch_id, limit, offset))]


def status(config, conn) -> dict:
    """Сводка: что лежит в корзине, сколько это весит и что просрочено."""
    row = conn.execute(
        "SELECT COUNT(*) AS files, COALESCE(SUM(size), 0) AS bytes "
        "FROM trash_items WHERE status = ?", (STATUS_MOVED,)).fetchone()
    open_batches = conn.execute(
        "SELECT COUNT(*) AS n FROM trash_batches WHERE purged_at IS NULL "
        "AND restored_at IS NULL").fetchone()["n"]
    enabled = config.trash.enabled
    root = str(root_for(config)) if enabled else None
    return {
        "enabled": enabled,
        "root": root,
        "exists": bool(root and os.path.isdir(paths.extended(root))),
        "keep_days": config.trash.keep_days,
        "batch_max": config.trash.batch_max,
        "files": row["files"],
        "bytes": row["bytes"],
        "batches": open_batches,
        "expired": expired(conn, keep_days=config.trash.keep_days) if enabled else [],
    }


@dataclass
class _Manifest:
    header: dict = field(default_factory=dict)
    planned: dict[str, dict] = field(default_factory=dict)
    items: dict[str, dict] = field(default_factory=dict)


def _load_manifest(path: str | os.PathLike[str]) -> _Manifest:
    entries = _Manifest()
    damaged = None
    with open(paths.extended(path), "rb") as handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            if damaged is not None:
                raise ValueError(f"{path}: запись {damaged} манифеста повреждена, и "
                                 "это не обрыв последней записи")
            try:
                # Декодирование всего файла уносило целые записи, если процесс
                # успел записать лишь первые байты последнего символа UTF-8.
                record = json.loads(line.decode("utf-8"))
            except ValueError:
                damaged = number
                continue
            if isinstance(record, dict):
                kind = record.get("kind")
                if kind == "batch" and not entries.header:
                    entries.header = record
                    continue
                rel_path = record.get("rel_path")
                if isinstance(rel_path, str) and rel_path and kind in ("planned", "item"):
                    table = entries.planned if kind == "planned" else entries.items
                    if rel_path not in table:
                        table[rel_path] = record
                        continue
            raise ValueError(f"{path}: запись {number} манифеста повреждена")
    return entries


def read_manifest(path: str | os.PathLike[str]) -> tuple[dict, list[dict]]:
    """Читает заголовок и записи с результатами переноса, даже без каталога БД."""
    entries = _load_manifest(path)
    return entries.header, list(entries.items.values())


def _plan_destination(gate: archivegate.Gate, rel_path: str) -> tuple[str, str]:
    target = ""
    try:
        target = gate.target_of(rel_path)
        try:
            os.lstat(paths.extended(target))
        except FileNotFoundError:
            return target, PLAN_DEST_FREE
        return target, "занято"
    except (OSError, archivegate.UnsafePath) as exc:
        return target, f"не проверено: {exc}"


def _plan_source(gate: archivegate.Gate, rel_path: str, item: dict) -> tuple[str, str]:
    source = ""
    try:
        source = gate.path_of(rel_path)
        info = os.stat(paths.extended(source))
        if not stat.S_ISREG(info.st_mode):
            return source, "в корзине лежит не обычный файл"
        expected = item.get("sha256")
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            return source, "исходная SHA-256 не записана"
        digest, size, _, _ = gate.digest(rel_path)
        if digest != expected or (item.get("size") is not None and item["size"] != size):
            return source, "SHA-256 или размер не совпадает"
        return source, PLAN_MATCHES
    except FileNotFoundError:
        return source, ("файла в корзине нет, исходная SHA-256 не записана"
                        if not item.get("sha256") else "файла в корзине нет")
    except (OSError, archivegate.UnsafePath) as exc:
        return source, f"не проверено: {exc}"


def restore_plan(manifest: Path, archive: Path) -> list[RestorePlanItem]:
    """Проверяет файлы пакета и пути возврата только чтением, без БД."""
    entries = _load_manifest(manifest)
    if not entries.header:
        raise TrashError("В манифесте нет заголовка пакета")
    if not Path(paths.extended(archive)).is_dir():
        raise TrashError("Указанный корень архива недоступен")
    # Манифест мог переехать с другой машины. Источник ищется рядом с ним по
    # относительному пути, без обращения к старому абсолютному trash_path.
    return _restore_plan(entries, manifest.parent / FILES_DIR, archive)


def restore_plan_for_batch(config, conn, batch: dict) -> list[RestorePlanItem]:
    """Проверяет манифест пакета текущего архива без изменения каталога."""
    try:
        root, _, entries = _batch_source(config, conn, batch)
    except archivegate.UnsafePath as exc:
        raise TrashError(str(exc)) from exc
    return _restore_plan(entries, root, config.archive.path)


def _restore_plan(entries: _Manifest, root: Path, archive) -> list[RestorePlanItem]:
    source_gate = archivegate.Gate(root)
    destination_gate = archivegate.Gate(archive)
    result = []
    for rel_path in sorted(entries.planned.keys() | entries.items.keys()):
        source, verification = _plan_source(
            source_gate, rel_path, entries.items.get(rel_path, entries.planned.get(rel_path, {})))
        target, destination = _plan_destination(destination_gate, rel_path)
        result.append(RestorePlanItem(rel_path, source, target, verification, destination))
    return result
