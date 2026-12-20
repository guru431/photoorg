r"""ExifTool в постоянном пакетном режиме.

Холодный старт ExifTool на этой машине — около 2 секунд: он распаковывает
встроенное дерево Perl. При 47 814 файлах запуск процесса на файл означает
сутки только на старты, поэтому используется `-stay_open True -@ -`: один
процесс живёт всё сканирование, пачки путей подаются в stdin, ответы
разделяются маркером `{ready}`.

Две вещи, без которых режим ломается молча:

* кодировки. Без `-charset filename=UTF8` кириллические имена папок дают
  «File not found», а значения тегов возвращаются в CP1251 и неотличимы от
  повреждённых;
* watchdog. Один зависший файл вешает процесс навсегда: чтение из pipe
  блокирующее. Поэтому stdout читает отдельный поток, а основной ждёт `{ready}`
  с таймаутом и при его истечении убивает процесс.

ExifTool не понимает префиксную форму `\\?\UNC\...` — ему передаётся обычный
UNC-путь. Собственные обращения приложения к файловой системе идут через
префиксную форму независимо от этого.
"""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

READY_MARKER = "{ready}"
DEFAULT_TIMEOUT = 60.0
DEFAULT_BATCH = 150

# -G даёт группу тега (EXIF:, File:, Composite:), -n — числовые значения без
# человекочитаемого форматирования, -fast2 останавливает разбор после метаданных.
COMMON_ARGS = (
    "-json", "-G", "-n",
    "-charset", "filename=UTF8",
    "-charset", "exiftool=UTF8",
    "-charset", "iptc=UTF8",
)


class ExifToolError(RuntimeError):
    pass


class ExifToolTimeout(TimeoutError):
    """Пачка не ответила за отведённое время: процесс перезапущен."""


@dataclass
class ExifToolStats:
    batches: int = 0
    files: int = 0
    restarts: int = 0
    timeouts: int = 0


class ExifTool:
    """Один долгоживущий процесс ExifTool.

    Использование:

        with ExifTool(exe) as et:
            for record in et.read_batch(paths):
                ...
    """

    def __init__(self, executable: str | Path, *, timeout: float = DEFAULT_TIMEOUT,
                 fast: bool = True) -> None:
        self.executable = str(executable)
        self.timeout = timeout
        self.fast = fast
        self.stats = ExifToolStats()
        self.last_stderr: str | None = None
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None

    # --- жизненный цикл процесса -------------------------------------------

    def start(self) -> None:
        if self._proc is not None:
            return
        self._proc = subprocess.Popen(
            [self.executable, "-stay_open", "True", "-@", "-"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding="utf-8", errors="replace", bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        # Очередь отдаётся потоку аргументом, а не читается им из атрибута:
        # поток прежнего процесса умирает уже после перезапуска, и его
        # завершающий None попадал в новую очередь — следующая пачка получала
        # «процесс завершился неожиданно» и новый перезапуск (ревью 2026-10-04).
        self._lines = queue.Queue()
        self._reader = threading.Thread(target=self._pump,
                                        args=(self._proc, self._lines), daemon=True)
        self._reader.start()
        # stderr читается отдельно и выбрасывается: непрочитанный pipe рано или
        # поздно переполняется, и процесс встаёт намертво посреди пачки.
        self._stderr_reader = threading.Thread(target=self._drain_stderr,
                                               args=(self._proc,), daemon=True)
        self._stderr_reader.start()

    @staticmethod
    def _pump(proc: subprocess.Popen, lines: queue.Queue) -> None:
        try:
            for line in proc.stdout:
                lines.put(line.rstrip("\r\n"))
        except (ValueError, OSError):
            pass
        finally:
            lines.put(None)

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        try:
            for line in proc.stderr:
                text = line.strip()
                if text:
                    self.last_stderr = text
        except (ValueError, OSError):
            pass

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.stdin.write("-stay_open\nFalse\n")
                proc.stdin.flush()
                proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            proc.kill()
            proc.wait(timeout=10)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass

    def restart(self) -> None:
        self.stop()
        self.stats.restarts += 1
        self.start()

    def __enter__(self) -> "ExifTool":
        self.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.stop()

    # --- запросы ------------------------------------------------------------

    def version(self) -> str:
        return self._execute(["-ver"]).strip()

    def read_batch(self, paths: list[str], *, tags: tuple[str, ...] = (),
                   duplicates: bool = False) -> list[dict]:
        """Метаданные для пачки путей.

        Возвращает список записей ExifTool; порядок соответствует ответу, а не
        входу — сопоставление выполняется по полю `SourceFile`.

        `tags` ограничивает вывод перечисленными тегами, `duplicates` (`-a`)
        оставляет одноимённые теги разных групп по отдельности: `EXIF:GPSLatitude`
        и `XMP:GPSLatitude` — это не одно значение, а признак того, что координата
        дописана постфактум (раздел «Этап 7» плана).
        """
        # Режим `-@` читает по аргументу на строку и экранирования не знает: путь
        # с переводом строки распадается на несколько аргументов, и хвост имени
        # вида `-all=` становится ключом — команда чтения начинает писать в
        # оригиналы всей пачки. В Win32 такого имени не бывает, на POSIX оно
        # законно. Такой путь не подаётся вовсе: записи на него не придёт, и
        # вызывающий заведёт на файл ошибку метаданных, как на любой другой,
        # который ExifTool не прочёл (FINDINGS, 2026-10-10).
        paths = [path for path in paths if "\n" not in path and "\r" not in path]
        if not paths:
            return []
        args = list(COMMON_ARGS)
        if duplicates:
            args.append("-a")
        if self.fast:
            args.append("-fast2")
        args.extend(f"-{tag}" for tag in tags)
        args.extend(paths)

        raw = self._execute(args)
        self.stats.batches += 1
        self.stats.files += len(paths)
        if not raw.strip():
            return []
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ExifToolError(f"нечитаемый JSON от ExifTool: {exc}") from exc

    def _execute(self, args: list[str]) -> str:
        if self._proc is None:
            self.start()
        proc = self._proc
        assert proc is not None

        try:
            proc.stdin.write("\n".join(args) + "\n-execute\n")
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            self.restart()
            raise ExifToolError(f"процесс ExifTool не принял запрос: {exc}") from exc

        collected: list[str] = []
        # Дедлайн на пачку целиком, а не на каждую строку. С таймаутом на строку
        # ExifTool, отвечающий по строке раз в `timeout - 1` секунду, не истекал
        # никогда: зависшая пачка висела вечно вопреки обещанию в шапке модуля
        # убить процесс по таймауту (FINDINGS, 2026-09-20).
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                line = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty as exc:
                self.stats.timeouts += 1
                self.restart()
                raise ExifToolTimeout(
                    f"ExifTool не ответил за {self.timeout:.0f} с — процесс перезапущен"
                ) from exc
            if line is None:
                self.restart()
                raise ExifToolError("процесс ExifTool завершился неожиданно")
            if line.strip() == READY_MARKER:
                return "\n".join(collected)
            collected.append(line)


def chunks(items: list, size: int = DEFAULT_BATCH):
    """Пачки фиксированного размера.

    Размер 100-200 путей — компромисс: одно зависание не обесценивает большой
    объём работы, но и накладные расходы на пачку не доминируют.
    """
    for start in range(0, len(items), size):
        yield items[start:start + size]
