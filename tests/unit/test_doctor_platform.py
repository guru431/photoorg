"""Диагностика обязана работать на обеих поддерживаемых платформах.

До 2026-08-08 `check_platform` возвращал FAIL на всём, что не Windows, и это
было верно: приложение туда не переносилось. Теперь переносится, и отказ по
имени платформы стал бы отказом на рабочем сервере.
"""

from __future__ import annotations

import os
import subprocess

import pytest

from photoorg import doctor

# Каталог называется `unit`, но эти проверки опрашивают саму машину (PowerShell,
# BitLocker, права файловой системы). Замер 2026-08-17: 66 с на файл, из них 53 с
# на одном тесте — при 170 с всего «быстрого» набора. По канону это `integration`.
pytestmark = pytest.mark.integration


def test_platform_check_passes_on_the_current_system():
    check = doctor.check_platform()
    assert check.status == doctor.OK
    assert check.message


def test_platform_check_names_the_system():
    check = doctor.check_platform()
    expected = "Windows" if os.name == "nt" else "Linux"
    assert expected in check.message


# --- права на data/ ------------------------------------------------------------
#
# `check_acl` и `check_bitlocker` звали `powershell`, на Linux получали код -1 и
# печатали warn с советами `manage-bde -status C:` и `icacls` — две строки шума
# про несуществующий диск. Хуже другое: проверки прав на каталог с биометрией на
# сервере не осталось вовсе, POSIX-аналога никто не написал.

def test_permissions_check_is_named_for_this_platform(config):
    """Совет в отчёте обязан быть исполним на той системе, где отчёт читают."""
    config.storage.root.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        config.storage.root.chmod(0o755)
    check = doctor.check_permissions(config)
    assert check.name == "Права на data/"
    foreign = "manage-bde" if os.name != "nt" else "chmod"
    assert foreign not in check.message


def test_group_and_other_access_to_data_is_a_warning(config, tmp_path):
    """На сервере `data/` лежит рядом с чужими службами того же хоста."""
    if os.name == "nt":
        return
    config.storage.root.mkdir(parents=True, exist_ok=True)
    config.storage.root.chmod(0o755)
    assert doctor.check_permissions(config).status == doctor.WARN

    config.storage.root.chmod(0o700)
    assert doctor.check_permissions(config).status == doctor.OK


@pytest.mark.skipif(os.name != "nt", reason="ACL читается PowerShell только на Windows")
def test_a_quote_in_the_data_path_does_not_break_the_acl_check(config, tmp_path):
    """Апостроф в пути законен, а путь стоял внутри строки PowerShell в `'…'`.

    Команда не разбиралась, и вместо ответа про права печаталось «ACL прочитать
    не удалось» на исправном каталоге (FINDINGS, 2026-09-26).
    """
    root = tmp_path / "O'Brien" / "data"
    root.mkdir(parents=True)
    object.__setattr__(config.storage, "root", root)
    check = doctor.check_permissions(config)
    assert "прочитать не удалось" not in check.message, check.message


# --- сетевая файловая система под базой ----------------------------------------
#
# `is_unc` на POSIX всегда false: шара смонтирована в дерево, и по виду пути
# `/mnt/fileserver/photos` неотличим от локального каталога. База на CIFS
# показывалась как локальная — вопреки инварианту, ради которого проверка и
# заведена.

MOUNTINFO = (
    "25 30 0:23 / /proc rw - proc proc rw\n"
    "26 30 8:1 / / rw - ext4 /dev/sda1 rw\n"
    "31 30 0:41 / /mnt/fileserver rw - cifs //fileserver/dd$ rw\n"
    "32 30 0:42 / /mnt/nfs rw - nfs4 srv:/export rw\n"
)


def test_a_cifs_mount_is_recognised_as_network(tmp_path):
    from photoorg import _paths_posix                            # noqa: PLC0415

    source = tmp_path / "mountinfo"
    source.write_text(MOUNTINFO, encoding="utf-8")
    assert _paths_posix.network_filesystem("/mnt/fileserver/photos/data.sqlite3",
                                           str(source)) == "cifs"
    assert _paths_posix.network_filesystem("/mnt/nfs/x", str(source)) == "nfs4"
    assert _paths_posix.network_filesystem("/home/user/data", str(source)) is None


def test_the_mount_device_is_read_from_mountinfo(tmp_path):
    """Устойчивый признак источника на POSIX — устройство, а не `st_dev`."""
    from photoorg import _paths_posix                            # noqa: PLC0415

    source = tmp_path / "mountinfo"
    source.write_text(MOUNTINFO, encoding="utf-8")
    mount = _paths_posix.mount_of("/mnt/fileserver/photos/2007/IMG.jpg", str(source))
    assert mount == {"point": "/mnt/fileserver", "filesystem": "cifs",
                     "device": "//fileserver/dd$"}
    assert _paths_posix.mount_of("/home/user/x", str(source))["device"] == "/dev/sda1"
    assert _paths_posix.mount_of("/x", str(tmp_path / "нет-такого")) is None


def test_a_remount_does_not_look_like_a_foreign_source(tmp_path):
    """`st_dev` ядро выдаёт заново при монтировании — отказ по нему был бы ложным.

    Одновременно проверяется обратное: другая шара с тем же номером устройства
    источником не считается.
    """
    from photoorg import _paths_posix                            # noqa: PLC0415

    same = _paths_posix.same_source({"serial": 41, "label": "//fileserver/dd$"},
                                    {"serial": 44, "label": "//fileserver/dd$"})
    assert same is True
    foreign = _paths_posix.same_source({"serial": 41, "label": "//fileserver/dd$"},
                                       {"serial": 41, "label": "//debian/dd$"})
    assert foreign is False
    # Устройство неизвестно ни одной стороне — остаётся `st_dev`.
    assert _paths_posix.same_source({"serial": 41, "label": None},
                                    {"serial": 44, "label": None}) is False
    assert _paths_posix.same_source({"serial": None, "label": None},
                                    {"serial": 44, "label": None}) is True


def test_on_windows_the_serial_decides(tmp_path):
    """Метка тома на Windows признаком не является: её меняет человек."""
    from photoorg import _paths_nt                               # noqa: PLC0415

    assert _paths_nt.same_source({"serial": 41, "label": "Архив"},
                                 {"serial": 41, "label": "Архив-2"}) is True
    assert _paths_nt.same_source({"serial": 41, "label": "Архив"},
                                 {"serial": 42, "label": "Архив"}) is False


def test_an_unreadable_mountinfo_is_not_a_verdict(tmp_path):
    """«Узнать нечем» — это не «локальная»: молчание не должно выглядеть как да."""
    from photoorg import _paths_posix                            # noqa: PLC0415

    assert _paths_posix.network_filesystem(
        "/mnt/fileserver/x", str(tmp_path / "нет-такого")) is None


def test_the_database_check_names_the_filesystem(config, monkeypatch):
    """Отказ обязан называть тип: «сетевой путь» на Linux ничего не объясняет."""
    monkeypatch.setattr(doctor.paths, "network_filesystem",
                        lambda path: "cifs")
    config.storage.database.parent.mkdir(parents=True, exist_ok=True)
    config.storage.database.touch()
    names = {check.name: check for check in doctor.check_storage(config)}
    check = names["БД на локальном диске"]
    assert check.status == doctor.FAIL and "cifs" in check.message


def test_previews_check_matches_what_the_pipeline_does(config):
    """Локального кэша превью не существует — runner возвращает `None`."""
    check = doctor.check_previews(config)
    assert check.status == doctor.OK
    assert "локальный кэш" not in check.message


# --- ExifTool -------------------------------------------------------------------
#
# Проверка обязана мерить ровно тот бинарь, который запустит конвейер. Пока она
# при отсутствии файла подменяла цель на `shutil.which("exiftool")`, на машине с
# apt-овским ExifTool и неправленой конфигурацией doctor печатал зелёное, а
# первый же `scan` падал `FileNotFoundError`: приложение разрешает только
# абсолютный `[tools].exiftool_path` и в PATH не смотрит никогда.

def test_a_missing_configured_exiftool_fails_even_if_one_is_in_path(config, tmp_path,
                                                                    monkeypatch):
    object.__setattr__(config, "exiftool_path", tmp_path / "нет-такого" / "exiftool")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/exiftool")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **k: pytest.fail("запускать нечего: файла нет"))
    check = doctor.check_exiftool(config)
    assert check.status == doctor.FAIL
    assert "[tools].exiftool_path" in check.message
    assert "/usr/bin/exiftool" in check.message


def test_the_configured_exiftool_is_the_one_measured(config, monkeypatch, tmp_path):
    exe = tmp_path / "exiftool.exe"
    exe.write_text("", encoding="utf-8")
    object.__setattr__(config, "exiftool_path", exe)

    seen = {}

    def fake_run(args, **kwargs):
        seen["exe"] = args[0]
        return subprocess.CompletedProcess(args, 0, "13.30\n", "")

    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/exiftool")
    monkeypatch.setattr(doctor.subprocess, "run", fake_run)
    check = doctor.check_exiftool(config)
    assert check.status == doctor.OK
    assert seen["exe"] == str(exe)
    assert check.details["path"] == str(exe)


# --- барьер перед коммитом ------------------------------------------------------
#
# `.githooks/pre-commit` включается ручной командой и в свежем клоне не работает.
# Ни одна из двадцати с лишним проверок doctor раньше не смотрела на git — а
# именно этот хук стоит между реальными координатами в `docs/` и историей Git.

def test_a_repository_without_the_hook_is_a_warning(config, tmp_path, monkeypatch):
    root = tmp_path / "clone"
    (root / ".git").mkdir(parents=True)
    object.__setattr__(config, "project_root", root)
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 1, "", ""))

    check = doctor.check_git_hooks(config)
    assert check.status == doctor.WARN
    assert "git config core.hooksPath .githooks" in check.message


def _clone(root, config, monkeypatch, *, hooks_path=".githooks"):
    (root / ".git").mkdir(parents=True, exist_ok=True)
    object.__setattr__(config, "project_root", root)
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(
                            a, 0, f"{hooks_path}\n", ""))


def test_the_enabled_hook_is_ok(config, tmp_path, monkeypatch):
    root = tmp_path / "clone"
    _clone(root, config, monkeypatch)
    assert doctor.check_git_hooks(config).status == doctor.OK


@pytest.mark.skipif(os.name == "nt",
                    reason="бит доступа на Windows ничего не значит")
def test_a_hook_without_the_executable_bit_is_a_warning(config, tmp_path, monkeypatch):
    """Git пропускает неисполняемый хук молча — «путь задан» тут ещё не ответ.

    Ровно так барьер и оказался мёртвым на рабочем контуре: файл приехал из
    репозитория режимом 100644, `core.hooksPath` был бы настроен, а проверка
    индекса не выполнялась бы вовсе.
    """
    root = tmp_path / "clone"
    hook = root / ".githooks" / "pre-commit"
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/bin/sh\n", encoding="utf-8")
    hook.chmod(0o644)
    _clone(root, config, monkeypatch)

    check = doctor.check_git_hooks(config)
    assert check.status == doctor.WARN
    assert "chmod +x" in check.message

    hook.chmod(0o755)
    assert doctor.check_git_hooks(config).status == doctor.OK


def test_outside_a_repository_the_check_is_absent_rather_than_green(config, tmp_path):
    """Неприменимое не превращается в ok — иначе отчёт врёт длиной."""
    object.__setattr__(config, "project_root", tmp_path / "not-a-repo")
    assert doctor.check_git_hooks(config) is None


def test_a_corrupt_catalog_does_not_stop_the_rest_of_the_diagnosis(config):
    """Ровно ради повреждённого каталога `doctor` и запускают.

    `check_database` не превращала `sqlite3.DatabaseError` в отказ проверки, а
    `run` не изолировала проверки: команда падала трассировкой и теряла всё
    остальное — состояние резервной копии, корзину, снимок «Здоровья»
    (FINDINGS, 2026-08-12).
    """
    config.storage.database.parent.mkdir(parents=True, exist_ok=True)
    config.storage.database.write_bytes("это не база данных".encode() * 16)

    checks = doctor.run(config)
    names = {check.name: check for check in checks}
    assert names["База данных"].status == doctor.FAIL
    assert "проверка не выполнена" in names["База данных"].message
    # Остальные проверки выполнены: отчёт не оборвался на первой ошибке.
    assert len(checks) > 10
    assert "Корзина" in names


def test_the_report_has_no_bitlocker_line_on_linux(config):
    """Строка про том `C:` на сервере — шум, а не проверка."""
    names = [check.name for check in doctor.run(config)]
    if os.name == "nt":
        assert "Шифрование тома" in names
    else:
        assert "Шифрование тома" not in names
    assert names.count("Права на data/") == 1


# --- источники координат -------------------------------------------------------
#
# Недоступность источника сама по себе ещё не нехватка. Рабочий контур переехал на
# debian, а два файловых источника остались на шаре рабочей станции — и оба к тому
# моменту были забраны целиком. Карточка требовала внимания вечно, а сделать по ней
# было нечего (2026-08-15).

GEO_SECTION = """
[geo.sources]
order = ["gpx"]

[geo.sources.gpx]
enabled = true
paths   = ["{path}"]
"""

MISSING_GPX = "/нет-такого-каталога/LocationHistory.gpx"


def _with_gpx_source(project):
    from photoorg import config as config_mod

    path = project / "config.toml"
    path.write_text(path.read_text(encoding="utf-8")
                    + GEO_SECTION.format(path=MISSING_GPX), encoding="utf-8")
    return config_mod.load(path, project_root=project)


def _record_import(config, *, origin: str, points: int = 56923) -> None:
    from photoorg import db as db_mod

    config.storage.database.parent.mkdir(parents=True, exist_ok=True)
    conn = db_mod.connect(config.storage.database)
    try:
        db_mod.apply_migrations(conn)
        conn.execute(
            "INSERT INTO track_sources (code, kind, points, origin, last_ts, "
            "imported_at) VALUES (?,?,?,?,?,?)",
            ("gpx:LocationHistory.gpx", "gpx", points, origin, 1352276987,
             "2026-08-04T16:47:18+00:00"))
        conn.commit()
    finally:
        conn.close()


def test_an_unreachable_source_with_nothing_imported_needs_attention(project):
    config = _with_gpx_source(project)
    check = doctor.check_track_sources(config)
    assert check.status == doctor.WARN
    assert MISSING_GPX in check.message
    assert "недоступен" in check.message


def test_an_unreachable_source_already_taken_is_a_fact_not_a_lack(project):
    """Источник исчерпан: по такой карточке человеку делать нечего."""
    config = _with_gpx_source(project)
    _record_import(config, origin=MISSING_GPX)

    check = doctor.check_track_sources(config)
    assert check.status == doctor.OK
    assert "уже импортирован" in check.message
    assert "точек 56923" in check.message
    assert "2012-11-07" in check.message          # по какой день забрано
    assert check.details["problems"] == []


def test_a_source_taken_from_elsewhere_is_matched_by_its_origin(project):
    """Сверка идёт по происхождению: чужая запись импорта чужой и остаётся."""
    config = _with_gpx_source(project)
    _record_import(config, origin="/другой/путь/LocationHistory.gpx")

    check = doctor.check_track_sources(config)
    assert check.status == doctor.WARN
    assert "недоступен" in check.message
