r"""Диагностика окружения перед любой длительной работой.

Каждая проверка возвращает один из трёх статусов:

* `ok`   — условие выполнено;
* `warn` — работать можно, но последствия описаны;
* `fail` — запускать нельзя.

Отдельная задача `doctor` — отличать похожие отказы: недоступность
административного шара по правам выглядит так же, как отсутствие каталога, и
без явного разбора превращается в часы поисков не там.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import backup as backup_mod
from . import db, directory, forecast, locking, paths, runtime, workspace
from ._paths_posix import _unescape
from .config import Config, ConfigError, cloud_sync_roots, writable_paths

OK = "ok"
WARN = "warn"
FAIL = "fail"

ERROR_ACCESS_DENIED = 5
ERROR_PATH_NOT_FOUND = 3
ERROR_BAD_NETPATH = 53
ERROR_NETWORK_ACCESS_DENIED = 65
ERROR_LOGON_FAILURE = 1326


@dataclass
class Check:
    name: str
    status: str
    message: str
    details: dict = field(default_factory=dict)


def _powershell(command: str, timeout: int = 30) -> tuple[int, str]:
    try:
        # `errors="replace"`: вывод PowerShell 5.1 приходит в OEM, и байт, которого
        # нет в ANSI, ронял бы `doctor` `UnicodeDecodeError` мимо обработчика.
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True, text=True, errors="replace", timeout=timeout,
            check=False,
        )
        return proc.returncode, (proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, str(exc)


def _ps_literal(value) -> str:
    """Строка PowerShell в одинарных кавычках для произвольного пути.

    Внутри `'…'` особый смысл у одного знака — кавычки, а PowerShell считает
    кавычкой и четыре её типографских двойника (‘ ’ ‚ ‛). Удвоение делает
    каждую литералом и сохраняет именно её (проверено на PowerShell 5.1,
    2026-09-28). Апостроф в пути законен: `C:\\AI\\O'Brien\\data` рвал команду,
    и проверка прав печатала «прочитать не удалось» на исправном каталоге
    (FINDINGS, 2026-09-26).
    """
    text = str(value)
    for quote in "'\u2018\u2019\u201a\u201b":
        text = text.replace(quote, quote * 2)
    return f"'{text}'"


# --- Проверки ---------------------------------------------------------------

def check_platform() -> Check:
    """Платформа и версия интерпретатора.

    Поддерживаются две системы: Windows (машина разработки) и Linux (рабочий
    сервер). Всё остальное — отказ, а не предупреждение: на неизвестной системе
    неизвестно и поведение блокировки, и семантика тома, и правила путей.
    """
    import platform  # noqa: PLC0415
    import sys  # noqa: PLC0415

    # Имя системы, а не только `os.name`: под `posix` попадают и macOS, и BSD, а
    # проверялись из них ровно ноль. Называть их Linux — значит утверждать про
    # блокировки и монтирования то, чего никто не проверял.
    name = platform.system() or os.name
    if os.name != "nt" and name != "Linux":
        return Check("Платформа", FAIL,
                     f"Поддерживаются Windows и Linux, обнаружено {name}")
    if sys.version_info < (3, 14):
        return Check("Платформа", FAIL,
                     f"Требуется Python 3.14+, установлен {sys.version.split()[0]}")
    return Check("Платформа", OK,
                 f"{'Windows' if os.name == 'nt' else 'Linux'}, "
                 f"Python {sys.version.split()[0]} x64",
                 runtime.versions())


def check_mounts(config: Config, source: str = "/proc/mounts") -> Check:
    """Смонтирован ли том архива и пишется ли он.

    Linux-аналог проверки формы пути: буквы дисков здесь нет, и «путь есть, но
    шара отвалилась» выглядит как пустой каталог, а не как ошибка доступа.
    Различить это до начала работы дешевле, чем после часа обхода в пустоту.

    Корень `/` покрывает любой абсолютный путь, поэтому «покрыт хоть какой-то
    точкой» не значило ничего: отвалившаяся шара проходила как OK с типом
    корневой ФС, а отказ «том не подключён» не достигался никогда (ревью
    2026-10-25). Подключённым томом архива считается только точка глубже корня.
    Архив на корневой ФС — предупреждение, а не отказ: законно так лежит лишь
    локальный архив разработки, а отличить его от пустого каталога на месте
    шары проверка не может.
    """
    archive = config.archive.path
    readable = os.access(archive, os.R_OK)
    try:
        with open(source, encoding="utf-8") as handle:
            points = {}
            for line in handle:
                fields = line.split()
                if len(fields) >= 3:
                    points[_unescape(fields[1])] = fields[2]
    except OSError as exc:
        return Check("Монтирование архива", WARN,
                     f"{source} недоступен ({exc}) — проверить нечем")

    covering = [(point, kind) for point, kind in points.items()
                if point != "/" and (archive == point
                                     or archive.startswith(point.rstrip("/") + "/"))]
    if not covering:
        if not readable:
            return Check("Монтирование архива", FAIL,
                         f"{archive} не читается и не покрыт ни одной точкой "
                         "монтирования, кроме корня: том не подключён. Проверьте "
                         "`mount /mnt/fileserver` и запись в /etc/fstab")
        return Check("Монтирование архива", WARN,
                     f"{archive} лежит на корневой ФС, отдельного тома под ним "
                     "нет. Если архив на шаре — она не подключена и каталог на её "
                     "месте пуст: проверьте `mount /mnt/fileserver`. Для локального "
                     "архива (разработка, тесты) предупреждение ожидаемо")
    point, kind = max(covering, key=lambda pair: len(pair[0]))
    if kind == "autofs":
        return Check("Монтирование архива", FAIL,
                     f"{point}: automount не подключил файловую систему архива",
                     {"mount": point, "fstype": kind})
    if not readable:
        return Check("Монтирование архива", FAIL,
                     f"{archive} смонтирован на {point} ({kind}), но не читается: "
                     "проверьте права и учётные данные CIFS",
                     {"mount": point, "fstype": kind})
    return Check("Монтирование архива", OK,
                 f"{point} ({kind})", {"mount": point, "fstype": kind})


def check_case(config: Config) -> Check:
    """Различает ли файловая система архива имена по регистру.

    Ключ строки каталога (`rel_path_key`) регистр не различает, поэтому на
    чувствительной к регистру системе `2020/A.jpg` и `2020/a.jpg` сходятся в
    одну строку: второй файл занимает её у первого вместе с метаданными,
    эмбеддингами и подтверждениями лиц. Сканер такую пару теперь не индексирует
    и называет ошибкой, но знать об этом свойстве архива нужно **до** обхода —
    отсюда строка в диагностике.

    Проверяется путь, а не платформа: измерено 2026-08-09, архив на debian лежит
    на шаре Windows (`/mnt/fileserver`, cifs) и регистр не различает, тогда как
    соседний ext4 различает.
    """
    answer = paths.case_sensitive(config.archive.path)
    if answer is None:
        return Check("Регистр имён в архиве", WARN,
                     f"{config.archive.path}: определить нечем — каталог пуст, "
                     "недоступен либо все имена без букв")
    if not answer:
        return Check("Регистр имён в архиве", OK,
                     "имена не различаются по регистру — пары вида A.jpg и "
                     "a.jpg тут не бывает")
    return Check(
        "Регистр имён в архиве", WARN,
        "имена различаются по регистру: пара вида A.jpg и a.jpg даёт одну "
        "строку каталога, и второй такой файл в индекс не берётся (ошибка "
        "case-collision в отчёте скана). Переименуйте один из пары")


def check_long_paths() -> Check:
    code, value = _powershell(
        "(Get-ItemProperty 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\FileSystem'"
        " -Name LongPathsEnabled -ErrorAction SilentlyContinue).LongPathsEnabled"
    )
    value = value.strip()
    if code != 0 or value not in {"0", "1"}:
        return Check("Длинные пути", WARN, "Состояние LongPathsEnabled определить не удалось")
    if value == "1":
        return Check("Длинные пути", OK, "LongPathsEnabled = 1")
    return Check(
        "Длинные пути", WARN,
        "LongPathsEnabled = 0 — все обращения к файлам обязаны идти через "
        "префиксную форму \\\\?\\UNC\\; приложение это делает, но сторонние "
        "инструменты на длинных путях будут отказывать",
        {"long_paths_enabled": value},
    )


def check_archive(config: Config) -> list[Check]:
    """Доступность архива, разрешение буквы диска и идентичность тома."""
    archive = config.archive.path
    checks: list[Check] = []

    if os.name == "nt" and not paths.is_unc(archive):
        checks.append(Check(
            "Архив: форма пути", WARN,
            f"{archive} — не UNC. Перед фоновым запуском путь обязан быть UNC: "
            "подключённый диск отсутствует в сессии до логона",
        ))
    else:
        checks.append(Check("Архив: форма пути", OK, archive))

    extended = paths.extended(archive)
    try:
        with os.scandir(extended) as it:
            next(iter(it), None)
        reachable = True
        error = None
    except OSError as exc:
        reachable = False
        error = exc

    if reachable:
        checks.append(Check("Архив: доступность", OK, "корень читается"))
    else:
        winerror = getattr(error, "winerror", None)
        share = "\\".join(archive.split("\\")[:4])
        if winerror in (ERROR_ACCESS_DENIED, ERROR_NETWORK_ACCESS_DENIED,
                        ERROR_LOGON_FAILURE):
            message = (
                f"отказано в доступе (код {winerror}). Каталог, скорее всего, "
                f"существует, но у учётной записи нет прав на {share}: это "
                "административный скрытый шар, доступ к нему требует прав "
                "администратора на сервере, а не прав на папку"
            )
        elif winerror in (ERROR_PATH_NOT_FOUND, ERROR_BAD_NETPATH, 2, 67):
            message = f"путь не найден (код {winerror}): проверьте имя хоста и шары"
        else:
            message = f"{type(error).__name__}: {error}"
        checks.append(Check("Архив: доступность", FAIL, message,
                            {"winerror": winerror}))
        return checks

    volume = paths.volume_id(archive)
    host = paths.host_of(archive)
    # На Linux хоста у пути нет вовсе, и «хост None» в отчёте выглядело бы как
    # сбой определения, а не как «шара смонтирована в дерево».
    where = f"хост {host}, " if host else ""
    checks.append(Check(
        "Архив: идентичность тома", OK,
        f"{where}том {volume['serial']}, метка {volume['label']}",
        {"host": host, **{k: v for k, v in volume.items()}},
    ))

    # Сверка с записью в БД: на машине несколько шар с одинаковым именем.
    if config.storage.database.is_file():
        conn = db.connect(config.storage.database, read_only=True)
        try:
            if db.schema_version(conn) >= 1:
                row = conn.execute(
                    "SELECT unc_path, host, volume_serial, volume_label "
                    "FROM archive_roots ORDER BY id LIMIT 1"
                ).fetchone()
            else:
                row = None
        finally:
            conn.close()
        if row is not None:
            same_path = paths.same_path(row["unc_path"], archive)
            # Сверка идёт тем же правилом, что и в `scan`: на POSIX устойчив не
            # `st_dev`, а устройство монтирования. Иначе диагностика и
            # сканирование расходились бы в том, чужой это источник или тот же
            # самый после перемонтирования (FINDINGS, 2026-08-09).
            same_volume = paths.same_source(
                {"serial": row["volume_serial"], "label": row["volume_label"]},
                volume)
            if same_path and same_volume:
                checks.append(Check("Архив: совпадение с индексом", OK,
                                    "путь, хост и признаки тома совпадают"))
            else:
                checks.append(Check(
                    "Архив: совпадение с индексом", FAIL,
                    "индекс построен по другому источнику: в БД "
                    f"{row['unc_path']} (том {row['volume_serial']}, "
                    f"{row['volume_label']}), в конфигурации {archive} "
                    f"(том {volume['serial']}, {volume['label']})",
                ))
    return checks


def check_storage(config: Config) -> list[Check]:
    checks: list[Check] = []
    storage = config.storage

    writable = writable_paths(config)
    inside = [f"{name} = {path}" for name, path in writable
              if paths.is_within(path, config.archive.path)]
    if inside:
        checks.append(Check("Рабочий каталог вне архива", FAIL,
                            "внутри архива: " + ", ".join(inside)))
    else:
        checks.append(Check("Рабочий каталог вне архива", OK,
                            f"{len(writable)} записываемых путей вне "
                            f"{config.archive.path}"))

    clouds = cloud_sync_roots()
    risky = [f"{name} = {path}" for name, path in writable
             for cloud in clouds if paths.is_within(path, cloud)]
    if risky:
        checks.append(Check("Рабочий каталог вне облака", FAIL,
                            "в синхронизируемом каталоге: " + ", ".join(risky)))
    else:
        detail = ("проверены облачные каталоги: " + ", ".join(str(c) for c in clouds)
                  if clouds else "облачных каталогов в профиле не найдено")
        checks.append(Check("Рабочий каталог вне облака", OK, detail))

    # Тип файловой системы, а не синтаксис пути. На Linux шара смонтирована в
    # дерево, `is_unc` там всегда false, и база на CIFS показывалась как
    # локальная — вопреки инварианту, ради которого проверка и существует.
    network = paths.network_filesystem(str(storage.database))
    if network:
        checks.append(Check("БД на локальном диске", FAIL,
                            f"{storage.database} — на сетевой файловой системе "
                            f"({network}); SQLite там теряет блокировки и "
                            "повреждается"))
    else:
        checks.append(Check("БД на локальном диске", OK, str(storage.database)))

    return checks


def check_disk_space(config: Config) -> list[Check]:
    """Свободное место на каждом томе, который приложение наполняет само.

    Одна строка «требуется столько-то локально» была верна ровно при той
    раскладке, где на сервер уезжали только превью. Кэш целиком (миниатюры,
    вырезки лиц, эмбеддинги) с тех пор живёт там же, где превью, и общая сумма
    требовала гигабайты на системном диске, которых там не нужно, а на самом
    сервере не проверяла ничего.
    """
    indexed = 0
    database_size = None
    if config.storage.database.is_file():
        conn = db.connect(config.storage.database, read_only=True)
        try:
            # Размер логического снимка включает страницы последних коммитов
            # из WAL, но исключает старые версии страниц, которых нет в копии.
            database_size = (conn.execute("PRAGMA page_count").fetchone()[0]
                             * conn.execute("PRAGMA page_size").fetchone()[0])
            if db.schema_version(conn) >= 2:
                indexed = conn.execute(
                    "SELECT COUNT(*) AS c FROM media_files "
                    "WHERE state NOT IN ('deleted', 'skipped-service')"
                ).fetchone()["c"]
        finally:
            conn.close()

    gib = 1024 ** 3
    if not indexed and not database_size:
        drive = forecast.volume_of(config.storage.database)
        usage = shutil.disk_usage(drive)
        required = forecast.MIN_FREE_BYTES
        message = (f"{drive}: свободно {usage.free / gib:.1f} ГБ, требуется "
                   f"{required / gib:.1f} ГБ (индекс пуст — минимальный порог; "
                   "точный прогноз появится после scan)")
        details = {"free": usage.free, "forecast": required, "volume": drive}
        status = FAIL if usage.free < required else OK
        return [Check("Свободное место", status, message, details)]

    estimate = forecast.estimate(indexed, backup_keep=config.backup.keep,
                                 database_size=database_size)
    needs = forecast.by_volume(
        estimate, database=config.storage.database, cache=config.storage.cache,
        models=config.storage.models, backup=config.backup.path,
        previews=config.storage.previews)

    checks: list[Check] = []
    for need in needs:
        title = f"Свободное место: {need.volume}"
        try:
            usage = shutil.disk_usage(need.volume)
        except OSError as exc:
            checks.append(Check(title, WARN,
                                f"том недоступен, проверить место нечем: {exc}",
                                {"volume": need.volume, "forecast": need.total}))
            continue
        what = ", ".join(name for name, _ in need.artifacts)
        message = (f"свободно {usage.free / gib:.1f} ГБ, требуется "
                   f"{need.total / gib:.1f} ГБ по {indexed} файлам ({what})")
        details = {"free": usage.free, "forecast": need.total,
                   "volume": need.volume}
        if usage.free < need.total:
            checks.append(Check(title, FAIL, message, details))
        elif usage.free < need.total * 1.25:
            checks.append(Check(title, WARN, message + " — запас меньше 25%", details))
        else:
            checks.append(Check(title, OK, message, details))
    return checks


def check_bitlocker(config: Config) -> Check:
    """Шифрование тома с `data/`. Только Windows: см. `run` — на Linux эта
    проверка в список не попадает вовсе, как и `check_long_paths`.

    Аналога на сервере намеренно нет. LUKS ставится при установке системы и
    после неё не включается, поэтому «выключен» там не совет, а констатация,
    которую никто не исполнит; а `lsblk`-разбор дал бы ответ про том, на котором
    приложение не решает ничего. Это осознанный пробел, а не забытая ветка.
    """
    drive = (Path(config.storage.root).drive or "C:").rstrip("\\")
    code, out = _powershell(
        f"(Get-BitLockerVolume -MountPoint {_ps_literal(drive)} -ErrorAction Stop)"
        ".ProtectionStatus"
    )
    if code != 0 or not out:
        return Check(
            "Шифрование тома", WARN,
            f"состояние BitLocker для {drive} определить не удалось "
            "(нужны права администратора). Каталог содержит биометрию — "
            "проверьте вручную: manage-bde -status " + drive,
        )
    if out.strip().lower() in ("on", "1"):
        return Check("Шифрование тома", OK, f"BitLocker включён на {drive}")
    return Check(
        "Шифрование тома", WARN,
        f"BitLocker на {drive} выключен. Каталог data/ содержит эмбеддинги лиц "
        "и координаты; при передаче диска третьим лицам они читаются целиком "
        "(раздел 2.2 плана)",
    )


def check_permissions(config: Config) -> Check:
    """Права на рабочий каталог. Вопрос один, ответы у платформ разные.

    На Windows это ACL: доступ `Users`/`Everyone` к `data/` означает, что
    эмбеддинги лиц и координаты читает любой вошедший. На Linux — режим
    каталога: `data/` живёт на хосте рядом с чужими службами, и `o+rx` там
    значит ровно то же самое.

    Разводить это по имени платформы обязательно: `check_acl` звал `powershell`,
    на Linux получал код -1 и печатал warn с советом `icacls`. Отказа не было,
    но и проверки не было тоже — а выглядело как проверка.
    """
    return _check_acl(config) if os.name == "nt" else _check_mode(config)


def check_people_storage(config: Config) -> Check:
    name = "Права на справочник людей"
    try:
        target = workspace.of_config(config).directory
    except ConfigError as exc:
        return Check(name, FAIL, str(exc))
    if os.name == "nt":
        return _check_acl(config, target=target, name=name)
    return _check_mode(config, target=target, name=name)


def check_people_projection(config: Config) -> Check:
    name = "Проекция справочника людей"
    try:
        target = workspace.of_config(config).directory
        config.storage.database.stat()
        target.stat()
    except FileNotFoundError:
        return Check(name, WARN, "Справочник или каталог ещё не создан. Выполните photoorg init.")
    except (ConfigError, OSError) as exc:
        return Check(name, FAIL, str(exc))

    try:
        with (closing(directory.connect(target, read_only=True)) as handle,
              closing(db.connect(config.storage.database, read_only=True)) as catalog):
            handle.execute("BEGIN")
            catalog.execute("BEGIN")
            pending = directory.projection_drift(handle, catalog)
    except (directory.DirectoryError, OSError, sqlite3.Error) as exc:
        return Check(name, FAIL, str(exc))
    if pending:
        return Check(name, WARN, "Архив ждёт обновления справочника. Запустите photoorg serve.",
                     {"pending": pending})
    return Check(name, OK, "Записи справочника отражены в каталоге")


def _check_mode(config: Config, *, target: Path | None = None,
                name: str = "Права на data/") -> Check:
    """POSIX: кто, кроме владельца, дотягивается до каталога с биометрией."""
    target = target or config.storage.root
    if not target.exists():
        return Check(name, WARN, f"{target} ещё не создан — запустите init")
    mode = os.stat(target).st_mode & 0o777
    broad = mode & 0o077
    if not broad:
        return Check(name, OK, f"режим {mode:04o}: только владелец",
                     {"mode": f"{mode:04o}"})
    return Check(
        name, WARN,
        f"режим {mode:04o}: путь открыт группе или остальным. Там лежат "
        "эмбеддинги лиц и координаты, а на этом хосте работают чужие службы. "
        f"Закрыть: chmod {'700' if target.is_dir() else '600'} {target}",
        {"mode": f"{mode:04o}"},
    )


#: Широкие группы Windows по их хорошо известным SID. Имя — только для текста
#: замечания, сравнение идёт по SID.
BROAD_SIDS = {
    "S-1-1-0": "Everyone",
    "S-1-5-11": "NT AUTHORITY\\Authenticated Users",
    "S-1-5-32-545": "BUILTIN\\Users",
}


def _check_acl(config: Config, *, target: Path | None = None,
               name: str = "Права на data/") -> Check:
    """Windows: доступ Users/Everyone означает утечку биометрии."""
    target = target or config.storage.root
    if not target.exists():
        return Check(name, WARN, f"{target} ещё не создан — запустите init")

    # SID, а не имена групп: имена локализованы («BUILTIN\Пользователи»), а
    # PowerShell 5.1 пишет в канал кодировкой OEM, которую Python читает как
    # ANSI. Кириллица приходила кракозябрами, не совпадала ни с одним именем
    # набора, и проверка биометрии зеленела при открытом доступе (ревью
    # 2026-10-26). SID одинаков на любой локали и всегда ASCII.
    code, out = _powershell(
        f"(Get-Acl -LiteralPath {_ps_literal(target)}).GetAccessRules("
        "$true, $true, [System.Security.Principal.SecurityIdentifier]) | "
        "ForEach-Object { $_.IdentityReference.Value }"
    )
    if code != 0:
        return Check(name, WARN, f"ACL прочитать не удалось: {out}")

    found = sorted({BROAD_SIDS[line.strip()] for line in out.splitlines()
                    if line.strip() in BROAD_SIDS})
    if found:
        return Check(
            name, WARN,
            "доступ имеют группы " + ", ".join(found) + ". Снять наследование:\n"
            f"    icacls \"{target}\" /inheritance:r /grant:r \"%USERNAME%\":(OI)(CI)F",
            {"identities": found},
        )
    return Check(name, OK, "широких групп в ACL нет")


def check_exiftool(config: Config) -> Check:
    """Проверяется ровно тот бинарь, который запустит конвейер, — и только он.

    Раньше при отсутствии файла по `[tools].exiftool_path` проверка подменяла
    цель на `shutil.which("exiftool")` и мерила уже её. Ни один рабочий модуль
    такого запасного пути не имеет: и scanner, и geo, и exifwrite передают
    `Popen` абсолютный `config.exiftool_path`, а через PATH имя не разрешается
    никогда. На машине с умолчанием пути (`{storage_root}/tools/exiftool/…`) и
    установленным из apt `/usr/bin/exiftool` doctor печатал зелёное «версия
    13.x», а первый же `scan` падал `FileNotFoundError` (FINDINGS, 2026-08-09).
    Ложно-зелёная проверка хуже отсутствующей — она отменяет тот единственный
    шаг, на котором расхождение видно.
    """
    exe = config.exiftool_path
    if not exe.is_file():
        found = shutil.which("exiftool")
        hint = (f"в PATH найден {found}, но приложение зовёт только "
                "[tools].exiftool_path — пропишите этот путь в конфигурации"
                if found else
                "Установите: python scripts/fetch_exiftool.py")
        return Check("ExifTool", FAIL,
                     f"нет файла по [tools].exiftool_path = {exe}. {hint}",
                     {"path": str(exe), "in_path": found})

    started = time.perf_counter()
    try:
        proc = subprocess.run([str(exe), "-ver"], capture_output=True, text=True,
                              timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return Check("ExifTool", FAIL, f"запуск не удался: {exc}")
    cold_start = time.perf_counter() - started

    version = (proc.stdout or "").strip()
    if proc.returncode != 0 or not version:
        return Check("ExifTool", FAIL,
                     f"`-ver` вернул код {proc.returncode}: {proc.stderr.strip()}")
    return Check("ExifTool", OK,
                 f"версия {version}, холодный старт {cold_start:.2f} с",
                 {"version": version, "cold_start_s": round(cold_start, 3),
                  "path": str(exe)})


def check_database(config: Config) -> list[Check]:
    checks: list[Check] = []
    database = config.storage.database

    if not database.is_file():
        checks.append(Check("База данных", WARN,
                            f"{database} не создана — запустите photoorg init"))
        return checks

    conn = db.connect(database, read_only=True)
    try:
        version = db.schema_version(conn)
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        pending = db.pending(conn)
        # Незакрытая строка очереди — это производный файл, который человек велел
        # удалить, а удаление не довелось до конца. Для вырезки лица это
        # оставшаяся на диске биометрия, и молчать о ней нельзя (миграция 031).
        stuck = conn.execute(
            "SELECT COUNT(*) AS n FROM cache_deletions"
        ).fetchone()["n"] if version >= 31 else 0
    finally:
        conn.close()

    wal = database.with_name(database.name + "-wal")
    wal_size = wal.stat().st_size if wal.is_file() else 0
    message = (f"SQLite {runtime.versions()['sqlite']}, схема {version}, "
               f"журнал {journal}, -wal {wal_size / 1024 / 1024:.1f} МБ, "
               f"файл {database}")
    status = OK if not pending else WARN
    if pending:
        message += f"; не применены миграции: {', '.join(m.name for m in pending)}"
    checks.append(Check("База данных", status, message,
                        {"schema_version": version, "journal_mode": journal,
                         "wal_bytes": wal_size}))

    if stuck:
        checks.append(Check(
            "Очередь удалений кэша", WARN,
            f"{stuck} незакрытых удалений: файлы, которые велено удалить, ещё на "
            "диске. Ближайший этап (`faces detect`, `scan`) или любое действие "
            "интерфейса доведут их до конца; если число не падает — смотрите "
            "`last_error` в `cache_deletions`", {"pending": stuck}))
    else:
        checks.append(Check("Очередь удалений кэша", OK, "пуста"))

    owner = locking.read_owner(config.storage.lock_file)
    if locking.is_locked(config.storage.lock_file):
        checks.append(Check("Писатель БД", WARN,
                            f"lock удерживается: {owner}", owner or {}))
    else:
        checks.append(Check("Писатель БД", OK, "свободен"))
    return checks


def check_backup(config: Config) -> Check:
    abandoned = backup_mod.abandoned(config.backup.path, config.storage.database)
    residue = (f". Незавершённых копий старше суток: {len(abandoned)}. "
               "Проверьте photoorg backup gc" if abandoned else "")
    latest = backup_mod.latest(config.backup.path, database=config.storage.database)
    if latest is None:
        return Check("Резервная копия", WARN,
                     f"копий нет в {config.backup.path} — сделайте photoorg backup create"
                     f"{residue}")
    if backup_mod.is_encrypted(latest):
        payload = backup_mod.status_of(latest) or {}
        if not backup_mod.is_known_good(latest):
            return Check("Резервная копия", FAIL, f"{latest.name}: нет подходящей отметки проверки")
        problem = backup_mod.verified_files_problem(latest, payload)
        if problem:
            return Check("Резервная копия", FAIL, f"{latest.name}: {problem}")
        return Check("Резервная копия", WARN if abandoned else OK,
                     f"{latest.name}: SHA-256 зашифрованных файлов совпадает. "
                     f"Для проверки восстановления нужен backup drill --decrypt{residue}",
                     {"path": str(latest), "abandoned_count": len(abandoned), "encrypted": True})
    result = backup_mod.verify(latest)
    if not result.ok:
        return Check("Резервная копия", FAIL,
                     f"{latest.name}: {'; '.join(result.problems[:3])}")
    return Check("Резервная копия", WARN if abandoned else OK,
                 f"{latest.name}, {latest.stat().st_size / 1024 / 1024:.1f} МБ, "
                 f"integrity_check пройден{residue}",
                 {"path": str(latest), "abandoned_count": len(abandoned)})


def check_destructive_ready(config: Config) -> Check:
    """Готовность к необратимым операциям — тем же условием, каким они закрыты.

    Проверка отвечает на вопрос «почему корзина отказывает» до того, как человек
    нажмёт кнопку и получит отказ на полпути.
    """
    from . import preflight  # noqa: PLC0415

    if not config.storage.database.is_file():
        return Check("Корзина и запись EXIF", WARN, "база не создана")
    conn = db.connect(config.storage.database, read_only=True)
    try:
        found = preflight.problems(config, conn)
    finally:
        conn.close()
    if found:
        return Check("Корзина и запись EXIF", WARN,
                     "закрыты: " + "; ".join(found) + ". " + preflight.COMMAND_HINT,
                     {"problems": found})
    return Check("Корзина и запись EXIF", OK,
                 "открыты: копия базы свежая и проверенная, приёмка отмечена")


def check_previews(config: Config) -> Check:
    previews = config.storage.previews
    if not previews:
        # Раньше здесь было обещание локального кэша, которого не существует:
        # `media.runner.previews_root` возвращает `None`, и превью не строятся
        # вовсе. Диагностика, обещающая несделанное, хуже её отсутствия.
        return Check("Каталог превью", OK,
                     "не задан — превью не строятся; интерфейс показывает "
                     "миниатюры и читает оригинал")

    extended = paths.extended(previews)
    if not os.path.isdir(extended):
        return Check("Каталог превью", WARN,
                     f"{previews} недоступен: этап миниатюр не остановится, "
                     "превью будут помечены отложенными")

    markers = [name for name in os.listdir(extended)
               if name in (".stfolder", ".sync", ".stversions")]
    if markers:
        return Check("Каталог превью", WARN,
                     f"{previews} содержит маркеры синхронизаторов ({', '.join(markers)}): "
                     "уменьшенные копии личных фотографий будут разъезжаться по узлам")

    probe = Path(extended) / ".photoorg-write-probe"
    try:
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as exc:
        return Check("Каталог превью", WARN, f"{previews} недоступен на запись: {exc}")
    return Check("Каталог превью", OK, f"{previews} доступен на запись")


def check_offline(config: Config) -> list[Check]:
    checks = [Check(
        "Офлайн-режим", OK if config.processing.offline else WARN,
        "включён: обычное сканирование и распознавание не обращаются в сеть"
        if config.processing.offline else
        "выключен в конфигурации — внешние обращения не блокируются",
    )]
    for status in runtime.disable_telemetry():
        checks.append(Check(
            f"Телеметрия: {status.runtime}",
            OK if status.disabled else WARN,
            status.detail,
        ))
    providers = runtime.execution_providers()
    if providers:
        checks.append(Check(
            "Execution providers", OK, ", ".join(providers),
            {"providers": providers, "used": "CPUExecutionProvider"},
        ))
    return checks


def check_web_exposure(config: Config) -> Check:
    """Выставленность интерфейса в сеть — состояние, а не настройка.

    Оно живёт в конфигурации, но последствия у него внешние: архив становится
    доступен всей подсети по открытому http. Такое положение вещей обязано быть
    видно в сводке проверок, а не только в файле, куда заглядывают раз в месяц.
    """
    from .web.security import is_loopback  # noqa: PLC0415 — пакет тянет FastAPI

    web = config.web
    if web.on_socket:
        # За сокетом host/port не используются вовсе, и печатать их значило бы
        # называть адрес, по которому никто не слушает. Наружу отдаёт прокси, и
        # это положение вещей описывается именами, а не портом.
        names = ", ".join(web.allowed_hosts) or "имена не заданы"
        return Check("Интерфейс", OK,
                     f"unix-сокет {web.socket}, наружу через обратный прокси "
                     f"({names}{web.root_path}/) — своего TCP-порта нет",
                     {"socket": web.socket, "root_path": web.root_path,
                      "allowed_hosts": list(web.allowed_hosts),
                      "permanent_token": bool(web.token),
                      "password_login": bool(web.password_hash)})
    if is_loopback(web.host):
        return Check("Интерфейс", OK,
                     f"слушает {web.host}:{web.port} — за пределы машины не выходит")
    detail = (f"слушает {web.host}:{web.port} — архив доступен сети по открытому "
              "http; из четырёх рубежей раздела 2.2 работает один")
    if web.token:
        detail += ". Токен постоянный: ключ на предъявителя лежит в config.toml"
    elif web.password_hash:
        # Пароль короче токена по определению, и это единственное место, где
        # разница видна снаружи: открытый http плюс подбираемый секрет.
        detail += (". Вход по паролю: подбор сдерживает только пауза после "
                   "промахов")
    return Check("Интерфейс", WARN, detail,
                 {"host": web.host, "port": web.port,
                  "permanent_token": bool(web.token),
                  "password_login": bool(web.password_hash)})


def check_models(config: Config) -> Check:
    """Локальные модели с контрольными суммами: автозагрузчики запрещены."""
    models_dir = config.storage.models
    if not models_dir.is_dir():
        return Check("Модели", WARN, f"{models_dir} не создан — моделей нет")
    files = sorted(p for p in models_dir.rglob("*") if p.is_file())
    if not files:
        return Check("Модели", WARN, f"{models_dir} пуст — этапы 5-6 не запустятся")

    import hashlib  # noqa: PLC0415

    listing = {}
    for path in files:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        # Ключ — путь от каталога моделей, а не имя: обход рекурсивный, и
        # одноимённый файл из подкаталога (отложенная прежняя версия) подменял
        # сумму того, который этапы на самом деле загружают, — `faces.models`
        # берёт файлы только из корня (FINDINGS, 2026-10-10).
        listing[path.relative_to(models_dir).as_posix()] = digest.hexdigest()
    return Check("Модели", OK,
                 "; ".join(f"{name} sha256:{value[:12]}…" for name, value in listing.items()),
                 {"models": listing})


def check_gazetteer(config: Config) -> Check:
    """Справочник мест: без него этап 7 работает, но места остаются безымянными."""
    from .geo import reverse  # noqa: PLC0415

    try:
        gazetteer = reverse.load(config.storage.geodata)
    except reverse.GazetteerMissing as exc:
        return Check("Справочник мест", WARN,
                     f"{exc}\nМеста получат координатные названия без страны, "
                     "региона и города")
    return Check("Справочник мест", OK,
                 f"{gazetteer.dataset}, населённых пунктов {len(gazetteer)}",
                 {"dataset": gazetteer.dataset, "cities": len(gazetteer)})


#: Каталоги, по которым узнаются синхронизаторы архива, и их хранилища версий.
#: Syncthing кладёт прежние версии в `.stversions`, Resilio — в `.sync\Archive`.
SYNC_MARKERS = (
    ("Syncthing", ".stfolder", ".stversions"),
    ("Resilio", ".sync", os.path.join(".sync", "Archive")),
)


def _departures(config: Config) -> dict[str, int] | None:
    """Сколько раз содержимое архива уходило или менялось: корзина и запись EXIF.

    `None` — сосчитать нечем (базы ещё нет или она младше этих журналов); тогда
    вызывающий остаётся при прежнем, осторожном выводе.
    """
    database = Path(config.storage.database)
    if not database.is_file():
        return None
    try:
        conn = db.connect(database, read_only=True)
    except sqlite3.Error:
        return None
    try:
        return {
            "trash": int(conn.execute(
                "SELECT COUNT(*) AS n FROM trash_batches").fetchone()["n"]),
            "exif": int(conn.execute(
                "SELECT COUNT(*) AS n FROM exif_write_batches").fetchone()["n"]),
        }
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def check_sync_versioning(config: Config) -> Check:
    r"""Что произойдёт с удалённым файлом на остальных репликах архива.

    Перенос файла в корзину выглядит для Syncthing и Resilio как удаление и
    расходится по всем узлам за минуты. Единственное, что отличает поправимую
    ошибку от безвозвратной, — включённое версионирование на принимающей
    стороне. На 2026-07-30 оба каталога версий были пусты, и это осталось
    непроверенным утверждением: проверка нужна была здесь, а не в памяти.

    Пустой каталог версий — не доказательство отключённого версионирования
    (удалять могло быть просто нечего), поэтому это `warn`, а не `fail`. Но
    молчать о нём нельзя: именно из этого «наверное, включено» и получается
    потеря.

    «Удалять могло быть просто нечего» — не догадка, а проверяемое условие:
    файл покидает архив через корзину, а меняется на месте — записью EXIF, и то
    и другое пересчитывается по журналам. Пока из архива не ушло и не изменилось
    ничего, пустое хранилище версий не говорит вообще ни о чём, и `warn` там
    требует внимания к тому, чего ещё не происходило (2026-08-15). После первой
    же партии проверка становится содержательной сама: версии обязаны появиться.
    """
    archive = config.archive.path
    extended = paths.extended(archive)
    if not os.path.isdir(extended):
        return Check("Версионирование синхронизации", WARN,
                     "архив недоступен — проверить нечем")

    found: list[str] = []
    details: dict = {}
    for name, marker, versions in SYNC_MARKERS:
        if not os.path.isdir(os.path.join(extended, marker)):
            continue
        store = os.path.join(extended, versions)
        if not os.path.isdir(store):
            found.append(f"{name}: каталога версий {versions} нет")
            details[name] = "absent"
            continue
        try:
            entries = len(os.listdir(store))
        except OSError as exc:
            found.append(f"{name}: {versions} не читается ({exc})")
            details[name] = "unreadable"
            continue
        if entries:
            details[name] = f"{entries} записей"
            continue
        found.append(f"{name}: каталог версий {versions} пуст")
        details[name] = "empty"

    if not details:
        return Check("Версионирование синхронизации", OK,
                     "маркеров Syncthing и Resilio в архиве нет — удаление "
                     "остаётся локальным")
    if not found:
        return Check("Версионирование синхронизации", OK,
                     "версии есть: " + ", ".join(f"{k} — {v}" for k, v in
                                                 details.items()), details)
    departures = _departures(config)
    details["departures"] = departures
    if departures is not None and not sum(departures.values()):
        return Check(
            "Версионирование синхронизации", OK,
            "\n".join(found) + "\nНо из архива ещё ничего не уходило и ничего в "
            "нём не менялось: ни одного пакета корзины, ни одной партии записи "
            "EXIF. Версионировать было нечего, и пустое хранилище пока не "
            "говорит ни о чём. Проверка станет содержательной после первой "
            "отправки кадров в корзину через веб или записи EXIF.", details)
    counted = ""
    if departures:
        counted = (f" Из архива уже уходило: пакетов корзины "
                   f"{departures['trash']}, партий записи EXIF "
                   f"{departures['exif']} — версии обязаны были появиться.")
    return Check(
        "Версионирование синхронизации", WARN,
        "\n".join(found) + "\nАрхив синхронизируется, и перенос файла в корзину "
        "выглядит для реплик как удаление: оно разойдётся по всем узлам за "
        "минуты." + counted + " Проверить хранение версий на принимающей стороне "
        "— иначе отменять будет нечего (раздел 5.3 PLAN-dashboard.md).",
        details)


def check_trash(config: Config) -> Check:
    """Готовность корзины: настроена ли, на том ли томе и есть ли место."""
    if not config.trash.enabled:
        return Check("Корзина", OK,
                     "[trash].path не задан — удаление файлов выключено")

    trash = str(config.trash.path)
    archive_volume = paths.volume_id(config.archive.path)
    trash_volume = paths.volume_id(trash)
    details = {"path": trash, "keep_days": config.trash.keep_days,
               "batch_max": config.trash.batch_max}

    if trash_volume["serial"] is None:
        return Check("Корзина", FAIL,
                     f"{trash}: том не определяется, а без этого перенос может "
                     "оказаться копированием по сети", details)
    if (str(archive_volume["root"]).lower() != str(trash_volume["root"]).lower()
            or archive_volume["serial"] != trash_volume["serial"]):
        return Check("Корзина", FAIL,
                     f"{trash} лежит на другом томе, чем архив: перенос стал бы "
                     "копированием десятков гигабайт по SMB", details)

    if not os.path.isdir(paths.extended(trash)):
        return Check("Корзина", WARN,
                     f"{trash} ещё не создан — появится при первом удалении",
                     details)
    try:
        usage = shutil.disk_usage(paths.strip_extended(trash))
        free = f", свободно {usage.free / 1024 ** 3:.0f} ГБ"
    except OSError:
        free = ""
    return Check("Корзина", OK,
                 f"{trash}, срок хранения {config.trash.keep_days} дней, "
                 f"потолок пакета {config.trash.batch_max}{free}", details)


def imported_tracks(config: Config) -> tuple[dict[str, dict], dict[str, dict]]:
    """Что из источников уже забрано: по происхождению и по виду источника.

    Читается своим соединением только на чтение — как и у остальных проверок
    `doctor`; отсутствие базы не отказ, а «пока неизвестно».
    """
    database = Path(config.storage.database)
    if not database.is_file():
        return {}, {}
    try:
        conn = db.connect(database, read_only=True)
    except sqlite3.Error:
        return {}, {}
    try:
        rows = [dict(row) for row in conn.execute(
            "SELECT code, kind, origin, points, imported_at, last_ts "
            "FROM track_sources")]
    except sqlite3.Error:
        # Таблицы ещё нет — база младше этапа 7б.
        return {}, {}
    finally:
        conn.close()

    by_origin: dict[str, dict] = {}
    by_kind: dict[str, dict] = {}
    for row in rows:
        by_origin[str(row["origin"] or "").strip().lower()] = row
        seen = by_kind.get(row["kind"])
        # У вида источника несколько устройств: показывается самое свежее.
        if seen is None or str(row["imported_at"] or "") > str(seen["imported_at"] or ""):
            by_kind[row["kind"]] = row
    return by_origin, by_kind


def _import_note(kind: str, what: str, row: dict) -> str:
    """Строка «здесь недоступен, но уже забран» — с числами, а не на слово."""
    from .geo import tracks  # noqa: PLC0415

    last = tracks.epoch_to_iso(row["last_ts"])
    # «точек 6363», а не «6363 точек»: число впереди требует склонения
    # существительного, и оно ошибается на каждом третьем значении. Так же
    # напечатан справочник мест выше.
    return (f"{kind}: {what} — здесь недоступен, но уже импортирован "
            f"{str(row['imported_at'] or '')[:10]}: точек {row['points']}"
            + (f" по {last[:10]}" if last else ""))


def check_track_sources(config: Config) -> Check:
    """Источники координат этапа 7б: что включено и чего им не хватает.

    Соединение здесь не открывается: `doctor` обязан работать офлайн и не
    ходить в сеть ради диагностики. Проверяется только то, что можно проверить
    локально — заданы ли переменные окружения, существуют ли файлы и каталоги,
    установлен ли драйвер MySQL.

    Недоступность источника сама по себе ещё не нехватка. Рабочий контур
    переехал на debian, а два файловых источника остались на шаре рабочей
    станции — и оба к тому моменту были забраны целиком: выгрузка Google
    Location History закончилась в 2012 году, папка Pixel'а помечена `legacy`.
    Карточка при этом требовала внимания вечно, а сделать по ней было нечего
    (2026-08-15). Поэтому недостающее сверяется с `track_sources`: то, что уже
    импортировано, называется числами и в нехватку не идёт, а нехваткой
    остаётся источник, из которого не забрано ничего.
    """
    from .geo import tracks  # noqa: PLC0415

    entries = tracks.enabled_sources(config)
    if not entries:
        return Check("Источники координат", OK,
                     "все выключены — конвейер работает офлайн, кандидаты "
                     "координат не строятся")

    by_origin, by_kind = imported_tracks(config)
    problems: list[str] = []
    notes: list[str] = []
    needs_driver = False
    for entry in entries:
        kind, settings = entry["kind"], entry["settings"]
        if kind in (tracks.KIND_OPENGTS, tracks.KIND_PHONETRACK):
            name = settings.get("dsn_env", "")
            value = os.environ.get(name, "")
            if not value:
                seen = by_kind.get(kind)
                if seen is None:
                    problems.append(
                        f"{kind}: переменная окружения {name!r} не задана")
                else:
                    notes.append(_import_note(kind, f"{name} не задана", seen))
            elif value.startswith("mysql"):
                needs_driver = True
            if not settings.get("devices"):
                problems.append(f"{kind}: не перечислены устройства")
        else:
            for item in settings.get("paths", []):
                target = paths.extended(item)
                if os.path.isfile(target) or os.path.isdir(target):
                    continue
                seen = by_origin.get(item.strip().lower())
                if seen is None:
                    problems.append(f"{kind}: недоступен {item}")
                else:
                    notes.append(_import_note(kind, item, seen))

    if needs_driver:
        try:
            import pymysql  # noqa: F401, PLC0415
        except ImportError:
            try:
                import mysql.connector  # noqa: F401, PLC0415
            except ImportError:
                problems.append(
                    "драйвер MySQL не установлен (pip install pymysql). Он "
                    "намеренно не входит в зависимости проекта: нужен только "
                    "этим источникам и только на этой машине")

    names = ", ".join(entry["kind"] for entry in entries)
    details = {"enabled": names, "problems": problems, "imported": notes}
    if problems:
        return Check("Источники координат", WARN,
                     f"включены: {names}\n" + "\n".join(problems + notes),
                     details)
    if notes:
        return Check("Источники координат", OK,
                     f"включены: {names}\n" + "\n".join(notes)
                     + "\nИх точки уже в базе. Повторный импорт — там, где "
                       "источник доступен: файловые на машине с этой шарой, "
                       "базовые при поднятом туннеле.",
                     details)
    return Check("Источники координат", OK, f"включены: {names}", details)


#: Кадры архива позже последней известной точки трека, у которых координаты нет.
BEYOND_HORIZON = """
SELECT COUNT(*) AS beyond,
       COALESCE(SUM(CASE WHEN gp.media_id IS NULL THEN 1 ELSE 0 END), 0) AS no_gps
FROM media_files f
JOIN media_effective_dates ed ON ed.media_id = f.id
LEFT JOIN geo_points gp ON gp.media_id = f.id
WHERE f.state = 'indexed' AND unixepoch(ed.effective_at) > ?
"""


def check_track_coverage(config: Config) -> Check | None:
    """Догоняет ли трек архив: есть ли кадры, которым сопоставлять уже нечего.

    Задумывалось это как порог на возраст импорта (IDEAS, 2026-08-15), но
    откалибровать его оказалось нечем: импорт треков выполнялся **один раз**
    (`analysis_runs`, этап `geo-tracks`, 2026-08-04), то есть частоты, по которой
    выбирают такой порог, не существует. Круглое число вместо неё дало бы
    предупреждение, не связанное ни с чем, — а такие и приучают не читать отчёт.

    Поэтому проверяется не возраст импорта, а его следствие. Горизонт трека —
    последняя точка, которой мы располагаем; кадр позже него и без координаты не
    получит кандидата ни при каком прогоне `geo candidates`, потому что
    сопоставлять его не с чем. Это же снимает предупреждение само: свежий импорт
    двигает горизонт, и никакой отдельной отметки «проверено» не требуется.

    `None` — когда точек нет вовсе: этап 7б в этом архиве не используется, и
    строка о покрытии была бы шумом.
    """
    database = Path(config.storage.database)
    if not database.is_file():
        return None
    try:
        conn = db.connect(database, read_only=True)
    except sqlite3.Error:
        return None
    try:
        horizon = conn.execute(
            "SELECT MAX(ts_utc) AS ts FROM track_points WHERE duplicate = 0"
        ).fetchone()["ts"]
        if horizon is None:
            return None
        # Наивное время кадра трактуется как UTC — так же, как в
        # `geo.candidates.local_epoch`, иначе сравнение зависело бы от пояса
        # машины, на которой запущен doctor.
        moment = datetime.fromtimestamp(int(horizon), tz=timezone.utc)
        edge = moment.strftime("%Y-%m-%dT%H:%M:%S")
        row = conn.execute(BEYOND_HORIZON, (int(horizon),)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()

    beyond, without = int(row["beyond"]), int(row["no_gps"])
    details = {"horizon": edge, "beyond": beyond, "without_gps": without}
    if not without:
        return Check("Покрытие архива треком", OK,
                     f"трек доходит до {edge[:10]}; кадров без координат за этой "
                     "границей нет", details)
    return Check("Покрытие архива треком", WARN,
                 f"трек кончается {edge[:10]}, а в архиве кадров позже: {beyond}, "
                 f"из них без координат {without}. Кандидаты для них не строятся "
                 "— сопоставлять не с чем. Забрать свежие точки: "
                 "photoorg geo import-tracks", details)


HOOKS_PATH = ".githooks"


def check_git_hooks(config: Config) -> Check | None:
    """Включён ли барьер приватности перед коммитом.

    `.githooks/pre-commit` лежит в репозитории, но сам по себе не работает:
    его включает ручная команда `git config core.hooksPath .githooks`,
    упомянутая только в тексте документов. Свежий клон — а рабочий контур
    переезжал — остаётся без проверки, и реальные координаты, вставленные в
    `docs/current-state.md` как «измерение с датой и способом получения»
    (чего CLAUDE.md прямо требует), уходят в историю Git: `.gitignore`
    прикрывает `data/`, но не `docs/` (IDEAS, 2026-08-09).

    Вне рабочего дерева Git проверка не добавляется вовсе — `None`. Неприменимое
    не превращается в ok: список из зелёных строк, часть которых ничего не
    проверяла, врёт тем сильнее, чем он длиннее.
    """
    root = config.project_root
    if root is None or not (Path(root) / ".git").exists():
        return None
    try:
        proc = subprocess.run(["git", "config", "--get", "core.hooksPath"],
                              cwd=str(root), capture_output=True, text=True,
                              timeout=15, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return Check("Барьер pre-commit", WARN, f"git не запустился: {exc}")

    current = (proc.stdout or "").strip()
    if current.replace("\\", "/").rstrip("/") != HOOKS_PATH:
        where = f"сейчас core.hooksPath = {current}" if current else "он не задан"
        return Check("Барьер pre-commit", WARN,
                     f"проверка индекса перед коммитом выключена: {where}. Включить:\n"
                     f"    git config core.hooksPath {HOOKS_PATH}",
                     {"hooks_path": current or None})

    # Настроенный путь — половина ответа. Git пропускает неисполняемый хук
    # молча, поэтому проверка «core.hooksPath задан» сама была бы ложно-зелёной:
    # ровно так барьер и оказался мёртвым на debian 2026-08-10 — файл приехал из
    # репозитория режимом 100644. На Windows бит доступа не значит ничего
    # (`core.filemode=false`), там вопрос не задаётся.
    hook = Path(root) / HOOKS_PATH / "pre-commit"
    if os.name != "nt" and hook.is_file() and not os.access(hook, os.X_OK):
        return Check("Барьер pre-commit", WARN,
                     f"{HOOKS_PATH}/pre-commit не исполняем — git такой хук "
                     "пропускает молча, и проверка индекса не выполняется. "
                     f"Починить: chmod +x {HOOKS_PATH}/pre-commit",
                     {"hooks_path": current, "executable": False})
    return Check("Барьер pre-commit", OK,
                 f"core.hooksPath = {current}", {"hooks_path": current})


def guarded(name: str, produce) -> list[Check]:
    """Одна проверка в изоляции: её отказ — строка отчёта, а не конец команды.

    Именно ради повреждённого каталога `doctor` и запускают, а он падал на нём
    первым же `sqlite3.DatabaseError` — вместе с оставшимися проверками,
    состоянием резервной копии и снимком для страницы «Здоровье»
    (FINDINGS, 2026-08-12). Ловятся ошибки ввода-вывода и SQLite: они означают
    «носитель или файл не в порядке», то есть ровно предмет диагностики.
    Остальное — дефект кода проверки, и прятать его нельзя.
    """
    try:
        result = produce()
    except (OSError, sqlite3.Error) as exc:
        return [Check(name, FAIL,
                      f"проверка не выполнена: {type(exc).__name__}: {exc}")]
    if result is None:
        return []
    return result if isinstance(result, list) else [result]


def run(config: Config) -> list[Check]:
    # Проверки, у которых нет смысла на другой платформе, не превращаются в
    # «ok, потому что неприменимо»: строка со статусом ok читается как
    # выполненная проверка, и такой список врёт тем сильнее, чем он длиннее.
    steps: list[tuple[str, object]] = [("Платформа", check_platform)]
    if os.name == "nt":
        steps.append(("Длинные пути", check_long_paths))
    else:
        steps.append(("Монтирование архива", lambda: check_mounts(config)))
    steps.append(("Архив", lambda: check_archive(config)))
    # Только там, где ответ бывает разным: на Windows он один и тот же всегда, и
    # строка о нём была бы шумом.
    if os.name != "nt":
        steps.append(("Регистр имён", lambda: check_case(config)))
    steps += [
        ("Рабочие каталоги", lambda: check_storage(config)),
        ("Свободное место", lambda: check_disk_space(config)),
    ]
    if os.name == "nt":
        steps.append(("BitLocker", lambda: check_bitlocker(config)))
    steps += [
        ("Права", lambda: check_permissions(config)),
        ("Права на справочник людей", lambda: check_people_storage(config)),
        ("Проекция справочника людей", lambda: check_people_projection(config)),
        ("ExifTool", lambda: check_exiftool(config)),
        ("База данных", lambda: check_database(config)),
        ("Резервная копия", lambda: check_backup(config)),
        ("Готовность к необратимому", lambda: check_destructive_ready(config)),
        ("Превью", lambda: check_previews(config)),
        ("Корзина", lambda: check_trash(config)),
        ("Версионирование синхронизации", lambda: check_sync_versioning(config)),
        ("Офлайн", lambda: check_offline(config)),
        ("Доступность интерфейса", lambda: check_web_exposure(config)),
        ("Модели", lambda: check_models(config)),
        ("Справочник мест", lambda: check_gazetteer(config)),
        ("Источники треков", lambda: check_track_sources(config)),
        ("Покрытие треком", lambda: check_track_coverage(config)),
        ("Барьер pre-commit", lambda: check_git_hooks(config)),
    ]

    checks: list[Check] = []
    for name, produce in steps:
        checks.extend(guarded(name, produce))
    return checks


def worst(checks: list[Check]) -> str:
    if any(c.status == FAIL for c in checks):
        return FAIL
    if any(c.status == WARN for c in checks):
        return WARN
    return OK


def redacted_checks(checks: list[Check]) -> list[Check]:
    """Share only fixed labels and technical values. Free-form errors can
    contain source names, credentials or paths without a recognizable prefix.
    """
    safe_numbers = {"schema", "counts", "pending", "free_gb", "total_gb",
                    "bytes", "files", "errors", "runs", "needed_gb"}
    safe_labels = {"fstype", "mode", "python", "sqlite", "exiftool"}
    result = []
    for check in checks:
        details = {}
        for key, value in (check.details or {}).items():
            if key in safe_numbers and isinstance(value, (int, float)):
                details[key] = value
            if (key in safe_labels and isinstance(value, str)
                    and re.fullmatch(r"[a-z0-9_.+-]{1,32}", value, re.ASCII)):
                details[key] = value
        result.append(Check(check.name, check.status, "<скрыто>", details))
    return result
