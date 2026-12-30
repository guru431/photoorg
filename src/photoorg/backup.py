"""Резервное копирование БД.

Только онлайновый backup API SQLite (раздел 6.1 плана). Копирование файла БД
средствами файловой системы при активном WAL запрещено: закоммиченные, но не
checkpoint-нутые страницы живут в `-wal`, и такая копия открывается без ошибки,
но теряет данные.

**Копия собирается на локальном диске, даже когда хранится на сервере.** Backup
API пишет постранично, и на сетевой шаре каждая страница — отдельная запись с
латентностью SMB 20–76 мс: замер 2026-08-09 на debian показал, что копия
базы в 780 МБ так не создаётся вовсе — двадцать минут и ноль байт. Поэтому
копия строится рядом с базой (это место `doctor` уже проверил как локальное),
там же проверяется, и только готовый файл уезжает на шару одним последовательным
потоком — те же 780 МБ за десяток секунд. Публикация остаётся атомарной:
переименование делается уже внутри каталога назначения.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from . import ageio, db, directory, fileops, paths
from .config import resolved_path
from .locking import LockBusy, WriterLock

log = logging.getLogger(__name__)

#: Расширение файла-спутника с результатом проверки копии. Без него ретенция
#: знает только имена файлов и не может отличить проверенную копию от негодной.
STATUS_SUFFIX = ".verified.json"
CATALOG_NAME = re.compile(
    r"catalog-\d{8}-\d{6}(?:-\d{6}(?:-[a-f0-9]{32})?)?\.sqlite3(?:\.age)?\Z")
ORPHAN_NAME = re.compile(
    r"(catalog-\d{8}-\d{6}-\d{6}-[a-f0-9]{32})(\.people)?\.sqlite3"
    r"(\.age)?(\.partial|\.staging)?\Z")
ORPHAN_AGE_SECONDS = 24 * 60 * 60


class BackupError(Exception):
    """Копия не создана или не прошла проверку: публиковать её нельзя."""


@dataclass(frozen=True)
class BackupInfo:
    path: Path
    size: int
    created_at: str
    #: Результат проверки, по которому копия и была опубликована.
    verified: "VerifyResult"


@dataclass(frozen=True)
class VerifyResult:
    path: Path
    ok: bool
    problems: list[str]
    source_counts: dict[str, int]
    backup_counts: dict[str, int]
    notes: list[str] = field(default_factory=list)

    @property
    def mismatched(self) -> dict[str, tuple[int, int]]:
        keys = set(self.source_counts) | set(self.backup_counts)
        return {
            key: (self.source_counts.get(key, -1), self.backup_counts.get(key, -1))
            for key in sorted(keys)
            if self.source_counts.get(key, -1) != self.backup_counts.get(key, -1)
        }


def create(database: Path, backup_dir: Path, *, keep: int = 5,
           directory_database: Path | None = None,
           encrypt: ageio.Encrypt | None = None) -> BackupInfo:
    try:
        with WriterLock(Path(backup_dir) / ".backup.lock", purpose="backup create"):
            if encrypt is not None:
                with ageio.private_stage(Path(database).parent) as local:
                    plain = _create(database, local, keep=1, directory_database=directory_database,
                                    private_local=True)
                    return _publish_encrypted(Path(database), Path(backup_dir), plain,
                                              encrypt, keep=keep)
            return _create(database, backup_dir, keep=keep,
                           directory_database=directory_database)
    except LockBusy as exc:
        raise BackupError(f"Каталог копий занят: {exc}") from exc


def _create(database: Path, backup_dir: Path, *, keep: int,
            directory_database: Path | None, private_local: bool = False) -> BackupInfo:
    """Создаёт копию, проверяет её и только потом публикует и применяет ретенцию.

    Порядок здесь — суть операции. Пока новая копия не проверена, она не
    существует под своим именем и не участвует в ретенции; прежняя заведомо
    исправная копия остаётся на месте. Обратный порядок (опубликовать, подчистить
    старые, проверить) при `keep = 1` удалял последнюю проверенную копию до того,
    как выяснится, годится ли новая.
    """
    database = Path(database)
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)

    # В одном каталоге могут одновременно публиковаться разные архивы. Время
    # задаёт порядок ротации, независимая часть имени разводит их временные файлы.
    stamp = f"{datetime.now():%Y%m%d-%H%M%S-%f}-{uuid.uuid4().hex}"
    target = backup_dir / f"catalog-{stamp}.sqlite3"

    # Собирается копия всегда рядом с базой, то есть на локальном диске: backup
    # API пишет постранично, и на шаре это не работает вовсе (см. шапку модуля).
    # Когда каталог копий и без того локальный, лишнего переноса не будет —
    # `staging` и есть тот самый `.partial` в каталоге назначения.
    remote = not private_local and not fileops.same_volume(database.parent, backup_dir)
    staging = ((database.parent / f"catalog-{stamp}.sqlite3.staging") if remote
               else target.with_suffix(".sqlite3.partial"))
    arriving = target.with_suffix(".sqlite3.partial")
    companion = companion_of(target)
    people_staging = staging.with_name(f"catalog-{stamp}.people{''.join(staging.suffixes)}")
    people_arriving = companion.with_suffix(".sqlite3.partial")
    people_digest = None
    owned: list[Path] = []

    def reserve(path: Path) -> None:
        with path.open("xb"):
            owned.append(path)

    def publish(source: Path, destination: Path) -> None:
        if os.path.lexists(destination):
            raise BackupError(f"Имя копии уже занято: {destination}")
        source.replace(destination)
        owned.append(destination)
        fileops.sync_directory(destination.parent)

    # Недособранная копия — это та же база целиком, с именами и биометрией, а
    # ретенция видит только `catalog-*.sqlite3`. Поэтому любой отказ ниже, до
    # публикации, убирает и локальный `.staging`, и приехавший `.partial`. Прежде
    # уборка стояла по веткам и не везде: сбой `copyfile` оставлял на шаре
    # частичный файл, а отказ `backup()` или `verify()` — `.staging` у базы, и
    # они копились навсегда (ревью 2026-10-26).
    try:
        reserve(staging)
        _copy_sqlite(database, staging)
        result = verify(staging, database)
        if not result.ok:
            # Негодная копия сохраняется отдельным именем: удалить её молча
            # значило бы выбросить единственное свидетельство того, что именно
            # пошло не так. Кладётся она туда же, где строилась, — тащить
            # негодные 780 МБ на шару незачем.
            # Имя строится от метки, а не `with_suffix`: тот заменяет последний
            # суффикс (`.partial`/`.staging`) и давал `catalog-….sqlite3.sqlite3
            # .rejected` — имя, которого нет ни в одном шаблоне команд
            # (FINDINGS, 2026-08-15).
            rejected = staging.with_name(f"catalog-{stamp}.rejected")
            staging.replace(rejected)
            raise BackupError(
                f"Копия не прошла проверку целостности и не опубликована: "
                f"{rejected}. " + "; ".join(result.problems))

        # Отпечаток снимается с проверенного файла, пока он ещё локальный:
        # чтение 780 МБ с диска стоит секунды, с шары — десятки.
        expected = digest_of(staging)

        if directory_database is not None:
            reserve(people_staging)
            _copy_sqlite(directory_database, people_staging)
            problems = _pair_problems(staging, people_staging)
            if problems:
                people_rejected = staging.with_name(f"catalog-{stamp}.people.rejected")
                people_staging.replace(people_rejected)
                raise BackupError("Справочник не прошёл проверку: " + "; ".join(problems))
            people_digest = digest_of(people_staging)
            if remote:
                reserve(people_arriving)
                _send(people_staging, people_arriving, people_digest)
                people_staging.unlink()
            publish(people_arriving, companion)

        if remote:
            # Готовый файл уезжает одним потоком, и только потом
            # переименовывается уже внутри каталога назначения: под своим именем
            # копия появляется целой, а не растущей.
            # Приехавший файл читается обратно и сверяется с отпечатком. До
            # 2026-08-09 его не читал никто: проверялся локальный staging, а
            # удостоверение получала копия на шаре — то есть ровно тот файл,
            # который никто не видел. Клиентский кэш SMB может отдать часть
            # байтов из памяти, и обрыв посреди копирования это ловит надёжнее,
            # чем порчу носителя, — но «не проверяли вовсе» это заменяет
            # полностью.
            reserve(arriving)
            _send(staging, arriving, expected)
            staging.unlink(missing_ok=True)
            staging = arriving

        publish(staging, target)
        result = replace(result, path=target)
        # Удостоверение закрывает комплект только после публикации обоих файлов.
        write_status(target, result, digest=expected, owner=owner_key(database),
                     companion_digest=people_digest)
    except BaseException:
        _discard(*owned)
        raise
    _prune(backup_dir, keep=keep, database=database)
    return BackupInfo(path=target, size=target.stat().st_size,
                      created_at=datetime.now().isoformat(timespec="seconds"),
                      verified=result)


def _publish_encrypted(database: Path, backup_dir: Path, plain: BackupInfo,
                       encrypt: ageio.Encrypt, *, keep: int) -> BackupInfo:
    target = backup_dir / (plain.path.name + ageio.SUFFIX)
    original = status_of(plain.path)
    if not original or not original.get("sha256"):
        raise BackupError("Нет отметки проверки открытого снимка перед шифрованием.")
    published: list[Path] = []

    def seal(source: Path, output: Path) -> str:
        local = source.with_name(output.name)
        encrypt.seal(source, local)
        digest = digest_of(local)
        partial = output.with_name(output.name + ".partial")
        with partial.open("xb"):
            published.append(partial)
        _send(local, partial, digest)
        fileops.rename_noreplace(partial, output)
        published.append(output)
        fileops.sync_directory(output.parent)
        return digest

    try:
        people_digest = (seal(companion_of(plain.path), companion_of(target))
                         if original.get("people_sha256") else None)
        digest = seal(plain.path, target)
        result = replace(plain.verified, path=target)
        write_status(target, result, digest=digest, owner=owner_key(database),
                     companion_digest=people_digest, plaintext_digest=original["sha256"],
                     plaintext_companion_digest=original.get("people_sha256"))
    except BaseException:
        _discard(*published)
        raise
    _prune(backup_dir, keep=keep, database=database)
    return BackupInfo(target, target.stat().st_size, plain.created_at, result)


def _discard(*candidates: Path) -> None:
    """Убирает недособранную копию. Отказ удаления не подменяет исходную ошибку:
    на отвалившейся шаре `unlink` падает так же, как упавший перед ним `copyfile`."""
    for path in dict.fromkeys(candidates):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            try:
                log.warning("Не удалось удалить незавершённую копию %s: %s", path, exc)
            except OSError:
                # Журнал может лежать на том же отказавшем диске; его ошибка
                # не должна скрыть исходную причину отказа резервной копии.
                pass


def _copy_sqlite(source: Path, target: Path) -> None:
    conn = db.connect(source, read_only=True)
    try:
        copied = sqlite3.connect(target)
        try:
            conn.backup(copied, pages=256, sleep=0.05)
            # У старых источников могли остаться удалённые данные:
            # пересобираем снимок из живых строк без freelist источника.
            copied.execute("VACUUM")
        finally:
            copied.close()
    finally:
        conn.close()


def _send(source: Path, target: Path, expected: str) -> None:
    try:
        shutil.copyfile(source, target)
        with target.open("r+b") as transferred:
            os.fsync(transferred.fileno())
    except OSError as exc:
        raise BackupError(
            f"Копия построена, но не доехала в {target.parent}: {exc}") from exc
    try:
        arrived = digest_of(target)
    except OSError as exc:
        raise BackupError(
            f"Копия доехала в {target.parent}, но не читается обратно: {exc}") from exc
    if arrived != expected:
        raise BackupError(
            "Копия изменилась при переносе и не опубликована: у файла в "
            f"{target.parent} отпечаток {arrived[:12]}…, у проверенного "
            f"{expected[:12]}…")


def owner_key(database: Path) -> str:
    canonical = paths.path_key(resolved_path(database))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def companion_of(backup_path: Path) -> Path:
    if is_encrypted(backup_path):
        plain = backup_path.with_suffix("")
        return plain.with_suffix(".people.sqlite3.age")
    return backup_path.with_suffix(".people.sqlite3")


def is_encrypted(backup_path: Path) -> bool:
    return Path(backup_path).suffix.lower() == ageio.SUFFIX


def status_path(backup_path: Path) -> Path:
    return Path(str(backup_path) + STATUS_SUFFIX)


def digest_of(path: Path) -> str:
    """SHA-256 файла. Читается блоками: копия — сотни мегабайт."""
    sha = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            sha.update(block)
    return sha.hexdigest()


def write_status(backup_path: Path, result: "VerifyResult", *,
                 digest: str | None = None, owner: str | None = None,
                 companion_digest: str | None = None, plaintext_digest: str | None = None,
                 plaintext_companion_digest: str | None = None) -> Path:
    """Фиксирует результат проверки рядом с копией — и удостоверение самой копии.

    Без этой отметки ретенция знает только имена файлов и не может отличить
    проверенную копию от той, чьё состояние никто не проверял.

    Размер, время изменения и SHA-256 записываются, чтобы отметка описывала
    **этот** файл, а не была утверждением рядом с ним. Пока их не было,
    достаточно оказалось положить `{"ok": true}` рядом с 17 байтами мусора —
    и обязательный рубеж перед корзиной и записью EXIF считал условие
    выполненным (воспроизведение 2026-08-09).

    `digest` передаётся готовым, когда его уже посчитали при переносе: на шаре
    это экономит второе полное чтение сотен мегабайт. Пересчитывается он ровно
    для того же файла, поэтому значения совпадают по построению.
    """
    path = status_path(backup_path)
    stat = Path(backup_path).stat()
    sealed = {"plaintext_sha256": plaintext_digest,
              "people_plaintext_sha256": plaintext_companion_digest} if plaintext_digest else {}
    fileops.publish_text(path, json.dumps({
        "ok": result.ok,
        "verified_at": db.utcnow(),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": digest or digest_of(Path(backup_path)),
        "owner": owner,
        "people_sha256": companion_digest,
        "problems": result.problems,
        "counts_match": not result.mismatched if result.source_counts else None,
        **sealed,
    }, ensure_ascii=False), encoding="utf-8", durable=True)
    return path


def status_of(backup_path: Path) -> dict | None:
    """Прочитанная отметка проверки или `None`, если её нет и читать нечего."""
    path = status_path(backup_path)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def is_known_good(backup_path: Path) -> bool:
    """Копия, для которой сохранён успешный результат проверки **этого файла**.

    Сверяются размер и время изменения — два `stat` без чтения содержимого:
    функция вызывается ретенцией по каждому файлу каталога, и полный SHA-256 на
    сотни мегабайт здесь стоил бы секунд на ровном месте. Полное сравнение
    делает `digest_matches` там, где файл и без того читается целиком.

    Отсутствие полей удостоверения — отказ, а не совместимость: отметка старого
    формата не связана с файлом ничем, а именно это и проверяется.
    """
    payload = status_of(backup_path)
    if not payload or not payload.get("ok") or payload.get("pruning"):
        return False
    if payload.get("size") is None or payload.get("mtime_ns") is None:
        return False
    if is_encrypted(backup_path) and (not payload.get("sha256") or not payload.get("plaintext_sha256")
            or bool(payload.get("people_sha256")) != bool(payload.get("people_plaintext_sha256"))):
        return False
    if payload.get("people_sha256") and not companion_of(backup_path).is_file():
        return False
    try:
        stat = Path(backup_path).stat()
    except OSError:
        return False
    return (payload["size"] == stat.st_size
            and payload["mtime_ns"] == stat.st_mtime_ns)


def digest_matches(backup_path: Path) -> bool:
    """Полное сравнение содержимого с записанным при проверке SHA-256.

    Отдельно от `is_known_good` по цене: читает файл целиком, поэтому
    вызывается там, где он и так читается — `backup verify` и `backup drill`.
    """
    payload = status_of(backup_path)
    stored = (payload or {}).get("sha256")
    if not stored:
        return False
    try:
        wal = Path(f"{backup_path}-wal")
        if wal.is_file() and wal.stat().st_size:
            return False
        return stored == digest_of(Path(backup_path))
    except OSError:
        return False


def _publication_problems(backup_path: Path, payload: dict) -> list[str]:
    problems = []
    if payload.get("sha256") and not digest_matches(backup_path):
        problems.append("содержимое копии не совпадает с SHA-256 или изменено в WAL")
    people_digest = payload.get("people_sha256")
    if people_digest:
        companion = companion_of(backup_path)
        try:
            wal = Path(f"{companion}-wal")
            valid = (not (wal.is_file() and wal.stat().st_size)
                     and digest_of(companion) == people_digest)
        except OSError:
            valid = False
        if not valid:
            problems.append("копия справочника отсутствует или не совпадает с SHA-256")
    return problems


def verified_files_problem(backup_path: Path, payload: dict) -> str | None:
    problems = _publication_problems(backup_path, payload)
    return "; ".join(problems) or None


def existing(backup_dir: Path, *, database: Path | None = None) -> list[Path]:
    backup_dir = Path(backup_dir)
    if not backup_dir.is_dir():
        return []
    owner = owner_key(database) if database is not None else None
    found = []
    for path in backup_dir.glob("catalog-*.sqlite3*"):
        if not CATALOG_NAME.fullmatch(path.name):
            continue
        status = status_of(path) or {}
        if not status.get("pruning") and (owner is None or status.get("owner") == owner):
            found.append(path)
    return sorted(found)


def prune(backup_dir: Path, *, keep: int, database: Path | None = None) -> list[Path]:
    if not Path(backup_dir).is_dir():
        return []
    try:
        with WriterLock(Path(backup_dir) / ".backup.lock", purpose="backup prune"):
            return _prune(backup_dir, keep=keep, database=database)
    except LockBusy as exc:
        raise BackupError(f"Каталог копий занят: {exc}") from exc


def _prune(backup_dir: Path, *, keep: int, database: Path | None) -> list[Path]:
    """Удаляет копии сверх ретенции. Старая копия содержит биометрию — она
    удаляется, а не остаётся «на всякий случай» (раздел 11 плана).

    Единственное исключение — последняя копия с сохранённым успешным
    результатом проверки: known-good состояние не удаляется никогда, даже если
    ретенция формально требует освободить место. Ретенция без этого правила
    постепенно вытесняет проверенные копии файлами, о состоянии которых ничего
    не известно.
    """
    backup_dir = Path(backup_dir)
    files = existing(backup_dir, database=database)
    records = {}
    for marker in backup_dir.glob(f"catalog-*.sqlite3*{STATUS_SUFFIX}"):
        path = marker.with_name(marker.name.removesuffix(STATUS_SUFFIX))
        if CATALOG_NAME.fullmatch(path.name):
            status = status_of(path)
            if status and status.get("owner"):
                records[path] = status
    if database is None:
        # Даже явная ротация без владельца не должна смешивать архивы.
        owners = {status["owner"] for status in records.values()}
        if len(owners) != 1:
            return []
        owner = next(iter(owners))
        files = [path for path in files if records.get(path, {}).get("owner") == owner]
    else:
        owner = owner_key(database)
    good = [path for path in files if is_known_good(path)]
    protected = good[-1] if good else None
    plain = next((path for path in reversed(good) if not is_encrypted(path)), None)

    removed: list[Path] = []
    candidates = set(files[:-keep] if keep > 0 else files)
    for path, status in records.items():
        if status["owner"] != owner:
            continue
        # До появления отметки ротации основной файл удалялся первым.
        # Такой остаток убираем лишь при наличии более свежей проверенной пары.
        if status.get("pruning") or (protected and path < protected and not path.exists()):
            candidates.add(path)
    for path in sorted(candidates):
        if path in {protected, plain}:
            continue
        status = records.get(path)
        if status is None:
            continue
        if not status.get("pruning"):
            fileops.publish_text(status_path(path), json.dumps({**status, "pruning": True},
                                                              ensure_ascii=False),
                                 encoding="utf-8", durable=True)
        path.unlink(missing_ok=True)
        companion_of(path).unlink(missing_ok=True)
        status_path(path).unlink(missing_ok=True)
        removed.append(path)
    return removed


def abandoned(backup_dir: Path, database: Path, *, now: float | None = None) -> list[Path]:
    """Распознаёт старые файлы публикации без удостоверения; `.rejected` сохраняет."""
    backup_dir = Path(backup_dir)
    database = Path(database)
    cutoff = (time.time() if now is None else now) - ORPHAN_AGE_SECONDS
    found = []
    for root in {backup_dir, database.parent}:
        for path in root.glob("catalog-*sqlite3*"):
            match = ORPHAN_NAME.fullmatch(path.name)
            if match is None or path.is_symlink():
                continue
            stamp, _, encrypted_suffix, phase = match.groups()
            if ((root == backup_dir and phase != ".staging")
                    or (root == database.parent and phase == ".staging")):
                published = root / f"{stamp}.sqlite3{encrypted_suffix or ''}"
                if phase is None and os.path.lexists(status_path(published)):
                    continue
                try:
                    old = path.is_file() and path.stat().st_mtime < cutoff
                except FileNotFoundError:
                    continue
                if old:
                    found.append(path)
    return sorted(found)


def gc(backup_dir: Path, database: Path, *, apply: bool = False) -> list[Path]:
    if not apply:
        return abandoned(backup_dir, database)
    try:
        with WriterLock(Path(backup_dir) / ".backup.lock", purpose="backup gc"):
            found = abandoned(backup_dir, database)
            for path in found:
                path.unlink(missing_ok=True)
            return found
    except LockBusy as exc:
        raise BackupError(f"Каталог копий занят: {exc}") from exc


def latest(backup_dir: Path, *, database: Path | None = None) -> Path | None:
    files = existing(backup_dir, database=database)
    return files[-1] if files else None


@contextmanager
def _decoded_backup(backup_path: Path, decrypt_with: tuple[Path, Path] | None,
                    workdir: Path | None):
    if decrypt_with is None or workdir is None:
        raise BackupError("Для проверки зашифрованной копии укажите --decrypt <файл ключа>.")
    tool, identity = decrypt_with
    payload = status_of(backup_path) or {}
    if not is_known_good(backup_path) or not payload.get("sha256"):
        raise BackupError("Нет отметки проверки зашифрованной копии этого каталога.")
    problems = _publication_problems(backup_path, payload)
    if problems:
        raise BackupError("; ".join(problems))
    with ageio.private_stage(workdir) as local:
        target = local / "catalog.sqlite3"
        ageio.decrypt(tool, backup_path, target, identity)
        if digest_of(target) != payload["plaintext_sha256"]:
            raise BackupError("Открытый снимок каталога не совпадает с SHA-256.")
        if payload.get("people_sha256"):
            people = companion_of(target)
            ageio.decrypt(tool, companion_of(backup_path), people, identity)
            if digest_of(people) != payload["people_plaintext_sha256"]:
                raise BackupError("Открытый снимок справочника не совпадает с SHA-256.")
            problems = _pair_problems(target, people)
            if problems:
                raise BackupError("; ".join(problems))
        yield target


def drill(backup_path: Path, source_database: Path | None = None, *,
          workdir: Path | None = None,
          decrypt_with: tuple[Path, Path] | None = None) -> dict:
    r"""Разворачивает копию рядом и убеждается, что из неё поднимается база.

    `verify` отвечает на вопрос «этот файл читается»; на вопрос «из него можно
    начать работать» он не отвечает. Разница обнаруживается ровно один раз и
    именно тогда, когда копия нужна: файл открывается, `integrity_check`
    проходит, а схема в нём на три миграции старше приложения, и первый же
    запрос падает на отсутствующей таблице.

    Поэтому проверка делает то, что сделал бы человек: копирует файл в
    отдельное место (копию, а не оригинал — оригинал в этой операции не
    участвует вовсе), открывает его как обычную базу, **доводит схему
    миграциями** и считает строки. Развёрнутый файл удаляется сразу: это вторая
    полная копия биометрии, и оставлять её «на всякий случай» — то самое место,
    откуда она потом утекает.

    Миграции применяются, а не служат поводом для отказа. Отставание схемы —
    нормальное состояние любой копии, сделанной до выката: копия от 31.08 не
    знала миграции `vouched-prototypes`, и учения на debian падали каждую ночь
    (FINDINGS, 2026-09-01). Отказ там был ложным вдвойне — восстановление из
    такой копии выполнимо, человек просто запустит миграции, — и по устройству
    неизбежным: каждая новая миграция роняла бы учения до первого нового
    бэкапа, то есть ровно в те дни, когда схема менялась и проверять копию
    важнее всего. Настоящий отказ — это когда миграции к копии **не
    применяются**: тогда восстановление действительно невозможно, и об этом
    надо узнать на учениях, а не в день аварии.
    """
    import shutil  # noqa: PLC0415 — нужен только здесь
    import time  # noqa: PLC0415

    backup_path = Path(backup_path)
    if is_encrypted(backup_path):
        started = time.perf_counter()
        try:
            with _decoded_backup(backup_path, decrypt_with, workdir) as target:
                result = drill(target, source_database, workdir=target.parent)
                result["notes"] = [note for note in result["notes"]
                                   if not note.startswith("отметка SHA-256 отсутствует")]
                result["notes"].insert(0, "Копия расшифрована, сверены отпечатки снимков.")
        except (ageio.AgeError, BackupError, OSError, sqlite3.Error) as exc:
            result = {"ok": False, "checked_at": datetime.now().isoformat(timespec="seconds"),
                      "rows": 0, "schema_version": None, "problems": [str(exc)], "notes": []}
        return {**result, "backup": str(backup_path),
                "seconds": round(time.perf_counter() - started, 1)}
    workdir = Path(workdir or backup_path.parent)
    workdir.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=workdir, prefix="restore-drill-", suffix=".sqlite3")
    os.close(fd)
    target = Path(temporary)

    started = time.perf_counter()
    problems: list[str] = []
    # Отставание копии от рабочей базы — не дефект копии, а её возраст: между
    # копией и проверкой мог пройти скан. Смешивать это с повреждением нельзя,
    # иначе исправная вчерашняя копия объявляется негодной.
    notes: list[str] = []
    rows = 0
    version = None
    try:
        # Полное сравнение с записанным SHA-256 делается здесь, а не в
        # `is_known_good`: копия и так читается целиком, а ретенция, вызывающая
        # `is_known_good` по каждому файлу, платила бы за это секундами.
        payload = status_of(backup_path) or {}
        problems.extend(_publication_problems(backup_path, payload))
        if not payload.get("sha256"):
            notes.append("отметка SHA-256 отсутствует, проверена структура копии")
        shutil.copy2(backup_path, target)
        conn = _open_copy(target)
        try:
            ok, found = db.integrity(conn)
            problems.extend(found)
            # Версия сообщается та, что лежит в самой копии: это факт о бэкапе.
            # Что было доведено миграциями при развёртывании — в замечаниях.
            version = db.schema_version(conn)
            missing = db.pending(conn)
            schema_problem = _schema_problem(conn)
            if schema_problem:
                problems.append(schema_problem)
                ok = False
        finally:
            conn.close()

        if ok and missing:
            conn = db.connect(target)
            try:
                db.apply_migrations(conn)
            except sqlite3.Error as exc:
                ok = False
                problems.append(
                    "миграции не применяются к копии, восстановление из неё "
                    f"невозможно (первая недостающая — {missing[0].name}): {exc}")
            else:
                notes.append(
                    f"схема копии {version}, при развёртывании применены "
                    "миграции: " + ", ".join(m.name for m in missing))
            finally:
                conn.close()

        if ok:
            conn = _open_copy(target)
            try:
                rows = conn.execute(
                    "SELECT COUNT(*) AS c FROM media_files").fetchone()["c"]
            finally:
                conn.close()

        # Только когда строки копии действительно посчитаны: у непригодной
        # копии `rows` остаётся нулём, и заметка «копия сделана до последнего
        # сканирования» объясняла бы отказ ложной причиной (ревью 2026-10-03).
        if ok and source_database is not None and Path(source_database).is_file():
            src = db.connect(source_database, read_only=True)
            try:
                live = src.execute(
                    "SELECT COUNT(*) AS c FROM media_files").fetchone()["c"]
            finally:
                src.close()
            if live != rows:
                notes.append(
                    f"в копии {rows} кадров, в рабочей базе {live} — копия "
                    "сделана до последнего сканирования")
    except (OSError, sqlite3.DatabaseError) as exc:
        problems.append(f"{type(exc).__name__}: {exc}")
    finally:
        # `-wal`/`-shm` появляются от записи миграций. Обычно SQLite убирает их
        # сам при закрытии, но после сбоя посреди миграции они остаются рядом —
        # а это те же биометрические страницы, только под другим именем.
        target.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm", "-journal"):
            target.with_name(target.name + suffix).unlink(missing_ok=True)

    return {
        "ok": not problems,
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "backup": str(backup_path),
        "rows": rows,
        "schema_version": version,
        "seconds": round(time.perf_counter() - started, 1),
        "problems": problems,
        "notes": notes,
    }


def _open_copy(path: Path) -> sqlite3.Connection:
    """Опубликованная копия открывается неизменяемой (`immutable=1`).

    Проверка целостности не имеет права зависеть от того, умеет ли носитель
    блокировки. `[backup].path` рабочего контура — CIFS, а SQLite и под
    `mode=ro` держит WAL-режим через разделяемую память: 2026-08-10 `doctor`
    вернул `[ОТКАЗ] проверка прервана: locking protocol` на копии, у которой
    `integrity_check` десятью минутами позже прошёл. Отказ носителя объявлялся
    непригодностью копии — то есть проверка врала в самую опасную сторону, а
    ночной прогон получал то отказ, то успех на одном и том же файле.

    `immutable=1` снимает блокировки целиком и корректен по построению:
    публикация атомарна (переименование внутри каталога назначения), приложение
    в опубликованную копию не пишет никогда, а её `-wal` пуст — соединение
    назначения закрывается сразу после `backup()`, то есть с checkpoint.

    Непустой `-wal` — единственный случай, когда это неверно: часть страниц
    живёт вне основного файла, и `immutable=1` их не увидит. Тогда открываем
    обычным `mode=ro`: пусть лучше проверка откажет на носителе, чем подтвердит
    целостность неполной копии.
    """
    wal = Path(f"{path}-wal")
    try:
        empty_wal = not wal.exists() or wal.stat().st_size == 0
    except OSError:
        empty_wal = False
    return db.connect(path, read_only=True, immutable=empty_wal)


def _schema_problem(conn) -> str | None:
    version = db.schema_version(conn)
    if not 1 <= version <= db.MIGRATIONS[-1].version:
        return f"копия не содержит поддерживаемую схему каталога photoorg ({version})"
    versions = list(conn.execute("SELECT version, name FROM schema_migrations ORDER BY version"))
    expected = [(migration.version, migration.name)
                for migration in db.MIGRATIONS if migration.version <= version]
    if [tuple(row) for row in versions] != expected:
        return "история миграций копии не соответствует схеме photoorg"
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "archive_roots" not in tables or (version >= 2 and "media_files" not in tables):
        return "в копии отсутствуют таблицы каталога photoorg"
    return None


def _pair_problems(catalog: Path, companion: Path) -> list[str]:
    try:
        people = _open_copy(companion)
        try:
            _, problems = db.integrity(people)
            if problems:
                return problems
            archive = _open_copy(catalog)
            try:
                directory.identity(people)
                if db.schema_version(archive) >= 8:
                    directory.check_pair(people, archive)
            finally:
                archive.close()
        finally:
            people.close()
    except (directory.DirectoryError, sqlite3.DatabaseError, OSError) as exc:
        return [str(exc)]
    return []


def verify(backup_path: Path, source_database: Path | None = None, *,
           decrypt_with: tuple[Path, Path] | None = None, workdir: Path | None = None) -> VerifyResult:
    """`integrity_check`, `foreign_key_check` и сверка счётчиков с источником."""
    backup_path = Path(backup_path)
    if is_encrypted(backup_path):
        try:
            with _decoded_backup(backup_path, decrypt_with, workdir) as target:
                result = verify(target, source_database)
                return replace(result, path=backup_path, notes=["Отпечатки снимков сверены после расшифровки."])
        except (ageio.AgeError, BackupError, OSError, sqlite3.Error) as exc:
            return VerifyResult(backup_path, False, [str(exc)], {}, {})
    conn = _open_copy(backup_path)
    try:
        ok, problems = db.integrity(conn)
        if ok and (schema_problem := _schema_problem(conn)):
            problems.append(schema_problem)
        backup_counts = db.counts(conn) if not problems else {}
    finally:
        conn.close()

    payload = status_of(backup_path) or {}
    problems.extend(_publication_problems(backup_path, payload))
    if not problems and payload.get("people_sha256"):
        problems.extend(_pair_problems(backup_path, companion_of(backup_path)))
    notes = [] if payload.get("sha256") else [
        "Отметка SHA-256 отсутствует. Выполнена структурная проверка."]

    source_counts: dict[str, int] = {}
    if source_database is not None and Path(source_database).is_file():
        src = db.connect(source_database, read_only=True)
        try:
            source_counts = db.counts(src)
        finally:
            src.close()

    # Расхождение счётчиков на `ok` не влияет: между созданием копии и проверкой
    # источник мог измениться, и порчей копии это не является. Оно отдаётся
    # отдельно — свойством `mismatched`, которое печатают `backup create` и
    # `backup verify` и которое уходит в отметку как `counts_match`. Прежде здесь
    # стояла ветка с одним `pass` и обещанием «сообщается» (FINDINGS, 2026-10-17).
    return VerifyResult(path=backup_path, ok=not problems, problems=problems,
                        source_counts=source_counts, backup_counts=backup_counts,
                        notes=notes)
