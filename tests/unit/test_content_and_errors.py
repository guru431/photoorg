"""Дешёвый ключ, определение формата, инкрементальность и категории ошибок."""

from __future__ import annotations

import errno
import os

import pytest

from photoorg import errors as err
from photoorg.scanner import content


def write(path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# --- формат по содержимому --------------------------------------------------

def test_detect_jpeg():
    assert content.detect_format(b"\xff\xd8\xff\xe0" + b"\x00" * 20) == "JPEG"


def test_detect_png():
    assert content.detect_format(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20) == "PNG"


def test_unknown_format_is_none():
    assert content.detect_format(b"not an image at all") is None


def test_extension_does_not_decide_format(tmp_path):
    """Файл с расширением .jpg, но не JPEG внутри, обязан выдать себя."""
    path = write(tmp_path / "фальшивка.jpg", b"%PDF-1.4\n" + b"x" * 1000)
    assert content.probe(str(path)).signature is None


# --- дешёвый ключ -----------------------------------------------------------

def test_quick_key_is_stable(tmp_path):
    path = write(tmp_path / "a.jpg", b"\xff\xd8\xff" + os.urandom(300_000))
    assert content.probe(str(path)).quick_key == content.probe(str(path)).quick_key


def test_quick_key_differs_for_different_content(tmp_path):
    a = write(tmp_path / "a.jpg", b"\xff\xd8\xff" + b"a" * 200_000)
    b = write(tmp_path / "b.jpg", b"\xff\xd8\xff" + b"b" * 200_000)
    assert content.probe(str(a)).quick_key != content.probe(str(b)).quick_key


def test_quick_key_notices_change_in_the_middle(tmp_path):
    """Середину файла ключ не читает — это осознанный компромисс, и он описан."""
    body = bytearray(b"\xff\xd8\xff" + b"a" * 500_000)
    path = write(tmp_path / "a.jpg", bytes(body))
    first = content.probe(str(path)).quick_key

    body[250_000] = ord("b")
    path.write_bytes(bytes(body))
    second = content.probe(str(path)).quick_key
    assert first == second   # ключ дешёвый; полная сумма считается отдельно


def test_quick_key_survives_short_reads(tmp_path, monkeypatch):
    """Сетевая ФС вправе отдать меньше запрошенного за один `read`.

    Дескриптор открыт без буферизации, и короткое чтение края давало другой
    дешёвый ключ у того же файла: группы копий не собирались, кэш по ключу
    переставал попадать (FINDINGS, 2026-09-20).
    """
    path = write(tmp_path / "a.jpg", b"\xff\xd8\xff" + os.urandom(300_000))
    honest = content.probe(str(path)).quick_key

    real_open = open

    def stingy_open(*args, **kwargs):
        handle = real_open(*args, **kwargs)
        read = handle.read

        # По 4 КБ за раз — так выглядит чтение с оборвавшегося SMB-соединения.
        def short(size=-1):
            return read(size) if size is None or size < 0 else read(min(size, 4096))

        handle.read = short
        return handle

    monkeypatch.setattr("builtins.open", stingy_open)
    assert content.probe(str(path)).quick_key == honest


def test_quick_key_depends_on_size(tmp_path):
    a = write(tmp_path / "a.jpg", b"\xff\xd8\xff" + b"a" * 100)
    b = write(tmp_path / "b.jpg", b"\xff\xd8\xff" + b"a" * 101)
    assert content.probe(str(a)).quick_key != content.probe(str(b)).quick_key


def test_full_hash_matches_known_value(tmp_path):
    import hashlib  # noqa: PLC0415

    data = b"\xff\xd8\xff" + b"photoorg" * 1000
    path = write(tmp_path / "a.jpg", data)
    digest, size, _ = content.full_hash(str(path))
    assert digest == hashlib.sha256(data).hexdigest()
    assert size == len(data)


def test_read_all_refuses_a_file_over_the_memory_limit(tmp_path, monkeypatch):
    """Предел проверяется по размеру открытого файла, а не по индексу.

    Вызывающие сверяли размер из базы, и пять из семи пропускали проверку при
    неизвестном размере (`size and size > …`), а самопроверка лиц не сверяла
    вовсе. Файл, выросший после скана, тоже проходил (FINDINGS, 2026-09-26).
    """
    from photoorg.media import decode  # noqa: PLC0415

    monkeypatch.setattr(content, "MAX_IN_MEMORY_BYTES", 100)
    path = write(tmp_path / "a.jpg", b"\xff\xd8\xff" + b"x" * 200)
    with pytest.raises(decode.MemoryBudgetExceeded):
        content.read_all(str(path))
    assert content.read_all(str(write(tmp_path / "b.jpg", b"\xff\xd8\xff"))) \
        == b"\xff\xd8\xff"


def test_read_all_keeps_its_budget_when_file_grows_after_stat(tmp_path, monkeypatch):
    path = write(tmp_path / "a.jpg", b"abc")
    real_open = open
    read_sizes = []

    class GrowingFile:
        def __enter__(self):
            self.handle = real_open(path, "rb")
            return self

        def __exit__(self, *_):
            self.handle.close()

        def fileno(self):
            return self.handle.fileno()

        def read(self, size=-1):
            read_sizes.append(size)
            with real_open(path, "ab") as writer:
                writer.write(b"x" * 100)
            return self.handle.read(size)

    monkeypatch.setattr(content, "MAX_IN_MEMORY_BYTES", 10)
    monkeypatch.setattr(content, "open", lambda *args, **kwargs: GrowingFile(), raising=False)
    with pytest.raises(content.ChangedDuringRead):
        content.read_all(str(path))
    assert read_sizes == [4]


def test_identity_is_text_not_number(tmp_path):
    """Индекс файла на SMB — 128-битный, в INTEGER SQLite он не помещается."""
    path = write(tmp_path / "a.jpg", b"\xff\xd8\xff" + b"x" * 100)
    identity = content.probe(str(path)).identity
    assert isinstance(identity, str) and ":" in identity


def test_hardlinks_share_identity(tmp_path):
    original = write(tmp_path / "a.jpg", b"\xff\xd8\xff" + b"x" * 100)
    link = tmp_path / "b.jpg"
    try:
        os.link(original, link)
    except OSError:
        pytest.skip("жёсткие ссылки недоступны в этой файловой системе")
    assert content.probe(str(original)).identity == content.probe(str(link)).identity


# --- быстрый признак состояния ----------------------------------------------

def test_unchanged_requires_same_size():
    assert not content.unchanged(100, 1_000_000_000, 101, 1_000_000_000)


def test_unchanged_tolerates_two_seconds():
    """Гранулярность времени на сетевой ФС отличается от локальной."""
    assert content.unchanged(100, 3_000_000_000, 100, 1_500_000_000)


def test_unchanged_rejects_bigger_drift():
    assert not content.unchanged(100, 5_000_000_000, 100, 1_000_000_000)


def test_unknown_previous_state_is_not_unchanged():
    assert not content.unchanged(100, 1, None, None)


# --- ошибки -----------------------------------------------------------------

def make_os_error(winerror: int) -> OSError:
    exc = OSError("тест")
    exc.winerror = winerror
    return exc


@pytest.mark.parametrize("code", sorted(err.NETWORK_ERROR_CODES))
def test_network_codes_are_transient(code):
    classified = err.classify(make_os_error(code))
    assert classified.transient, code


def test_sharing_violation_is_transient():
    """Файл занят синхронизатором — это повтор, а не повреждение."""
    assert err.classify(make_os_error(32)).transient


def test_access_denied_is_permanent():
    classified = err.classify(make_os_error(5))
    assert classified.category == err.ACCESS
    assert not classified.transient


def test_missing_file_is_disappeared():
    classified = err.classify(FileNotFoundError(2, "нет файла"))
    assert classified.category == err.DISAPPEARED


def make_posix_error(code: int) -> OSError:
    """Ошибка так, как она приходит на debian: errno есть, winerror нет."""
    return OSError(code, os.strerror(code))


@pytest.mark.parametrize("code", sorted(err.POSIX_NETWORK_ERRNOS))
def test_posix_network_errnos_are_transient(code):
    """Рабочий контур — debian с архивом по CIFS.

    Обрыв сессии там приходит с errno и без winerror: классификация по одной
    таблице Windows записывала его постоянным, и повтор `--transient` такие
    файлы не подбирал (FINDINGS, 2026-09-20).
    """
    classified = err.classify(make_posix_error(code))
    assert classified.transient, code
    assert classified.network, code


def test_posix_busy_is_transient_but_not_network():
    """Занятость — повтор, но предохранитель обрыва шары она не взводит."""
    classified = err.classify(make_posix_error(errno.EBUSY))
    assert classified.transient
    assert not classified.network


def test_windows_access_denied_stays_permanent_next_to_posix_table():
    """Пространства номеров не смешиваются: 5 — это EIO на Linux и отказ в
    доступе на Windows, и общая таблица сделала бы отказ временным."""
    classified = err.classify(make_os_error(5))
    assert not classified.transient
    assert not classified.network


def test_changed_during_read_is_transient():
    assert err.is_transient(err.CHANGED_DURING_READ)


def test_corrupt_is_permanent():
    assert not err.is_transient(err.CORRUPT)
