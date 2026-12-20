"""Отчёт об окружении обязан строиться на обеих поддерживаемых платформах.

`hardware` была Windows-only на уровне исполнения — `ctypes.windll`, PowerShell
и диск `C:\\`, — и на debian, где с 2026-08-08 живёт рабочий контур, падала
исключением до первой полезной строки. Полный набор тестов этого не замечал:
POSIX-ветки не было, а значит, и проверять было нечего.
"""

from __future__ import annotations

import os

import pytest

from photoorg import inventory

# Опрос настоящего железа через ctypes/PowerShell: 12 с на файл (замер
# 2026-08-17). По канону — `integration`, в быстрый набор не входит.
pytestmark = pytest.mark.integration


def test_hardware_answers_on_the_current_platform(tmp_path):
    found = inventory.hardware(tmp_path)
    assert found["logical_cpus"] and found["python"] and found["os"]
    assert found["drive_total"] > 0
    assert found["drive_free"] >= 0
    assert found["cpu"]


def test_an_unavailable_probe_is_named_not_faked(tmp_path):
    """«Видеокарт нет» и «спросить нечем» — разные утверждения."""
    found = inventory.hardware(tmp_path)
    if os.name == "nt":
        return
    assert found["gpu"] == inventory.UNAVAILABLE
    assert found["long_paths_enabled"] == inventory.UNAVAILABLE
    assert found["ram_bytes"] > 0, "объём памяти на Linux берётся из sysconf"


def test_the_posix_branch_works_on_any_platform(tmp_path):
    """Ветка проверяется и с Windows: иначе о ней узнают на сервере.

    На Windows `/proc/cpuinfo` нет и `sysconf` неполон — оба ответа и нужны:
    недоступный показатель обязан оставаться отчётом, а не исключением.
    """
    found = inventory._hardware_posix(tmp_path)      # noqa: SLF001 — свой модуль
    assert found["drive_total"] > 0
    assert found["cpu"]
    assert found["gpu"] == inventory.UNAVAILABLE
