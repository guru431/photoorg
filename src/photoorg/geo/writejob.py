r"""Задание для ExifTool и сверка после записи (этап 7б.4).

Единственная часть проекта, которая может изменить оригинал. Она намеренно
отделена: приложение **не пишет в файлы** — оно формирует задание, а ExifTool
запускает человек отдельной командой. По той же логике приложение формирует
`duplicates.csv`, но ничего не удаляет.

Порядок жёсткий, и каждый шаг существует из-за конкретного риска:

1. `export-write-job` — задание и манифест с контрольными суммами. Для **каждого**
   затрагиваемого файла в каталоге `--backup` должна найтись копия с тем же
   размером и SHA-256: архив под управлением Syncthing и Resilio, и ошибочная
   массовая запись разъедется по всем репликам за минуты. Непустого каталога для
   этого недостаточно — один посторонний файл копией шести оригиналов не является;
2. `verify-write --before` — перечитывает файлы прямо перед запуском ExifTool и
   исключает из задания те, что изменились после его формирования. Синхронизация
   не останавливается на время работы (решение 2026-08-02), поэтому «файл тот
   же» — это проверяемое утверждение, а не допущение. Список доживших до записи
   сохраняется отдельным файлом `*.survivors.json`: исходный манифест остаётся
   свидетельством исходного состояния, а постпроверка идёт по тому, что реально
   записывалось;
3. запуск ExifTool человеком. Между шагами 2 и 3 остаётся окно, в котором
   синхронизация всё ещё может подменить файл, поэтому в само задание встроен
   второй барьер: ExifTool пишет файл только при совпадении размера с тем, что
   был снят при формировании (`-if $FileSize# == N`);
4. `verify-write` — сверяет с манифестом все записанные теги: координаты,
   `GPSMapDatum`, `GPSDateStamp`/`GPSTimeStamp` и сохранность времени изменения
   файла.

Высота не пишется ни при каких условиях: достоверного источника высоты для этих
кадров не существует. Обратная операция — очистка недостоверной высоты у 2 600
файлов кампании 2018 — оформляется таким же заданием и тоже только по явному
решению человека.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import archivegate, paths
from ..config import ConfigError, check_output_target
from ..db import utcnow
from ..fileops import publish_text, publishing, rename_noreplace, sha256_of
from ..review import ReviewError
from .candidates import recorded_instant

KIND_WRITE = "gps-write"
KIND_ALTITUDE = "altitude-cleanup"

# Допуск сверки. Координата пишется в EXIF рациональными числами
# градус/минута/секунда, и обратное чтение даёт доли метра расхождения.
TOLERANCE_DEGREES = 1e-6


@dataclass
class JobItem:
    media_id: int
    path: str
    sha256: str
    size: int
    #: Время изменения на момент формирования задания. `-P` обязан его сохранить:
    #: 27 тысяч «только что изменённых» файлов синхронизаторы разослали бы целиком.
    mtime_ns: int = 0
    #: Файл резервной копии, побайтно совпавший с оригиналом. Пустое значение
    #: означает, что копии нет, и задание с таким элементом не формируется.
    backup_path: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    accuracy_m: float | None = None
    taken_at: str | None = None
    # Время съёмки в UTC: `taken_at` записала камера, и её часы врали. В
    # `GPSDateStamp`/`GPSTimeStamp` обязано попасть настоящее UTC, иначе тег,
    # смысл которого — «время получения координаты со спутника», получит
    # местное время с ошибкой хода часов.
    gps_utc: str | None = None
    rel_path: str | None = None


@dataclass
class Job:
    kind: str
    created_at: str
    backup: str
    args_path: str
    manifest_path: str
    items: list = field(default_factory=list)
    archive_root: str | None = None

    def as_dict(self) -> dict:
        return {
            "kind": self.kind, "created_at": self.created_at, "backup": self.backup,
            "args_path": self.args_path,
            "archive_root": self.archive_root,
            "items": [item.__dict__ for item in self.items],
        }


def _check_backup(backup: str | None) -> str:
    """Каталог резервной копии. Само по себе его наличие ничего не доказывает."""
    if not backup:
        raise ReviewError(
            "Не указан путь к резервной копии затрагиваемых файлов. Архив "
            "синхронизируется двумя клиентами: ошибочная запись разъедется по "
            "всем репликам за минуты, и откатывать будет нечего. Укажите "
            "--backup <каталог с копией>.")
    resolved = paths.normalize(backup)
    if not os.path.isdir(paths.extended(resolved)):
        raise ReviewError(f"Резервной копии нет: {resolved} — каталог не существует. "
                          "Сначала скопируйте затрагиваемые файлы.")
    return resolved


def _backup_index(root: str) -> dict[tuple[str, int], list[str]]:
    """Файлы резервной копии по имени и размеру.

    Раскладка копии заранее неизвестна — человек копирует файлы как ему удобно.
    Поэтому соответствие ищется по имени и размеру, а подтверждается хешем: имя
    и размер лишь сужают перебор.
    """
    index: dict[tuple[str, int], list[str]] = {}
    for directory, _, files in os.walk(paths.extended(root)):
        for name in files:
            full = os.path.join(directory, name)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            index.setdefault((name.lower(), size), []).append(full)
    return index


def match_backups(items: list[JobItem], backup_root: str) -> list[JobItem]:
    """Сопоставляет каждому файлу задания его резервную копию один к одному.

    Проверка «каталог не пуст» доказательством не была: один посторонний файл
    считался достаточной копией для любого числа оригиналов. Здесь для каждого
    затрагиваемого файла требуется копия с совпадающими размером и SHA-256 —
    иначе откатывать ошибочную запись будет нечем.
    """
    index = _backup_index(backup_root)
    root = Path(backup_root).resolve(strict=True)
    try:
        originals = {archivegate.identity_of(item.path) for item in items}
    except (OSError, archivegate.UnsafePath) as exc:
        raise ReviewError(f"Не удалось проверить оригиналы задания: {exc}") from exc
    without: list[JobItem] = []
    for item in items:
        candidates = index.get((os.path.basename(item.path).lower(), item.size), ())
        item.backup_path = next((candidate for candidate in candidates
                                 if _valid_backup(item, candidate, root, originals)), None)
        if item.backup_path is None:
            without.append(item)
    return without


def _valid_backup(item: JobItem, candidate: str, root: Path,
                  originals: set[archivegate.Identity]) -> bool:
    try:
        resolved = Path(paths.strip_extended(str(Path(candidate).resolve(strict=True))))
        if not resolved.is_relative_to(root) or not resolved.is_file():
            return False
        identity = archivegate.identity_of(resolved)
        if identity in originals:
            return False
        digest, size = sha256_of(str(resolved))
        # Имя могло начать указывать на другой файл, пока читалась копия.
        return (digest, size) == (item.sha256, item.size) and (
            identity == archivegate.identity_of(resolved))
    except (OSError, ValueError, RuntimeError, archivegate.UnsafePath):
        return False


CONFIRMED_QUERY = """
SELECT c.media_id, f.rel_path, g.latitude, g.longitude, g.accuracy_m,
       ed.effective_at AS taken_at,
       c.offset_seconds, c.offset_method
FROM geo_candidates c
JOIN media_files f ON f.id = c.media_id
JOIN geo_points g ON g.media_id = c.media_id
JOIN media_effective_dates ed ON ed.media_id = c.media_id
WHERE c.status = 'confirmed' AND g.source = 'inferred-track' AND f.state = 'indexed'
  AND c.date_stale = 0
ORDER BY f.rel_path
"""

STALE_QUERY = """
SELECT COUNT(*) AS n FROM geo_candidates c
JOIN media_files f ON f.id = c.media_id
WHERE c.status = 'confirmed' AND c.date_stale = 1 AND f.state = 'indexed'
"""

ALTITUDE_QUERY = """
SELECT g.media_id, f.rel_path
FROM geo_points g
JOIN media_files f ON f.id = g.media_id
WHERE g.altitude_suspect = 1 AND f.state = 'indexed'
ORDER BY f.rel_path
"""


def collect(config, conn, *, kind: str = KIND_WRITE, progress=None) -> list[JobItem]:
    """Файлы задания вместе с их контрольными суммами на текущий момент."""
    gate = archivegate.Gate(config.archive.path)
    rows = list(conn.execute(ALTITUDE_QUERY if kind == KIND_ALTITUDE
                             else CONFIRMED_QUERY))
    items: list[JobItem] = []
    for position, row in enumerate(rows):
        try:
            path = gate.path_of(row["rel_path"])
            digest, size, _, metadata = gate.digest(row["rel_path"])
        except (OSError, archivegate.UnsafePath) as exc:
            raise ReviewError(f"Файл задания недоступен: {row['rel_path']} — {exc}. "
                              "Задание не формируется частично.") from exc
        items.append(JobItem(
            media_id=row["media_id"], path=path, sha256=digest, size=size,
            mtime_ns=metadata.st_mtime_ns, rel_path=row["rel_path"],
            latitude=row["latitude"] if kind == KIND_WRITE else None,
            longitude=row["longitude"] if kind == KIND_WRITE else None,
            accuracy_m=row["accuracy_m"] if kind == KIND_WRITE else None,
            taken_at=row["taken_at"] if kind == KIND_WRITE else None,
            gps_utc=(_to_utc(row["taken_at"], row["offset_seconds"], row["offset_method"])
                     if kind == KIND_WRITE else None)))
        if progress:
            progress(position + 1, len(rows))
    return items


def _to_utc(taken_at: str | None, offset_seconds: int | None,
            offset_method: str | None = None) -> str | None:
    """Время съёмки минус поправка часов камеры — настоящее UTC.

    Поправка — это ровно та величина, на которую часы камеры расходились с UTC
    (в ней слиты часовой пояс и ход часов). Если её нет, времени GPS у нас тоже
    нет: писать местное время в тег, означающий UTC, нельзя.
    """
    moment = recorded_instant(taken_at)
    if moment is None:
        return None
    if moment.tzinfo is not None:
        resolved = moment.astimezone(timezone.utc).replace(tzinfo=None)
    elif offset_seconds is not None and offset_method not in (None, "none"):
        resolved = moment - timedelta(seconds=int(offset_seconds))
    else:
        return None
    return resolved.isoformat(timespec="seconds")


def _gps_stamp(gps_utc: str | None) -> tuple[str, str] | None:
    """`GPSDateStamp` и `GPSTimeStamp` пишутся только когда UTC известно."""
    if not gps_utc:
        return None
    try:
        moment = datetime.fromisoformat(gps_utc)
    except ValueError:
        return None
    return moment.strftime("%Y:%m:%d"), moment.strftime("%H:%M:%S")


def render_args(items: list[JobItem], *, kind: str = KIND_WRITE) -> str:
    """Файл аргументов ExifTool.

    `-overwrite_original_in_place` сохраняет исходный файл и его альтернативные
    потоки, `-P` — время изменения файла. Без второго ключа архив после записи
    выглядел бы как 27 тысяч только что изменённых файлов, и синхронизаторы
    разослали бы их целиком.
    """
    lines: list[str] = []
    for item in items:
        lines += ["-charset", "filename=UTF8", "-overwrite_original_in_place", "-P"]
        # Второй барьер против подмены файла синхронизацией: ExifTool сам
        # отказывается писать, если размер отличается от снятого при
        # формировании задания. Первый барьер — сверка SHA-256 непосредственно
        # перед запуском (`verify-write --before`); этот работает уже в момент
        # записи, когда приложение файл не держит.
        lines += ["-if", f"$FileSize# == {item.size}"]
        if kind == KIND_ALTITUDE:
            lines += ["-GPSAltitude=", "-GPSAltitudeRef=",
                      "-XMP-exif:GPSAltitude=", "-XMP-exif:GPSAltitudeRef="]
        else:
            reference_lat = "N" if (item.latitude or 0) >= 0 else "S"
            reference_lon = "E" if (item.longitude or 0) >= 0 else "W"
            lines += [
                f"-GPSLatitude={abs(item.latitude or 0):.7f}",
                f"-GPSLatitudeRef={reference_lat}",
                f"-GPSLongitude={abs(item.longitude or 0):.7f}",
                f"-GPSLongitudeRef={reference_lon}",
                "-GPSMapDatum=WGS-84",
            ]
            stamp = _gps_stamp(item.gps_utc)
            if stamp:
                lines += [f"-GPSDateStamp={stamp[0]}", f"-GPSTimeStamp={stamp[1]}"]
        # Файл аргументов разбирается построчно, и экранирования у `-@` нет: путь
        # с переводом строки распался бы на несколько аргументов, а хвост имени
        # вида `-all=` стал бы опцией записи в оригиналы. В Win32 такого имени не
        # бывает, на рабочем контуре оно возможно (клиент CIFS отображает
        # зарезервированные символы обратно в управляющие). Отказ, а не пропуск:
        # это задание человек запускает сам, и оно обязано охватывать ровно то,
        # что перечисляет манифест (тот же барьер — `exifwrite._argfile_path`).
        if "\n" in item.path or "\r" in item.path:
            raise ReviewError(
                f"Путь {item.path!r} содержит перевод строки — ExifTool принял бы "
                "остаток имени за опции записи. Переименуйте файл, повторите "
                "scan и сформируйте задание заново.")
        lines += [item.path, "-execute"]
    return "\n".join(lines) + "\n"


def export(config, conn, *, backup: str | None, kind: str = KIND_WRITE,
           progress=None) -> Job:
    """Формирует задание и манифест. В оригиналы не пишет ни байта."""
    resolved_backup = _check_backup(backup)
    if kind == KIND_WRITE:
        stale = conn.execute(STALE_QUERY).fetchone()["n"]
        if stale:
            raise ReviewError(
                f"У {stale} подтверждённых кандидатов дата кадра исправлена после "
                "подтверждения. Координата взята из трека на прежний момент "
                "времени, а offset_seconds даёт для неё GPSDateStamp: запись "
                "соединила бы новую дату со старой координатой. Выполните "
                "photoorg geo revoke-stale, затем photoorg geo candidates и "
                "подтвердите съёмки заново.")
    items = collect(config, conn, kind=kind, progress=progress)
    if not items:
        raise ReviewError(
            "Подтверждённых кандидатов нет — писать нечего. Подтвердите съёмки "
            "в интерфейсе или командой photoorg geo confirm."
            if kind == KIND_WRITE else
            "Файлов с недостоверной высотой нет.")

    missing = match_backups(items, resolved_backup)
    if missing:
        listed = "\n".join(f"  {item.path}" for item in missing[:10])
        more = f"\n  … и ещё {len(missing) - 10}" if len(missing) > 10 else ""
        raise ReviewError(
            f"В резервной копии {resolved_backup} нет копии для "
            f"{len(missing)} из {len(items)} затрагиваемых файлов:\n{listed}{more}\n"
            "Копия проверяется по размеру и SHA-256 для каждого файла отдельно: "
            "непустой каталог сам по себе откатить ошибочную запись не позволяет.")

    return _publish_job(Path(config.storage.exports), kind, resolved_backup, items,
                        archive_root=paths.normalize(config.archive.path))


def _publish_job(exports: Path, kind: str, backup: str, items: list[JobItem], *,
                 archive_root: str | None = None) -> Job:
    """Публикует готовое задание, сохраняя выпуски с той же меткой времени."""
    arguments = render_args(items, kind=kind)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    attempt = 1
    while True:
        name = f"exiftool-{kind}-{stamp}" + (f"-{attempt}" if attempt > 1 else "")
        args_path = exports / f"{name}.args"
        manifest_path = exports / f"{name}.manifest.json"
        attempt += 1
        if args_path.exists() or manifest_path.exists():
            continue
        job = Job(kind=kind, created_at=utcnow(), backup=backup,
                  args_path=str(args_path), manifest_path=str(manifest_path), items=items,
                  archive_root=archive_root)
        manifest = json.dumps(job.as_dict(), ensure_ascii=False, indent=1)
        try:
            with publishing(args_path, encoding="utf-8", newline="\n", durable=True,
                            publish=lambda temporary: rename_noreplace(temporary, args_path)) as handle:
                handle.write(arguments)
        except FileExistsError:
            continue
        # Манифест служит признаком готовности: к моменту его появления ExifTool
        # уже может прочитать файл аргументов целиком.
        try:
            with publishing(manifest_path, encoding="utf-8", newline="\n", durable=True,
                            publish=lambda temporary: rename_noreplace(temporary, manifest_path)) as handle:
                handle.write(manifest)
        except BaseException as exc:
            Path(paths.extended(args_path)).unlink(missing_ok=True)
            if isinstance(exc, FileExistsError):
                continue
            raise
        return job


def load_manifest(path: str | os.PathLike[str]) -> Job:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    job = Job(kind=data["kind"], created_at=data["created_at"],
              backup=data.get("backup", ""), args_path=data.get("args_path", ""),
              manifest_path=str(path), archive_root=data.get("archive_root"))
    job.items = [JobItem(**item) for item in data["items"]]
    return job


def survivors_path(manifest_path: str | os.PathLike[str]) -> Path:
    """Файл со списком того, что реально ушло в запись.

    Исходный манифест — свидетельство состояния на момент формирования задания и
    не переписывается. Но проверять после записи нужно ровно то, что осталось в
    `.args` после preflight: иначе postflight ищет теги в файлах, которые сам же
    из задания и исключил.
    """
    text = str(manifest_path)
    stem = text[:-len(".manifest.json")] if text.endswith(".manifest.json") else text
    return Path(stem + ".survivors.json")


def write_survivors(job: Job, survivors: list[JobItem]) -> Path:
    path = survivors_path(job.manifest_path)
    return publish_text(path, json.dumps({
        "checked_at": utcnow(),
        "manifest": job.manifest_path,
        "media_ids": [item.media_id for item in survivors],
    }, ensure_ascii=False, indent=1), durable=True)


def written_items(job: Job) -> list[JobItem]:
    """Элементы задания, дожившие до записи. Без preflight — все.

    «Файла нет» и «файл не читается» — разные ответы. Нет файла — preflight не
    запускался, и в запись ушло всё задание. Файл есть, но битый — неизвестно,
    что записывалось, и полный список здесь уже не умолчание, а подмена: сверка
    пошла бы и по файлам, которые preflight исключил, ExifTool их не писал, и
    задание объявлялось несошедшимся из-за «координат нет» у них, а не по
    настоящей причине (FINDINGS, 2026-09-26).
    """
    path = survivors_path(job.manifest_path)
    try:
        try:
            allowed = json.loads(path.read_text(encoding="utf-8"))["media_ids"]
        except FileNotFoundError:
            allowed = [item.media_id for item in job.items]
        selected = [item for item in job.items if item.media_id in allowed]
        if [item.media_id for item in selected] != allowed:
            raise ValueError("не совпадает состав списка файлов")
        if job.args_path and Path(job.args_path).read_text(encoding="utf-8") != (
                render_args(selected, kind=job.kind)):
            raise ValueError("файл аргументов и список файлов не совпадают")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ReviewError(
            f"список файлов, доживших до записи, повреждён: {path} ({exc}). "
            "Сверять по полному заданию нельзя: исключённые preflight файлы "
            "ExifTool не писал, и они дали бы ложные расхождения. До запуска "
            "ExifTool список пересоздаёт `photoorg geo verify-write --before`; "
            "после запуска повторять его нельзя — записанные файлы изменились, и "
            "preflight исключит их все") from exc
    return selected


# --- сверка -----------------------------------------------------------------

@dataclass
class VerifyResult:
    kind: str
    checked: int = 0
    matched: int = 0
    mismatched: list = field(default_factory=list)
    changed_before_write: list = field(default_factory=list)
    missing: list = field(default_factory=list)
    invalid_backup: list = field(default_factory=list)
    excluded: int = 0

    @property
    def ok(self) -> bool:
        return not (self.mismatched or self.missing or self.changed_before_write
                    or self.invalid_backup)


def _archive_gate(config, job: Job) -> archivegate.Gate:
    gate = archivegate.Gate(config.archive.path)
    if job.archive_root is not None and not paths.same_path(job.archive_root, gate.root):
        raise ReviewError("Манифест составлен для другого архива")
    return gate


def _relative_item(gate: archivegate.Gate, item: JobItem) -> str:
    if not os.path.isabs(item.path) or not paths.is_within(item.path, gate.root):
        raise archivegate.UnsafePath("файл манифеста вне архива")
    relative = item.rel_path
    if relative is None:
        relative = os.path.relpath(item.path, gate.root).replace(os.sep, archivegate.DB_SEP)
    checked = gate.path_of(relative)
    if not paths.same_path(item.path, checked):
        raise archivegate.UnsafePath("относительный и полный пути манифеста ведут к разным файлам")
    return relative


def verify_before(config, job: Job) -> VerifyResult:
    """Проверка перед запуском ExifTool: файл тот же, что при формировании.

    Синхронизация архива не останавливается, поэтому между формированием задания
    и записью файл мог быть заменён репликой. Такие файлы исключаются из задания:
    записать координату в другой файл хуже, чем не записать её вовсе.
    """
    gate = _archive_gate(config, job)
    try:
        if job.args_path:
            check_output_target(config, "задание ExifTool", job.args_path,
                                marker=("-charset\nfilename=UTF8", "\n"))
        check_output_target(config, "список файлов", survivors_path(job.manifest_path),
                            marker='{\n "checked_at"')
    except ConfigError as exc:
        raise ReviewError(str(exc)) from exc

    result = VerifyResult(kind=job.kind)
    originals: set[archivegate.Identity] = set()
    backup_root = Path(job.backup).resolve() if job.backup else None
    unchanged: list[JobItem] = []
    for item in job.items:
        result.checked += 1
        try:
            relative = _relative_item(gate, item)
            digest, size, identity, _ = gate.digest(relative)
        except (OSError, archivegate.UnsafePath):
            result.missing.append(item.path)
            continue
        originals.add(identity)
        if digest != item.sha256 or size != item.size:
            result.changed_before_write.append(item.path)
            continue
        unchanged.append(item)
    survivors: list[JobItem] = []
    for item in unchanged:
        if (backup_root is None or not item.backup_path
                or not _valid_backup(item, item.backup_path, backup_root, originals)):
            result.invalid_backup.append(item.path)
            continue
        survivors.append(item)
        result.matched += 1

    result.excluded = len(job.items) - len(survivors)
    if job.args_path:
        publish_text(job.args_path, render_args(survivors, kind=job.kind), durable=True)
    write_survivors(job, survivors)
    # При обрыве между публикациями следующая проверка обнаружит расхождение,
    # а повторная проверка до запуска соберёт оба файла из исходного манифеста.
    written_items(job)
    return result


def _mtime_preserved(item: JobItem) -> bool:
    """`-P` обязан сохранить время изменения файла.

    Допуск — две секунды: время восстанавливается с точностью файловой системы,
    а не побитно. Расхождение больше означает, что ключ не сработал, и архив для
    синхронизаторов выглядит как заново изменённый целиком.
    """
    if not item.mtime_ns:
        return True
    try:
        actual = os.stat(paths.extended(item.path)).st_mtime_ns
    except OSError:
        return False
    return abs(actual - item.mtime_ns) <= 2_000_000_000


def verify_after(config, job: Job) -> VerifyResult:
    """Сверка того, что записано, с тем, что задание обещало записать.

    Проверяются все записываемые теги, а не только широта и долгота: задание
    пишет ещё `GPSMapDatum`, `GPSDateStamp` и `GPSTimeStamp` и обещает сохранить
    время изменения файла. Проверка одних координат оставляла три обещания без
    подтверждения.
    """
    from ..metadata.exiftool import chunks  # noqa: PLC0415
    from ..scanner.runner import ExifToolPool  # noqa: PLC0415
    from ..metadata.normalize import parse_coordinate  # noqa: PLC0415

    gate = _archive_gate(config, job)
    selected = written_items(job)
    result = VerifyResult(kind=job.kind, checked=len(selected))
    items = []
    for item in selected:
        try:
            _relative_item(gate, item)
        except (OSError, archivegate.UnsafePath):
            result.missing.append(item.path)
        else:
            items.append(item)
    by_path = {paths.path_key(item.path): item for item in items}
    tags = ("GPSLatitude", "GPSLongitude", "GPSLatitudeRef", "GPSLongitudeRef",
            "GPSAltitude", "GPSMapDatum", "GPSDateStamp", "GPSTimeStamp")
    if job.kind == KIND_ALTITUDE:
        tags = ("GPSAltitude", "GPSAltitudeRef")

    with ExifToolPool(config.exiftool_path,
                      size=max(1, min(4, config.processing.io_workers))) as pool:
        for block in chunks([item.path for item in items], 400):
            records, failed = pool.read(block, tags=tags,
                                       duplicates=job.kind == KIND_ALTITUDE)
            failed_keys = {paths.path_key(path) for path in failed}
            for path in block:
                key = paths.path_key(path)
                item = by_path.get(key)
                if item is None:
                    continue
                if key in failed_keys:
                    result.missing.append(item.path)
                    continue
                record = records.get(key)
                if record is None:
                    result.missing.append(item.path)
                    continue
                if job.kind == KIND_ALTITUDE:
                    # Задание снимает высоту и из EXIF, и из XMP, а без `-a`
                    # ExifTool отдаёт уцелевшую копию под её группой —
                    # `XMP:GPSAltitude`. Проверка одного EXIF-ключа называла
                    # такой файл чистым (FINDINGS, 2026-10-17).
                    altitude = next(
                        (value for name, value in record.items()
                         if name.rsplit(":", 1)[-1] in tags
                         and value not in (None, "")), None)
                    if altitude is not None:
                        result.mismatched.append(
                            {"path": item.path, "expected": "нет GPSAltitude и GPSAltitudeRef",
                             "actual": str(altitude)})
                    elif not _mtime_preserved(item):
                        result.mismatched.append(
                            {"path": item.path,
                             "expected": "время изменения файла сохранено (-P)",
                             "actual": "время изменения переписано"})
                    else:
                        result.matched += 1
                    continue

                latitude = parse_coordinate(
                    record.get("Composite:GPSLatitude", record.get("EXIF:GPSLatitude")),
                    record.get("EXIF:GPSLatitudeRef"))
                longitude = parse_coordinate(
                    record.get("Composite:GPSLongitude",
                               record.get("EXIF:GPSLongitude")),
                    record.get("EXIF:GPSLongitudeRef"))
                if latitude is None or longitude is None:
                    result.mismatched.append(
                        {"path": item.path,
                         "expected": f"{item.latitude:.6f}, {item.longitude:.6f}",
                         "actual": "координат нет"})
                    continue
                close = (abs(latitude - (item.latitude or 0)) <= TOLERANCE_DEGREES
                         and abs(longitude - (item.longitude or 0)) <= TOLERANCE_DEGREES)
                if not close:
                    result.mismatched.append(
                        {"path": item.path,
                         "expected": f"{item.latitude:.6f}, {item.longitude:.6f}",
                         "actual": f"{latitude:.6f}, {longitude:.6f}"})
                    continue

                problem = _tag_mismatch(item, record)
                if problem is not None:
                    result.mismatched.append({"path": item.path, **problem})
                    continue
                result.matched += 1
    return result


def _tag_mismatch(item: JobItem, record: dict) -> dict | None:
    """Первое расхождение по остальным обещаниям задания либо None."""
    datum = record.get("EXIF:GPSMapDatum", record.get("GPSMapDatum"))
    if str(datum or "").strip() != "WGS-84":
        return {"expected": "GPSMapDatum=WGS-84", "actual": str(datum or "нет тега")}

    stamp = _gps_stamp(item.gps_utc)
    if stamp:
        date = str(record.get("EXIF:GPSDateStamp",
                              record.get("GPSDateStamp")) or "").strip()
        time = str(record.get("EXIF:GPSTimeStamp",
                              record.get("GPSTimeStamp")) or "").strip()
        # ExifTool может дополнить целую секунду нулевой дробной частью.
        # Любая ненулевая доля или произвольный хвост — уже расхождение.
        if date != stamp[0] or re.fullmatch(re.escape(stamp[1]) + r"(?:\.0+)?", time) is None:
            return {"expected": f"GPS UTC {stamp[0]} {stamp[1]}",
                    "actual": f"{date or 'нет даты'} {time or 'нет времени'}"}

    if not _mtime_preserved(item):
        return {"expected": "время изменения файла сохранено (-P)",
                "actual": "время изменения переписано"}
    return None


def instructions(job: Job, exiftool_path) -> list[str]:
    """Что человеку сделать дальше. Команда не запускается приложением."""
    return [
        "Задание сформировано. Приложение в оригиналы не пишет — запись выполняете вы:",
        "",
        f"  1. photoorg geo verify-write --manifest {job.manifest_path} --before",
        f'  2. "{exiftool_path}" -@ "{job.args_path}"',
        f"  3. photoorg geo verify-write --manifest {job.manifest_path}",
        "",
        f"Резервная копия проверена по SHA-256 для каждого файла: {job.backup}",
        f"Файлов в задании: {len(job.items)}",
        "",
        "ExifTool сам пропустит файл, размер которого изменился после шага 1, и "
        "сообщит «files failed condition» с ненулевым кодом возврата. Это "
        "означает подмену файла синхронизацией, а не ошибку задания: повторите "
        "шаги 1–3. Повторный запуск того же .args по уже записанным файлам тоже "
        "не пройдёт условие — задание одноразовое.",
    ]
