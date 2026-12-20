"""Выборка обследования обязана оставаться стратифицированной на обеих платформах.

`rel_path` хранится с разделителем `\\` всегда (`archivegate.DB_SEP`), а группа
бралась платформенным `PurePath`: на Linux это `PurePosixPath`, для которого
весь путь — один компонент. Каждая группа оказывалась размером в один файл,
`per_group` вырождался в единицу, и на выходе получалась равномерная случайная
выборка вместо стратифицированной — молча, без единого признака в отчёте
(FINDINGS, 2026-08-09).
"""

from __future__ import annotations

from dataclasses import dataclass

from photoorg.inventory import stratified_sample


@dataclass
class Entry:
    rel_path: str


def archive() -> list[Entry]:
    """Три папки верхнего уровня, одна из них подавляюще большая."""
    files = [Entry(f"2007\\Отпуск\\IMG_{index:04}.jpg") for index in range(500)]
    files += [Entry(f"2019\\Крым\\IMG_{index:04}.jpg") for index in range(30)]
    files += [Entry("2020\\Дома\\IMG_0001.jpg")]
    return files


def test_every_top_level_folder_is_represented():
    sample = stratified_sample(archive(), 30, seed=7)
    tops = {entry.rel_path.split("\\", 1)[0] for entry in sample}
    assert tops == {"2007", "2019", "2020"}
    assert len(sample) == 30


def test_the_sample_is_deterministic_for_a_seed():
    first = [entry.rel_path for entry in stratified_sample(archive(), 20, seed=3)]
    second = [entry.rel_path for entry in stratified_sample(archive(), 20, seed=3)]
    assert first == second


def test_extension_is_read_by_the_rules_of_the_stored_path(config, archive_dir,
                                                           tmp_path, monkeypatch):
    """Расширение берётся у имени файла, а не у хвоста всего пути.

    Группу выборки исправили, а расширение осталось на платформенном `PurePath`:
    на Linux весь `2012\\07.15\\IMG0001` — одно имя, и «расширением» файла без
    расширения становилось `.15\\img0001` — своя строка таблицы форматов на
    каждый такой файл, с куском пути внутри (FINDINGS, 2026-10-10). Платформа
    сервера подставляется явно: иначе о дефекте узнают только на debian.
    """
    import json  # noqa: PLC0415
    from pathlib import PurePosixPath  # noqa: PLC0415

    from photoorg import inventory  # noqa: PLC0415

    from ..conftest import make_jpeg  # noqa: PLC0415

    source = make_jpeg(tmp_path / "кадр.jpg")
    target = archive_dir / "2012" / "07.15" / "IMG0001"
    target.parent.mkdir(parents=True)
    target.write_bytes(source.read_bytes())

    monkeypatch.setattr(inventory, "PurePath", PurePosixPath, raising=False)
    # Опрос настоящего железа — 12 с через PowerShell, и к расширениям он
    # отношения не имеет.
    monkeypatch.setattr(inventory, "hardware", lambda root: {
        "cpu": "тест", "logical_cpus": 1, "ram_bytes": 0, "gpu": "",
        "long_paths_enabled": "0", "drive_total": 1, "drive_free": 1,
        "python": "3", "os": "тест"})

    _, json_path = inventory.run(config, sample_size=5, skip_bench=True)
    found = json.loads(json_path.read_text(encoding="utf-8"))
    assert [row[:2] for row in found["extensions"]] == [["", 1]]


def test_a_small_size_still_leaves_one_frame_per_folder():
    """Ради этого стратификация и нужна: 3 кадра из 531 — по одному на папку."""
    sample = stratified_sample(archive(), 3, seed=11)
    tops = {entry.rel_path.split("\\", 1)[0] for entry in sample}
    assert tops == {"2007", "2019", "2020"}
