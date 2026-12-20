r"""Шлюз доступа к оригиналу: путь обязан быть доказан, а не собран из строк.

Сканер по reparse point не идёт, но кадр живёт в базе относительным путём, и
каждая более поздняя операция строила абсолютный путь заново. Подмена уже
пройденного каталога junction'ом уводила туда и сверку SHA-256, и копию
оригинала, и перенос в корзину: сумма доказывает содержимое, но не
принадлежность файлу архивного корня.

Подмена каталога делается `link_dir` из общей conftest: junction на Windows
(`mklink /J`, прав администратора не требует), символическая ссылка на Linux.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from photoorg import archivegate, paths

from ..conftest import link_dir


def junction(link: Path, target: Path) -> None:
    link_dir(link, target)


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    root = tmp_path / "archive"
    (root / "2020" / "Лето").mkdir(parents=True)
    (root / "2020" / "Лето" / "IMG_0001.jpg").write_bytes(b"mine")
    return root


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    other = tmp_path / "outside" / "Лето"
    other.mkdir(parents=True)
    (other / "IMG_0001.jpg").write_bytes(b"mine")   # то же содержимое!
    return tmp_path / "outside"


def test_an_ordinary_file_passes(archive):
    gate = archivegate.Gate(archive)
    path = gate.path_of("2020\\Лето\\IMG_0001.jpg")
    assert Path(path) == archive / "2020" / "Лето" / "IMG_0001.jpg"


def test_the_digest_identity_and_size_come_from_one_open_file(archive):
    import hashlib

    gate = archivegate.Gate(archive)
    digest, size, identity, st = gate.digest("2020\\Лето\\IMG_0001.jpg")
    assert size == 4
    assert digest == hashlib.sha256(b"mine").hexdigest()
    assert identity == archivegate.identity_of(
        archive / "2020" / "Лето" / "IMG_0001.jpg")
    assert st.st_size == 4


def test_a_junction_in_the_middle_of_the_path_is_refused(archive, outside):
    """Тот же относительный путь, то же содержимое — и всё-таки чужой файл."""
    swapped = archive / "2020"
    for item in swapped.rglob("*"):
        if item.is_file():
            item.unlink()
    for item in sorted(swapped.rglob("*"), reverse=True):
        item.rmdir()
    swapped.rmdir()
    junction(swapped, outside)

    gate = archivegate.Gate(archive)
    with pytest.raises(archivegate.UnsafePath, match="настоящим каталогом"):
        gate.path_of("2020\\Лето\\IMG_0001.jpg")
    with pytest.raises(archivegate.UnsafePath):
        gate.digest("2020\\Лето\\IMG_0001.jpg")


def test_the_parent_is_checked_again_before_a_write(archive, outside):
    """Кэш проверенных каталогов не должен пережить подмену родителя."""
    gate = archivegate.Gate(archive)
    gate.path_of("2020\\Лето\\IMG_0001.jpg")
    gate.recheck_parent("2020\\Лето\\IMG_0001.jpg")

    swapped = archive / "2020" / "Лето"
    (swapped / "IMG_0001.jpg").unlink()
    swapped.rmdir()
    junction(swapped, outside / "Лето")

    with pytest.raises(archivegate.UnsafePath, match="настоящим каталогом"):
        gate.recheck_parent("2020\\Лето\\IMG_0001.jpg")


# --- разделитель и подмена каталога на обеих платформах ----------------------

def test_relative_path_is_joined_with_os_separator(tmp_path):
    """Путь из базы приходит с обратным слэшем на любой платформе.

    Канон базы — обратный слэш (17 модулей и 6 шаблонов разбирают `rel_path`
    именно так). Шлюз — единственное место, где он превращается в разделитель
    файловой системы.
    """
    (tmp_path / "2025" / "поездка").mkdir(parents=True)
    (tmp_path / "2025" / "поездка" / "кадр.jpg").write_bytes(b"x")

    gate = archivegate.Gate(tmp_path)
    resolved = gate.path_of(r"2025\поездка\кадр.jpg")

    assert os.path.isfile(paths.extended(resolved))
    assert os.path.basename(paths.strip_extended(resolved)) == "кадр.jpg"


def test_forward_slash_is_accepted_too(tmp_path):
    """Путь, пришедший из адресной строки, тоже обязан открываться."""
    (tmp_path / "2025").mkdir()
    (tmp_path / "2025" / "кадр.jpg").write_bytes(b"x")

    gate = archivegate.Gate(tmp_path)
    assert gate.path_of("2025/кадр.jpg") == gate.path_of(r"2025\кадр.jpg")


# --- значимые символы имени на POSIX ------------------------------------------
#
# Linux-обходчик сохраняет имя буквально, а шлюз применял `.strip()` ко всему
# относительному пути. На POSIX ведущий пробел первого компонента и хвостовой
# пробел последнего — часть имени: шлюз адресовал другой файл или сообщал, что
# исходника нет. Опаснее всего это когда рядом существуют обе формы: производные,
# сумма и разрушительная операция привязались бы не к той строке базы.

posix_only = pytest.mark.skipif(
    os.name == "nt", reason="Win32 сам отбрасывает хвостовой пробел при открытии")


def test_a_leading_space_is_part_of_the_name_on_both_platforms(tmp_path):
    """Win32 отбрасывает при открытии хвостовые пробелы и точки, но не ведущие.

    `.strip()` по всему пути срезал и то и другое, то есть менял допустимое имя
    даже на той платформе, чьи правила пытался повторить.
    """
    gate = archivegate.Gate(tmp_path)
    assert os.path.basename(gate.read_path(" кадр.jpg")) == " кадр.jpg"


@pytest.mark.skipif(os.name != "nt", reason="правило отбрасывания — Win32")
def test_a_trailing_space_is_dropped_on_windows(tmp_path):
    gate = archivegate.Gate(tmp_path)
    assert os.path.basename(gate.read_path("кадр.jpg ")) == "кадр.jpg"


@pytest.mark.skipif(os.name != "nt", reason="правило отбрасывания — Win32")
def test_a_windows_component_of_only_spaces_is_refused(tmp_path):
    """Компонент, который Win32 стирает целиком, — не повод молча укоротить путь."""
    gate = archivegate.Gate(tmp_path)
    with pytest.raises(archivegate.UnsafePath):
        gate.read_path("2020\\   \\кадр.jpg")


@posix_only
@pytest.mark.parametrize("name", [" ведущий.jpg", "хвостовой.jpg ", "точка."])
def test_significant_spaces_and_dots_are_kept_on_posix(tmp_path, name):
    (tmp_path / name).write_bytes(b"x")
    gate = archivegate.Gate(tmp_path)
    assert os.path.basename(gate.path_of(name)) == name


@posix_only
def test_both_forms_of_a_name_address_different_files(tmp_path):
    """`b.jpg` и `b.jpg ` — два разных файла, и шлюз обязан их различать."""
    (tmp_path / "b.jpg").write_bytes(b"first")
    (tmp_path / "b.jpg ").write_bytes(b"second")
    gate = archivegate.Gate(tmp_path)
    assert gate.digest("b.jpg")[1] == 5
    assert open(gate.path_of("b.jpg "), "rb").read() == b"second"


@posix_only
def test_a_directory_with_a_trailing_space_is_traversed(tmp_path):
    folder = tmp_path / "2020 "
    folder.mkdir()
    (folder / "IMG.jpg").write_bytes(b"x")
    gate = archivegate.Gate(tmp_path)
    assert gate.read_path("2020 \\IMG.jpg").endswith("2020 /IMG.jpg")


# --- точка подключения внутри архива -------------------------------------------
#
# Текст отказа Linux-ветки называл «символическую ссылку или точку подключения»,
# а `_is_link` сводился к `stat.S_ISLNK`. Обычный mount и bind mount выглядят
# каталогом: обходчик входил в них, и шлюз считал чужое дерево частью архива.
# Настоящее монтирование в тесте требует root, поэтому проверяется решение —
# то, что шлюз спрашивает платформенный слой и отказывает по его ответу.

def test_a_mount_point_inside_the_archive_is_refused(tmp_path, monkeypatch):
    root = tmp_path / "архив"
    (root / "2020").mkdir(parents=True)
    (root / "2020" / "IMG.jpg").write_bytes(b"x")
    mounted = str(root / "2020")

    monkeypatch.setattr(archivegate.paths, "is_mount_point",
                        lambda path: str(path) == mounted)
    gate = archivegate.Gate(root)
    with pytest.raises(archivegate.UnsafePath, match="точка подключения"):
        gate.path_of("2020\\IMG.jpg")


def test_the_archive_root_itself_may_be_a_mount_point(tmp_path, monkeypatch):
    """`/mnt/fileserver` — это и есть шара: запрет относится к тому, что внутри."""
    root = tmp_path / "архив"
    (root / "2020").mkdir(parents=True)
    (root / "2020" / "IMG.jpg").write_bytes(b"x")

    monkeypatch.setattr(archivegate.paths, "is_mount_point",
                        lambda path: str(path) == str(root))
    gate = archivegate.Gate(root)
    assert gate.path_of("2020\\IMG.jpg")


@pytest.mark.skipif(os.name == "nt",
                    reason="создание симлинка на Windows требует привилегии")
def test_symlinked_directory_inside_archive_is_refused(tmp_path):
    """Подмена каталога симлинком — то, ради чего шлюз и заведён."""
    outside_dir = tmp_path / "снаружи"
    outside_dir.mkdir()
    (outside_dir / "чужой.jpg").write_bytes(b"x")

    root = tmp_path / "архив"
    root.mkdir()
    (root / "2025").symlink_to(outside_dir, target_is_directory=True)

    gate = archivegate.Gate(root)
    with pytest.raises(archivegate.UnsafePath):
        gate.path_of(r"2025\чужой.jpg")


@pytest.mark.parametrize("rel", [
    "..\\наружу.jpg",
    "2020\\..\\..\\наружу.jpg",
    "C:\\Windows\\notepad.exe",
    "\\\\fileserver\\dd$\\чужое.jpg",
    "",
])
def test_a_path_that_leaves_the_root_is_refused(archive, rel):
    gate = archivegate.Gate(archive)
    with pytest.raises(archivegate.UnsafePath):
        gate.path_of(rel)


@pytest.mark.skipif(os.name != "nt",
                    reason="альтернативных потоков данных на POSIX нет")
def test_an_alternate_data_stream_is_refused_on_windows(archive):
    gate = archivegate.Gate(archive)
    with pytest.raises(archivegate.UnsafePath, match="поток"):
        gate.path_of("2020\\Лето\\IMG_0001.jpg:поток")


@pytest.mark.skipif(os.name == "nt",
                    reason="двоеточие в имени файла Windows недопустимо")
def test_a_colon_in_a_name_is_an_ordinary_character_on_posix(tmp_path):
    """Общий запрет двоеточия делал кадр, который нельзя ни прочитать, ни удалить.

    Scanner такой файл индексирует, а Gate потом отказывался его обслуживать:
    строка каталога есть, обработать её нечем (воспроизведение 2026-08-09).
    """
    root = tmp_path / "archive-colon"
    folder = root / "2020"
    folder.mkdir(parents=True)
    (folder / "name:part.jpg").write_bytes(b"mine")

    gate = archivegate.Gate(root)
    assert gate.path_of("2020\\name:part.jpg").endswith("name:part.jpg")
    digest, size, _, _ = gate.digest("2020\\name:part.jpg")
    assert size == 4 and digest


@pytest.mark.skipif(os.name != "nt",
                    reason="формы 8.3 на POSIX не существует — проверять нечего")
def test_a_short_8_3_name_is_refused(tmp_path):
    """`PROGRA~1` разрешается файловой системой во что угодно."""
    root = tmp_path / "archive83"
    folder = root / "Очень длинное имя папки"
    folder.mkdir(parents=True)
    (folder / "IMG_0001.jpg").write_bytes(b"mine")

    gate = archivegate.Gate(root)
    short = _short_name(str(folder))
    if short is None or short.lower() == folder.name.lower():
        pytest.skip("короткие имена 8.3 на этом томе выключены")
    with pytest.raises(archivegate.UnsafePath, match="8.3"):
        gate.path_of(f"{short}\\IMG_0001.jpg")


def _short_name(path: str) -> str | None:
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    ctypes.windll.kernel32.GetShortPathNameW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    ctypes.windll.kernel32.GetShortPathNameW.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(1024)
    size = ctypes.windll.kernel32.GetShortPathNameW(path, buffer, len(buffer))
    if not 0 < size < len(buffer):
        return None
    return os.path.basename(buffer.value)


def test_a_missing_file_is_reported_as_missing_not_as_a_substitution(archive):
    """«Файла нет» — состояние кадра, а не подозрение на подмену."""
    gate = archivegate.Gate(archive)
    with pytest.raises(FileNotFoundError):
        gate.path_of("2020\\Лето\\нет-такого.jpg")


def test_a_target_that_does_not_exist_yet_is_allowed(archive):
    """Возврат из корзины пишет по пути, которого ещё нет."""
    gate = archivegate.Gate(archive)
    path = gate.target_of("2021\\Новая папка\\IMG_0002.jpg")
    assert not Path(path).exists()
    assert Path(path).is_relative_to(archive)


def test_the_cheap_read_path_still_catches_a_swapped_folder(archive, outside):
    """Массовые этапы платят один `lstat` на папку — и ловят ровно ту подмену."""
    gate = archivegate.Gate(archive)
    assert Path(gate.read_path("2020\\Лето\\IMG_0001.jpg")).is_file()

    swapped = archive / "2020" / "Лето"
    (swapped / "IMG_0001.jpg").unlink()
    swapped.rmdir()
    junction(swapped, outside / "Лето")

    # Кэш проверенных каталогов не должен пережить подмену: `read_path`
    # спрашивает файловую систему заново для каждого нового относительного пути.
    fresh = archivegate.Gate(archive)
    with pytest.raises(archivegate.UnsafePath, match="настоящим каталогом"):
        fresh.read_path("2020\\Лето\\IMG_0001.jpg")


def test_a_target_behind_a_junction_is_still_refused(archive, outside):
    swapped = archive / "2020" / "Лето"
    (swapped / "IMG_0001.jpg").unlink()
    swapped.rmdir()
    junction(swapped, outside / "Лето")

    gate = archivegate.Gate(archive)
    with pytest.raises(archivegate.UnsafePath, match="настоящим каталогом"):
        gate.target_of("2020\\Лето\\IMG_0002.jpg")
