"""Корень `/` не считается подключённым томом архива.

`/` покрывает любой абсолютный путь, и проверка «архив покрыт точкой
монтирования» не отказывала никогда: каталог на месте отвалившейся шары
проходил как OK с типом корневой ФС (ревью 2026-10-25).

Список точек подаётся файлом, доступ к пути подменён: проверка сравнивает
строки POSIX-путей и на Windows иначе не запускается.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from photoorg import doctor

MOUNTS = ("/dev/sda1 / ext4 rw 0 0\n"
          "proc /proc proc rw 0 0\n")
CIFS = "//fileserver/Public /mnt/fileserver cifs rw 0 0\n"
ARCHIVE = "/mnt/fileserver/PhotoArchive"


def check(tmp_path, monkeypatch, mounts: str, *, readable: bool):
    source = tmp_path / "mounts"
    source.write_text(mounts, encoding="utf-8")
    monkeypatch.setattr(doctor.os, "access", lambda path, mode: readable)
    config = SimpleNamespace(archive=SimpleNamespace(path=ARCHIVE))
    return doctor.check_mounts(config, str(source))


def test_a_mounted_share_is_ok(tmp_path, monkeypatch):
    result = check(tmp_path, monkeypatch, MOUNTS + CIFS, readable=True)
    assert result.status == doctor.OK
    assert result.details == {"mount": "/mnt/fileserver", "fstype": "cifs"}


@pytest.mark.parametrize("readable, status", [(True, doctor.WARN),
                                              (False, doctor.FAIL)])
def test_the_root_alone_is_not_the_archive_volume(tmp_path, monkeypatch,
                                                  readable, status):
    """Пустой каталог на месте шары — не OK; нечитаемый путь — «не подключён»."""
    result = check(tmp_path, monkeypatch, MOUNTS, readable=readable)
    assert result.status == status
    assert "mount /mnt/fileserver" in result.message
    assert "ext4" not in result.message
