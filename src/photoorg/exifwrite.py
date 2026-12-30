r"""Запись метаданных в оригиналы (этап 4 плана дашборда).

До этого этапа приложение оригиналы только читало и переносило: запись
координат существовала как **задание** для ExifTool, которое запускал человек
(`geo/writejob.py`). Здесь та же дисциплина обобщается с координат на
произвольные теги, а запуск переходит к приложению. Порядок остаётся жёстким, и
каждый шаг существует из-за конкретного риска:

1. **план** — что и во сколько файлов будет записано, со снимком прежних
   значений. План ничего не пишет и показывается человеку целиком;
2. **копия оригинала** — обязательная, на том же томе, рядом с корзиной. Без неё
   «обратимо» было бы обещанием: ExifTool переписывает файл на месте, и вернуть
   прежнее содержимое иначе неоткуда;
3. **сверка перед записью** — контрольная сумма пересчитывается прямо перед
   действием. Архив синхронизируется Syncthing и Resilio, и между планом и
   записью реплика могла подменить файл. Такой файл не трогается;
4. **запись** одним заданием `-@ argfile` с `-overwrite_original_in_place`;
5. **сверка после записи** — записалось ли ровно то, что обещано, и сохранилось
   ли время изменения файла;
6. **откат** — по снимку тегов, а не по «поставить пусто»: тег, которого не
   было, после отката обязан снова отсутствовать. Откат отказывается работать,
   если файл изменился после записи: тогда он вернул бы теги поверх чужой работы.

Три отдельных действия, а не флаги одного:

* `tags` — разрешённые теги из редактора. Список закрыт: форма в браузере не
  должна уметь писать в оригинал произвольный тег;
* `dates` — действующая дата съёмки в EXIF. По умолчанию **отказывается**
  трогать файлы, у которых дата пришла из самого EXIF или XMP: там уже есть
  показание камеры, и переписывать его молча нечем оправдать;
* `file-date` — время изменения файла по дате съёмки. Единственное действие без
  `-P`, потому что менять mtime и есть его смысл.

`-overwrite_original` с созданием `_original` рядом не используется: он создаёт
новые файлы внутри синхронизируемого архива.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PureWindowsPath

from . import archivegate, fileops, paths
from .db import utcnow
from .metadata.normalize import FILE_SOURCES
from .review import AUTHOR, ReviewError, audit

KIND_TAGS = "tags"
KIND_DATES = "dates"
KIND_FILE_DATE = "file-date"
KINDS = (KIND_TAGS, KIND_DATES, KIND_FILE_DATE)

KIND_TITLES = {
    KIND_TAGS: "теги",
    KIND_DATES: "дата съёмки в EXIF",
    KIND_FILE_DATE: "дата файла по дате съёмки",
}

STAGE = "exif-write"

#: Каталог копий внутри корзины. Это не пакет удаления: оригиналы остаются на
#: месте, а здесь лежит их состояние до записи.
BACKUP_DIR = "exif-backup"
FILES_DIR = "files"
MANIFEST_NAME = "manifest.jsonl"

STATUS_PLANNED = "planned"
STATUS_WRITTEN = "written"
STATUS_CHANGED = "changed-before-write"
STATUS_FAILED = "failed"
STATUS_MISMATCHED = "mismatched"
STATUS_ROLLED_BACK = "rolled-back"
ROLLBACK_STATUSES = (STATUS_WRITTEN, STATUS_PLANNED, STATUS_MISMATCHED)

BATCH_PLANNED = "planned"
BATCH_WRITTEN = "written"
BATCH_FAILED = "failed"
BATCH_ROLLED_BACK = "rolled-back"

#: Теги, которые приложению разрешено писать. Список закрыт намеренно: редактор
#: в браузере, умеющий писать произвольный тег, — это способ испортить архив
#: одной опечаткой в имени поля.
WRITABLE_TAGS = {
    "DateTimeOriginal": "дата и время съёмки",
    "CreateDate": "дата создания файла камерой",
    "Artist": "автор съёмки",
    "Copyright": "правообладатель",
    "ImageDescription": "описание кадра",
    "UserComment": "заметка",
}

#: Теги действующей даты. `ModifyDate` сюда не входит: это время последнего
#: изменения файла камерой, а не время съёмки, и подменять его датой съёмки
#: значило бы стереть ещё один факт.
DATE_TAGS = ("DateTimeOriginal", "CreateDate")

#: Источники даты, которые запись по умолчанию не переписывает: показание
#: камеры уже есть, и человеку придётся сказать об этом отдельно. Список общий
#: с лентой происхождения и заменой датой файла (`FILE_SOURCES`): здесь не было
#: `media-created`, и запись `CreateDate` ложилась поверх даты контейнера
#: молча (ревью 2026-10-26).
AUTHORITATIVE_SOURCES = FILE_SOURCES


class ExifWriteError(ReviewError):
    """Запись невозможна. Частичного выполнения без отчёта не бывает."""


@dataclass
class PlanItem:
    media_id: int
    rel_path: str
    path: str
    tags_before: dict = field(default_factory=dict)
    tags_after: dict = field(default_factory=dict)
    sha256: str = ""
    size: int = 0
    mtime_ns: int = 0
    #: Том и номер файла, снятые у открытого дескриптора перед копией
    #: оригинала. По ним запись отказывается от файла, подменённого после.
    identity: object | None = None
    read_problem: str | None = None

    @property
    def changes(self) -> list[tuple[str, str | None, str | None]]:
        """Структурированный diff: тег, было, стало. Порядок устойчив.

        Только по ключам `tags_after`: запись пишет ровно их (`render_args`), а
        удаление тега — это ключ со значением `None`, а не отсутствие ключа.
        `tags_before` держит все разрешённые теги файла ради отката, и по
        объединению ключей нетронутая дата съёмки шла в план как «удалить», а
        файл со значениями «уже такими» проходил полный цикл записи (ревью
        2026-10-25).
        """
        names = sorted(self.tags_after)
        return [(name, self.tags_before.get(name), self.tags_after.get(name))
                for name in names
                if self.tags_before.get(name) != self.tags_after.get(name)]


@dataclass
class Refusal:
    rel_path: str
    reason: str


@dataclass
class WritePlan:
    kind: str
    items: list = field(default_factory=list)
    refused: list = field(default_factory=list)

    @property
    def bytes(self) -> int:
        """Сколько будет скопировано в резервную копию. Это цена обратимости."""
        return sum(item.size for item in self.items)


@dataclass
class WriteResult:
    batch_id: str
    kind: str
    root: str
    args_path: str
    requested: int = 0
    written: int = 0
    skipped: int = 0
    failed: int = 0
    items: list = field(default_factory=list)
    output: str = ""

    @property
    def ok(self) -> bool:
        return not self.failed


# --- расположение копий -----------------------------------------------------

def backup_root(config) -> Path:
    """Каталог копий оригиналов. Требования те же, что у корзины, и по той же
    причине: копия обязана делаться на томе архива, иначе резервное копирование
    станет перекачкой десятков гигабайт по сети."""
    if not config.trash.enabled:
        raise ExifWriteError(
            "Запись в оригиналы недоступна: в config.toml нет [trash].path. "
            "Копия оригинала обязательна, а класть её некуда — записи без "
            "копии в приложении не существует.")
    if not fileops.same_volume(config.archive.path, config.trash.path):
        raise ExifWriteError(
            f"Каталог копий {config.trash.path} сейчас не на том же томе, что "
            f"архив {config.archive.path}. Копирование пошло бы по сети — это "
            "отказ, а не повод копировать.")
    return Path(config.trash.path) / config.archive_id / BACKUP_DIR


def batch_root(config, batch_id: str) -> Path:
    if not batch_id or not all(char in "0123456789abcdef" for char in batch_id):
        raise ExifWriteError(f"Неверный идентификатор пакета: {batch_id!r}")
    return backup_root(config) / batch_id


# --- план -------------------------------------------------------------------

SELECT_QUERY = """
SELECT f.id, f.rel_path, f.size, f.state, mm.datetime_source,
       ed.effective_at, ed.confidence
FROM media_files f
LEFT JOIN media_metadata mm ON mm.media_id = f.id
LEFT JOIN media_effective_dates ed ON ed.media_id = f.id
WHERE f.id IN ({placeholders})
"""


def exif_datetime(value: str | None) -> str | None:
    """ISO-время в форму EXIF `YYYY:MM:DD HH:MM:SS`."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).rstrip("Z"))
    except ValueError:
        return None
    return moment.strftime("%Y:%m:%d %H:%M:%S")


def _desired_tags(kind: str, row: dict, values: dict) -> dict:
    if kind == KIND_TAGS:
        return dict(values)
    if kind == KIND_DATES:
        stamp = exif_datetime(row["effective_at"])
        return {tag: stamp for tag in DATE_TAGS} if stamp else {}
    return {}


def plan(config, conn, media_ids, *, kind: str = KIND_TAGS,
         values: dict | None = None, allow_authoritative: bool = False,
         progress=None) -> WritePlan:
    """Что будет записано. Ничего не пишет и файлов не трогает.

    Прежние значения читаются из самих файлов, а не из индекса: индекс мог
    устареть, а откат обязан вернуть то, что в файле есть сейчас.
    """
    if kind not in KINDS:
        raise ExifWriteError(f"Неизвестный вид записи: {kind!r}")
    values = {name: (None if value == "" else value)
              for name, value in (values or {}).items()}
    if kind == KIND_TAGS:
        unknown = sorted(set(values) - set(WRITABLE_TAGS))
        if unknown:
            raise ExifWriteError(
                f"Приложению не разрешено писать теги: {', '.join(unknown)}. "
                f"Разрешены: {', '.join(sorted(WRITABLE_TAGS))}.")
        if not values:
            raise ExifWriteError("Не задано ни одного значения")
        # Значения проверяются здесь, а не при сборке файла аргументов: к тому
        # моменту оригиналы уже скопированы, и отказ обходится дороже.
        for name, value in values.items():
            _argfile_value(name, value)

    ordered = list(dict.fromkeys(int(value) for value in media_ids))
    if not ordered:
        raise ExifWriteError("Не выбрано ни одного кадра")

    placeholders = ",".join("?" * len(ordered))
    rows = {row["id"]: dict(row) for row in conn.execute(
        SELECT_QUERY.format(placeholders=placeholders), ordered)}
    missing = [value for value in ordered if value not in rows]
    if missing:
        raise ExifWriteError(
            f"В индексе нет кадров: {', '.join(str(v) for v in missing[:10])}")

    from .scanner import Walker  # noqa: PLC0415 — scanner тянет метаданные

    walker = Walker(config.archive.path)
    result = WritePlan(kind=kind)
    candidates: list[PlanItem] = []
    for media_id in ordered:
        row = rows[media_id]
        if row["state"] != "indexed":
            result.refused.append(Refusal(row["rel_path"], "файла нет в архиве"))
            continue
        if kind == KIND_DATES:
            if not row["effective_at"]:
                result.refused.append(Refusal(
                    row["rel_path"], "действующей даты нет — писать нечего"))
                continue
            if (row["datetime_source"] in AUTHORITATIVE_SOURCES
                    and row["confidence"] != "override"
                    and not allow_authoritative):
                result.refused.append(Refusal(
                    row["rel_path"],
                    f'дата взята из {row["datetime_source"]} — в файле уже есть '
                    "показание камеры. Перезапись требует отдельного согласия"))
                continue
        if kind == KIND_FILE_DATE and not row["effective_at"]:
            result.refused.append(Refusal(
                row["rel_path"], "действующей даты нет — по чему ставить mtime"))
            continue
        if "\n" in row["rel_path"] or "\r" in row["rel_path"]:
            # Отказ по одному кадру здесь, а не всему заданию при сборке файла
            # аргументов: к тому моменту оригиналы остальных уже скопированы
            # (см. `_argfile_path`).
            result.refused.append(Refusal(
                row["rel_path"], "в имени файла перевод строки — ExifTool "
                "принял бы остаток имени за опции записи; переименуйте файл"))
            continue

        path = walker.plain(row["rel_path"])
        candidates.append(PlanItem(
            media_id=media_id, rel_path=row["rel_path"], path=path,
            tags_after=_desired_tags(kind, row, values)))

    if candidates:
        _read_before(config, candidates, kind=kind, progress=progress)

    for item in candidates:
        if item.read_problem is not None or not item.sha256:
            result.refused.append(Refusal(
                item.rel_path, item.read_problem or "файл недоступен"))
            continue
        if kind == KIND_FILE_DATE and not item.tags_before.get("DateTimeOriginal"):
            # Запись копирует `DateTimeOriginal` самого файла (`render_args`), а
            # не действующую дату базы. Без тега она не делала ничего, и кадр,
            # пропущенный планом по одной лишь `effective_at`, всплывал отказом
            # сверки уже после копирования оригинала (ревью 2026-10-26).
            result.refused.append(Refusal(
                item.rel_path, "в файле нет DateTimeOriginal — время изменения "
                "ставить не по чему; сначала запишите дату съёмки (--dates)"))
            continue
        if kind != KIND_FILE_DATE and not item.changes:
            result.refused.append(Refusal(
                item.rel_path, "значения уже такие — записывать нечего"))
            continue
        if kind != KIND_FILE_DATE:
            try:
                for name in item.tags_after:
                    _argfile_value(name, item.tags_before.get(name))
            except ExifWriteError as exc:
                result.refused.append(Refusal(
                    item.rel_path, f"прежнее значение не получится вернуть: {exc}"))
                continue
        result.items.append(item)
    return result


def _read_before(config, items: list[PlanItem], *, kind: str, progress=None) -> None:
    """Снимок текущих значений тегов и контрольных сумм."""
    wanted = _readable_tags(kind)
    gate = archivegate.Gate(config.archive.path)
    snapshots = {}
    for item in items:
        try:
            item.sha256, item.size, item.identity, info = gate.digest(item.rel_path)
            item.path = gate.path_of(item.rel_path)
            item.mtime_ns = info.st_mtime_ns
            snapshots[item.path] = _stat_version(info)
        except (OSError, archivegate.UnsafePath) as exc:
            item.read_problem = f"файл недоступен: {exc}"
    records = _read_tags(config.exiftool_path, list(snapshots), wanted=wanted,
                         workers=config.processing.io_workers) if snapshots else {}
    for position, item in enumerate(items):
        if item.read_problem is None:
            record = records.get(paths.path_key(item.path))
            try:
                # На Windows stat по имени и fstat по дескриптору могут
                # возвращать различные времена создания одного файла.
                handle, _, info = gate.open(item.rel_path)
                handle.close()
                if _stat_version(info) != snapshots[item.path]:
                    item.read_problem = "файл изменился во время чтения тегов"
                elif record is None:
                    item.read_problem = "ExifTool не прочитал прежние значения"
                else:
                    item.tags_before = {
                        name: value for name in wanted
                        if (value := _tag_value(record, name)) is not None}
            except (OSError, archivegate.UnsafePath) as exc:
                item.read_problem = f"файл недоступен: {exc}"
        if progress:
            progress(position + 1, len(items))


def _stat_version(info) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _readable_tags(kind: str) -> tuple[str, ...]:
    if kind == KIND_FILE_DATE:
        return "DateTimeOriginal", "FileModifyDate"
    return tuple(sorted(WRITABLE_TAGS))


def _tag_value(record: dict, name: str) -> str | None:
    """Значение тега независимо от группы, в которой его вернул ExifTool."""
    for key in (f"EXIF:{name}", f"XMP:{name}", f"Composite:{name}", name,
                f"File:{name}"):
        if key in record and record[key] not in (None, ""):
            return str(record[key])
    return None


# --- задание ExifTool -------------------------------------------------------

def _argfile_value(name: str, value: str | None) -> str:
    """Строка `-Тег=значение` для файла аргументов ExifTool.

    Файл аргументов разбирается **построчно**: один аргумент — одна строка.
    Поэтому значение с переводом строки перестаёт быть значением и становится
    новыми аргументами: `'подпись\\n-overwrite_original\\n-Artist=…\\n<путь>'`
    из редактора в браузере превращался в произвольные опции записи, вплоть до
    записи в чужой файл (FINDINGS, 2026-08-15). Экранирования у `-@` для этого
    нет, поэтому такое значение отвергается, а не чинится.
    """
    if value is None:
        return f"-{name}="
    text = str(value)
    if "\n" in text or "\r" in text:
        raise ExifWriteError(
            f"Значение тега {name} содержит перевод строки. Файл аргументов "
            "ExifTool разбирается построчно, и такое значение стало бы "
            "отдельными опциями записи, а не текстом тега.")
    return f"-{name}={text}"


def _argfile_path(path: str) -> str:
    """Строка пути для файла аргументов ExifTool.

    Тот же барьер, что у значений, и по той же причине: путь с переводом строки
    распадается на несколько аргументов, и хвост имени вида `-all=` становится
    опцией записи в оригиналы блока. В Win32 такого имени не бывает, на рабочем
    контуре оно возможно — клиент CIFS отображает зарезервированные символы
    обратно в управляющие. Чтение метаданных такой путь просто не подаёт
    (`metadata/exiftool.py`, FINDINGS 2026-10-10); записи нужен отказ: задание,
    охватившее не то, что показал план, хуже несостоявшегося.
    """
    text = str(path)
    if "\n" in text or "\r" in text:
        raise ExifWriteError(
            f"Путь {text!r} содержит перевод строки. Файл аргументов ExifTool "
            "разбирается построчно, и остаток имени стал бы отдельными опциями "
            "записи. Переименуйте файл и повторите scan.")
    return text


def render_args(items: list[PlanItem], *, kind: str) -> str:
    """Файл аргументов. Один блок на файл, каждый со своим барьером по размеру.

    Барьер `-if $FileSize# == N` работает уже в момент записи, когда приложение
    файл не держит: между сверкой суммы и запуском ExifTool остаётся окно, в
    котором синхронизация всё ещё может подменить файл.
    """
    lines: list[str] = []
    for item in items:
        lines += ["-charset", "filename=UTF8", "-charset", "exiftool=UTF8",
                  "-overwrite_original_in_place"]
        if kind != KIND_FILE_DATE:
            # Время изменения файла сохраняется: иначе архив после записи
            # выглядит для синхронизаторов как изменённый целиком.
            lines.append("-P")
        lines += ["-if", f"$FileSize# == {item.size}"]
        if kind == KIND_FILE_DATE:
            lines.append("-FileModifyDate<DateTimeOriginal")
        else:
            for name, value in sorted(item.tags_after.items()):
                lines.append(_argfile_value(name, value))
        lines += [_argfile_path(item.path), "-execute"]
    return "\n".join(lines) + "\n"


def render_rollback_args(items: list[dict]) -> str:
    """Откат восстанавливает только теги, которые передавались при записи."""
    lines: list[str] = []
    for position, item in enumerate(items):
        lines += ["-charset", "filename=UTF8", "-charset", "exiftool=UTF8",
                  "-overwrite_original_in_place", "-P"]
        # Размер снят вместе с проверенной суммой, а не взят из старого плана:
        # после записи он уже другой. Условие проверит его в самом ExifTool.
        lines += ["-if", f"$FileSize# == {item['current_size']}"]
        for name, value in sorted(_rollback_expectation(item).items()):
            lines.append(_argfile_value(name, value))
        lines += ["-echo3", f"photoorg rollback item {position}",
                  _argfile_path(item["path"]), "-execute"]
    return "\n".join(lines) + "\n"


def _updated_targets(output: str) -> set[int]:
    """`-echo3` выводит маркер после результата своего блока, включая последний."""
    updated: set[int] = set()
    successful = False
    for line in output.splitlines():
        line = line.strip()
        if line == "1 image files updated":
            successful = True
        elif line.startswith("photoorg rollback item "):
            position = line.removeprefix("photoorg rollback item ")
            if successful and position.isascii() and position.isdecimal():
                updated.add(int(position))
            successful = False
    return updated


#: Бюджет времени на задание ExifTool: постоянная часть плюс доля на файл.
#: Запись идёт в оригиналы на сетевой шаре, и зависание процесса (потеря связи,
#: файл занят репликой) держало вызывающего вечно — вместе с `catalog.lock`, то
#: есть веб и соседние этапы стояли без признака сброса (FINDINGS, 2026-09-20).
#: Числа с запасом: пакет из 500 файлов получает почти полчаса, а не минуту.
RUN_TIMEOUT_BASE_SECONDS = 120.0
RUN_TIMEOUT_PER_FILE_SECONDS = 3.0


def _run(config, args_path: Path, *, files: int = 1, cwd: Path | None = None) -> tuple[int, str]:
    """Запуск ExifTool одним заданием. Код возврата 1 — это «часть файлов не
    прошла условие», а не общий отказ, и разбирается сверкой после записи.

    Истечение бюджета — отказ задания целиком: процесс убивается, а что он успел
    записать, выясняет сверка после записи по суммам файлов. Ждать дальше нечего
    — незавершённый ExifTool не отпустит ни файл, ни замок.
    """
    budget = RUN_TIMEOUT_BASE_SECONDS + RUN_TIMEOUT_PER_FILE_SECONDS * max(1, files)
    try:
        process = subprocess.run(
            [str(config.exiftool_path), "-@", str(args_path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
            timeout=budget, cwd=cwd)
    except subprocess.TimeoutExpired as exc:
        output = "".join(
            part.decode("utf-8", "replace") if isinstance(part, bytes) else part
            for part in (exc.stdout, exc.stderr) if part)
        return -1, (f"{output}\nExifTool не завершился за {budget:.0f} с на "
                    f"{files} файлах и был снят. Что успело записаться, "
                    "показывает сверка после записи").strip()
    return process.returncode, (process.stdout or "") + (process.stderr or "")


def args_dir(config) -> Path:
    path = Path(config.storage.exports)
    path.mkdir(parents=True, exist_ok=True)
    return path


# --- предпросмотр в XMP -----------------------------------------------------

def sidecars(config, plan: WritePlan) -> Path:
    """XMP-предпросмотр: те же значения, но рядом с файлом, а не в нём.

    Sidecar — штатный режим предпросмотра, а не отдельная функция для энтузиаста
    (раздел 12.7). Оригинал при этом не открывается на запись ни разу: ExifTool
    читает его и создаёт отдельный файл.
    """
    if plan.kind == KIND_FILE_DATE:
        raise ExifWriteError(
            "Время изменения файла в XMP не описывается: у этого действия нет "
            "предпросмотра в sidecar, есть только список файлов")
    # К метке времени — уникальный суффикс: две сборки в одну секунду (двойной
    # клик, повторная отправка формы) попадали в один каталог, `mkdir(exist_ok)`
    # подмешивал новые .xmp к прежним, и человек принимал решение о записи в
    # оригиналы по чужим значениям (FINDINGS, 2026-09-19).
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = args_dir(config) / f"exif-sidecar-{stamp}-{uuid.uuid4().hex[:8]}"
    target.mkdir(parents=True, exist_ok=True)

    lines: list[str] = []
    written: list[Path] = []
    for number, item in enumerate(plan.items, start=1):
        # Имя достаётся из каноничного пути базы, а не из `Path`: на Linux тот
        # не увидел бы в нём разделителей и вернул бы всю строку одним «именем».
        name = PureWindowsPath(item.rel_path).stem.replace("%", "_")
        out = target / f"{number:04d}-{name}.xmp"
        written.append(out)
        source, sidecar = _argfile_path(item.path), _argfile_path(out.name)
        lines += ["-charset", "filename=UTF8", "-charset", "exiftool=UTF8",
                  "-tagsfromfile", "@", "-all:all", "-o", sidecar,
                  source, "-execute"]
        lines += ["-charset", "filename=UTF8", "-charset", "exiftool=UTF8",
                  "-overwrite_original_in_place"]
        for tag, value in sorted(item.tags_after.items()):
            lines.append(_argfile_value(tag, value))
        lines += [sidecar, "-execute"]

    args_path = target / "sidecar.args"
    args_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    code, output = _run(config, args_path.absolute(), files=len(written), cwd=target)
    if code not in (0, 1):
        # Молчаливый отказ здесь дороже, чем кажется: человек принимает решение
        # о записи в оригиналы по этому предпросмотру, а каталог без части .xmp
        # выглядит ровно как каталог с полным предпросмотром
        # (FINDINGS, 2026-08-15).
        raise ExifWriteError(
            f"ExifTool не собрал предпросмотр (код {code}): {output.strip()}")
    missing = [out.name for out in written if not out.is_file()]
    if missing:
        raise ExifWriteError(
            f"Предпросмотр неполон: не создано файлов {len(missing)} из "
            f"{len(written)} (например, {missing[0]}). {output.strip()}")
    return target


# --- запись -----------------------------------------------------------------

def _copy_original(item: PlanItem, files_root: Path) -> tuple[str, str | None]:
    """Копия оригинала со сверкой. Возвращает (путь копии, причина отказа)."""
    # Копии складываются деревом, повторяющим архив, поэтому относительный путь
    # базы здесь встречается с файловой системой и обязан быть переведён: без
    # этого на Linux получился бы один файл с обратными слэшами в имени, а
    # `exif rollback` искал бы копию по дереву и не находил.
    target = files_root / archivegate.to_fs(item.rel_path)
    try:
        def verify_copy(temporary):
            digest, size = fileops.sha256_of(temporary)
            if digest != item.sha256 or size != item.size:
                raise ExifWriteError("копия не совпала с оригиналом по SHA-256")

        with (open(paths.extended(item.path), "rb") as source,
              fileops.publishing(target, binary=True, durable=True,
                                 before_replace=verify_copy) as destination):
            shutil.copyfileobj(source, destination, length=fileops.READ_CHUNK)
    except (OSError, ExifWriteError) as exc:
        return "", f"копия не создана: {exc}"
    return str(target), None


def apply(config, conn, plan: WritePlan, *, author: str = AUTHOR,
          force_large: bool = False, progress=None) -> WriteResult:
    """Записывает план в оригиналы. Вызывающий обязан держать `WriterLock`.

    Порядок ровно тот, что описан в шапке модуля, и он не переставляется:
    сначала копия, потом сверка, потом запись. Обрыв на любом шаге оставляет
    состояние, из которого возможен откат, — или не оставляет записи вовсе.
    """
    from . import preflight  # noqa: PLC0415 — тянет backup, нужен только здесь

    require_schema(conn)
    if not plan.items:
        raise ExifWriteError("В плане нет ни одного файла к записи")
    # До первого изменённого байта в архиве: проверенная копия базы и отметка
    # приёмки. Откат опирается на копии оригиналов и на строки в базе — обе
    # опоры исчезают вместе с базой, если та окажется испорченной.
    preflight.guard(config, conn, operation="Запись EXIF")
    limit = config.trash.batch_max
    if len(plan.items) > limit and not force_large:
        raise ExifWriteError(
            f"В пакете {len(plan.items)} файлов при пределе {limit}. Запись "
            "меняет содержимое файлов внутри синхронизируемого архива: пакет "
            "такого размера разойдётся по репликам за минуты. Подтвердите "
            "размер явно.")

    batch_id = uuid.uuid4().hex
    root = batch_root(config, batch_id)
    files_root = root / FILES_DIR
    files_root.mkdir(parents=True, exist_ok=True)
    args_path = args_dir(config) / f"exif-{plan.kind}-{batch_id[:8]}.args"
    result = WriteResult(batch_id=batch_id, kind=plan.kind, root=str(root),
                         args_path=str(args_path), requested=len(plan.items))

    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "INSERT INTO exif_write_batches (batch_id, archive_id, kind, root, "
        "args_path, requested, status, author, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (batch_id, config.archive_id, plan.kind, str(root), str(args_path),
         len(plan.items), BATCH_PLANNED, author, utcnow()))
    conn.commit()

    gate = archivegate.Gate(config.archive.path)
    survivors: list[PlanItem] = []
    outcomes: list[dict] = []
    manifest = root / MANIFEST_NAME
    with open(manifest, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps({
            "kind": "batch", "batch_id": batch_id, "operation": plan.kind,
            "archive_id": config.archive_id, "archive_path": config.archive.path,
            "created_at": utcnow(), "requested": len(plan.items),
        }, ensure_ascii=False) + "\n")
        handle.flush()

        for position, item in enumerate(plan.items):
            outcome = {"item": item, "status": STATUS_PLANNED, "detail": None,
                       "backup": None}
            try:
                # Путь оригинала берётся у шлюза, а не складывается из строк:
                # подменённый junction'ом каталог увёл бы и копию оригинала, и
                # саму запись за пределы архивного корня.
                digest, size, identity, _ = gate.digest(item.rel_path)
                item.path = gate.path_of(item.rel_path)
                item.identity = identity
            except archivegate.UnsafePath as exc:
                outcome.update(status=STATUS_FAILED, detail=str(exc))
                outcomes.append(outcome)
                continue
            except OSError as exc:
                outcome.update(status=STATUS_FAILED, detail=f"файл недоступен: {exc}")
                outcomes.append(outcome)
                continue
            if digest != item.sha256 or size != item.size:
                # Между планом и записью файл подменила синхронизация. Записать
                # теги в другой файл хуже, чем не записать их вовсе.
                outcome.update(status=STATUS_CHANGED,
                               detail="содержимое изменилось после составления плана")
                outcomes.append(outcome)
                continue

            backup, problem = _copy_original(item, files_root)
            if problem:
                outcome.update(status=STATUS_FAILED, detail=problem)
                outcomes.append(outcome)
                continue
            outcome["backup"] = backup
            survivors.append(item)
            outcomes.append(outcome)
            handle.write(json.dumps({
                "kind": "item", "media_id": item.media_id,
                "rel_path": item.rel_path, "backup_path": backup,
                "sha256_before": item.sha256, "size_before": item.size,
                "mtime_ns_before": item.mtime_ns,
                "tags_before": item.tags_before, "tags_after": item.tags_after,
                "copied_at": utcnow(),
            }, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
            if progress:
                progress(position + 1, len(plan.items))

    fileops.sync_directory(root)
    fileops.sync_directory(root.parent)

    # ExifTool получает имена, а не дескрипторы, поэтому последняя проверка —
    # прямо перед запуском: родитель тот же и файл тот же, что открывался при
    # снятии суммы. Иначе между копией оригинала и записью остаётся окно, в
    # котором каталог можно подменить.
    ready: list[PlanItem] = []
    by_id = {id(item): outcome for outcome in outcomes for item in [outcome["item"]]}
    for item in survivors:
        try:
            gate.recheck_parent(item.rel_path)
            if archivegate.identity_of(item.path) != item.identity:
                raise archivegate.UnsafePath(
                    "файл подменён между копией оригинала и записью")
        except (archivegate.UnsafePath, OSError) as exc:
            by_id[id(item)].update(status=STATUS_FAILED, detail=str(exc))
            continue
        ready.append(item)
    survivors = ready

    if survivors:
        # Строки заводятся в базе **до** запуска ExifTool. Прежний порядок писал
        # их только после него, и прерванный на середине прогон оставлял пакет
        # `planned` без единого item'а: часть оригиналов уже изменена, а
        # `rollback` выбирает только `written` и отвечает «откатывать нечего»
        # (FINDINGS, 2026-08-12). Теперь состояние на диске описано в базе до
        # того, как оно возникло.
        # Сравнение по `id`, а не по значению: `PlanItem` — обычный dataclass,
        # и равенство у него полевое, как и у `by_id` выше.
        chosen = {id(item) for item in survivors}
        _prerecord(conn, result, [outcome for outcome in outcomes
                                  if id(outcome["item"]) in chosen])
        fileops.publish_text(args_path, render_args(survivors, kind=plan.kind), durable=True)
        code, output = _run(config, args_path, files=len(survivors))
        result.output = output.strip()
        _verify_after(config, survivors, outcomes, kind=plan.kind)
        if code not in (0, 1):
            result.output += f"\nExifTool завершился с кодом {code}"

    _record(conn, config, result, outcomes, author=author)
    return result


def _matches(name: str, expected, actual) -> bool:
    """Совпало ли прочитанное после записи с обещанным.

    Сравнение по первым 19 символам осмысленно только для даты: там ExifTool
    дописывает доли секунды и пояс, и формат «ГГГГ:ММ:ДД чч:мм:сс» — это ровно
    девятнадцать символов. Для остальных тегов то же усечение принимало
    обрезанную при записи строку за «записано ровно то, что обещано»
    (FINDINGS, 2026-08-15).
    """
    if actual is None:
        return False
    if name in DATE_TAGS:
        return str(actual).startswith(str(expected)[:19])
    return str(actual).strip() == str(expected).strip()


def _tags_match(record: dict | None, wanted: dict) -> str | None:
    """Совпал ли прочитанный файл с ожидаемым набором тегов. `None` — совпал.

    Один комплект правил на все сверки: после записи, перед откатом `planned` и
    после отката. Расходящиеся копии этой проверки означали бы, что «записано»
    и «откачено» подтверждаются по-разному.
    """
    if record is None:
        return "ExifTool не прочитал теги файла"
    for name, expected in sorted(wanted.items()):
        actual = _tag_value(record, name)
        if expected is None:
            if actual is not None:
                return f"{name}: тег остался — {actual}"
            continue
        if not _matches(name, expected, actual):
            return f"{name}: ожидалось {expected}, прочитано {actual or 'нет'}"
    return None


def _rollback_expectation(item: dict) -> dict:
    """Прежние значения затронутых тегов, включая их исходное отсутствие."""
    before = json.loads(item["tags_before"] or "{}")
    after = json.loads(item["tags_after"] or "{}")
    return {name: before.get(name) for name in after}


def _read_tags(executable, targets: list[str], *,
               wanted: tuple[str, ...] | None = None, workers: int = 1) -> dict[str, dict]:
    """Текущие значения записываемых тегов файлов. Ключ — `paths.path_key`."""
    from .metadata.exiftool import chunks  # noqa: PLC0415
    from .scanner.runner import ExifToolPool  # noqa: PLC0415

    wanted = wanted or tuple(sorted(WRITABLE_TAGS))
    records: dict[str, dict] = {}
    with ExifToolPool(executable, size=max(1, min(4, workers))) as pool:
        for block in chunks(targets, 400):
            found, failed = pool.read(block, tags=wanted, duplicates=False)
            failed_keys = {paths.path_key(path) for path in failed}
            records.update({
                key: record for key, record in found.items()
                if key not in failed_keys and record is not None and not any(
                    name.rsplit(":", 1)[-1].lower() == "error" and value
                    for name, value in record.items())})
    return records


def _verify_after(config, items: list[PlanItem], outcomes: list[dict], *,
                  kind: str) -> None:
    """Сверка записанного с обещанным. Молчаливого «наверное, записалось» нет."""
    by_item = {id(item): outcome for outcome in outcomes
               for item in [outcome["item"]]}
    by_path = {paths.path_key(item.path): item for item in items}

    records = _read_tags(config.exiftool_path, [item.path for item in items],
                         wanted=_readable_tags(kind), workers=config.processing.io_workers)

    for key, item in by_path.items():
        outcome = by_item[id(item)]
        record = records.get(key)
        if record is None:
            outcome.update(detail="после записи ExifTool не прочитал теги файла")
            continue
        try:
            digest, size = fileops.sha256_of(item.path)
        except OSError as exc:
            outcome.update(detail=f"после записи: {exc}")
            continue
        outcome["sha256_after"], outcome["size_after"] = digest, size

        if kind == KIND_FILE_DATE:
            taken = _tag_value(record, "DateTimeOriginal")
            actual = _tag_value(record, "FileModifyDate")
            same = bool(taken) and bool(actual) and actual.startswith(taken[:19])
            outcome.update(status=STATUS_WRITTEN if same else STATUS_MISMATCHED,
                           detail=None if same else
                           f"дата файла {actual or 'не прочитана'} против "
                           f"даты съёмки {taken or 'нет'}")
            continue

        problem = _tags_match(record, item.tags_after)
        if problem is None and kind != KIND_FILE_DATE and item.mtime_ns:
            try:
                now_ns = os.stat(paths.extended(item.path)).st_mtime_ns
            except OSError as exc:
                # Не подставлять прежнее значение: оно делало несостоявшуюся
                # проверку `-P` неотличимой от пройденной (ревью 2026-10-26).
                problem = f"время изменения после записи не прочитано: {exc}"
            else:
                if abs(now_ns - item.mtime_ns) > 2_000_000_000:
                    problem = "время изменения файла переписано, хотя обещан -P"
        outcome.update(status=STATUS_WRITTEN if problem is None else STATUS_MISMATCHED,
                       detail=problem)


def _prerecord(conn, result: WriteResult, outcomes: list[dict]) -> None:
    """Строки будущих изменений — до запуска ExifTool.

    Пишется всё, что нужно откату: путь копии оригинала, прежние и будущие теги,
    прежняя сумма. Статус — `planned`: файл ещё не тронут, и объявлять его
    изменённым нельзя. `_record` переводит эти строки в исход.
    """
    now = utcnow()
    conn.execute("BEGIN IMMEDIATE")
    for outcome in outcomes:
        item: PlanItem = outcome["item"]
        cursor = conn.execute(
            "INSERT INTO exif_write_items (batch_id, media_id, rel_path, "
            "backup_path, tags_before, tags_after, sha256_before, size_before, "
            "mtime_ns_before, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (result.batch_id, item.media_id, item.rel_path, outcome.get("backup"),
             json.dumps(item.tags_before, ensure_ascii=False),
             json.dumps(item.tags_after, ensure_ascii=False),
             item.sha256, item.size, item.mtime_ns, STATUS_PLANNED, now))
        outcome["row_id"] = int(cursor.lastrowid)
    conn.commit()


def _record(conn, config, result: WriteResult, outcomes: list[dict], *,
            author: str) -> None:
    """Одна короткая транзакция после файловой работы."""
    now = utcnow()
    conn.execute("BEGIN IMMEDIATE")
    for outcome in outcomes:
        item: PlanItem = outcome["item"]
        if outcome.get("row_id"):
            conn.execute(
                "UPDATE exif_write_items SET sha256_after = ?, size_after = ?, "
                "status = ?, detail = ?, resolved_at = ? WHERE id = ?",
                (outcome.get("sha256_after"), outcome.get("size_after"),
                 outcome["status"], outcome.get("detail"),
                 now if outcome["status"] not in (STATUS_WRITTEN, STATUS_PLANNED) else None,
                 outcome["row_id"]))
        else:
            conn.execute(
                "INSERT INTO exif_write_items (batch_id, media_id, rel_path, "
                "backup_path, tags_before, tags_after, sha256_before, size_before, "
                "mtime_ns_before, sha256_after, size_after, status, detail, "
                "created_at, resolved_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (result.batch_id, item.media_id, item.rel_path, outcome.get("backup"),
                 json.dumps(item.tags_before, ensure_ascii=False),
                 json.dumps(item.tags_after, ensure_ascii=False),
                 item.sha256, item.size, item.mtime_ns, outcome.get("sha256_after"),
                 outcome.get("size_after"), outcome["status"], outcome.get("detail"),
                 now, now if outcome["status"] != STATUS_WRITTEN else None))
        # Журнал ручных решений хранит старое и новое значение: без них запись в
        # оригинал остаётся фактом без содержания. Только для файлов, отданных
        # ExifTool (`row_id` — строка `planned` до запуска): отказ до записи
        # (файл подменён, копия не снята) попадал в журнал изменением тегов,
        # которого не было, — как и откат пишет журнал лишь по подтверждённым
        # (ревью 2026-10-26). Сам отказ остаётся строкой `exif_write_items`.
        if outcome.get("row_id"):
            audit(conn, action=f"exif-write-{result.kind}", object_type="media",
                  object_id=item.media_id,
                  old_value=json.dumps(item.tags_before, ensure_ascii=False),
                  new_value=json.dumps(item.tags_after, ensure_ascii=False),
                  batch_id=result.batch_id, author=author)
            # Отказ до передачи ExifTool не является попыткой записи и не
            # должен затирать результат предыдущего задания этого кадра.
            conn.execute(
                "INSERT INTO job_results (stage, media_id, status, attempts, "
                "finished_at) VALUES (?,?,?,1,?) "
                "ON CONFLICT(stage, media_id) DO UPDATE SET status = excluded.status, "
                "attempts = job_results.attempts + 1, finished_at = excluded.finished_at",
                (STAGE, item.media_id,
                 "succeeded" if outcome["status"] == STATUS_WRITTEN else "failed", now))

        if outcome["status"] == STATUS_WRITTEN:
            result.written += 1
        elif outcome["status"] == STATUS_CHANGED:
            result.skipped += 1
        else:
            result.failed += 1
        result.items.append({"rel_path": item.rel_path,
                             "status": outcome["status"],
                             "detail": outcome.get("detail")})

    # Файл, изменившийся между планом и записью, — не отказ операции: он именно
    # тот исход, ради которого сверка и стоит. Отказом считается неудачная или
    # неверная запись.
    status = BATCH_WRITTEN if not result.failed else BATCH_FAILED
    conn.execute(
        "UPDATE exif_write_batches SET written = ?, skipped = ?, failed = ?, "
        "status = ?, finished_at = ? WHERE batch_id = ?",
        (result.written, result.skipped, result.failed, status, now,
         result.batch_id))
    conn.commit()


# --- откат ------------------------------------------------------------------

@dataclass
class RollbackResult:
    batch_id: str
    restored: int = 0
    refused: list = field(default_factory=list)
    #: Файлы, у которых после отката прежние теги не прочитались. Статус строки
    #: не меняется — повторный откат обязан их выбрать.
    mismatched: list = field(default_factory=list)
    output: str = ""

    @property
    def ok(self) -> bool:
        return not (self.refused or self.mismatched)


def rollback(config, conn, batch_id: str, *, author: str = AUTHOR) -> RollbackResult:
    """Возвращает прежние значения тегов. Вызывающий обязан держать `WriterLock`.

    Возвращаются **теги**, а не файл целиком: копия оригинала остаётся на диске
    как последнее средство, но откат, переписывающий весь файл, вернул бы и то,
    что человек изменил после записи другими средствами.

    Файл, изменившийся после записи, не трогается: его текущее состояние — не
    то, которое эта операция создавала, и возвращать поверх него нечего.
    """
    if conn.execute("SELECT 1 FROM pragma_table_info('exif_write_items') "
                    "WHERE name = 'rollback_retry_sha256'").fetchone() is None:
        raise ExifWriteError("Для отката нужна миграция журнала. Выполните photoorg init.")
    batch = batch_of(conn, batch_id)
    if batch is None:
        raise ExifWriteError(f"Пакета {batch_id} нет")
    if batch["rolled_back_at"]:
        raise ExifWriteError(f"Пакет {batch_id} уже откачен {batch['rolled_back_at']}")
    if batch["kind"] == KIND_FILE_DATE:
        raise ExifWriteError(
            "Откат даты файла не поддерживается: прежнее время изменения — не "
            "метаданные кадра, а состояние файловой системы, и восстанавливать "
            "его поверх синхронизации значило бы менять файл ещё раз. "
            "Восстановите mtime вручную по манифесту пакета.")

    gate = archivegate.Gate(config.archive.path)
    result = RollbackResult(batch_id=batch_id)
    untouched: list[int] = []
    targets: list[dict] = []
    recovery: list[dict] = []
    #: Строки `planned`, отличающиеся от снятой до записи суммы. Отличие само по
    #: себе не доказывает, что файл изменил ExifTool: за то же время реплика
    #: могла подменить файл целиком, и откат записал бы прежние теги поверх
    #: версии, которую эта операция не создавала (FINDINGS, 2026-08-30). У
    #: `written` такой неоднозначности нет — там известна сумма после записи.
    suspect: list[dict] = []
    # `planned` берётся наравне с `written`: так выглядит запись, прерванная
    # между запуском ExifTool и записью результата. Часть оригиналов при этом
    # уже изменена, и именно их и надо вернуть. `mismatched` тоже мог изменить
    # файл. С ним, как и с `written`, сверяемся по снятой после записи сумме.
    for row in conn.execute(
            "SELECT * FROM exif_write_items WHERE batch_id = ? AND status IN (?, ?, ?) "
            "ORDER BY id", (batch_id, *ROLLBACK_STATUSES)):
        item = dict(row)
        try:
            # Откат пишет в оригиналы ровно так же, как запись, — и путь берётся
            # у того же шлюза, а не складывается из корня и строки в базе.
            digest, size, identity, _st = gate.digest(item["rel_path"])
            item["path"] = gate.path_of(item["rel_path"])
            item["identity"] = identity
            item["current_size"] = size
            item["current_digest"] = digest
        except archivegate.UnsafePath as exc:
            result.refused.append({"rel_path": item["rel_path"],
                                   "reason": str(exc)})
            continue
        except OSError as exc:
            result.refused.append({"rel_path": item["rel_path"],
                                   "reason": f"файл недоступен: {exc}"})
            continue
        if item["status"] == STATUS_PLANNED and digest == item["sha256_before"]:
            untouched.append(item["id"])
            continue
        if digest in (item["rollback_retry_sha256"], item["sha256_after"]):
            pass
        elif item["rollback_attempted_at"]:
            if item["rollback_retry_sha256"] is None:
                recovery.append(item)
                continue
            result.refused.append({
                "rel_path": item["rel_path"],
                "reason": "файл изменился после попытки отката — повтор "
                          "вернул бы теги поверх чужой работы"})
            continue
        elif item["status"] == STATUS_PLANNED:
            suspect.append(item)
        else:
            result.refused.append({
                "rel_path": item["rel_path"],
                "reason": "файл изменился после записи — откат вернул бы теги "
                          "поверх чужой работы"})
            continue
        targets.append(item)

    if recovery:
        need_tags = [item["path"] for item in recovery
                     if item["current_digest"] != item["sha256_before"]]
        records = (_read_tags(config.exiftool_path, need_tags,
                              workers=config.processing.io_workers) if need_tags else {})
        recovered = []
        for item in recovery:
            try:
                digest, _, identity, _ = gate.digest(item["rel_path"])
                if digest != item["current_digest"] or identity != item["identity"]:
                    raise archivegate.UnsafePath("состояние файла изменилось при проверке")
                if digest != item["sha256_before"]:
                    record = records.get(paths.path_key(item["path"]))
                    problem = _tags_match(record, _rollback_expectation(item))
                    if problem is not None:
                        raise ExifWriteError(
                            f"после попытки отката прежние теги не подтверждены: {problem}")
                recovered.append((item, digest))
            except (OSError, archivegate.UnsafePath, ExifWriteError) as exc:
                result.refused.append({"rel_path": item["rel_path"], "reason": str(exc)})
        with conn:
            for item, digest in recovered:
                _record_rolled_back(conn, result, item, digest, now=utcnow(), author=author)

    if suspect:
        # Признак «файл изменил именно ExifTool» — обещанные теги на месте. Не
        # совпали — файл сложился из чего-то другого, и откат ему не адресован.
        records = _read_tags(config.exiftool_path, [item["path"] for item in suspect],
                             workers=config.processing.io_workers)
        excluded: set[int] = set()
        for item in suspect:
            problem = _tags_match(records.get(paths.path_key(item["path"])),
                                  json.loads(item["tags_after"] or "{}"))
            if problem is None:
                continue
            excluded.add(int(item["id"]))
            result.refused.append({
                "rel_path": item["rel_path"],
                "reason": "файл отличается от снятого до записи, но записанных "
                          f"тегов в нём нет ({problem}) — его подменили, а не "
                          "изменила эта операция"})
        targets = [item for item in targets if int(item["id"]) not in excluded]

    # Та же последняя проверка, что у записи: ExifTool получает имена, и между
    # снятием суммы и запуском каталог можно подменить.
    checked: list[dict] = []
    for item in targets:
        try:
            digest, size, identity, _ = gate.digest(item["rel_path"])
            if (identity != item["identity"] or size != item["current_size"]
                    or digest != item["current_digest"]):
                raise archivegate.UnsafePath(
                    "файл подменён между проверкой и откатом")
        except (archivegate.UnsafePath, OSError) as exc:
            result.refused.append({"rel_path": item["rel_path"], "reason": str(exc)})
            continue
        checked.append(item)
    targets = checked
    if not targets:
        with conn:
            _finish_rollback(conn, result, untouched, now=utcnow())
        if result.refused:
            raise ExifWriteError(
                "Откатывать нечего: ни один файл пакета не остался в том "
                "состоянии, в котором его оставила запись.\n"
                + "\n".join(f'  {row["rel_path"]}: {row["reason"]}'
                            for row in result.refused[:10]))
        return result

    args_path = args_dir(config) / f"exif-rollback-{batch_id[:8]}.args"
    fileops.publish_text(args_path, render_rollback_args(targets), durable=True)
    # Попытка фиксируется до запуска: при аварии журнал отличает начатый
    # откат от файла, который приложение вообще не собиралось трогать.
    conn.execute("BEGIN IMMEDIATE")
    for item in targets:
        conn.execute("UPDATE exif_write_items SET rollback_attempted_at = ? "
                     "WHERE id = ?", (utcnow(), item["id"]))
    conn.commit()
    code, output = _run(config, args_path, files=len(targets))
    updated = _updated_targets(output or "")

    # Откат сверяется так же, как запись. Прежде код возврата и вывод ExifTool
    # выбрасывались, а сумма считалась и ни с чем не сравнивалась: файл, до
    # которого ExifTool не дошёл (EBUSY на CIFS — например, его держит
    # Syncthing), получал `rolled-back`, пакет — `rolled_back_at`, и повторить
    # откат было уже нечем — «уже откачен» (FINDINGS, 2026-08-30).
    records = _read_tags(config.exiftool_path, [item["path"] for item in targets],
                         workers=config.processing.io_workers)
    verified: list[dict] = []
    observed: dict[int, str] = {}
    retry: dict[int, str] = {}
    for position, item in enumerate(targets):
        record = records.get(paths.path_key(item["path"]))
        problem = _tags_match(record, _rollback_expectation(item))
        try:
            digest, _, identity, _ = gate.digest(item["rel_path"])
            if identity != item["identity"]:
                raise archivegate.UnsafePath("файл подменён во время отката")
            observed[int(item["id"])] = digest
            if position in updated:
                retry[int(item["id"])] = digest
            elif digest != item["current_digest"]:
                problem = "файл изменился, но ExifTool не подтвердил запись"
        except (OSError, archivegate.UnsafePath) as exc:
            problem = f"состояние после отката не проверено: {exc}"
        if problem is None:
            verified.append(item)
        else:
            result.mismatched.append({"rel_path": item["rel_path"],
                                      "reason": problem})

    now = utcnow()
    conn.execute("BEGIN IMMEDIATE")
    for item_id, digest in observed.items():
        conn.execute("UPDATE exif_write_items SET rollback_sha256 = ? WHERE id = ?",
                     (digest, item_id))
    for item_id, digest in retry.items():
        # Наблюдение после отказа недостаточно: оно могло снять чужую версию.
        conn.execute("UPDATE exif_write_items SET rollback_retry_sha256 = ? WHERE id = ?",
                     (digest, item_id))
    for item in verified:
        _record_rolled_back(conn, result, item, observed[int(item["id"])], now=now,
                            author=author)
    for row in result.mismatched:
        # Статус сохраняется для повторного отката. Без записанной причины
        # её пришлось бы выяснять вручную по копии в `exif-backup`.
        conn.execute(
            "UPDATE exif_write_items SET detail = ? WHERE batch_id = ? "
            "AND rel_path = ?",
            (f"откат не подтверждён: {row['reason']}", batch_id, row["rel_path"]))
    _finish_rollback(conn, result, untouched, now=now)
    conn.commit()
    if code not in (0, 1):
        result.output = (output or "").strip() + \
            f"\nExifTool завершился с кодом {code}"
    return result


def _record_rolled_back(conn, result: RollbackResult, item: dict, digest: str, *,
                        now: str, author: str) -> None:
    conn.execute(
        "UPDATE exif_write_items SET status = ?, detail = ?, resolved_at = ?, "
        "rollback_sha256 = ? WHERE id = ?",
        (STATUS_ROLLED_BACK, f"откат: sha256 {digest[:12]}", now, digest, item["id"]))
    audit(conn, action="exif-rollback", object_type="media",
          object_id=item["media_id"], old_value=item["tags_after"],
          new_value=item["tags_before"], batch_id=result.batch_id, author=author)
    result.restored += 1


def _finish_rollback(conn, result: RollbackResult, untouched: list[int], *, now: str) -> None:
    conn.executemany(
        "UPDATE exif_write_items SET status = ?, detail = ?, resolved_at = ? WHERE id = ?",
        [(STATUS_CHANGED, "запись прервалась до этого файла, байты совпадают", now, row_id)
         for row_id in untouched])
    for row in result.refused:
        conn.execute(
            "UPDATE exif_write_items SET detail = ? WHERE batch_id = ? AND rel_path = ?",
            (f"откат не выполнен: {row['reason']}", result.batch_id, row["rel_path"]))
    left = conn.execute(
        "SELECT 1 FROM exif_write_items WHERE batch_id = ? AND status IN (?, ?, ?) LIMIT 1",
        (result.batch_id, *ROLLBACK_STATUSES)).fetchone()
    if left is None:
        conn.execute(
            "UPDATE exif_write_batches SET status = ?, rolled_back_at = ? "
            "WHERE batch_id = ?", (BATCH_ROLLED_BACK, now, result.batch_id))


@dataclass(frozen=True)
class RestorePlanItem:
    rel_path: str
    state: str
    backup_verified: bool
    detail: str


def _load_restore_manifest(manifest: Path) -> tuple[str, list[dict]]:
    operation = None
    items: dict[str, dict] = {}
    with open(paths.extended(manifest), "rb") as handle:
        lines = handle.readlines()
    for number, line in enumerate(lines, 1):
        try:
            entry = json.loads(line)
        except ValueError as exc:
            if number == len(lines) and not line.endswith(b"\n") and operation is not None:
                # Последняя запись могла оборваться до подтверждения копии.
                raise ExifWriteError(
                    "Последняя запись манифеста оборвана. Состав пакета не доказан.") from exc
            raise ExifWriteError(f"Повреждена строка {number} манифеста") from exc
        if not isinstance(entry, dict):
            raise ExifWriteError(f"Повреждена строка {number} манифеста")
        if number == 1 and entry.get("kind") == "batch" and entry.get("operation") in KINDS:
            operation = entry["operation"]
            continue
        rel = entry.get("rel_path")
        digest = entry.get("sha256_before")
        size = entry.get("size_before")
        tags = entry.get("tags_after")
        if (operation is None or entry.get("kind") != "item" or not isinstance(rel, str)
                or not rel or rel in items or not isinstance(digest, str)
                or len(digest) != 64 or set(digest) - set("0123456789abcdef")
                or type(size) is not int or size < 0 or not isinstance(tags, dict)
                or set(tags) - set(WRITABLE_TAGS)):
            raise ExifWriteError(f"Повреждена строка {number} манифеста")
        items[rel] = entry
    if operation is None or not items:
        raise ExifWriteError("В манифесте нет проверяемых копий оригиналов")
    return operation, list(items.values())


def restore_plan(manifest: Path, archive: Path, copies: Path, executable) -> list[RestorePlanItem]:
    """Проверяет текущее состояние и первоначальные копии без доступа к БД."""
    kind, entries = _load_restore_manifest(manifest)
    archive_gate = archivegate.Gate(archive)
    copies_gate = archivegate.Gate(copies)
    rows = []
    for entry in entries:
        rel = entry["rel_path"]
        current = None
        copied = None
        try:
            digest, size, identity, info = archive_gate.digest(rel)
            current = digest, size, identity, info.st_mtime_ns, archive_gate.path_of(rel)
        except (OSError, archivegate.UnsafePath):
            pass
        try:
            digest, size, identity, _ = copies_gate.digest(rel)
            copied = digest, size, identity
        except (OSError, archivegate.UnsafePath):
            pass
        expected = entry["sha256_before"], entry["size_before"]
        backup_ok = bool(copied and copied[:2] == expected and
                         (current is None or copied[2] != current[2]))
        rows.append((entry, current, expected, backup_ok))

    targets = [current[4] for _, current, expected, _ in rows
               if current and (kind == KIND_FILE_DATE or current[:2] != expected)]
    records = _read_tags(executable, targets, wanted=_readable_tags(kind)) if targets else {}
    result = []
    for entry, current, expected, backup_ok in rows:
        if current is None:
            state, detail = "unreadable", "оригинал не прочитан"
        elif current[:2] == expected and (kind != KIND_FILE_DATE or
                                         current[3] == entry.get("mtime_ns_before")):
            state, detail = "unchanged", "исходная версия на месте"
        else:
            record = records.get(paths.path_key(current[4]))
            if kind == KIND_FILE_DATE and record is not None and current[:2] == expected:
                taken = _tag_value(record, "DateTimeOriginal")
                modified = _tag_value(record, "FileModifyDate")
                problem = None if taken and modified and modified.startswith(taken[:19]) else (
                    "mtime не совпадает с заданием")
            elif kind == KIND_FILE_DATE:
                problem = "байты изменились или время не прочитано"
            else:
                problem = _tags_match(record, entry["tags_after"])
            if problem is None:
                state, detail = "matches-job", "теги совпадают, происхождение изменений не доказано"
            elif record is None:
                state, detail = "unreadable", problem
            else:
                state, detail = "diverged", problem
        result.append(RestorePlanItem(entry["rel_path"], state, backup_ok, detail))
    return result


# --- чтение журнала ---------------------------------------------------------

_BATCH_QUERY = """
SELECT b.*,
       (b.rolled_back_at IS NULL AND
        (b.status = 'planned' OR EXISTS (
            SELECT 1 FROM exif_write_items i
            WHERE i.batch_id = b.batch_id AND i.status = 'planned'))) AS incomplete,
       (b.rolled_back_at IS NULL AND b.kind != ? AND EXISTS (
            SELECT 1 FROM exif_write_items i
            WHERE i.batch_id = b.batch_id
            AND i.status IN (?, ?, ?))) AS can_rollback
FROM exif_write_batches b
"""


def require_schema(conn) -> None:
    """Отказ до начала работы, если таблиц записи в базе ещё нет.

    База, созданная версией до миграции 019, переживает и план, и копирование
    оригиналов, и падает на записи результата — то есть после того, как файлы
    уже изменены. Отказ обязан приходить первой секундой и называть команду,
    которая его снимает.
    """
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'exif_write_batches'").fetchone() is None:
        raise ExifWriteError(
            "в базе нет таблиц записи в оригиналы: она создана версией до "
            "миграции 019. Выполните photoorg init — он применит недостающие "
            "миграции и ничего не удалит.")


def batch_of(conn, batch_id: str) -> dict | None:
    require_schema(conn)
    row = conn.execute(_BATCH_QUERY + " WHERE b.batch_id = ?",
                       (KIND_FILE_DATE, *ROLLBACK_STATUSES, batch_id)).fetchone()
    return dict(row) if row else None


def batches(conn, *, limit: int = 50, offset: int = 0) -> list[dict]:
    require_schema(conn)
    return [dict(row) for row in conn.execute(
        _BATCH_QUERY + " ORDER BY b.created_at DESC, b.batch_id "
        "LIMIT ? OFFSET ?", (KIND_FILE_DATE, *ROLLBACK_STATUSES, limit, offset))]


ITEM_FAILURES = (
    " AND (status NOT IN ('written', 'rolled-back') "
    "OR detail LIKE 'откат не %')"
)


def count_items(conn, batch_id: str, *, failures: bool = False) -> int:
    require_schema(conn)
    condition = ITEM_FAILURES if failures else ""
    return conn.execute(
        "SELECT COUNT(*) FROM exif_write_items WHERE batch_id = ?" + condition,
        (batch_id,)).fetchone()[0]


def items_of(conn, batch_id: str, *, limit: int = 500, offset: int = 0,
             failures: bool = False) -> list[dict]:
    require_schema(conn)
    condition = ITEM_FAILURES if failures else ""
    rows = []
    for row in conn.execute(
            "SELECT * FROM exif_write_items WHERE batch_id = ?" + condition
            + " ORDER BY id LIMIT ? OFFSET ?", (batch_id, limit, offset)):
        item = dict(row)
        item["before"] = json.loads(item["tags_before"] or "{}")
        item["after"] = json.loads(item["tags_after"] or "{}")
        rows.append(item)
    return rows
