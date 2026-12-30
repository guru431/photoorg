r"""Детерминированный обход архива.

Обход только читает. Символические ссылки и точки повторного разбора не
раскрываются: `os.stat(follow_symlinks=False)` и явная проверка атрибутов, а не
надежда на поведение `os.walk`.

Отдельная категория `skipped-service` для служебных файлов синхронизаторов
нужна, чтобы «пропущено» не смешивалось с «не найдено» в отчёте (раздел 2.6).
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from fnmatch import fnmatchcase

from .. import _paths_posix, paths
from ..archivegate import to_fs

FILE_ATTRIBUTE_HIDDEN = 0x2
FILE_ATTRIBUTE_SYSTEM = 0x4
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000

STATE_FILE = "file"
STATE_SKIPPED_SERVICE = "skipped-service"
STATE_SKIPPED_REPARSE = "skipped-reparse"
STATE_CLOUD_PLACEHOLDER = "cloud-placeholder"


@dataclass(frozen=True)
class Entry:
    rel_path: str
    kind: str
    size: int = 0
    mtime_ns: int = 0
    attributes: int = 0
    reparse_tag: int | None = None


@dataclass
class WalkStats:
    directories: int = 0
    files: int = 0
    skipped_service_files: int = 0
    skipped_service_dirs: int = 0
    reparse: int = 0
    cloud_placeholders: int = 0
    access_errors: list[tuple[str, OSError]] = field(default_factory=list)


class Walker:
    def __init__(self, root: str, *, exclude_dirs=(), exclude_globs=()) -> None:
        self.root = paths.normalize(root)
        self.root_extended = paths.extended(self.root)
        self.exclude_dirs = {name.casefold() for name in exclude_dirs}
        self.exclude_globs = tuple(pattern.casefold() for pattern in exclude_globs)
        self.stats = WalkStats()

    def is_service_name(self, name: str) -> bool:
        key = name.casefold()
        return any(fnmatchcase(key, pattern) for pattern in self.exclude_globs)

    def absolute(self, rel_path: str) -> str:
        """Путь для собственных обращений — всегда в префиксной форме.

        Разделитель базы переводится в разделитель файловой системы тем же
        `to_fs`, что и в шлюзе: обходчик — второе место, где они
        встречаются. Без перевода на Linux `2020\\Лето\\IMG.jpg` превращался бы
        в имя файла с обратными слэшами внутри, и кадр «пропадал» бы молча.
        """
        return os.path.join(self.root_extended, to_fs(rel_path))

    def plain(self, rel_path: str) -> str:
        """Обычный путь без префиксной формы: ExifTool её не понимает."""
        return os.path.join(self.root, to_fs(rel_path))

    def __iter__(self):
        mounts = ()
        root_device = None
        if os.name != "nt":
            try:
                root_device = os.stat(self.root_extended).st_dev
                mounts = _paths_posix.mount_points()
            except OSError as exc:
                self.stats.access_errors.append((".", exc))
                return
        stack: list[tuple[str, str]] = [(self.root_extended, "")]
        while stack:
            abs_dir, rel_dir = stack.pop()
            self.stats.directories += 1
            try:
                with os.scandir(abs_dir) as entries_handle:
                    entries = sorted(entries_handle, key=lambda e: e.name)
            except OSError as exc:
                self.stats.access_errors.append((rel_dir or ".", exc))
                continue

            for entry in entries:
                rel = f"{rel_dir}\\{entry.name}" if rel_dir else entry.name
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    self.stats.access_errors.append((rel, exc))
                    continue

                attrs = getattr(st, "st_file_attributes", 0)

                # На Linux атрибутов Win32 у `stat` нет вовсе, и без проверки
                # `S_ISLNK` симлинк на файл попал бы в индекс обычным кадром, а
                # симлинк на каталог — кадром, который не открывается. Обещание
                # «ссылки не раскрываются» обязано выполняться на обеих системах.
                if attrs & (FILE_ATTRIBUTE_RECALL_ON_OPEN
                            | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS):
                    self.stats.cloud_placeholders += 1
                    yield Entry(rel, STATE_CLOUD_PLACEHOLDER, size=st.st_size,
                                mtime_ns=st.st_mtime_ns, attributes=attrs)
                    continue

                if (attrs & FILE_ATTRIBUTE_REPARSE_POINT or stat.S_ISLNK(st.st_mode)
                        or (root_device is not None
                            and (st.st_dev != root_device or entry.path in mounts))):
                    self.stats.reparse += 1
                    yield Entry(rel, STATE_SKIPPED_REPARSE, attributes=attrs,
                                reparse_tag=getattr(st, "st_reparse_tag", None))
                    continue

                if stat.S_ISDIR(st.st_mode):
                    hidden_system = (attrs & FILE_ATTRIBUTE_HIDDEN
                                     and attrs & FILE_ATTRIBUTE_SYSTEM)
                    if entry.name.casefold() in self.exclude_dirs or hidden_system:
                        self.stats.skipped_service_dirs += 1
                        continue
                    stack.append((entry.path, rel))
                    continue

                if self.is_service_name(entry.name):
                    self.stats.skipped_service_files += 1
                    yield Entry(rel, STATE_SKIPPED_SERVICE, size=st.st_size,
                                mtime_ns=st.st_mtime_ns, attributes=attrs)
                    continue

                if stat.S_ISREG(st.st_mode):
                    self.stats.files += 1
                    yield Entry(rel, STATE_FILE, size=st.st_size,
                                mtime_ns=st.st_mtime_ns, attributes=attrs)
