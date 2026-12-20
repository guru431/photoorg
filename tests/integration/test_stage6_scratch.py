"""Приёмка этапа 6 дашборда: произвольная папка и копии между архивами.

Проверяется то, ради чего папка сделана **архивом**, а не режимом «работать по
любому пути»:

* у временного архива своя база, свой корень и свой lock — инвариант «индекс
  привязан к корню» остаётся буквальным, и конвейер не меняется ни строкой;
* папка внутри уже зарегистрированного архива (и наоборот) — отказ: один файл
  в двух базах означает, что «удалить копию» когда-нибудь удалит оригинал;
* `scratch check` отвечает на единственный важный вопрос принесённой флешки —
  чего из этого в архиве ещё нет — и считает файлы без полной суммы отдельно:
  «нечем проверить» не то же самое, что «нового нет»;
* `scratch close` уносит индекс и кэш, но не папку: приложение пришло
  посмотреть, а не распоряжаться;
* межархивные копии ищутся по содержимому, а не по похожести, и экран их
  только показывает.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import cli, crossref, scratch, workspace
from photoorg.config import load

from ..conftest import Client, link_dir, serve

FOLDER = Path("2020") / "Поездка (лето) & дача"


def run_cli(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


def run_archive(project: Path, archive_id: str, *args: str) -> int:
    """Команда над временным архивом.

    Конфигурация называется файлом, а не `--archive <id>`: последний ищет корень
    проекта от установленного пакета, и во временном каталоге теста он нашёл бы
    не его. В рабочей установке пакет лежит внутри проекта, и `--archive`
    работает — это проверяется отдельно, чтением рабочего пространства.
    """
    config_path = project / scratch.SCRATCH_DIR / archive_id / "config.toml"
    return cli.main(["--config", str(config_path), "--quiet", *args])


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root)
    return root


@pytest.fixture
def flash(tmp_path: Path, archive_dir: Path, jpeg_factory) -> Path:
    """«Принесённая флешка»: два кадра уже есть в архиве, один новый."""
    folder = archive_dir / FOLDER
    jpeg_factory(folder / "known-1.jpg", color=(10, 20, 30),
                 datetime_original="2020:07:04 12:01:00")
    jpeg_factory(folder / "known-2.jpg", color=(30, 20, 10),
                 datetime_original="2020:07:04 12:02:00")

    stick = tmp_path / "flash"
    stick.mkdir()
    (stick / "known-1.jpg").write_bytes((folder / "known-1.jpg").read_bytes())
    (stick / "known-2.jpg").write_bytes((folder / "known-2.jpg").read_bytes())
    jpeg_factory(stick / "brand-new.jpg", color=(200, 200, 10),
                 datetime_original="2021:01:01 10:00:00")
    return stick


@pytest.fixture
def indexed(project_dir: Path, flash: Path):
    """Основной архив проиндексирован вместе с полными суммами."""
    assert run_cli(project_dir, "init") == cli.EXIT_OK
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    assert run_cli(project_dir, "dups", "scan", "--near") == cli.EXIT_OK
    return load(project_dir / "config.toml", project_root=project_dir)


@pytest.fixture
def opened(indexed, project_dir: Path, flash: Path):
    """Флешка открыта временным архивом и проиндексирована."""
    space = workspace.of_config(indexed)
    entry = scratch.open_folder(indexed, space, str(flash), archive_id="s-flash")
    assert run_archive(project_dir, "s-flash", "init") == cli.EXIT_OK
    assert run_archive(project_dir, "s-flash", "scan") == cli.EXIT_OK
    assert run_archive(project_dir, "s-flash", "dups", "scan", "--near") == cli.EXIT_OK
    return entry


# --- открытие ---------------------------------------------------------------

def test_scratch_folder_becomes_an_archive_with_its_own_index(opened, project_dir,
                                                              flash):
    assert opened.config_path.is_file()
    config = scratch.config_of(project_dir, "s-flash")
    assert config.storage.database.is_file()
    # Свой lock и своя база — то же, что у постоянного архива.
    assert config.storage.lock_file != (project_dir / "data" / "catalog.lock")
    assert config.archive.path.lower().endswith("flash")

    conn = __import__("photoorg", fromlist=["db"]).db.connect(
        config.storage.database, read_only=True)
    try:
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM media_files").fetchone()["n"] == 3
        # Корень записан как корень: индекс привязан к папке, а не к архиву.
        root = conn.execute("SELECT unc_path FROM archive_roots").fetchone()
        assert root["unc_path"].lower().endswith("flash")
    finally:
        conn.close()

    # Сама папка не тронута: три файла как были.
    assert len(list(flash.glob("*.jpg"))) == 3


def test_scratch_appears_in_the_workspace_marked_as_temporary(opened, project_dir,
                                                              indexed):
    space = workspace.load(project_root=project_dir)
    assert "s-flash" in space.ids
    entry = space.entry("s-flash")
    assert entry.scratch is True
    # Временный архив не занимает место первого: по умолчанию открывается
    # постоянный.
    assert space.default_id != "s-flash"


def test_a_quote_in_the_folder_name_does_not_break_the_generated_config():
    """Конфигурация временного архива собирается шаблоном, а не сериализатором.

    Экранировались только обратные слэши, поэтому кавычка в имени каталога
    (законная на POSIX) разрывала строку TOML, и остаток пути становился
    произвольными ключами конфигурации (FINDINGS, 2026-08-15).
    """
    import tomllib

    for folder in ('/data/архив "лето"', "/data/строка\nвторая", r"C:\фото\2020"):
        text = scratch.CONFIG_TEMPLATE.format(
            folder="—", folder_escaped=scratch._toml_text(folder),
            created_at="2026-08-15T00:00:00", archive_id="tmp",
            title=scratch._toml_text("временный"), storage="scratch/tmp/data",
            models="models", geodata="geodata", exiftool="exiftool",
            io_workers=4, cpu_workers=4)
        assert tomllib.loads(text)["archive"]["path"] == folder


def test_a_folder_inside_a_registered_archive_is_refused(indexed, archive_dir):
    space = workspace.of_config(indexed)
    with pytest.raises(scratch.ScratchError) as error:
        scratch.open_folder(indexed, space, str(archive_dir / FOLDER))
    assert "пересекается с архивом" in str(error.value)

    with pytest.raises(scratch.ScratchError):
        scratch.open_folder(indexed, space, str(archive_dir.parent))


def test_a_second_scratch_with_the_same_id_is_refused(opened, indexed, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    space = workspace.load(project_root=indexed.project_root)
    with pytest.raises(scratch.ScratchError) as error:
        scratch.open_folder(indexed, space, str(other), archive_id="s-flash")
    assert "уже занят" in str(error.value)


# --- чего ещё нет -----------------------------------------------------------

def test_check_says_what_is_already_in_the_main_archive(opened, project_dir):
    space = workspace.load(project_root=project_dir)
    result = crossref.compare(space, "s-flash", "main")

    assert result.files == 3
    assert result.known == 2, "две копии уже есть в архиве"
    assert result.unknown == 1
    assert result.without_hash == 0
    assert [row["rel_path"] for row in result.samples] == ["brand-new.jpg"]
    assert 0.6 < result.share < 0.7


def test_files_without_a_full_sum_are_counted_apart(opened, project_dir):
    """«Нечем проверить» не складывается ни с «уже есть», ни с «новое»."""
    config = scratch.config_of(project_dir, "s-flash")
    conn = __import__("photoorg", fromlist=["db"]).db.connect(config.storage.database)
    try:
        conn.execute("UPDATE media_files SET content_hash = NULL, "
                     "content_hash_algo = NULL WHERE rel_path LIKE '%brand-new%'")
        conn.commit()
    finally:
        conn.close()

    result = crossref.compare(workspace.load(project_root=project_dir),
                              "s-flash", "main")
    assert result.without_hash == 1
    assert result.known + result.unknown + result.without_hash == result.files
    assert result.unknown == 0


def test_cli_check_refuses_when_the_main_archive_cannot_be_read(opened, indexed,
                                                               project_dir, capsys):
    """Непрочитанный архив — отказ с его именем, а не «всё новое» с кодом 0.

    `compare` получал от недоступного архива пустое множество, и команда
    сообщала, что на флешке три новых файла, хотя два из них в архиве лежат.
    """
    indexed.storage.database.unlink()

    assert run_cli(project_dir, "scratch", "check", "--id", "s-flash") == cli.EXIT_ERROR
    captured = capsys.readouterr()
    assert "«main» прочитать не удалось" in captured.err
    assert "нового" not in captured.out


def test_cli_check_and_close(opened, project_dir, flash):
    assert run_cli(project_dir, "scratch", "list") == cli.EXIT_OK
    assert run_cli(project_dir, "scratch", "check", "--id", "s-flash") == cli.EXIT_OK

    assert run_cli(project_dir, "scratch", "close", "--id", "s-flash") == cli.EXIT_OK
    assert not (project_dir / "scratch" / "s-flash").exists()
    # Индекс исчез, папка — нет.
    assert len(list(flash.glob("*.jpg"))) == 3
    assert "s-flash" not in workspace.load(project_root=project_dir).ids


def test_a_file_vanishing_during_close_does_not_stop_it(tmp_path, monkeypatch):
    """Размер удалённого — справка, и сбой её подсчёта не отменяет удаление.

    Между `rglob` и `stat` файл вправе исчезнуть — `-wal` базы при закрытии
    соединения, временный файл синхронизатора. `FileNotFoundError` из подсчёта
    размера прерывал `close` до `rmtree`, и временный архив оставался открытым
    (FINDINGS, 2026-09-26).
    """
    root = tmp_path / "project" / scratch.SCRATCH_DIR / "s-gone"
    (root / "data").mkdir(parents=True)
    (root / "config.toml").write_text("", encoding="utf-8")
    (root / scratch.MARKER).write_text('{"id": "s-gone", "folder": "X"}',
                                       encoding="utf-8")
    victim = root / "data" / "catalog.sqlite3-wal"
    victim.write_bytes(b"wal")

    original = Path.is_file

    def vanishing(self: Path) -> bool:
        found = original(self)
        if found and self.name == victim.name:
            self.unlink()          # был на месте при проверке, исчез сразу после
        return found

    monkeypatch.setattr(Path, "is_file", vanishing)
    removed = scratch.close(tmp_path / "project", "s-gone")
    monkeypatch.undo()

    assert removed["id"] == "s-gone"
    assert not root.exists()


def test_a_busy_scratch_archive_is_not_closed(opened, project_dir):
    """Закрытие ждёт не этапа, а свободного `catalog.lock` временного архива.

    Без замка `rmtree` шёл по каталогу, в который пишет идущий этап: на Windows
    он удалял `config.toml`, падал на открытой базе, и остаток с кэшем вырезок
    лиц исчезал из `scratch list` — закрыть его второй раз было уже нечем.
    """
    from photoorg import locking

    config = scratch.config_of(project_dir, "s-flash")
    lock = locking.WriterLock(config.storage.lock_file, purpose="faces detect")
    lock.acquire()
    try:
        assert run_cli(project_dir, "scratch", "close",
                       "--id", "s-flash") == cli.EXIT_BUSY
    finally:
        lock.release()

    assert opened.config_path.is_file()
    assert config.storage.database.is_file()
    assert "s-flash" in [entry.id for entry in scratch.entries(project_dir)]


def test_close_does_not_follow_a_link_on_the_lock_path(tmp_path):
    root = scratch.root_for(tmp_path) / "s-linked"
    root.mkdir(parents=True)
    (root / "config.toml").write_text("# synthetic\n", encoding="utf-8")
    (root / scratch.MARKER).write_text(
        '{"id": "s-linked", "folder": "synthetic"}', encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    protected = outside / "keep.txt"
    protected.write_bytes(b"outside must survive")
    link_dir(root / "data", outside)

    scratch.close(tmp_path, "s-linked")

    assert protected.read_bytes() == b"outside must survive"
    assert not root.exists()


def test_a_close_interrupted_after_config_removal_can_resume(tmp_path, monkeypatch):
    root = scratch.root_for(tmp_path) / "s-resume"
    root.mkdir(parents=True)
    (root / "config.toml").write_text("# synthetic\n", encoding="utf-8")
    (root / scratch.MARKER).write_text(
        '{"id": "s-resume", "folder": "synthetic"}', encoding="utf-8")
    (root / "derivative").write_bytes(b"data")
    unlink = Path.unlink

    def interrupt(path, *args, **kwargs):
        if path == root / "data" / "catalog.lock":
            raise OSError("interrupted")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as failure:
        failure.setattr(Path, "unlink", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            scratch.close(tmp_path, "s-resume")

    assert not (root / "derivative").exists()
    assert not scratch.entries(tmp_path)
    pending, = scratch.inspect_for_wipe(tmp_path)
    assert pending.id == "s-resume" and pending.closing
    (root / "unexpected").touch()
    with pytest.raises(scratch.ScratchError, match="неполное описание"):
        scratch.inspect_for_wipe(tmp_path)
    scratch.close(tmp_path, "s-resume")
    assert not root.exists()


# --- копии между архивами ---------------------------------------------------

def test_copies_between_archives_are_found_by_content(opened, project_dir):
    space = workspace.load(project_root=project_dir)
    groups = crossref.groups(space)

    assert len(groups) == 2, "два одинаковых файла лежат в двух архивах"
    for group in groups:
        assert sorted(group.archives) == ["main", "s-flash"]
        assert group.wasted == group.size
    # Новый файл флешки в межархивные копии не попадает.
    names = {place.rel_path for group in groups for place in group.places}
    assert not any("brand-new" in name for name in names)


def test_copies_ignore_duplicates_inside_one_archive(indexed, project_dir,
                                                     archive_dir, jpeg_factory):
    """Две копии внутри одного архива — работа `dups`, а не этого экрана."""
    source = archive_dir / FOLDER / "known-1.jpg"
    (archive_dir / FOLDER / "known-1-copy.jpg").write_bytes(source.read_bytes())
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    assert run_cli(project_dir, "dups", "scan", "--near") == cli.EXIT_OK

    space = workspace.load(project_root=project_dir)
    assert crossref.groups(space) == []


# --- страницы ---------------------------------------------------------------

@pytest.fixture
def client(opened, project_dir):
    space = workspace.load(project_root=project_dir)
    for server in serve(space):
        session = Client(server)
        session.login()
        yield session


def test_copies_page_shows_where_each_version_lies(client):
    status, _, payload = client.get("/copies")
    assert status == 200
    text = payload.decode("utf-8")
    assert "Копии между архивами" in text
    assert "known-1.jpg" in text and "brand-new" not in text


def test_scratch_archive_is_marked_in_the_switcher(client):
    status, _, payload = client.get("/a/s-flash/")
    assert status == 200
    assert "временный" in payload.decode("utf-8")
