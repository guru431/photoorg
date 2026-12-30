"""Authenticated backup encryption through the native age CLI."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from . import paths

SUFFIX = ".age"
HEADER = b"age-encryption.org/v1\n"
_ALPHABET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_RECIPIENT = re.compile(r"age1(?:[" + _ALPHABET + r"]{58}|pq1[" + _ALPHABET + r"]{1952})")
_IDENTITY = re.compile(r"AGE-SECRET-KEY-(?:PQ-)?1[" + _ALPHABET.upper() + r"]{58}")
_MAX_IDENTITY_BYTES = 16 * 1024
_TOOL_TIMEOUT = 1800


class AgeError(Exception):
    """The selected age operation could not be completed."""


def accepts_recipient(value: object) -> bool:
    return isinstance(value, str) and _RECIPIENT.fullmatch(value) is not None


def executable(configured: Path | None) -> Path:
    found = shutil.which("age") if configured is None else configured
    if found is None:
        raise AgeError("Укажите исполняемый age в [tools].age_path или в PATH.")
    target = Path(found).resolve()
    if not target.is_file() or (os.name == "nt" and target.suffix.lower() != ".exe"):
        raise AgeError("[tools].age_path должен указывать на исполняемый age.")
    return target


@contextmanager
def private_stage(parent: Path):
    """Plaintext staging is local and owner-only on supported platforms."""
    parent = Path(parent).resolve()
    if paths.network_filesystem(parent):
        raise AgeError("Для шифрования и расшифровки нужен локальный каталог базы.")
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="photoorg-age-", dir=parent) as temporary:
        yield Path(temporary)


@dataclass(frozen=True)
class Encrypt:
    tool: Path
    recipient: str

    def __post_init__(self) -> None:
        if not accepts_recipient(self.recipient):
            raise AgeError("Для шифрования задайте публичный ключ age1… в [backup].encrypt_recipient.")

    def seal(self, source: Path, target: Path) -> None:
        with target.open("x+b") as output:
            _run(self.tool, ["--encrypt", "--recipient", self.recipient], source, output)
            output.seek(0)
            if output.read(len(HEADER)) != HEADER:
                raise AgeError("Исполняемый age не выдал зашифрованный файл ожидаемого формата.")


def _run(tool: Path, arguments: list[str], source: Path, output: BinaryIO) -> None:
    try:
        with source.open("rb") as handle:
            result = subprocess.run([str(tool), *arguments], stdin=handle, stdout=output,
                                    stderr=subprocess.DEVNULL, check=False, timeout=_TOOL_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise AgeError("Операция age превысила допустимое время.") from exc
    except OSError as exc:
        raise AgeError("Не удалось запустить age или открыть входной файл.") from exc
    if result.returncode:
        raise AgeError(f"Операция age завершилась с кодом {result.returncode}.")


def decrypt(tool: Path, source: Path, target: Path, identity: Path) -> None:
    """Decrypts into a private staging directory using native age identities."""
    try:
        with identity.open("rb") as handle:
            data = handle.read(_MAX_IDENTITY_BYTES + 1)
        lines = [line.strip() for line in data.decode("ascii").splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
    except (OSError, UnicodeError) as exc:
        raise AgeError("Не удалось прочитать файл закрытого ключа age.") from exc
    if (len(data) > _MAX_IDENTITY_BYTES or not lines
            or any(_IDENTITY.fullmatch(line) is None for line in lines)):
        raise AgeError("Укажите файл закрытого ключа, созданный age-keygen.")
    # Используем проверенные строки в закрытом каталоге, не открываем исходный
    # ключ повторно: age поддерживает плагины, которые здесь не используются.
    with tempfile.NamedTemporaryFile(prefix="identity-", suffix=".txt", dir=target.parent,
                                     delete=False) as copy:
        key_path = Path(copy.name)
        copy.write(("\n".join(lines) + "\n").encode("ascii"))
    try:
        with target.open("xb") as output:
            _run(tool, ["--decrypt", "--identity", str(key_path)], source, output)
    finally:
        key_path.unlink(missing_ok=True)
