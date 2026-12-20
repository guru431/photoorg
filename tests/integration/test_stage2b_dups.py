"""Приёмка этапа 2б: точные и близкие дубликаты.

Проверки взяты из плана дословно: копия в другой папке попадает в ту же группу,
уменьшенная копия — в near, но не в exact, жёсткая ссылка не попадает ни в одну
группу, и полное содержимое читается только у файлов-кандидатов.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path, PureWindowsPath

# `rel_path` хранится в каноне базы — с обратным слэшем на любой платформе,
# поэтому имя файла из него достаёт `PureWindowsPath`, а не `Path`: на Linux
# обычный `Path` вернул бы всю строку целиком.

import pytest

from photoorg import cli, db, dedup
from photoorg.config import load

from ..unit.test_dedup import photo_like


def run(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


def save_photo(path: Path, image, *, quality: int = 92,
               camera: str | None = "Canon EOS 350D",
               datetime_original: str | None = "2019:07:04 12:30:45") -> Path:
    from PIL import Image  # noqa: PLC0415

    path.parent.mkdir(parents=True, exist_ok=True)
    exif = Image.Exif()
    if camera:
        exif[0x010F] = camera
        exif[0x0110] = camera
    if datetime_original:
        exif.get_ifd(0x8769)[0x9003] = datetime_original
    image.save(path, format="JPEG", quality=quality, exif=exif.tobytes())
    return path


@pytest.fixture
def archive_with_copies(archive_dir: Path, project: Path, exiftool_path):
    """Оригинал, точная копия, уменьшенная копия, жёсткие ссылки и уникальный кадр."""
    original = save_photo(archive_dir / "2019" / "Поездка (лето) & дача" / "IMG_1.jpg",
                          photo_like(seed=11))
    (archive_dir / "2019" / "копия").mkdir(parents=True, exist_ok=True)
    shutil.copy2(original, archive_dir / "2019" / "копия" / "IMG_1.jpg")
    save_photo(archive_dir / "2020" / "small.jpg",
               photo_like(seed=11).resize((400, 300)), quality=70)
    save_photo(archive_dir / "2020" / "other.jpg", photo_like(seed=42))

    unique = save_photo(archive_dir / "2021" / "uniq.jpg", photo_like(seed=99))
    try:
        os.link(unique, archive_dir / "2021" / "uniq-link.jpg")
    except OSError:
        pytest.skip("файловая система не поддерживает жёсткие ссылки")

    assert run(project, "init") == cli.EXIT_OK
    assert run(project, "scan") == cli.EXIT_OK
    return load(project / "config.toml", project_root=project)


def do_dups(config, **kwargs):
    conn = db.connect(config.storage.database)
    try:
        return dedup.scan(config, conn, **kwargs)
    finally:
        conn.close()


def groups_of(config, kind=None, group_class=None):
    conn = db.connect(config.storage.database, read_only=True)
    try:
        return dedup.list_groups(conn, kind=kind, group_class=group_class)
    finally:
        conn.close()


def query(config, sql, params=()):
    conn = db.connect(config.storage.database, read_only=True)
    try:
        return [dict(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


def names(group) -> set[str]:
    return {PureWindowsPath(member["rel_path"]).name for member in group["members"]}


def paths_in(group) -> set[str]:
    return {member["rel_path"] for member in group["members"]}


# --- точные дубликаты -------------------------------------------------------

def test_copy_in_another_folder_forms_one_group(archive_with_copies):
    result = do_dups(archive_with_copies)
    assert result.status == "completed"
    assert result.counters.exact_groups == 1

    group = groups_of(archive_with_copies, kind="exact")[0]
    assert paths_in(group) == {"2019\\Поездка (лето) & дача\\IMG_1.jpg",
                               "2019\\копия\\IMG_1.jpg"}


def test_only_candidates_are_fully_read(archive_with_copies):
    """Полное содержимое читается только у файлов с совпавшим дешёвым ключом."""
    do_dups(archive_with_copies)
    hashed = {PureWindowsPath(row["rel_path"]).name for row in query(
        archive_with_copies,
        "SELECT rel_path FROM media_files WHERE content_hash IS NOT NULL")}
    assert hashed == {"IMG_1.jpg", "uniq.jpg", "uniq-link.jpg"}
    assert not query(archive_with_copies,
                     "SELECT id FROM media_files WHERE phash IS NOT NULL")


def test_hardlink_pair_is_not_a_group(archive_with_copies):
    """Два имени одного физического файла — не кандидат на удаление."""
    do_dups(archive_with_copies, near=True)
    found = groups_of(archive_with_copies)
    assert all(not ({"uniq.jpg", "uniq-link.jpg"} & names(group)) for group in found)


def test_hardlink_inside_a_group_leaves_one_path(archive_with_copies):
    """Ссылка на файл, у которого есть настоящая копия, не раздувает группу."""
    archive = Path(archive_with_copies.archive.path)
    original = archive / "2019" / "Поездка (лето) & дача" / "IMG_1.jpg"
    os.link(original, archive / "2019" / "link.jpg")
    assert run(Path(archive_with_copies.project_root), "scan") == cli.EXIT_OK

    do_dups(archive_with_copies)
    group = groups_of(archive_with_copies, kind="exact")[0]
    both_names_of_one_file = {"2019\\Поездка (лето) & дача\\IMG_1.jpg", "2019\\link.jpg"}
    assert len(paths_in(group) & both_names_of_one_file) == 1
    assert group["member_count"] == 2
    assert group["hardlinks_collapsed"] == 1


# --- близкие копии ----------------------------------------------------------

def test_downscaled_copy_is_near_but_not_exact(archive_with_copies):
    result = do_dups(archive_with_copies, near=True)
    assert result.counters.exact_groups == 1
    assert result.counters.near_groups == 1

    exact = groups_of(archive_with_copies, kind="exact")[0]
    assert "small.jpg" not in names(exact)

    near = groups_of(archive_with_copies, kind="near")[0]
    assert names(near) == {"IMG_1.jpg", "small.jpg"}
    assert "other.jpg" not in names(near)


@pytest.fixture
def archive_with_a_series(archive_with_copies):
    """Добавляет к архиву следующий кадр той же съёмки — близкий, но не копию."""
    from PIL import Image  # noqa: PLC0415

    from photoorg.dedup import phash as ph

    archive = Path(archive_with_copies.archive.path)
    frame = Image.blend(photo_like(seed=11), photo_like(seed=42), 0.1)
    later = save_photo(archive / "2020" / "series-2.jpg", frame,
                       datetime_original="2019:07:04 12:31:07")

    original = archive / "2019" / "Поездка (лето) & дача" / "IMG_1.jpg"
    distance = ph.hamming(ph.hash_bytes(original.read_bytes()),
                          ph.hash_bytes(later.read_bytes()))
    assert 0 < distance <= dedup.DEFAULT_NEAR_DISTANCE, (
        f"фикстура должна давать близкий, но не идентичный кадр: {distance}")

    assert run(Path(archive_with_copies.project_root), "scan") == cli.EXIT_OK
    return archive_with_copies


def test_series_is_kept_but_marked(archive_with_a_series):
    """Кадр, снятый через полминуты, остаётся в базе — но как серия, не копия."""
    do_dups(archive_with_a_series, near=True)
    series = [group for group in groups_of(archive_with_a_series, kind="near")
              if "series-2.jpg" in names(group)]
    assert len(series) == 1
    assert series[0]["group_class"] == dedup.CLASS_SERIES


def test_series_never_lands_in_a_copy_group(archive_with_a_series):
    """Класс — разное утверждение: цепочка не должна вносить серию к копиям."""
    do_dups(archive_with_a_series, near=True)
    copies = groups_of(archive_with_a_series, group_class=dedup.CLASS_COPY)
    assert copies, "группа настоящих копий должна остаться"
    assert all("series-2.jpg" not in names(group) for group in copies)


def test_series_does_not_inflate_reclaimable_space(archive_with_a_series):
    """«Освободится» считается только по копиям: серия — это разные кадры."""
    result = do_dups(archive_with_a_series, near=True)
    copies = groups_of(archive_with_a_series, group_class=dedup.CLASS_COPY)
    expected = sum(member["size"] for group in copies for member in group["members"]
                   if member["media_id"] != group["preferred_media_id"])
    assert result.counters.reclaimable_bytes == expected


def test_list_hides_other_classes_by_default(archive_with_a_series, capsys):
    """`dups list` по умолчанию показывает только то, что можно удалять."""
    do_dups(archive_with_a_series, near=True)
    project = Path(archive_with_a_series.project_root)

    assert run(project, "dups", "list") == cli.EXIT_OK
    default = capsys.readouterr().out
    assert "series-2.jpg" not in default
    assert "--all" in default

    assert run(project, "dups", "list", "--all") == cli.EXIT_OK
    assert "series-2.jpg" in capsys.readouterr().out


def test_near_group_prefers_the_larger_copy(archive_with_copies):
    do_dups(archive_with_copies, near=True)
    near = groups_of(archive_with_copies, kind="near")[0]
    preferred = [member for member in near["members"]
                 if member["media_id"] == near["preferred_media_id"]][0]
    assert PureWindowsPath(preferred["rel_path"]).name == "IMG_1.jpg"
    assert "разрешение" in near["preferred_reason"]


def test_exact_duplicates_do_not_return_as_near(archive_with_copies):
    """Точная копия уже учтена: во второй раз, уже как близкая, она не нужна."""
    do_dups(archive_with_copies, near=True)
    exact = groups_of(archive_with_copies, kind="exact")[0]
    near = groups_of(archive_with_copies, kind="near")[0]

    shared = paths_in(near) & paths_in(exact)
    assert len(shared) == 1
    assert shared == {member["rel_path"] for member in exact["members"]
                      if member["media_id"] == exact["preferred_media_id"]}


def test_second_run_recomputes_nothing(archive_with_copies):
    """Перцептивный хеш сохранён: повторный запуск не читает архив заново."""
    do_dups(archive_with_copies, near=True)
    again = do_dups(archive_with_copies, near=True)
    assert again.counters.signatures == 0
    assert again.counters.hashed_candidates == 0
    assert again.counters.near_groups == 1
    assert len(groups_of(archive_with_copies)) == 2   # группы не задвоились


def test_changed_file_loses_its_signatures(archive_with_copies):
    """Изменившийся файл не должен остаться в группе по признакам прежнего."""
    do_dups(archive_with_copies, near=True)
    save_photo(Path(archive_with_copies.archive.path) / "2020" / "other.jpg",
               photo_like(seed=77))

    assert run(Path(archive_with_copies.project_root), "scan") == cli.EXIT_OK
    stale = query(archive_with_copies,
                  "SELECT phash, content_hash FROM media_files "
                  "WHERE rel_path LIKE '%other.jpg'")
    assert stale[0]["phash"] is None
    assert stale[0]["content_hash"] is None


def test_interrupted_run_is_closed_by_the_next_one(archive_with_copies):
    """Прогон, оборванный вместе с процессом, не остаётся `running` навсегда."""
    conn = db.connect(archive_with_copies.storage.database)
    try:
        abandoned = dedup.runner.open_run(conn, near=False, near_distance=6)
        conn.commit()
    finally:
        conn.close()

    do_dups(archive_with_copies)
    statuses = {row["id"]: row["status"] for row in query(
        archive_with_copies, "SELECT id, status FROM analysis_runs")}
    assert statuses[abandoned] == "interrupted"
    assert "running" not in statuses.values()


# --- экспорт ----------------------------------------------------------------

def test_export_marks_the_copy_to_keep(archive_with_copies):
    do_dups(archive_with_copies, near=True)
    assert run(Path(archive_with_copies.project_root), "export", "duplicates") == cli.EXIT_OK

    target = Path(archive_with_copies.storage.exports) / "duplicates.csv"
    text = target.read_text(encoding="utf-8-sig")
    header, *rows = [line for line in text.splitlines() if line.strip()]
    assert header.startswith("group_id;kind;class;keep")
    assert sum(1 for line in rows if ";keep;" in line) == 2       # по одной на группу
    assert sum(1 for line in rows if ";duplicate;" in line) == 2
    assert "uniq" not in text                                     # жёсткие ссылки не в счёт


def test_export_names_the_class_of_every_row(archive_with_a_series):
    """По этому файлу человек удаляет: класс должен быть виден в каждой строке."""
    do_dups(archive_with_a_series, near=True)
    assert run(Path(archive_with_a_series.project_root),
               "export", "duplicates") == cli.EXIT_OK

    target = Path(archive_with_a_series.storage.exports) / "duplicates.csv"
    rows = [line.split(";") for line
            in target.read_text(encoding="utf-8-sig").splitlines()[1:] if line.strip()]
    assert {row[2] for row in rows} <= set(dedup.CLASS_TITLES.values())
    series = [row for row in rows if "series-2.jpg" in row[6]]
    assert series and all(row[2] == dedup.CLASS_TITLES[dedup.CLASS_SERIES]
                          for row in series)
    # Копии идут первыми — по ним работают.
    assert rows[0][2] == dedup.CLASS_TITLES[dedup.CLASS_COPY]


def test_cli_scan_and_list(archive_with_copies):
    project = Path(archive_with_copies.project_root)
    assert run(project, "dups", "scan", "--near") == cli.EXIT_OK
    assert run(project, "dups", "list", "--exact") == cli.EXIT_OK
    assert run(project, "dups", "list", "--near") == cli.EXIT_OK
    reports = list(Path(archive_with_copies.storage.reports).glob("dups-*.md"))
    assert reports and "Самые крупные группы" in reports[0].read_text(encoding="utf-8")
