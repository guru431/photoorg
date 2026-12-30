"""Shared exit codes and reporting for CLI commands."""

from __future__ import annotations

import time

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIG = 2
EXIT_BUSY = 3
EXIT_INTERRUPTED = 130


def _progress_printer(quiet: bool):
    state = {"last": 0.0}

    def report(done: int, total: int) -> None:
        if quiet:
            return
        now = time.monotonic()
        if now - state["last"] < 1.0 and done < total:
            return
        state["last"] = now
        share = done / total * 100 if total else 100.0
        print(f"\r  обработано {done}/{total} ({share:.0f}%)", end="", flush=True)

    return report


def _print_rows(rows: list[tuple[str, object]]) -> None:
    width = max((len(name) for name, _ in rows), default=0)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value:>8}")
