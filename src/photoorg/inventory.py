r"""Инвентаризация архива: объём, форматы, скорость чтения, прогноз места.

Раньше это был одноразовый скрипт `scripts/inventory.py` этапа 0. После
появления пакета логика живёт здесь и переиспользует общий обход
(`photoorg.scanner.walk`), поэтому исключения служебных файлов, reparse points
и заглушек облака в отчёте и в сканировании больше не могут разойтись.

Отчёт содержит реальные пути и пишется в `data/reports/`, вне Git.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import random
import shutil
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path, PureWindowsPath

from . import forecast as forecast_mod
from .fileops import publish_text
from .config import Config
from .scanner.content import detect_format
from .scanner.walk import STATE_FILE, Walker

IMAGE_EXT = {".jpg", ".jpeg", ".jpe", ".png", ".gif", ".bmp", ".tif", ".tiff",
             ".webp", ".heic", ".heif", ".avif", ".cr2", ".cr3", ".nef", ".arw",
             ".dng", ".orf", ".rw2", ".raf", ".pef", ".srw"}
VIDEO_EXT = {".mp4", ".mov", ".avi", ".mts", ".m2ts", ".mkv", ".wmv", ".3gp",
             ".mpg", ".mpeg", ".m4v", ".webm"}
SIDECAR_EXT = {".xmp", ".aae", ".thm", ".json", ".txt"}


# --- оборудование -----------------------------------------------------------

class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


def _powershell(command: str) -> str:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True, text=True, timeout=60, check=False,
        )
        return (out.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


#: Значение недоступного на этой платформе показателя. Не ноль и не пустая
#: строка: «видеокарт нет» и «спросить нечем» — разные утверждения, и первое
#: попадало бы в отчёт вместо второго.
UNAVAILABLE = "n/a"


def _hardware_nt(storage_root: Path) -> dict:
    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(_MemoryStatusEx)
    ram = status.ullTotalPhys if ctypes.windll.kernel32.GlobalMemoryStatusEx(
        ctypes.byref(status)) else 0
    usage = shutil.disk_usage(storage_root.anchor or "C:\\")
    return {
        "cpu": " ".join((_powershell("(Get-CimInstance Win32_Processor).Name")
                         or platform.processor()).split()),
        "ram_bytes": ram,
        "gpu": "; ".join(line.strip() for line in
                         _powershell("(Get-CimInstance Win32_VideoController).Name")
                         .splitlines() if line.strip()),
        # Отсутствующее значение реестра Windows читает как 0, и команда печатает
        # его сама. Пустой ответ остаётся только у несработавшего PowerShell —
        # это «спросить нечем», а не «длинные пути выключены» (FINDINGS,
        # 2026-10-17).
        "long_paths_enabled": _powershell(
            "$v = (Get-ItemProperty"
            " 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\FileSystem'"
            " -Name LongPathsEnabled -ErrorAction SilentlyContinue).LongPathsEnabled;"
            " if ($null -eq $v) { 0 } else { $v }"
        ) or UNAVAILABLE,
        "drive_total": usage.total,
        "drive_free": usage.free,
    }


def _cpu_name_posix() -> str:
    """Модель процессора из `/proc/cpuinfo`. Пусто — значит, спросить нечем."""
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                name, _, value = line.partition(":")
                if name.strip() in ("model name", "Model"):
                    return " ".join(value.split())
    except OSError:
        pass
    return ""


def _ram_bytes_posix() -> int:
    """Объём памяти из `sysconf`, без внешних команд и без разбора вывода."""
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (OSError, ValueError, AttributeError):
        return 0


def _hardware_posix(storage_root: Path) -> dict:
    """Те же показатели средствами системы, где `windll` не существует.

    Никаких внешних команд: `lshw` и `lspci` есть не везде, а отчёт об окружении
    не должен зависеть от того, что кто-то доустановил. Чего система не
    сообщает, помечается `n/a` — недоступный показатель не отменяет отчёт
    целиком (до 2026-08-09 команда на POSIX падала до первой полезной строки).
    """
    usage = shutil.disk_usage(storage_root if storage_root.exists() else Path("/"))
    return {
        "cpu": _cpu_name_posix() or platform.processor() or UNAVAILABLE,
        "ram_bytes": _ram_bytes_posix(),
        # Видеоядро спрашивать нечем без внешних утилит, а проект и так работает
        # только на CPU: `onnxruntime-gpu` не ставится.
        "gpu": UNAVAILABLE,
        # Длина пути на Linux не ограничена — вопроса не существует.
        "long_paths_enabled": UNAVAILABLE,
        "drive_total": usage.total,
        "drive_free": usage.free,
    }


def hardware(storage_root: Path) -> dict:
    """Окружение, в котором работает приложение. Ветка выбирается по платформе.

    Рабочий контур с 2026-08-08 живёт на debian, а функция была Windows-only на
    уровне исполнения: `ctypes.windll`, PowerShell и диск `C:\\`. На POSIX она
    падала исключением до первой полезной строки отчёта.
    """
    common = {
        "logical_cpus": os.cpu_count(),
        "python": sys.version.split()[0],
        "os": platform.platform(),
    }
    branch = _hardware_nt if os.name == "nt" else _hardware_posix
    return {**branch(Path(storage_root)), **common}


# --- замеры чтения ----------------------------------------------------------

#: Порция потокового чтения в замере пропускной способности. Файл целиком в
#: память не берётся: в выборку попадают и видео, а потоков до шестнадцати —
#: шестнадцать многогигабайтных файлов разом уводили `inventory` в нехватку
#: памяти (ревью 2026-10-26).
READ_CHUNK = 1 << 20


def _read_full(path: str) -> int | None:
    """Сколько байтов прочитано; `None` — файл исчез или недоступен.

    Отказ одного файла — не повод уронить весь замер: архив синхронизируется, и
    между обходом и чтением файл законно пропадает. `inspect_sample` считает
    такое ошибкой файла, а не прогона, — здесь то же правило.
    """
    total = 0
    try:
        with open(path, "rb", buffering=0) as handle:
            while block := handle.read(READ_CHUNK):
                total += len(block)
    except OSError:
        return None
    return total


def _read_head(path: str) -> int | None:
    try:
        with open(path, "rb", buffering=0) as handle:
            return len(handle.read(16384))
    except OSError:
        return None


def bench_throughput(walker: Walker, files, levels, per_level: int, *,
                     selected_paths: set[str] | None = None) -> list[dict]:
    """Каждому уровню — свой непересекающийся набор файлов, иначе замеряется
    кэш SMB-клиента, а не сеть."""
    pool = [f for f in files if f.size > 200_000]
    random.shuffle(pool)
    requested = per_level
    if len(pool) < per_level * len(levels):
        per_level = max(1, len(pool) // max(1, len(levels)))

    results = []
    for index, workers in enumerate(levels):
        chunk = pool[index * per_level:(index + 1) * per_level]
        note = (f"Сокращённая выборка: {len(chunk)} из {requested} файлов."
                if len(chunk) < requested else "")
        if not chunk:
            results.append({"workers": workers, "files": 0, "errors": 0,
                            "bytes": 0, "seconds": 0, "mb_per_s": None,
                            "note": "Замер не выполнен: недостаточно файлов."})
            continue
        if selected_paths is not None:
            # Даже при ошибке начало файла уже могло попасть в кэш.
            selected_paths.update(f.rel_path for f in chunk)
        targets = [walker.absolute(f.rel_path) for f in chunk]
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=workers) as pool_exec:
            sizes = list(pool_exec.map(_read_full, targets))
        elapsed = time.perf_counter() - started
        read = sum(size for size in sizes if size is not None)
        results.append({"workers": workers,
                        "files": sum(1 for size in sizes if size is not None),
                        "errors": sum(1 for size in sizes if size is None),
                        "bytes": read, "seconds": round(elapsed, 3),
                        "mb_per_s": round(read / elapsed / 1e6, 1), "note": note})
    return results


def bench_small_reads(walker: Walker, files, levels, per_level: int) -> list[dict]:
    pool = list(files)
    random.shuffle(pool)
    results = []
    for index, workers in enumerate(levels):
        chunk = pool[index * per_level:(index + 1) * per_level]
        if not chunk:
            results.append({"workers": workers, "files": 0, "errors": 0,
                            "ms_per_file": None,
                            "note": "Замер не выполнен: недостаточно файлов."})
            continue
        targets = [walker.absolute(f.rel_path) for f in chunk]
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=workers) as pool_exec:
            sizes = list(pool_exec.map(_read_head, targets))
        elapsed = time.perf_counter() - started
        results.append({"workers": workers, "files": len(chunk),
                        "errors": sum(1 for size in sizes if size is None),
                        "ms_per_file": round(elapsed / len(chunk) * 1000, 1),
                        "note": (f"Сокращённая выборка: {len(chunk)} из {per_level} файлов."
                                 if len(chunk) < per_level else "")})
    return results


# --- выборка ----------------------------------------------------------------

def stratified_sample(files, size: int, seed: int):
    # `rel_path` хранится с разделителем `\` на обеих платформах
    # (`archivegate.DB_SEP`), поэтому разбирается он всегда правилами Windows.
    # Платформенный `PurePath` на Linux — это `PurePosixPath`, для которого
    # `2020\Лето\IMG.jpg` целиком один компонент: каждая группа состояла бы
    # ровно из одного файла, и выборка молча переставала быть
    # стратифицированной (FINDINGS, 2026-08-09).
    groups = defaultdict(list)
    for rec in files:
        groups[PureWindowsPath(rec.rel_path).parts[0]].append(rec)
    rng = random.Random(seed)
    per_group = max(1, size // max(1, len(groups)))

    sample = []
    for key in sorted(groups):
        bucket = groups[key]
        sample.extend(rng.sample(bucket, min(per_group, len(bucket))))
    if len(sample) < size:
        taken = {id(rec) for rec in sample}
        rest = [rec for rec in files if id(rec) not in taken]
        sample.extend(rng.sample(rest, min(size - len(sample), len(rest))))
    rng.shuffle(sample)
    return sample[:size]


def inspect_sample(walker: Walker, sample) -> dict:
    from PIL import ExifTags, Image  # noqa: PLC0415

    Image.MAX_IMAGE_PIXELS = 300_000_000
    orientation_tag = next((k for k, v in ExifTags.TAGS.items() if v == "Orientation"), 274)
    gps_tag = next((k for k, v in ExifTags.TAGS.items() if v == "GPSInfo"), 34853)
    dto_tag = next((k for k, v in ExifTags.TAGS.items() if v == "DateTimeOriginal"), 36867)

    stats = {"checked": 0, "signature": Counter(), "ext_signature_mismatch": [],
             "decoded_ok": 0, "decode_errors": [], "with_exif": 0,
             "with_datetime_original": 0, "with_gps": 0, "orientation": Counter(),
             "megapixels": []}

    for rec in sample:
        path = walker.absolute(rec.rel_path)
        try:
            with open(path, "rb", buffering=0) as handle:
                head = handle.read(32)
        except OSError as exc:
            stats["decode_errors"].append((rec.rel_path, f"read: {exc}"))
            continue

        stats["checked"] += 1
        fmt = detect_format(head) or "unknown"
        stats["signature"][fmt] += 1
        ext = PureWindowsPath(rec.rel_path).suffix.lower()
        jpeg_ext = ext in (".jpg", ".jpeg", ".jpe")
        if (fmt == "JPEG") != jpeg_ext:
            stats["ext_signature_mismatch"].append((rec.rel_path, fmt))

        try:
            with Image.open(path) as img:
                img.load()
                stats["decoded_ok"] += 1
                stats["megapixels"].append(img.width * img.height / 1e6)
                exif = img.getexif()
                if not exif:
                    stats["orientation"]["нет EXIF"] += 1
                    continue
                stats["with_exif"] += 1
                orientation = exif.get(orientation_tag)
                stats["orientation"][orientation if orientation else "нет тега"] += 1
                if exif.get(gps_tag):
                    stats["with_gps"] += 1
                if exif.get_ifd(0x8769).get(dto_tag) or exif.get(dto_tag):
                    stats["with_datetime_original"] += 1
        except Exception as exc:  # noqa: BLE001 — интересен любой отказ декодера
            stats["decode_errors"].append((rec.rel_path, f"{type(exc).__name__}: {exc}"))

    return stats


# --- отчёт ------------------------------------------------------------------

def human_bytes(value: float) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if abs(value) < 1024 or unit == "ТБ":
            return f"{int(value)} Б" if unit == "Б" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} ТБ"


def human_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} с"
    if seconds < 3600:
        return f"{seconds / 60:.0f} мин"
    return f"{seconds / 3600:.1f} ч"


def categorize(ext: str) -> str:
    if ext in IMAGE_EXT:
        return "изображение"
    if ext in VIDEO_EXT:
        return "видео"
    if ext in SIDECAR_EXT:
        return "sidecar"
    return "неизвестно"


def build_report(data: dict) -> str:
    lines: list[str] = []
    add = lines.append
    walk = data["walk"]
    files = walk["count"]
    total = walk["bytes"]
    hw = data["hardware"]

    add(f"# Инвентаризация архива — {data['date']}")
    add("")
    add(f"Источник: `{data['root']}`  ")
    add(f"Команда: `photoorg inventory`, seed `{data['seed']}`  ")
    add("Режим: только чтение, в архив не записано ничего")
    add("")
    add("## Объём")
    add("")
    add("| Величина | Значение |")
    add("|---|---|")
    add(f"| Файлов (без служебных) | **{files}** |")
    add(f"| Общий объём | **{human_bytes(total)}** |")
    add(f"| Средний размер файла | {human_bytes(total / files) if files else '—'} |")
    add(f"| Каталогов пройдено | {walk['dirs']} |")
    add(f"| Время обхода | {walk['seconds']:.1f} с |")
    add(f"| Ошибок доступа | {len(walk['access_errors'])} |")
    add(f"| Служебных файлов | {walk['skipped_service']} |")
    add(f"| Пропущено служебных каталогов | {walk['skipped_service_dirs']} |")
    add(f"| Reparse points | {walk['reparse']} |")
    add(f"| Заглушек облачных клиентов | {walk['cloud_placeholders']} |")
    add("")
    add("## Форматы по расширению")
    add("")
    add("| Расширение | Категория | Файлов | Объём |")
    add("|---|---|---|---|")
    for ext, count, size, category in data["extensions"]:
        add(f"| `{ext or '(без расширения)'}` | {category} | {count} | {human_bytes(size)} |")
    add("")
    add("## Структура путей")
    add("")
    add("| Величина | Значение |")
    add("|---|---|")
    add(f"| Глубина: мин / медиана / макс | {data['depth']['min']} / "
        f"{data['depth']['median']} / {data['depth']['max']} |")
    add(f"| Длина пути: медиана / макс | {data['path_len']['median']} / "
        f"{data['path_len']['max']} |")
    add(f"| Путей длиннее 240 символов | {len(data['long_paths'])} |")
    add("")
    if data["long_paths"]:
        for rel in data["long_paths"][:50]:
            add(f"- `{rel}`")
        add("")
    add("## Оборудование и среда")
    add("")
    add("| Величина | Значение |")
    add("|---|---|")
    add(f"| CPU | {hw['cpu']} ({hw['logical_cpus']} логических) |")
    # Ноль — это отказ опроса на любой платформе, а не пустая машина: «0 Б»
    # выдавал бы непроизведённый замер за результат.
    add(f"| RAM | {human_bytes(hw['ram_bytes']) if hw['ram_bytes'] else UNAVAILABLE} |")
    add(f"| GPU | {hw['gpu'] or 'не определён'} |")
    add(f"| Диск данных | {human_bytes(hw['drive_total'])}, свободно "
        f"**{human_bytes(hw['drive_free'])}** |")
    add(f"| `LongPathsEnabled` | {hw['long_paths_enabled']} |")
    add(f"| Python | {hw['python']} |")
    add("")

    if data["throughput"]:
        add("## Пропускная способность по числу потоков")
        add("")
        add("| Потоков | Файлов | Прочитано | Секунд | МБ/с |")
        add("|---|---|---|---|---|")
        for row in data["throughput"]:
            speed = row["mb_per_s"] if row["mb_per_s"] is not None else "—"
            add(f"| {row['workers']} | {row['files']} | {human_bytes(row['bytes'])} | "
                f"{row['seconds']} | **{speed}** |")
        for row in data["throughput"]:
            if row.get("note"):
                add(f"Потоков {row['workers']}: {row['note']}")
        measured = [row for row in data["throughput"]
                    if row["mb_per_s"] is not None and row["mb_per_s"] > 0]
        add("")
        if measured:
            best = max(measured, key=lambda r: r["mb_per_s"])
            add(f"Максимум {best['mb_per_s']} МБ/с при {best['workers']} потоках; полное "
                f"чтение — **{human_duration(total / (best['mb_per_s'] * 1e6))}**.")
        lost = sum(row.get("errors", 0) for row in
                   data["throughput"] + (data.get("small_reads") or []))
        if lost:
            add(f"Не прочитано при замере: **{lost}** файлов — исчезли или стали "
                "недоступны после обхода; в числа выше они не вошли.")
        add("")
        add("Каждому уровню давался собственный набор файлов, поэтому уровни не "
            "греют кэш друг другу. Но если архив уже читался в этой сессии "
            "(например, командой `scan`), часть файлов лежит в кэше SMB-клиента и "
            "числа окажутся завышены в разы. Достоверный замер — первый после "
            "перезагрузки или на заведомо не читанном каталоге.")
        add("")

    if data["small_reads"]:
        add("## Мелкое чтение (16 КБ — дешёвый ключ дубликатов)")
        add("")
        add("Выборка исключает файлы, отобранные для замера полного чтения.")
        add("")
        add("| Потоков | Файлов | мс на файл |")
        add("|---|---|---|")
        for row in data["small_reads"]:
            elapsed = row["ms_per_file"] if row["ms_per_file"] is not None else "—"
            add(f"| {row['workers']} | {row['files']} | {elapsed} |")
            if row.get("note"):
                add(f"Потоков {row['workers']}: {row['note']}")
        add("")

    sample = data["sample"]
    add("## Выборочная проверка содержимого")
    add("")
    add(f"Выборка {sample['checked']} файлов, стратифицированная по годовым папкам.")
    add("")
    add("| Проверка | Результат |")
    add("|---|---|")
    add("| Формат по сигнатуре | " +
        ", ".join(f"{k} — {v}" for k, v in sample["signature"]) + " |")
    add(f"| Расширение расходится с сигнатурой | {len(sample['ext_signature_mismatch'])} |")
    add(f"| Декодировано | {sample['decoded_ok']} из {sample['checked']} |")
    add(f"| Ошибок декодирования | {len(sample['decode_errors'])} |")
    add(f"| С EXIF | {sample['with_exif']} |")
    add(f"| С `DateTimeOriginal` | {sample['with_datetime_original']} |")
    add(f"| С GPS | {sample['with_gps']} |")
    if sample["mp_max"]:
        add(f"| Мегапиксели: медиана / макс | {sample['mp_median']:.1f} / "
            f"{sample['mp_max']:.1f} |")
    add("")
    if sample["orientation"]:
        add("| EXIF Orientation | Файлов |")
        add("|---|---|")
        for key, count in sample["orientation"]:
            add(f"| {key} | {count} |")
        add("")
    for rel, message in sample["decode_errors"][:30]:
        add(f"- `{rel}` — {message}")
    if sample["decode_errors"]:
        add("")

    forecast = data["forecast"]
    add("## Прогноз дискового места")
    add("")
    add("Разложено по томам, а не по словам «локально» и «сервер»: где лежит "
        "артефакт, определяет конфигурация, и `[storage].cache` целиком может "
        "быть на сервере вместе с превью.")
    add("")
    add("| Том | Артефакт | Оценка |")
    add("|---|---|---|")
    for volume in forecast["volumes"]:
        for name, size in volume["artifacts"]:
            add(f"| `{volume['volume']}` | {name} | {human_bytes(size)} |")
        add(f"| `{volume['volume']}` | **Итого на томе** | "
            f"**{human_bytes(volume['total'])}** |")
    add("")
    # Отдельной строки про превью здесь больше нет: она повторяла обратную
    # реальности модель («готовые, только чтение») и печаталась ровно тогда,
    # когда путь задан, — то есть когда конвейер туда пишет. Теперь превью
    # попадают в таблицу томов по своему корню, как и всё остальное.
    add(f"Свободно на томе рабочего каталога: **{human_bytes(hw['drive_free'])}**.")
    add("")
    add("## Выводы")
    add("")
    for item in data["conclusions"]:
        add(f"- {item}")
    add("")
    add("---")
    add("")
    add(f"Сгенерировано `photoorg inventory` {data['generated_at']}. Отчёт содержит "
        "реальные пути и в Git не попадает.")
    return "\n".join(lines) + "\n"


# --- сборка -----------------------------------------------------------------

def run(config: Config, *, sample_size: int = 300, bench_files: int = 60,
        bench_workers=(1, 2, 4, 8, 16), skip_bench: bool = False,
        seed: int = 20260802) -> tuple[Path, Path]:
    random.seed(seed)
    walker = Walker(config.archive.path,
                    exclude_dirs=config.archive.exclude_dirs,
                    exclude_globs=config.archive.exclude_globs)

    started = time.perf_counter()
    entries = [entry for entry in walker if entry.kind == STATE_FILE]
    walk_seconds = time.perf_counter() - started

    ext_stats: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    depths, path_lens, long_paths = [], [], []
    for entry in entries:
        # Правилами Windows, как и группа в `stratified_sample`: платформенный
        # `PurePath` на Linux видит весь `rel_path` одним именем, и у файла без
        # расширения в папке `07.15` «расширением» выходил хвост пути
        # (FINDINGS, 2026-10-10).
        ext = PureWindowsPath(entry.rel_path).suffix.lower()
        ext_stats[ext][0] += 1
        ext_stats[ext][1] += entry.size
        depths.append(entry.rel_path.count("\\") + 1)
        length = len(os.path.join(walker.root, entry.rel_path))
        path_lens.append(length)
        if length > 240:
            long_paths.append(entry.rel_path)

    extensions = sorted(
        ((ext, count, size, categorize(ext)) for ext, (count, size) in ext_stats.items()),
        key=lambda item: -item[1])

    throughput, small_reads = [], []
    if not skip_bench and entries:
        levels = list(bench_workers)
        selected_paths: set[str] = set()
        throughput = bench_throughput(walker, entries, levels, bench_files,
                                      selected_paths=selected_paths)
        remaining = [entry for entry in entries if entry.rel_path not in selected_paths]
        small_reads = bench_small_reads(walker, remaining, levels, bench_files)

    sample = inspect_sample(walker, stratified_sample(entries, sample_size, seed))
    megapixels = sample.pop("megapixels")

    hw = hardware(config.storage.root)
    photos = len(entries)
    estimate = forecast_mod.estimate(photos, backup_keep=config.backup.keep)
    needs = forecast_mod.by_volume(
        estimate, database=config.storage.database, cache=config.storage.cache,
        models=config.storage.models, backup=config.backup.path,
        previews=config.storage.previews)
    forecast = {**estimate.as_dict(),
                "volumes": [{"volume": need.volume, "total": need.total,
                             "artifacts": list(need.artifacts)} for need in needs]}

    total_bytes = sum(entry.size for entry in entries)
    conclusions = []
    measured = [row for row in throughput
                if row["mb_per_s"] is not None and row["mb_per_s"] > 0]
    if measured:
        best = max(measured, key=lambda r: r["mb_per_s"])
        knee = min((r for r in measured if r["mb_per_s"] >= best["mb_per_s"] * 0.9),
                   key=lambda r: r["workers"])
        conclusions.append(
            f"`io_workers` = **{knee['workers']}**: {knee['mb_per_s']} МБ/с — 90% от "
            f"максимума {best['mb_per_s']} МБ/с при {best['workers']} потоках.")
        conclusions.append(
            "Полное чтение архива — около "
            f"{human_duration(total_bytes / (best['mb_per_s'] * 1e6))}; узкое место — сеть.")
    unknown = [ext for ext, _, _, category in extensions if category == "неизвестно"]
    conclusions.append(
        "Неизвестные расширения требуют решения до полного прогона: "
        + ", ".join(f"`{e or '(без расширения)'}`" for e in unknown[:10])
        if unknown else "Неизвестных расширений нет — состав архива закрыт.")
    if sample["ext_signature_mismatch"]:
        conclusions.append(
            f"Расширение расходится с сигнатурой у {len(sample['ext_signature_mismatch'])} "
            "файлов — они получат статус `unsupported` и попадут в отчёт скана.")
    conclusions.append(
        "Прогноз по томам: "
        + "; ".join(f"{need.volume} — {human_bytes(need.total)}" for need in needs)
        + f". На {forecast_mod.volume_of(config.storage.root)} свободно "
        + f"{human_bytes(hw['drive_free'])}.")

    data = {
        "date": datetime.now().strftime("%Y-%m-%d"),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "root": walker.root,
        "previews": config.storage.previews,
        "seed": seed,
        "walk": {
            "count": photos,
            "bytes": total_bytes,
            "dirs": walker.stats.directories,
            "seconds": walk_seconds,
            "access_errors": [(rel, str(exc)) for rel, exc in walker.stats.access_errors],
            "skipped_service": walker.stats.skipped_service_files,
            "skipped_service_dirs": walker.stats.skipped_service_dirs,
            "reparse": walker.stats.reparse,
            "cloud_placeholders": walker.stats.cloud_placeholders,
        },
        "extensions": extensions,
        "depth": {"min": min(depths, default=0), "max": max(depths, default=0),
                  "median": int(statistics.median(depths)) if depths else 0},
        "path_len": {"max": max(path_lens, default=0),
                     "median": int(statistics.median(path_lens)) if path_lens else 0},
        "long_paths": sorted(long_paths),
        "hardware": hw,
        "throughput": throughput,
        "small_reads": small_reads,
        "sample": {**sample,
                   "signature": sample["signature"].most_common(),
                   "orientation": sample["orientation"].most_common(),
                   "mp_median": statistics.median(megapixels) if megapixels else 0.0,
                   "mp_max": max(megapixels) if megapixels else 0.0},
        "forecast": forecast,
        "conclusions": conclusions,
    }

    stamp = data["date"]
    report_path = config.storage.reports / f"inventory-{stamp}.md"
    json_path = config.storage.reports / f"inventory-{stamp}.json"
    publish_text(report_path, build_report(data))
    publish_text(json_path, json.dumps(data, ensure_ascii=False, indent=2, default=str))
    return report_path, json_path
