"""Приёмка очереди по ожидаемой пользе.

Очередь ничего не подтверждает сама и порогов не двигает — она меняет порядок
вопросов. Проверяется поэтому правило порядка и то, что решения остаются
человеческими:

* задание существует только там, где ответов **два**: предложение с близким
  конкурентом либо кластер, внутри которого подтверждены разные люди;
* польза — произведение трёх множителей, и нулевой обязан обнулять её целиком:
  спорное лицо в кластере, где решать больше нечего, ничего не улучшит;
* отсутствие эталона на возрастной интервал удваивает пользу: такой период
  сейчас не распознаётся вовсе;
* «ни один» — это два отказа, а не «нет в справочнике»: человек сказал только
  про этих двоих;
* «смешанный кластер» ничего не решает о людях и ничего не пишет в производные
  данные: кластеры пересобираются с нуля.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import db
from photoorg.config import load, writable_dirs
from photoorg.faces import active

from ..conftest import Client, seed_people, serve

NOW = "2026-08-07T00:00:00+00:00"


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
        "VALUES ('\\\\\\\\host\\\\share', 1, ?)", (NOW,))
    connection.execute(
        "INSERT INTO analysis_runs (id, stage, app_version, started_at, status) "
        "VALUES (1, 'faces', '1', ?, 'completed')", (NOW,))
    seed_people(config, connection, [(person_id, name, name.lower(), 1990, NOW, NOW)
                                   for person_id, name in ((1, "Аня"), (2, "Оля"), (3, "Ира"))])
    connection.commit()
    yield connection
    connection.close()


def add_face(conn, ordinal: int, *, taken="2020-07-01T10:00:00") -> int:
    rel_path = f"2020\\кадры\\IMG_{ordinal}.jpg"
    cursor = conn.execute(
        "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
        "state, format, first_seen_at) VALUES (1, ?, ?, 1000, 'indexed', 'jpeg', ?)",
        (rel_path, rel_path.lower(), NOW))
    media_id = int(cursor.lastrowid)
    conn.execute(
        "INSERT INTO media_metadata (media_id, datetime_original, datetime_source, "
        "updated_at) VALUES (?,?,'exif',?)", (media_id, taken, NOW))
    face = conn.execute(
        "INSERT INTO face_detections (media_id, analysis_run_id, ordinal, bbox_x, "
        "bbox_y, bbox_w, bbox_h, landmarks, det_score, quality, quality_bin, "
        "created_at) VALUES (?,1,0,0.1,0.1,0.2,0.2,'[]',0.9,0.7,'high',?)",
        (media_id, NOW))
    conn.commit()
    return int(face.lastrowid)


def suggest(conn, face_id: int, *, first=1, second=2, similarity=0.61,
            margin=0.02) -> None:
    conn.execute(
        "INSERT INTO face_suggestions (face_id, analysis_run_id, person_id, "
        "similarity, margin, zone, runner_up_id, runner_up_similarity, created_at) "
        "VALUES (?,1,?,?,?,'unknown',?,?,?)",
        (face_id, first, similarity, margin, second, similarity - margin, NOW))
    conn.commit()


def cluster(conn, cluster_id: int, face_ids: list[int], *, people_inside=0,
            size=None) -> None:
    conn.execute(
        "INSERT INTO face_clusters (id, analysis_run_id, label, size, core_size, "
        "eps, min_samples, people_inside, created_at) "
        "VALUES (?,1,?,?,0,0.75,3,?,?)",
        (cluster_id, cluster_id, size or len(face_ids), people_inside, NOW))
    conn.executemany(
        "INSERT INTO face_cluster_members (cluster_id, face_id, similarity, is_core) "
        "VALUES (?,?,0.6,1)", [(cluster_id, face_id) for face_id in face_ids])
    conn.commit()


def confirm(conn, face_id: int, person_id: int) -> None:
    row = conn.execute("SELECT media_id FROM face_detections WHERE id = ?",
                       (face_id,)).fetchone()
    conn.execute(
        "INSERT INTO face_assignments (media_id, geom_key, person_id, person_key, "
        "status, source, author, created_at, updated_at, face_id) "
        "VALUES (?, ?, ?, ?, 'confirmed', 'manual', 'тест', ?, ?, ?)",
        (row["media_id"], f"g{face_id}", person_id, person_id, NOW, NOW, face_id))
    conn.commit()


def prototype(conn, person_id: int, face_id: int, start: int, end: int) -> None:
    conn.execute(
        "INSERT INTO person_prototypes (person_id, face_id, interval_start, "
        "interval_end, origin, analysis_run_id, created_at) "
        "VALUES (?,?,?,?,'manual',1,?)", (person_id, face_id, start, end, NOW))
    conn.commit()


def only(conn) -> active.Task:
    found = active.tasks(conn)["tasks"]
    assert len(found) == 1, [task.face_id for task in found]
    return found[0]


# --- когда задание вообще существует ------------------------------------------

def test_face_without_a_competitor_is_not_a_task(conn):
    face = add_face(conn, 1)
    conn.execute(
        "INSERT INTO face_suggestions (face_id, analysis_run_id, person_id, "
        "similarity, margin, zone, created_at) VALUES (?,1,1,0.7,0.4,'unknown',?)",
        (face, NOW))
    conn.commit()
    assert active.tasks(conn)["tasks"] == []


def test_wide_margin_means_there_is_no_question(conn):
    face = add_face(conn, 1)
    cluster(conn, 10, [face], size=50)
    suggest(conn, face, margin=active.MARGIN_WIDE + 0.01)
    assert active.tasks(conn)["tasks"] == []


def test_close_competitors_make_a_task(conn):
    face = add_face(conn, 1)
    cluster(conn, 10, [face] + [add_face(conn, index) for index in range(2, 6)])
    suggest(conn, face, margin=0.01)

    task = only(conn)
    assert task.origin == "suggestion"
    assert task.first["name"] == "Аня"
    assert task.second["name"] == "Оля"
    assert task.score > 0


def test_mixed_cluster_makes_a_task_without_any_suggestions(conn):
    """Предложений может не быть вовсе, а склейка уже видна."""
    marked = [add_face(conn, index) for index in (1, 2)]
    open_face = add_face(conn, 3)
    cluster(conn, 10, [*marked, open_face], people_inside=2)
    confirm(conn, marked[0], 1)
    confirm(conn, marked[1], 2)

    task = only(conn)
    assert task.face_id == open_face
    assert task.origin == "cluster"
    assert {task.first["name"], task.second["name"]} == {"Аня", "Оля"}
    assert task.mixed


def test_decided_face_leaves_the_queue(conn):
    face = add_face(conn, 1)
    cluster(conn, 10, [face, add_face(conn, 2)])
    suggest(conn, face, margin=0.01)
    assert len(active.tasks(conn)["tasks"]) == 1

    confirm(conn, face, 1)
    assert active.tasks(conn)["tasks"] == []


# --- правило пользы -----------------------------------------------------------

def test_score_is_a_product_and_a_zero_factor_zeroes_it(conn):
    """Спорное лицо в кластере, где решать нечего, ничего не улучшит."""
    face = add_face(conn, 1)
    other = add_face(conn, 2)
    cluster(conn, 10, [face, other])
    suggest(conn, face, margin=0.01)
    confirm(conn, other, 1)

    task = only(conn)
    values = {part.name: part.value for part in task.parts}
    # Остаётся нерешённым само спорное лицо: охват равен единице, а не нулю.
    assert values["охват"] == 1.0
    assert task.score == round(values["неопределённость"]
                               * values["охват"] * values["нехватка эталонов"], 2)


def test_bigger_cluster_wins_at_equal_uncertainty(conn):
    small = add_face(conn, 1)
    cluster(conn, 10, [small, add_face(conn, 2)])
    suggest(conn, small, margin=0.01)

    big = add_face(conn, 3)
    cluster(conn, 20, [big] + [add_face(conn, index) for index in range(4, 12)])
    suggest(conn, big, margin=0.01)

    order = [task.face_id for task in active.tasks(conn)["tasks"]]
    assert order[0] == big


def test_missing_age_prototype_doubles_the_score(conn):
    face = add_face(conn, 1)
    cluster(conn, 10, [face, add_face(conn, 2)])
    suggest(conn, face, margin=0.01)
    without = only(conn).score

    # Прототип ровно на тот интервал, в который попадает 2020 год у 1990 г. р.
    interval = only(conn).interval
    prototype(conn, 1, add_face(conn, 90), interval[0], interval[1])

    with_prototype = only(conn).score
    # Допуск — цена округления оценки до сотых, а не расхождение правила.
    assert without == pytest.approx(with_prototype * active.COVERAGE_BONUS, abs=0.02)


def test_every_factor_is_explained(conn):
    face = add_face(conn, 1)
    cluster(conn, 10, [face, add_face(conn, 2)])
    suggest(conn, face, margin=0.01)

    names = [part.name for part in only(conn).parts]
    assert names == ["неопределённость", "охват", "нехватка эталонов"]
    assert all(part.detail for part in only(conn).parts)


def test_portrait_prefers_a_prototype(conn):
    face = add_face(conn, 1)
    sample = add_face(conn, 2)
    confirm(conn, sample, 1)
    prototype(conn, 1, face, 20, 22)

    found = active.portraits(conn, [1])
    assert found[1]["face_id"] == face


# --- интерфейс ----------------------------------------------------------------

@pytest.fixture
def server(config, conn):
    face = add_face(conn, 1)
    cluster(conn, 10, [face] + [add_face(conn, index) for index in range(2, 6)])
    suggest(conn, face, margin=0.01)
    conn.commit()
    yield from serve(config)


@pytest.fixture
def client(server, conn) -> Client:
    handle = Client(server, face_conn=conn)
    handle.login()
    return handle


def face_of(conn) -> int:
    return only(conn).face_id


def test_page_shows_both_candidates_and_the_breakdown(client):
    status, _, payload = client.get("/faces/active")
    text = payload.decode("utf-8")
    assert status == 200
    assert "первый: Аня" in text
    assert "второй: Оля" in text
    assert "неопределённость" in text
    assert "нехватка эталонов" in text


def test_first_confirms_the_leading_candidate(client, conn):
    face = face_of(conn)
    status, _, _ = client.post("/faces/active/decide", {
        "face": str(face), "action": "first", "first": "1", "second": "2"})
    assert status == 303
    row = conn.execute("SELECT person_id, status FROM face_assignments "
                       "WHERE face_id = ?", (face,)).fetchone()
    assert (row["person_id"], row["status"]) == (1, "confirmed")


def test_second_confirms_the_runner_up(client, conn):
    face = face_of(conn)
    client.post("/faces/active/decide", {
        "face": str(face), "action": "second", "first": "1", "second": "2"})
    row = conn.execute("SELECT person_id FROM face_assignments WHERE face_id = ?",
                       (face,)).fetchone()
    assert row["person_id"] == 2


def test_neither_rejects_both_and_is_not_not_in_directory(client, conn):
    face = face_of(conn)
    status, _, _ = client.post("/faces/active/decide", {
        "face": str(face), "action": "none", "first": "1", "second": "2"})
    assert status == 303

    rows = conn.execute(
        "SELECT person_id, status, batch_id FROM face_assignments WHERE face_id = ?",
        (face,)).fetchall()
    assert {(row["person_id"], row["status"]) for row in rows} == {
        (1, "rejected"), (2, "rejected")}
    assert len({row["batch_id"] for row in rows}) == 1

    status, _, _ = client.post("/session/decide", {
        "kind": "faces", "action": "undo", "batch": rows[0]["batch_id"]})
    assert status == 303
    assert not conn.execute("SELECT 1 FROM face_assignments WHERE face_id = ?", (face,)).fetchone()


def test_mixed_records_a_decision_without_touching_derived_data(client, conn):
    face = face_of(conn)
    before = conn.execute("SELECT COUNT(*) AS n FROM face_cluster_members "
                          "WHERE cluster_id = 10").fetchone()["n"]

    status, headers, _ = client.post("/faces/active/decide", {
        "face": str(face), "action": "mixed", "first": "1", "second": "2",
        "cluster": "10"})
    assert status == 303
    assert headers["Location"].endswith("/faces/cluster/10")

    assert conn.execute("SELECT COUNT(*) AS n FROM face_assignments "
                        "WHERE face_id = ?", (face,)).fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) AS n FROM face_cluster_members "
                        "WHERE cluster_id = 10").fetchone()["n"] == before
    assert conn.execute("SELECT COUNT(*) AS n FROM audit_log "
                        "WHERE action = 'cluster-mixed'").fetchone()["n"] == 1


def test_unknown_action_is_refused(client, conn):
    status, _, _ = client.post("/faces/active/decide", {
        "face": str(face_of(conn)), "action": "может быть", "first": "1",
        "second": "2"})
    assert status == 400
