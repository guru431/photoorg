"""Версии рантаймов и явное отключение телеметрии.

Раздел 2.2 плана: телеметрия рантаймов отключается явно при инициализации, и
факт отключения фиксируется в журнале запуска — не «по умолчанию выключена»,
а вызвана и записана.
"""

from __future__ import annotations

import platform
import sqlite3
import sys
from dataclasses import dataclass


@dataclass(frozen=True)
class TelemetryStatus:
    runtime: str
    disabled: bool
    detail: str


def disable_telemetry() -> list[TelemetryStatus]:
    """Отключает телеметрию всех используемых рантаймов."""
    results: list[TelemetryStatus] = []
    try:
        import onnxruntime  # noqa: PLC0415
    except ImportError as exc:
        results.append(TelemetryStatus("onnxruntime", False, f"не установлен: {exc}"))
    else:
        try:
            onnxruntime.disable_telemetry_events()
            results.append(TelemetryStatus(
                "onnxruntime", True, "disable_telemetry_events() вызван"))
        except Exception as exc:  # noqa: BLE001
            results.append(TelemetryStatus("onnxruntime", False, str(exc)))
    return results


def versions() -> dict[str, str]:
    """Версии, попадающие в журнал запуска и в `analysis_runs`."""
    from . import __version__  # noqa: PLC0415

    info: dict[str, str] = {
        "photoorg": __version__,
        "python": sys.version.split()[0],
        "os": platform.platform(),
        "sqlite": sqlite3.sqlite_version,
        "sqlite3_module": sqlite3.version if hasattr(sqlite3, "version") else "—",
    }
    for name, module in (("numpy", "numpy"), ("pillow", "PIL"),
                         ("opencv", "cv2"), ("onnxruntime", "onnxruntime")):
        try:
            imported = __import__(module)
        except ImportError:
            info[name] = "не установлен"
            continue
        info[name] = getattr(imported, "__version__", "?")
    return info


def execution_providers() -> list[str]:
    """Фактически доступные провайдеры ONNX Runtime.

    По решению 2026-08-02 используется ровно один — CPUExecutionProvider; список
    печатается, чтобы молчаливый откат на CPU не остался незамеченным.
    """
    try:
        import onnxruntime  # noqa: PLC0415
    except ImportError:
        return []
    return list(onnxruntime.get_available_providers())
