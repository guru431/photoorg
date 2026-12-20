r"""Отчёт кусочной калибровки часов на настоящей базе.

Здесь проверяется то, чего не видно на числах: отбор наблюдений (отозванные
поправки не участвуют), список кадров, которые изменились бы, и главное — что
команда ничего не применяет. Граница отрезка меняет координаты кадров, и
принимать её молча нельзя.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import cli, db
from photoorg.config import load, writable_dirs
from photoorg.geo import calibration

from ..conftest import write_config

NOW = "2026-08-09T00:00:00+00:00"
HOUR = 3600
CAMERA = "Canon EOS 5D"


@pytest.fixture
def calibrated(tmp_path: Path):
    """Камера, у которой часы сбросились между июлем и сентябрём."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n",
                                         encoding="utf-8")
    archive = tmp_path / "archive"
    archive.mkdir()
    write_config(root / "config.toml", archive, root)
    config = load(root / "config.toml", project_root=root)
    for path in writable_dirs(config):
        path.mkdir(parents=True, exist_ok=True)

    conn = db.connect(config.storage.database)
    db.apply_migrations(conn)
    conn.execute("INSERT INTO archive_roots (unc_path, read_only, created_at) "
                 "VALUES (?, 1, ?)", (str(archive), NOW))

    media_id = 0
    # Июль перевешивает сентябрь намеренно: тогда единый сдвиг совпадает с
    # первым отрезком, и в отчёте видно и меняющиеся кадры, и остающиеся.
    days = [("2020-07-01", 3 * HOUR), ("2020-07-02", 3 * HOUR),
            ("2020-07-03", 3 * HOUR),
            ("2020-09-01", -8 * HOUR), ("2020-09-02", -8 * HOUR)]
    for day, seconds in days:
        conn.execute(
            "INSERT INTO geo_time_offsets (scope_type, scope_value, "
            "camera_model, shoot_day, seconds, method, samples, author, "
            "created_at) VALUES ('folder-day',?,?,?,?,'solved',10,'test',?)",
            (f"{day}|{CAMERA}", CAMERA, day, seconds, NOW))
        for number in range(2):
            media_id += 1
            rel = f"2020\\{day}\\IMG_{number}.jpg"
            conn.execute(
                "INSERT INTO media_files (id, archive_root_id, rel_path, "
                "rel_path_key, size, state, format, first_seen_at) "
                "VALUES (?,1,?,?,1000,'indexed','jpeg',?)",
                (media_id, rel, rel.lower(), NOW))
            conn.execute(
                "INSERT INTO media_metadata (media_id, camera_model, "
                "datetime_original, datetime_source, datetime_confidence, "
                "updated_at) VALUES (?,?,?,'exif','high',?)",
                (media_id, CAMERA, f"{day}T1{number}:00:00", NOW))
    conn.commit()
    yield {"config": config, "conn": conn, "root": root}
    conn.close()


def run_cli(root: Path, *args: str) -> int:
    return cli.main(["--config", str(root / "config.toml"), "--quiet", *args])


def test_a_clock_reset_is_found_in_the_daily_offsets(calibrated):
    found = calibration.report(calibrated["conn"], CAMERA)
    assert [item.seconds for item in found.segments] == [3 * HOUR, -8 * HOUR]
    assert found.worth_it


def test_a_revoked_offset_is_not_an_observation(calibrated):
    """Отзыв — решение человека, и учитывать отозванное значило бы его отменить."""
    conn = calibrated["conn"]
    conn.execute("UPDATE geo_time_offsets SET revoked_at = ? "
                 "WHERE shoot_day LIKE '2020-09-%'", (NOW,))
    conn.commit()
    found = calibration.report(conn, CAMERA)
    assert [item.seconds for item in found.segments] == [3 * HOUR]
    assert not found.worth_it


def test_only_the_effective_method_of_a_scope_is_an_observation(calibrated):
    """Одна область — одно наблюдение: то, которое применяет конвейер.

    В таблице рядом живут `manual`, `solved` и `recovered`; применяется
    сильнейший. Пока сюда попадали все, область входила в шкалу двумя строками,
    и отвергнутое конвейером значение двигало медиану наравне с действующим
    (воспроизведение 2026-08-09).
    """
    conn = calibrated["conn"]
    for day in ("2020-07-01", "2020-07-02", "2020-07-03"):
        conn.execute(
            "INSERT INTO geo_time_offsets (scope_type, scope_value, "
            "camera_model, shoot_day, seconds, method, samples, author, "
            "created_at) VALUES ('folder-day',?,?,?,?,'recovered',100,'test',?)",
            (f"{day}|{CAMERA}", CAMERA, day, -8 * HOUR, NOW))
    conn.commit()

    found = calibration.report(conn, CAMERA)
    assert len(found.observations) == 5, "область вошла в шкалу дважды"
    assert {item.method for item in found.observations} == {"solved"}
    assert [item.seconds for item in found.segments] == [3 * HOUR, -8 * HOUR]


def test_the_report_names_what_changes_and_what_does_not(calibrated):
    found = calibration.report(calibrated["conn"], CAMERA)
    # Единый сдвиг — медиана по всем наблюдениям; кадры того отрезка, где он
    # совпал, не меняются, кадры второго — меняются.
    assert found.single == 3 * HOUR
    assert found.changed_total + found.unchanged == 10
    assert found.changed_total == 4, "сентябрьские кадры обязаны измениться"
    assert found.unchanged == 6, "июльские кадры остаются как были"
    assert all(item["was"] == found.single for item in found.changed)
    assert all(item["becomes"] == -8 * HOUR for item in found.changed)


def test_the_command_changes_nothing(calibrated, capsys):
    conn = calibrated["conn"]
    before = conn.execute("SELECT COUNT(*) AS n FROM geo_time_offsets").fetchone()["n"]
    conn.commit()

    assert run_cli(calibrated["root"], "geo", "calibration",
                   "--camera", CAMERA) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "Ничего не применено" in out
    assert "+3:00:00" in out and "-8:00:00" in out
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM geo_time_offsets").fetchone()["n"] == before


def test_without_a_camera_the_command_lists_them(calibrated, capsys):
    assert run_cli(calibrated["root"], "geo", "calibration") == cli.EXIT_OK
    out = capsys.readouterr().out
    assert CAMERA in out
    assert "--camera" in out


def test_an_unknown_camera_is_not_an_error(calibrated, capsys):
    assert run_cli(calibrated["root"], "geo", "calibration",
                   "--camera", "нет такой") == cli.EXIT_OK
    assert "сравнивать нечего" in capsys.readouterr().out
