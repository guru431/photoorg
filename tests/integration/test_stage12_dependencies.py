"""Приёмка раздела 12.2: реестр зависимостей и предпросмотр «что станет stale».

До этой работы связь между артефактами существовала только в коде: единственное
записанное ребро — «коррекция даты обесценивает кандидата координат» — жило в
`review.mark_stale`, остальные приходилось помнить. Проверяется то, ради чего
реестр заведён:

* отпечаток входа описывает **состояние**, а не время: повторный прогон, ничего
  не изменивший, не делает соседей устаревшими;
* изменение входа делает устаревшими ровно те результаты, которые от него
  зависят, и не трогает остальные;
* результат, посчитанный до появления реестра, показывается как «не отмечен», а
  не как свежий: сказать про него «соответствует входам» было бы догадкой;
* предпросмотр отвечает числами до изменения, и отдельно называет, сколько среди
  затронутого — решений человека;
* сдвиг даты папки в интерфейсе идёт через этот предпросмотр, а не сразу;
* значимость кадра в реестре не числится намеренно: она считается
  представлением и устареть не может.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import db, dependencies
from photoorg.config import load, writable_dirs
from photoorg.quality import face_runner
from photoorg.review import SCOPE_FOLDER, KIND_SHIFT, add_override

from ..conftest import Client, serve

FOLDER = "2020\\поездка\\"


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root)
    return root


@pytest.fixture
def config(project_dir: Path):
    value = load(project_dir / "config.toml", project_root=project_dir)
    for path in writable_dirs(value):
        path.mkdir(parents=True, exist_ok=True)
    return value


@pytest.fixture
def conn(config):
    connection = db.connect(config.storage.database)
    db.apply_migrations(connection)
    connection.execute(
        "INSERT INTO archive_roots (unc_path, read_only, created_at) "
        "VALUES ('\\\\\\\\host\\\\share', 1, '2026-08-06T00:00:00+00:00')")
    connection.commit()
    yield connection
    connection.close()


def add_media(conn, name: str, taken: str) -> int:
    rel_path = FOLDER + name
    cursor = conn.execute(
        "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
        "state, format, first_seen_at) VALUES (1, ?, ?, 1000, 'indexed', 'jpeg', ?)",
        (rel_path, rel_path.lower(), taken))
    media_id = int(cursor.lastrowid)
    conn.execute(
        "INSERT INTO media_metadata (media_id, datetime_original, updated_at) "
        "VALUES (?, ?, ?)", (media_id, taken, taken))
    return media_id


def open_run(conn, stage: str) -> int:
    cursor = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, started_at, status) "
        "VALUES (?, '0', '2026-08-06T00:00:00+00:00', 'completed')", (stage,))
    return int(cursor.lastrowid)


@pytest.fixture
def archive(conn):
    """Три кадра, серия из них и кандидат координат у одного."""
    ids = [add_media(conn, f"IMG_{index}.jpg", f"2020-07-0{index + 1}T10:00:00")
           for index in range(3)]
    run_id = open_run(conn, "quality")
    cursor = conn.execute(
        "INSERT INTO series (analysis_run_id, camera_model, started_at, finished_at, "
        "member_count, best_media_id, best_source, created_at) "
        "VALUES (?, 'Camera', '2020-07-01T10:00:00', '2020-07-03T10:00:00', 3, ?, "
        "'score', '2026-08-06T00:00:00+00:00')", (run_id, ids[0]))
    series_id = int(cursor.lastrowid)
    conn.executemany(
        "INSERT INTO series_members (series_id, media_id, rank) VALUES (?,?,?)",
        [(series_id, media_id, index + 1) for index, media_id in enumerate(ids)])

    geo_run = open_run(conn, "geo-candidates")
    conn.execute(
        "INSERT INTO geo_candidates (analysis_run_id, media_id, group_key, latitude, "
        "longitude, uncertainty_m, method, offset_seconds, status, created_at) "
        "VALUES (?,?,?,55.75,37.61,120.0,'track',0,'confirmed',"
        "'2026-08-06T00:00:00+00:00')", (geo_run, ids[0], FOLDER + "|2020-07-01|Camera"))
    conn.commit()
    return ids


# --- отпечатки --------------------------------------------------------------

def test_fingerprint_describes_state_not_time(conn, archive):
    """Повторное чтение того же состояния даёт тот же отпечаток."""
    first = dependencies.input_fingerprint(conn, "dates")
    assert dependencies.input_fingerprint(conn, "dates") == first

    add_override(conn, scope_type=SCOPE_FOLDER, scope_value=FOLDER,
                 kind=KIND_SHIFT, seconds=3600, reason="проверка")
    conn.commit()
    assert dependencies.input_fingerprint(conn, "dates") != first


def test_state_asks_each_input_once(conn, archive):
    """Один вызов `state()` спрашивает вход один раз, а не по разу на узел.

    От `faces-model` зависят четыре узла, а запрос входа — полный проход по
    `face_embeddings` (на живом архиве это 113 117 строк и ~0.9 с). Пока счёт
    повторялся для каждого узла, страницы `/deps` и `/health` стоили 3.5 с.
    """
    asked: list[str] = []
    conn.set_trace_callback(asked.append)
    try:
        dependencies.state(conn)
    finally:
        conn.set_trace_callback(None)

    # Самый дорогой вход и самый востребованный — ровно один запрос на вызов.
    assert asked.count(dependencies.INPUT_QUERIES["faces-model"]) == 1
    for name, query in dependencies.INPUT_QUERIES.items():
        assert asked.count(query) <= 1, f"вход {name} посчитан больше одного раза"


def test_unstamped_result_is_unknown_not_fresh(conn, archive):
    found = {item.node.key: item for item in dependencies.state(conn)}
    assert found["series"].status == "unknown"
    assert found["series"].rows == 1


def test_face_quality_stage_stamps_a_completed_run(config, conn, archive):
    def quality_state():
        return next(item.status for item in dependencies.state(conn)
                    if item.node.key == "quality-faces")

    assert quality_state() == "unknown"
    result = face_runner.analyze_faces(config, conn)
    assert result.status == "completed"
    assert quality_state() == "fresh"
    run_id = open_run(conn, "faces")
    conn.execute("INSERT INTO face_detections (media_id, analysis_run_id, ordinal, bbox_x, "
                 "bbox_y, bbox_w, bbox_h, landmarks, det_score, quality_bin, created_at) "
                 "VALUES (?, ?, 0, .1, .1, .2, .2, '[]', .9, 'high', 'fixed')",
                 (archive[0], run_id))
    conn.execute("INSERT INTO face_embeddings (face_id, vector, dim, model_name, model_sha256, "
                 "preprocessing_id) VALUES (last_insert_rowid(), X'0000803F', 1, 'test', 'A', 'p')")
    conn.commit()
    assert quality_state() == "stale"


def test_stamp_then_change_makes_only_dependents_stale(conn, archive):
    for key in ("series", "geo-candidates", "face-clusters"):
        dependencies.stamp(conn, key)
    conn.commit()
    assert all(item.status == "fresh" for item in dependencies.state(conn)
               if item.node.key in ("series", "geo-candidates", "face-clusters"))

    add_override(conn, scope_type=SCOPE_FOLDER, scope_value=FOLDER,
                 kind=KIND_SHIFT, seconds=7200, reason="сдвиг часов камеры")
    conn.commit()

    found = {item.node.key: item.status for item in dependencies.state(conn)}
    assert found["series"] == "stale"
    assert found["geo-candidates"] == "stale"
    # Кластеры лиц от даты не зависят вовсе, и объявлять их устаревшими значило
    # бы отправлять человека пересчитывать часы работы без причины.
    assert found["face-clusters"] == "fresh"


def test_repeated_stamp_without_changes_keeps_neighbours_fresh(conn, archive):
    dependencies.stamp(conn, "series")
    dependencies.stamp(conn, "geo-candidates")
    conn.commit()
    dependencies.stamp(conn, "series")
    conn.commit()
    found = {item.node.key: item.status for item in dependencies.state(conn)}
    assert found["geo-candidates"] == "fresh"


def test_significance_is_not_in_the_registry(conn):
    """Представление устареть не может, и место ему — в списке «всегда свежее»."""
    assert "significance" not in dependencies.NODE_INDEX
    assert "significance" in dependencies.ALWAYS_FRESH


# --- предпросмотр -----------------------------------------------------------

def test_preview_counts_human_decisions_separately(conn, archive):
    impacts = {item.node.key: item for item in dependencies.preview_dates(conn, archive)}
    assert impacts["geo-candidates"].affected == 1
    assert "решений человека: 1" in impacts["geo-candidates"].detail
    assert impacts["series"].affected == 1
    assert "решений человека среди них нет" in impacts["series"].detail


def test_preview_of_nothing_is_empty(conn):
    assert dependencies.preview_dates(conn, []) == []


def test_preview_by_input_lists_dependents(conn, archive):
    keys = {item.node.key for item in dependencies.preview_input(conn, "faces-model")}
    assert keys == {"face-clusters", "prototypes", "face-suggestions", "quality-faces"}


# --- интерфейс --------------------------------------------------------------

@pytest.fixture
def server(config, conn, archive):
    conn.commit()
    yield from serve(config)


@pytest.fixture
def client(server) -> Client:
    handle = Client(server)
    handle.login()
    return handle


def test_page_lists_nodes_and_inputs(client):
    status, _, payload = client.get("/deps")
    text = payload.decode("utf-8")
    assert status == 200
    assert "кандидаты координат" in text
    assert "действующая дата съёмки" in text
    assert "не отмечено" in text


def test_date_shift_shows_the_impact_before_changing(client, conn):
    status, _, payload = client.post("/event/date-shift", {
        "dir": "2020\\поездка", "offset": "+1:00:00", "reason": "часы камеры"})
    text = payload.decode("utf-8")
    assert status == 200
    assert "Что станет устаревшим" in text
    assert "решений человека: 1" in text
    # Первый шаг ничего не изменил: коррекции в базе нет.
    assert conn.execute("SELECT COUNT(*) AS n FROM date_overrides").fetchone()["n"] == 0


def test_date_shift_applies_after_confirmation(client, conn):
    status, _, _ = client.post("/event/date-shift", {
        "dir": "2020\\поездка", "offset": "+1:00:00", "reason": "часы камеры",
        "confirm": "1"})
    assert status == 303
    assert conn.execute("SELECT COUNT(*) AS n FROM date_overrides").fetchone()["n"] == 1
    assert conn.execute(
        "SELECT date_stale FROM geo_candidates").fetchone()["date_stale"] == 1
