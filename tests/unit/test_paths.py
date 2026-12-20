r"""Нормализация путей Windows и построение префиксной формы `\\?\UNC\`.

Импортируется `_paths_nt`, а не фасад `paths`: правила Windows обязаны
проверяться и на машине разработчика под Linux. Тесты, которым нужен настоящий
Win32 (буква диска, серийный номер тома), помечены отдельно.
"""

from __future__ import annotations

import ctypes
import os

import pytest

from photoorg import _paths_nt as paths

ARCHIVE = r"\\fileserver\dd$\Public\PhotoArchive"
DRIVE_REMOTE = 4        # winbase.h: GetDriveTypeW про подключённый сетевой диск


def test_extended_unc():
    assert paths.extended(ARCHIVE) == r"\\?\UNC\fileserver\dd$\Public\PhotoArchive"


def test_extended_local():
    assert paths.extended(r"C:\Examples\Photos") == r"\\?\C:\Examples\Photos"


def test_extended_is_idempotent():
    once = paths.extended(ARCHIVE)
    assert paths.extended(once) == once


def test_normalize_removes_dot_segments_and_trailing_junk():
    assert paths.normalize("C:/a/b/../b/c/. ") == r"C:\a\b\c"


@pytest.mark.parametrize("given,expected", [
    ("IMG.jpg ", "IMG.jpg"),          # Win32 отбрасывает хвостовой пробел
    ("IMG.jpg.", "IMG.jpg"),          # и хвостовую точку
    (" IMG.jpg", " IMG.jpg"),         # а ведущий пробел — часть имени
    ("   ", ""),                      # компонент, от которого не остаётся ничего
])
def test_shape_component_follows_win32_open_rules(given, expected):
    assert paths.shape_component(given) == expected


def test_normalize_keeps_unc_root():
    assert paths.normalize(r"\\fileserver\dd$\Public\..\Public") == r"\\fileserver\dd$\Public"


def test_is_within_rejects_common_prefix_sibling():
    """`...PhotoArchivePRIVATE` не находится внутри `...PhotoArchive`."""
    assert paths.is_within(ARCHIVE + "PRIVATE", ARCHIVE) is False


def test_is_within_accepts_child():
    assert paths.is_within(ARCHIVE + r"\2020\лето", ARCHIVE) is True


def test_is_within_is_case_insensitive():
    assert paths.is_within(ARCHIVE.upper() + r"\2020", ARCHIVE) is True


def test_is_within_rejects_parent():
    assert paths.is_within(r"\\fileserver\dd$\Public", ARCHIVE) is False


def test_is_within_rejects_other_host():
    assert paths.is_within(r"\\debian\dd$\Public\PhotoArchive\2020", ARCHIVE) is False


def test_host_of():
    assert paths.host_of(ARCHIVE) == "fileserver"
    assert paths.host_of(r"C:\AI") is None


def test_dot_dot_escape_is_resolved_before_containment_check():
    """Попытка выйти за корень через `..` не должна проходить проверку."""
    escaped = ARCHIVE + r"\2020\..\..\..\Shared"
    assert paths.is_within(escaped, ARCHIVE) is False


@pytest.mark.skipif(os.name != "nt", reason="GetVolumeInformationW — вызов Win32")
def test_volume_id_local(tmp_path):
    info = paths.volume_id(tmp_path)
    assert info["serial"] is not None
    assert info["root"].endswith("\\")


def test_path_key_ignores_case_on_ntfs():
    """На NTFS регистр имени не значим — ключ обязан это учитывать."""
    assert paths.path_key(ARCHIVE.upper()) == paths.path_key(ARCHIVE)


def test_case_is_never_significant_on_windows(tmp_path):
    """Не свойство NTFS, а политика Win32: том умеет, а открывает одинаково.

    Пофайловый флаг каталога (`fsutil file setCaseSensitiveInfo`) существует, по
    умолчанию выключен и здесь не поддерживается — ответ один для любого пути,
    и пробовать дерево незачем.
    """
    assert paths.case_sensitive(ARCHIVE) is False
    assert paths.case_sensitive(tmp_path) is False


def test_facade_picks_implementation_by_platform():
    """Фасад обязан выбирать реализацию, а не совпадать с одной из них случайно."""
    from photoorg import _paths_posix, paths as facade

    expected = paths if os.name == "nt" else _paths_posix
    assert facade.normalize is expected.normalize
    assert facade.is_within is expected.is_within
    assert facade.path_key is expected.path_key
    assert facade.case_sensitive is expected.case_sensitive


@pytest.mark.archive
@pytest.mark.skipif(os.name != "nt", reason="WNetGetConnectionW — вызов Win32")
def test_resolve_drive_maps_to_unc():
    """S: — псевдоним административной шары; по букве источник не восстановим.

    Буква сетевого диска принадлежит сеансу пользователя, а не машине: полный
    набор гоняет планировщик из session 0, где никакого `S:` нет вовсе, и
    `resolve_drive` честно возвращает путь как есть. Предмета проверки в таком
    сеансе не существует — отсюда skip, а не падение (FINDINGS, 2026-08-22).
    Наличие буквы выясняется независимым вызовом `GetDriveTypeW`, а не самой
    проверяемой функцией: иначе тест молча пропускал бы себя и при её поломке.
    """
    if ctypes.windll.kernel32.GetDriveTypeW("S:\\") != DRIVE_REMOTE:
        pytest.skip("сетевой диск S: не подключён в этом сеансе")
    resolved = paths.resolve_drive(r"S:\Public\PhotoArchive")
    assert resolved.startswith("\\\\")
    assert paths.host_of(resolved)
