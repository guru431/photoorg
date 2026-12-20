"""photoorg — локальная индексация и организация личного фотоархива.

Версия составная: `0.1.0+g9dbf6e2`. Номер релиза не менялся с первого коммита
2026-08-03 и меняться не собирается — проект один, у него один пользователь, и
семантическое версионирование ему нечего описывать. Но `app_version` этой
строкой пишется в **каждую** строку `analysis_runs` и `scan_runs`, то есть
служит паспортом результата, а десятки разных реализаций под одним именем
`0.1.0` паспортом не являются: `scan` возобновлял прерванный прогон новым
кодом, не сличая версию, и один run_id объединял файлы, обработанные разными
коммитами (FINDINGS, 2026-08-12).

Отпечаток берётся у Git и один раз за процесс. Его отсутствие (установка не из
рабочего дерева, `git` недоступен) — не ошибка: остаётся голый номер, и это
честно означает «происхождение кода не установлено». Суффикс `.dirty`
добавляется при незакоммиченных изменениях: на машине разработки прогон чаще
всего идёт именно таким кодом, и делать вид, что он равен коммиту, нельзя.
Суффикс `.unknown` — коммит известен, а есть ли правки, Git не ответил.
"""

from __future__ import annotations

import functools
import subprocess
from pathlib import Path

RELEASE = "0.1.0"


@functools.cache
def build_id() -> str:
    """Версия релиза с отпечатком исходников. Считается один раз за процесс."""
    root = Path(__file__).resolve().parents[2]
    if not (root / ".git").exists():
        return RELEASE
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short=7", "HEAD"],
            capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return RELEASE
    if done.returncode != 0 or not done.stdout.strip():
        return RELEASE
    head = done.stdout.strip()
    # Отдельный `try`: сбой `git status` (таймаут на занятом репозитории)
    # уводил в общий отказ и стирал уже прочитанный коммит — прогон получал
    # голый `0.1.0`, то есть ту самую неоднозначность, от которой модуль и
    # защищает (ревью 2026-10-26). Без ответа о правках остаётся `.unknown`:
    # выдать такой код за чистый коммит было бы неправдой.
    try:
        dirty = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return f"{RELEASE}+g{head}.unknown"
    if dirty.returncode != 0:
        return f"{RELEASE}+g{head}.unknown"
    suffix = ".dirty" if dirty.stdout.strip() else ""
    return f"{RELEASE}+g{head}{suffix}"


__version__ = build_id()
