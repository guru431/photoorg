r"""Чувствительная геозона доходит до каждой выгрузки, а не до одной из них.

Правило, записанное в одном экспорте из трёх, — это не правило, а совпадение.
Здесь проверяется сквозной путь: зона заведена командой, и после этого её
политика видна в `timeline.csv`, `places.csv` и `labels.json`, а карточка кадра
предупреждает человека **до** того, как файл ушёл наружу.

Отдельно проверяется, что зона не касается оригиналов: правка файлов архива —
другая команда, с копией и откатом.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from photoorg import cli, db
from photoorg.config import load, writable_dirs
from photoorg.geo import zones as zones_mod

from ..conftest import Client, serve, write_config

NOW = "2026-08-09T00:00:00+00:00"
#: Условные точки теста, два знака после запятой — около километра. Точность
#: выше сюда не попадает намеренно: координаты в репозиторий не коммитятся
#: (`scripts/check_staged.py`), и тесту она не нужна.
HOME = (55.75, 37.60)
AWAY = (59.94, 30.32)


@pytest.fixture
def located(tmp_path: Path):
    """Два кадра: один дома, один за тысячу километров."""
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
    conn.execute("INSERT INTO analysis_runs (id, stage, app_version, started_at, "
                 "status) VALUES (1,'geo','test',?,'succeeded')", (NOW,))
    for media_id, point, name in ((1, HOME, "дома"), (2, AWAY, "поездка")):
        rel = f"2020\\{name}\\IMG_{media_id}.jpg"
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, "
            "rel_path_key, size, state, format, first_seen_at) "
            "VALUES (?,1,?,?,1000,'indexed','jpeg',?)",
            (media_id, rel, rel.lower(), NOW))
        conn.execute(
            "INSERT INTO media_metadata (media_id, datetime_original, "
            "datetime_source, datetime_confidence, updated_at) "
            "VALUES (?,?,'exif','high',?)",
            (media_id, f"2020-07-0{media_id}T12:00:00", NOW))
        conn.execute(
            "INSERT INTO geo_points (media_id, analysis_run_id, latitude, "
            "longitude, source, status, updated_at) "
            "VALUES (?,1,?,?,'manual','confirmed',?)",
            (media_id, point[0], point[1], NOW))
        conn.execute(
            "INSERT INTO places (id, name, name_source, kind, center_lat, "
            "center_lon, radius_m, member_count, created_at, updated_at) "
            "VALUES (?,?,'manual','manual',?,?,100,1,?,?)",
            (media_id, name, point[0], point[1], NOW, NOW))
    conn.commit()
    yield {"config": config, "conn": conn, "root": root}
    conn.close()


def run_cli(root: Path, *args: str) -> int:
    return cli.main(["--config", str(root / "config.toml"), "--quiet", *args])


def add_home_zone(root: Path, policy: str = "hide") -> int:
    return run_cli(root, "geo", "zone", "--name", "Дом",
                   "--at", f"{HOME[0]},{HOME[1]}", "--radius", "500",
                   "--policy", policy)


def read_csv(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle, delimiter=";"))


def test_the_zone_is_created_and_listed(located, capsys):
    assert add_home_zone(located["root"]) == cli.EXIT_OK
    assert run_cli(located["root"], "geo", "zone") == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "Дом" in out and "hide" in out
    assert "EXIF" in out, "команда обязана сказать, чего она не делает"


def test_hidden_coordinates_do_not_reach_the_timeline(located, capsys):
    assert add_home_zone(located["root"]) == cli.EXIT_OK
    assert run_cli(located["root"], "export", "timeline") == cli.EXIT_OK
    capsys.readouterr()

    rows = {row["media_id"]: row for row in read_csv(
        located["config"].storage.exports / "timeline.csv")}
    assert rows["1"]["latitude"] == "" and rows["1"]["longitude"] == ""
    assert rows["1"]["gps_zone"] == "hide"
    assert rows["2"]["latitude"] != "", "чужой кадр зона трогать не должна"
    assert rows["2"]["gps_zone"] == ""


def test_the_exact_flag_does_not_open_a_hidden_zone(located, capsys):
    """`--include-exact-gps` снимает общее огрубление, а не решение о зоне."""
    assert add_home_zone(located["root"]) == cli.EXIT_OK
    target = located["root"] / "exact.csv"
    assert run_cli(located["root"], "export", "timeline", "--include-exact-gps",
                   "--output", str(target)) == cli.EXIT_OK
    capsys.readouterr()

    rows = {row["media_id"]: row for row in read_csv(target)}
    assert rows["1"]["latitude"] == ""
    assert float(rows["2"]["latitude"]) == AWAY[0]


def test_coarsen_is_stricter_than_the_exact_flag(located, capsys):
    assert add_home_zone(located["root"], policy="coarsen") == cli.EXIT_OK
    target = located["root"] / "coarse.csv"
    assert run_cli(located["root"], "export", "timeline", "--include-exact-gps",
                   "--output", str(target)) == cli.EXIT_OK
    capsys.readouterr()

    rows = {row["media_id"]: row for row in read_csv(target)}
    assert rows["1"]["gps_zone"] == "coarsen"
    assert float(rows["1"]["latitude"]) == round(HOME[0], 1)


def test_places_and_labels_follow_the_same_rule(located, capsys):
    assert add_home_zone(located["root"]) == cli.EXIT_OK
    assert run_cli(located["root"], "export", "places") == cli.EXIT_OK
    assert run_cli(located["root"], "export", "labels") == cli.EXIT_OK
    capsys.readouterr()

    exports = located["config"].storage.exports
    rows = {row["id"]: row for row in read_csv(exports / "places.csv")}
    # Место 1 — дома, место 2 — поездка (см. фикстуру).
    assert rows["1"]["latitude"] == "" and rows["1"]["gps_zone"] == "hide"
    # Название и география скрытой зоны наружу не идут: «дома» без координаты
    # сообщает ровно то, что зона скрывает.
    assert rows["1"]["name"] == "" and rows["1"]["city"] == ""
    assert rows["2"]["latitude"] != "" and rows["2"]["name"] == "поездка"

    payload = json.loads((exports / "labels.json").read_text(encoding="utf-8"))
    home = [row for row in payload["places"] if row["id"] == 1][0]
    assert home["center_lat"] is None and home["gps_zone"] == "hide"
    assert home["name"] is None
    points = {row["media_id"]: row for row in payload["manual_points"]}
    assert points[1]["latitude"] is None
    assert points[2]["latitude"] is not None
    # Перечень зон — сам по себе карта чувствительных мест; в выгрузку идёт
    # только их число.
    assert payload["gps_zones"] == 1
    assert "Дом" not in (exports / "labels.json").read_text(encoding="utf-8")


def test_a_hidden_zone_takes_the_place_label_out_of_the_timeline(located, capsys):
    """Убранная координата рядом с названием места не защищает ничего.

    Воспроизведение 2026-08-09: `timeline.csv` не выпускал точку, но оставлял
    подпись места, город и область — ту самую семантику, ради которой зона и
    заведена.
    """
    conn = located["conn"]
    conn.execute("UPDATE places SET city = 'Москва', region = 'Московская' "
                 "WHERE id = 1")
    conn.execute("INSERT INTO place_memberships (media_id, place_id, source, "
                 "status, updated_at) VALUES (1,1,'manual-assign','confirmed',?)",
                 (NOW,))
    conn.commit()
    assert add_home_zone(located["root"]) == cli.EXIT_OK
    assert run_cli(located["root"], "export", "timeline") == cli.EXIT_OK
    capsys.readouterr()

    rows = {row["media_id"]: row for row in read_csv(
        located["config"].storage.exports / "timeline.csv")}
    assert rows["1"]["place"] == "" and rows["1"]["city"] == ""
    assert rows["1"]["region"] == "" and rows["1"]["gps_zone"] == "hide"


def test_a_coarsened_zone_keeps_the_city_and_drops_the_object_name(located,
                                                                   capsys):
    """`coarsen` огрубляет до района: город того же порядка, название — нет."""
    conn = located["conn"]
    conn.execute("UPDATE places SET city = 'Москва' WHERE id = 1")
    conn.execute("INSERT INTO place_memberships (media_id, place_id, source, "
                 "status, updated_at) VALUES (1,1,'manual-assign','confirmed',?)",
                 (NOW,))
    conn.commit()
    assert add_home_zone(located["root"], policy="coarsen") == cli.EXIT_OK
    assert run_cli(located["root"], "export", "timeline") == cli.EXIT_OK
    capsys.readouterr()

    rows = {row["media_id"]: row for row in read_csv(
        located["config"].storage.exports / "timeline.csv")}
    assert rows["1"]["place"] == "" and rows["1"]["city"] == "Москва"


# --- аудит выпущенных выгрузок --------------------------------------------------

def test_a_changed_zone_makes_the_released_export_stale(located, capsys):
    """Изменение зоны действует на будущие файлы; выпущенные лежат как вышли.

    По виду файла не сказать, устарел он или нет, — журнал выпусков и отвечает
    на этот вопрос. Ничего не удаляется: пересборку решает человек.
    """
    assert run_cli(located["root"], "export", "timeline") == cli.EXIT_OK
    assert run_cli(located["root"], "privacy", "exports") == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "соответствуют нынешним геозонам" in out

    assert add_home_zone(located["root"]) == cli.EXIT_OK
    assert run_cli(located["root"], "privacy", "exports") == cli.EXIT_ERROR
    out = capsys.readouterr().out
    assert "пересобрать" in out and "timeline.csv" in out

    # Пересборка возвращает файл в соответствие — и ничего не удаляет.
    assert run_cli(located["root"], "export", "timeline") == cli.EXIT_OK
    assert run_cli(located["root"], "privacy", "exports") == cli.EXIT_OK
    assert "соответствуют нынешним геозонам" in capsys.readouterr().out


def test_a_missing_released_file_is_named_not_ignored(located, capsys):
    assert run_cli(located["root"], "export", "places") == cli.EXIT_OK
    (Path(located["config"].storage.exports) / "places.csv").unlink()
    assert run_cli(located["root"], "privacy", "exports") == cli.EXIT_OK
    assert "а файла нет" in capsys.readouterr().out


def test_the_audit_says_when_nothing_was_released(located, capsys):
    assert run_cli(located["root"], "privacy", "exports") == cli.EXIT_OK
    assert "ни на диске, ни в журнале" in capsys.readouterr().out


def test_a_release_without_a_journal_entry_is_not_silence(located, capsys):
    """Воспроизведение находки: `timeline.csv` есть, журнала нет — код 0 и «не делали».

    Журнал отвечает, по каким правилам файл выпущен; каталог выгрузок — что файл
    существует. Одного журнала мало: он теряется, обрезается и не пишется
    атомарно вместе с файлом.
    """
    assert run_cli(located["root"], "export", "timeline") == cli.EXIT_OK
    Path(located["config"].storage.exports).joinpath("releases.jsonl").unlink()
    capsys.readouterr()

    assert run_cli(located["root"], "privacy", "exports") == cli.EXIT_ERROR
    captured = capsys.readouterr()
    assert "а в журнале о нём ничего" in captured.out
    assert "timeline.csv" in captured.out
    assert "Журнала выпусков нет вовсе" in captured.err


def test_a_damaged_journal_line_is_not_skipped_in_silence(located, capsys):
    """Битая строка журнала молча пропускалась, и проверка отвечала «всё чисто»."""
    assert run_cli(located["root"], "export", "places") == cli.EXIT_OK
    manifest = Path(located["config"].storage.exports) / "releases.jsonl"
    manifest.write_text(manifest.read_text(encoding="utf-8") + "{это не json\n",
                        encoding="utf-8")
    capsys.readouterr()

    assert run_cli(located["root"], "privacy", "exports") == cli.EXIT_ERROR
    assert "нечитаемых строк" in capsys.readouterr().err


def test_the_original_coordinate_stays_in_the_index(located):
    """Зона правит выгрузки, а не архив: индекс обязан помнить точку."""
    assert add_home_zone(located["root"]) == cli.EXIT_OK
    row = located["conn"].execute(
        "SELECT latitude FROM geo_points WHERE media_id = 1").fetchone()
    assert round(row["latitude"], 4) == round(HOME[0], 4)


def test_the_card_warns_before_the_file_leaves(located):
    assert add_home_zone(located["root"]) == cli.EXIT_OK
    located["conn"].commit()
    for server in serve(located["config"]):
        client = Client(server)
        client.login()
        status, _, payload = client.get("/media/1")
        assert status == 200
        text = payload.decode("utf-8")
        assert "Дом" in text and "геозоны" in text
        # На карточке координата остаётся как есть: человек смотрит свой архив,
        # и скрывать её от владельца незачем — скрывает выгрузка.
        assert f"{HOME[0]:.6f}" in text

        status, _, payload = client.get("/media/2")
        assert "геозоны" not in payload.decode("utf-8")


def test_a_bad_zone_is_refused(located, capsys):
    assert run_cli(located["root"], "geo", "zone", "--name", "  ",
                   "--at", "55.0,37.0", "--radius", "100") == cli.EXIT_ERROR
    assert run_cli(located["root"], "geo", "zone", "--name", "Дом",
                   "--at", "55.0,37.0", "--radius", "0") == cli.EXIT_ERROR
    assert zones_mod.load(located["conn"]) == []
