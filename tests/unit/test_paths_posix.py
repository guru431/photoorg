"""Правила путей POSIX. Проверяются на любой платформе: реализация работает
через `posixpath`, а не через `os.path`, и от системы под тестами не зависит."""

from __future__ import annotations

import os

import pytest

from photoorg import _paths_posix as paths


def test_mount_of_reports_the_visible_layer_at_the_same_path(tmp_path):
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "1 0 0:7 / /mnt/Photo\\040Share rw - autofs systemd-1 rw\n"
        "2 1 0:8 / /mnt/Photo\\040Share rw - cifs //server/share rw\n",
        encoding="utf-8")
    mounted = paths.mount_of("/mnt/Photo Share/Archive", str(mountinfo))
    assert mounted == {"point": "/mnt/Photo Share", "device": "//server/share",
                       "filesystem": "cifs"}
    assert not paths.same_source({"label": "systemd-1"},
                                 {"label": "systemd-1", "filesystem": "autofs"})

ARCHIVE = "/mnt/fileserver/Public/PhotoArchive"


def test_extended_is_identity():
    """Длина пути на Linux не ограничена — префиксной формы не существует."""
    assert paths.extended(ARCHIVE) == ARCHIVE


def test_strip_extended_is_identity():
    assert paths.strip_extended(ARCHIVE) == ARCHIVE


def test_normalize_removes_dot_segments():
    assert paths.normalize("/mnt/a/b/../b/c") == "/mnt/a/b/c"


def test_normalize_keeps_trailing_dot_in_name():
    """Точка в конце имени на Linux — часть имени, а не мусор, как в Win32."""
    assert paths.normalize("/mnt/a/b.") == "/mnt/a/b."


@pytest.mark.parametrize("name", [" ведущий.jpg", "хвостовой.jpg ", "точка.",
                                  "   ", "обычное.jpg"])
def test_shape_component_keeps_the_name_as_it_is(name):
    """Пробелы и точки на POSIX — часть имени, и шлюз обязан их сохранить.

    Шлюз применял `.strip()` ко всему относительному пути, то есть адресовал
    другой файл или сообщал, что исходника нет.
    """
    assert paths.shape_component(name) == name


MOUNTINFO = (
    "25 30 0:23 / /proc rw,nosuid shared:5 - proc proc rw\n"
    "31 30 8:1 / /mnt/fileserver rw,relatime shared:1 - cifs //fileserver/dd$ rw\n"
    "44 31 8:1 /real /mnt/fileserver/PhotoArchive/чужое rw - ext4 /dev/sda1 rw\n"
    "45 31 8:1 /x /mnt/с\\040пробелом rw - ext4 /dev/sda1 rw\n"
)


def test_mount_points_are_read_from_mountinfo(tmp_path):
    """`os.path.ismount` сравнивает `st_dev` с родительским и bind mount внутри
    той же файловой системы не замечает — его видно только в mountinfo."""
    source = tmp_path / "mountinfo"
    source.write_text(MOUNTINFO, encoding="utf-8")
    found = paths.mount_points(str(source))
    assert "/mnt/fileserver" in found
    assert "/mnt/fileserver/PhotoArchive/чужое" in found
    # Пробел в пути mountinfo экранирует восьмеричным `\040`.
    assert "/mnt/с пробелом" in found


def test_missing_mountinfo_is_an_empty_set(tmp_path):
    assert paths.mount_points(str(tmp_path / "нет")) == frozenset()


def test_is_unc_is_always_false():
    assert paths.is_unc(ARCHIVE) is False


def test_host_of_is_always_none():
    assert paths.host_of(ARCHIVE) is None


def test_resolve_drive_returns_normalized_path():
    assert paths.resolve_drive("/mnt/fileserver/Public/../Public") == "/mnt/fileserver/Public"


def test_is_within_accepts_child():
    assert paths.is_within(ARCHIVE + "/2020/лето", ARCHIVE) is True


def test_is_within_rejects_common_prefix_sibling():
    assert paths.is_within(ARCHIVE + "PRIVATE", ARCHIVE) is False


def test_is_within_rejects_parent():
    assert paths.is_within("/mnt/fileserver/Public", ARCHIVE) is False


def test_is_within_is_case_sensitive():
    """На Linux регистр значим: приведение к нижнему создало бы вторую,
    неверную модель того, какие имена считаются одинаковыми."""
    assert paths.is_within(ARCHIVE.upper() + "/2020", ARCHIVE) is False


def test_path_key_keeps_case_distinct_directories_apart():
    """`/data/A` и `/data/a` — два каталога, и ключ обязан их различать.

    Общий `.lower()` склеивал их в один: инвентаризация приватности считала два
    места одним, wipe обходил только первое и сообщал об успехе при оставшейся
    во втором биометрии.
    """
    assert paths.path_key("/data/A") != paths.path_key("/data/a")
    assert paths.path_key("/data/a/../a") == paths.path_key("/data/a")


@pytest.mark.skipif(os.name == "nt",
                    reason="posixpath не разбирает путь Windows: проба идёт по "
                           "настоящему дереву и требует POSIX")
def test_case_sensitivity_is_asked_about_the_tree_not_the_platform(tmp_path):
    """Ответ зависит от дерева: на Linux ext4 различает регистр, шара — нет.

    Проба только на чтение: каталог бывает архивом, а туда приложение не пишет.
    """
    (tmp_path / "Кадр.jpg").write_bytes(b"x")
    assert paths.case_sensitive(str(tmp_path)) is True


@pytest.mark.skipif(os.name == "nt", reason="то же: нужна POSIX-форма пути")
def test_an_undeterminable_directory_is_not_an_answer(tmp_path):
    """«Узнать нечем» и «не различает» — разные ответы."""
    empty = tmp_path / "пусто"
    empty.mkdir()
    assert paths.case_sensitive(str(empty)) is None
    assert paths.case_sensitive(str(tmp_path / "нет-такого")) is None

    digits = tmp_path / "цифры"
    digits.mkdir()
    (digits / "2020").write_bytes(b"x")
    assert paths.case_sensitive(str(digits)) is None


def test_listed_case_variants_are_distinct_names(monkeypatch):
    monkeypatch.setattr(paths.os, "listdir", lambda _: ["A.jpg", "a.JPG"])
    monkeypatch.setattr(paths.os, "lstat", lambda _: object())

    assert paths.case_sensitive("/archive") is True


def test_dot_dot_escape_is_resolved_before_containment_check():
    escaped = ARCHIVE + "/2020/../../../Shared"
    assert paths.is_within(escaped, ARCHIVE) is False


@pytest.mark.skipif(os.name == "nt",
                    reason="posixpath не разбирает путь Windows: том проверяется на Linux")
def test_volume_id_reports_device_of_existing_path(tmp_path):
    info = paths.volume_id(tmp_path)
    assert info["serial"] is not None
    assert info["root"] == "/"


@pytest.mark.skipif(os.name == "nt",
                    reason="posixpath не разбирает путь Windows: том проверяется на Linux")
def test_volume_id_of_a_missing_path_reports_the_nearest_existing_volume(tmp_path):
    """Каталога ещё нет — том всё равно известен, по ближайшему предку.

    Так же ведёт себя Windows-реализация: `GetVolumeInformationW` спрашивают
    про корень пути. Иначе проверка корзины отказывала бы до первого удаления,
    когда `[trash].path` ещё не создан.
    """
    info = paths.volume_id(tmp_path / "нет-такого" / "и-глубже")
    assert info["serial"] == paths.volume_id(tmp_path)["serial"]
    assert info["root"] == "/"
