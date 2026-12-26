"""Приёмка быстрой сессии разметки.

Сессия — способ смотреть на существующие очереди, а не новая сущность. Отсюда и
проверки:

* задания берутся те же, что на обычных страницах, и домашние функции те же:
  второго способа изменить решение о лице или координате не появилось;
* каждое решение уходит отдельным запросом с CSRF и сразу видно в журнале;
  накопленного скрытого autosave нет;
* счётчик сделанного живёт в адресе, а не в состоянии на сервере: сессию не
  надо открывать, закрывать и чинить после падения браузера;
* подтвердить лицо без выбранного имени нельзя;
* отмена последнего пакета доступна там же и отказывается работать, если после
  него те же лица трогали снова;
* без JavaScript страница остаётся списком форм с кнопками.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import db
from photoorg.config import load, writable_dirs
from photoorg.web import session as session_mod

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
    seed_people(config, connection, [(1, "Аня", "anya", 1990, NOW, NOW)])
    connection.commit()
    yield connection
    connection.close()


def add_face(conn, ordinal: int) -> int:
    rel_path = f"2020\\кадры\\IMG_{ordinal}.jpg"
    cursor = conn.execute(
        "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
        "state, format, first_seen_at) VALUES (1, ?, ?, 1000, 'indexed', 'jpeg', ?)",
        (rel_path, rel_path.lower(), NOW))
    media_id = int(cursor.lastrowid)
    conn.execute(
        "INSERT INTO media_metadata (media_id, datetime_original, datetime_source, "
        "updated_at) VALUES (?, '2020-07-01T10:00:00', 'exif', ?)", (media_id, NOW))
    face = conn.execute(
        "INSERT INTO face_detections (media_id, analysis_run_id, ordinal, bbox_x, "
        "bbox_y, bbox_w, bbox_h, landmarks, det_score, quality, quality_bin, "
        "created_at) VALUES (?,1,0,0.1,0.1,0.2,0.2,'[]',0.9,0.7,'high',?)",
        (media_id, NOW))
    conn.commit()
    return int(face.lastrowid)


def add_series(conn, members: list[int]) -> int:
    cursor = conn.execute(
        "INSERT INTO series (analysis_run_id, member_count, best_media_id, "
        "best_source, created_at) VALUES (1, ?, ?, 'score', ?)",
        (len(members), members[0], NOW))
    series_id = int(cursor.lastrowid)
    conn.executemany(
        "INSERT INTO series_members (series_id, media_id, rank) VALUES (?,?,?)",
        [(series_id, media_id, index + 1)
         for index, media_id in enumerate(members)])
    conn.commit()
    return series_id


def media_of(conn, face_id: int) -> int:
    return int(conn.execute("SELECT media_id FROM face_detections WHERE id = ?",
                            (face_id,)).fetchone()["media_id"])


# --- сборка заданий -----------------------------------------------------------

def test_faces_come_with_ranked_candidates(conn):
    add_face(conn, 1)
    rows = session_mod.items(conn, "faces")
    assert len(rows) == 1
    assert [person["name"] for person in rows[0]["candidates"]] == ["Аня"]


def test_series_with_manual_best_is_not_asked_again(conn):
    faces = [add_face(conn, index) for index in (1, 2)]
    series_id = add_series(conn, [media_of(conn, face) for face in faces])
    assert len(session_mod.items(conn, "series")) == 1

    conn.execute("UPDATE series SET best_source = 'manual' WHERE id = ?",
                 (series_id,))
    conn.commit()
    assert session_mod.items(conn, "series") == []
    assert session_mod.remaining(conn, "series") == 0


def test_unknown_kind_is_empty_not_an_error(conn):
    assert session_mod.items(conn, "чего-нибудь") == []
    assert session_mod.remaining(conn, "чего-нибудь") == 0


def test_remaining_counts_the_whole_queue_not_the_page(conn):
    for index in range(3):
        add_face(conn, index)
    assert session_mod.remaining(conn, "faces") == 3


# --- интерфейс ----------------------------------------------------------------

@pytest.fixture
def server(config, conn):
    conn.commit()
    yield from serve(config)


@pytest.fixture
def client(server, conn) -> Client:
    handle = Client(server, face_conn=conn)
    handle.login()
    return handle


def test_page_lists_hotkeys_and_progress(client, conn):
    add_face(conn, 1)
    status, _, payload = client.get("/session?kind=faces")
    text = payload.decode("utf-8")
    assert status == 200
    assert "Сделано за сессию" in text
    assert "пропустить" in text
    # Встроенных скриптов нет: CSP остаётся script-src 'self'.
    assert "<script>" not in text
    assert "/static/session.js" in text


def test_page_works_without_javascript(client, conn):
    """Карточки — обычные формы: без скрипта работает так же, только медленнее."""
    face = add_face(conn, 1)
    conn.execute("UPDATE media_files SET rel_path = ? WHERE id = ?",
                 ("2020/кадры/IMG_1.jpg", media_of(conn, face)))
    conn.commit()
    _, _, payload = client.get("/session?kind=faces")
    text = payload.decode("utf-8")
    from photoorg.faces.tasks import snapshot
    stamp = snapshot(conn.execute("SELECT * FROM face_detections WHERE id=?", (face,)).fetchone())
    assert f'name="face" value="{face}|{stamp}"' in text
    assert 'name="action" value="confirm"' in text
    assert 'name="csrf"' in text
    assert ">IMG_1.jpg</a>" in text


def test_weak_suggestion_is_visible_with_no_preselected_person(client, conn):
    face = add_face(conn, 1)
    conn.execute("INSERT INTO face_suggestions (face_id, analysis_run_id, person_id, similarity, "
                 "zone, created_at) VALUES (?, 1, 1, .4, 'unknown', ?)", (face, NOW))
    conn.commit()

    _, _, payload = client.get("/session?kind=faces")
    text = payload.decode("utf-8")
    assert "ближе всех Аня" in text
    options = text.split('<select name="person">', 1)[1].split("</select>", 1)[0]
    assert options.lstrip().startswith('<option value="">')
    assert '<option value="1">' in options


def test_reattach_queue_keeps_skips_and_persists_manual_link(client, conn):
    from photoorg.faces import identity, people, tasks

    face = add_face(conn, 1)
    another = add_face(conn, 2)
    label_id = people.confirm(conn, face, 1)
    conn.execute("UPDATE face_assignments SET face_id = NULL WHERE id = ?", (label_id,))
    conn.execute("UPDATE face_detections SET bbox_x = 0.65 WHERE id = ?", (face,))
    conn.commit()
    label = conn.execute("SELECT * FROM face_assignments WHERE id = ?", (label_id,)).fetchone()
    expected = people.orphan_snapshot(label)

    status, _, payload = client.get("/faces/orphans")
    page = payload.decode("utf-8")
    assert status == 200
    assert "Это Аня" in page
    assert "Прежняя рамка" in page and "Рамка 1" in page
    status, _, payload = client.get(f"/faces/orphans?after={label_id}")
    assert "Дальше решений нет" in payload.decode("utf-8")
    assert status == 200
    assert conn.execute("SELECT face_id FROM face_assignments WHERE id = ?",
                        (label_id,)).fetchone()[0] is None

    route = f"/faces/orphans/{label_id}/attach"
    another_row = conn.execute("SELECT * FROM face_detections WHERE id=?", (another,)).fetchone()
    status, _, _ = client.post(route, {"label": expected, "face": f"{another}|{tasks.snapshot(another_row)}"})
    assert status == 409
    face_row = conn.execute("SELECT * FROM face_detections WHERE id=?", (face,)).fetchone()
    status, _, _ = client.post(route, {"label": expected, "face": f"{face}|{tasks.snapshot(face_row)}"})
    assert status == 303
    current = conn.execute("SELECT * FROM face_assignments WHERE id = ?", (label_id,)).fetchone()
    assert current["face_id"] == face
    assert current["geom_key"] == identity.geom_key(.65, .1, .2, .2)
    assert tuple(current[field] for field in ("status", "author", "created_at")) == tuple(
        label[field] for field in ("status", "author", "created_at"))

    status, _, _ = client.post("/session/decide", {
        "kind": "faces", "action": "undo", "batch": current["batch_id"]})
    assert status == 303
    _, _, payload = client.get("/faces/orphans")
    assert "Это Аня" in payload.decode("utf-8")


def test_decision_is_recorded_and_counter_advances(client, conn):
    face = add_face(conn, 1)
    status, headers, _ = client.post("/session/decide", {
        "kind": "faces", "action": "confirm", "face": str(face), "person": "1",
        "done": "4"})
    assert status == 303
    assert "done=5" in headers["Location"]

    row = conn.execute("SELECT person_id, status FROM face_assignments "
                       "WHERE face_id = ?", (face,)).fetchone()
    assert (row["person_id"], row["status"]) == (1, "confirmed")
    # Решение сразу видно в журнале — накопленного autosave нет.
    assert conn.execute("SELECT COUNT(*) AS n FROM audit_log "
                        "WHERE action = 'face-confirm'").fetchone()["n"] == 1


def test_decision_without_csrf_is_refused(client, conn):
    face = add_face(conn, 1)
    status, _, _ = client.post("/session/decide", {
        "kind": "faces", "action": "confirm", "face": str(face), "person": "1"},
        csrf=False)
    assert status == 403
    assert conn.execute("SELECT COUNT(*) AS n FROM face_assignments"
                        ).fetchone()["n"] == 0


def test_confirm_without_a_person_is_refused(client, conn):
    face = add_face(conn, 1)
    status, _, _ = client.post("/session/decide", {
        "kind": "faces", "action": "confirm", "face": str(face), "person": ""})
    assert status == 400


def test_series_best_goes_through_the_same_domain_function(client, conn):
    faces = [add_face(conn, index) for index in (1, 2)]
    media = [media_of(conn, face) for face in faces]
    series_id = add_series(conn, media)

    status, _, _ = client.post("/session/decide", {
        "kind": "series", "action": "best", "series": str(series_id),
        "media": str(media[1]), "done": "0"})
    assert status == 303
    row = conn.execute("SELECT best_media_id, best_source FROM series WHERE id = ?",
                       (series_id,)).fetchone()
    assert (row["best_media_id"], row["best_source"]) == (media[1], "manual")


def test_undo_returns_the_previous_state(client, conn):
    face = add_face(conn, 1)
    client.post("/session/decide", {
        "kind": "faces", "action": "confirm", "face": str(face), "person": "1",
        "done": "0"})
    batch = session_mod.last_batch(conn)
    assert batch

    status, _, _ = client.post("/session/decide", {
        "kind": "faces", "action": "undo", "batch": batch, "done": "1"})
    assert status == 303
    assert conn.execute("SELECT COUNT(*) AS n FROM face_assignments "
                        "WHERE face_id = ?", (face,)).fetchone()["n"] == 0


def test_undo_of_an_unknown_batch_is_refused_with_an_explanation(client):
    status, _, payload = client.post("/session/decide", {
        "kind": "faces", "action": "undo", "batch": "нет такого", "done": "0"})
    assert status == 409
    assert "не найден" in payload.decode("utf-8")


def test_unknown_kind_falls_back_instead_of_failing(client):
    status, _, payload = client.get("/session?kind=whatever")
    assert status == 200
    assert "Сессия разметки: Лица" in payload.decode("utf-8")


def test_old_page_and_mixed_batch_return_conflict_without_partial_labels(client, conn):
    from photoorg.faces.tasks import snapshot
    first, second = add_face(conn, 1), add_face(conn, 2)
    def field(face_id):
        row = conn.execute("SELECT * FROM face_detections WHERE id=?", (face_id,)).fetchone()
        return f"{face_id}|{snapshot(row)}"
    old = field(second)
    conn.execute("UPDATE face_detections SET bbox_x=bbox_x+0.1 WHERE id=?", (second,))
    conn.commit()
    status, _, payload = client.post("/session/decide", {
        "kind": "faces", "action": "confirm", "face": old, "person": "1"})
    assert status == 409 and "Обновите" in payload.decode("utf-8")
    status, _, _ = client.post("/faces/confirm-batch", {
        "person": "1", "face": [field(first), old]})
    assert status == 409
    assert conn.execute("SELECT COUNT(*) FROM face_assignments").fetchone()[0] == 0


def test_batch_confirmation_stays_successful_when_crop_cleanup_fails(client, conn, monkeypatch):
    from photoorg.faces.tasks import snapshot
    from photoorg.media import cache

    face = add_face(conn, 1)
    conn.execute("UPDATE face_detections SET crop_key='synthetic.jpg' WHERE id=?", (face,))
    conn.commit()
    row = conn.execute("SELECT * FROM face_detections WHERE id=?", (face,)).fetchone()

    def fail_cleanup(*_args, **_kwargs):
        raise OSError("каталог вырезок временно недоступен")

    monkeypatch.setattr(cache, "sweep_deletions", fail_cleanup)
    status, _, _ = client.post("/faces/confirm-batch", {
        "person": "1", "face": [f"{face}|{snapshot(row)}"]})
    assert status == 303
    assert conn.execute("SELECT status FROM face_assignments WHERE face_id=?",
                        (face,)).fetchone()["status"] == "confirmed"
    assert cache.pending_deletions(conn) == 1


def test_defer_survives_page_reload_and_can_be_cancelled(client, conn, monkeypatch):
    from photoorg.faces import tasks
    now = "2026-11-06T00:00:00+00:00"
    monkeypatch.setattr(tasks, "utcnow", lambda: now)
    monkeypatch.setattr(db, "utcnow", lambda: now)
    face = add_face(conn, 1)
    status, _, _ = client.post("/face/defer", {"face": str(face),
                               "reason": "спросить семью", "until": "2026-12-01"})
    assert status == 303
    _, _, payload = client.get("/faces/queue")
    assert f'name="face" value="{face}|' not in payload.decode("utf-8")
    status, _, payload = client.get("/faces/deferred")
    assert status == 200 and "спросить семью" in payload.decode("utf-8")
    deferred_id = conn.execute("SELECT id FROM face_deferrals").fetchone()[0]
    assert conn.execute("SELECT COUNT(*) FROM face_assignments").fetchone()[0] == 0
    status, _, _ = client.post("/face/resume", {"deferred": str(deferred_id)})
    assert status == 303
    _, _, payload = client.get("/faces/queue")
    assert f'name="face" value="{face}|' in payload.decode("utf-8")
