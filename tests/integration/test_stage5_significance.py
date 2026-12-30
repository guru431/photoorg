"""Приёмка этапа 5 дашборда: малозначимые кадры и близкий круг.

Функция описывается одной фразой пользователя — «на кадре есть лица, и никого из
близкого круга», — но именно её буквальная реализация превращает приложение в
измельчитель. Поэтому проверяется не «код считает», а границы, за которыми он
считать отказывается:

* кадр, где решено не каждое лицо, кандидатом не становится **никогда**, и
  `undecided` не может превратиться в `no-circle` предположением системы;
* предложение «здесь ваш сын» кадр не спасает и не осуждает: он остаётся
  `undecided`, а счётчик предположений существует только ради объяснения;
* при пустом близком круге удаление отклоняется целиком: «никого из своих» —
  утверждение, истинное тривиально, пока не сказано, кто свои;
* признак круга живёт в общем справочнике и проецируется в архивы: «свой» в
  одном архиве обязан быть своим и во втором;
* запрет действует в самой корзине, а не только на странице: у удаления по
  значимости два входа, и правило у них одно;
* вердикт считается представлением, поэтому подтверждение лица меняет его
  сразу — страница не может показать вчерашнее решение как сегодняшнее.

Модель здесь не запускается: эмбеддинги задаются синтетическими векторами.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pytest

from photoorg import db, directory, significance, trash
from photoorg.config import load, writable_dirs
from photoorg.faces import identity, people as people_mod, runner
from photoorg.media import cache
from photoorg.review import ReviewError

from ..conftest import Client, open_destructive, serve

FOLDER = Path("2020") / "Поездка (лето) & дача"


# --- подготовка -------------------------------------------------------------

@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root, trash_path=tmp_path / "trash")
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
    # Корзина закрыта предохранителем, пока нет проверенной копии базы и отметки
    # приёмки. Здесь проверяется отказ по значимости, а не по предохранителю.
    open_destructive(config)
    yield connection
    connection.close()


@pytest.fixture
def handle(config):
    """Справочник людей — владелец признака «близкий круг»."""
    connection = directory.connect(directory.path_beside(config.storage.database))
    yield connection
    connection.close()


def unit(values) -> np.ndarray:
    vector = np.asarray(values, dtype=np.float32)
    return (vector / np.linalg.norm(vector)).astype(np.float32)


def person_vector(seed: int, size: int = 16) -> np.ndarray:
    base = np.zeros(size, dtype=np.float32)
    base[seed % size] = 1.0
    return unit(base)


def add_media(conn, rel_path: str, taken: str) -> int:
    cursor = conn.execute(
        "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
        "state, format, first_seen_at) VALUES (1, ?, ?, 1000, 'indexed', 'jpeg', ?)",
        (rel_path, rel_path.lower(), taken))
    media_id = int(cursor.lastrowid)
    conn.execute(
        "INSERT INTO media_metadata (media_id, datetime_original, updated_at) "
        "VALUES (?, ?, ?)", (media_id, taken, taken))
    return media_id


def open_run(conn) -> int:
    cursor = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, model_name, started_at, "
        "status) VALUES ('faces', '0', ?, '2026-08-06T00:00:00+00:00', 'completed')",
        (runner.signature(),))
    return int(cursor.lastrowid)


def face_payload(ordinal: int, vector: np.ndarray) -> dict:
    box = (0.1 + ordinal * 0.2, 0.1, 0.15, 0.15)
    return {
        "ordinal": ordinal, "bbox": box, "geom_key": identity.geom_key(*box),
        "landmarks": json.dumps([[0.1, 0.1]] * 5), "det_score": 0.9,
        "face_px": 200.0, "sharpness": 120.0, "frontality": 1.0,
        "quality": 0.9, "quality_bin": identity.BIN_HIGH, "truncated": 0,
        "vector": vector, "crop": b"crop",
    }


def store_faces(conn, config, media_id: int, count: int, *, run_id: int) -> list[int]:
    counters, staged = runner.FaceCounters(), []
    crops = cache.face_crops_root(config.storage.cache)
    ids = runner.replace_faces(
        conn, run_id, media_id,
        [face_payload(index, person_vector(index)) for index in range(count)],
        crops_root=crops, model_name="test.onnx", model_sha256="0" * 64,
        counters=counters, staged=staged)
    conn.commit()
    runner.publish_crops(conn, crops, staged, counters=counters)
    return ids


def add_person(conn, handle, name: str, *, circle: bool = False) -> int:
    person_id = directory.add_person(handle, name)
    if circle:
        directory.update_person(handle, person_id, inner_circle=1)
    handle.commit()
    directory.project(handle, conn)
    conn.commit()
    return person_id


@pytest.fixture
def archive(conn, config, handle):
    """Четыре кадра — по одному на каждое состояние значимости.

    Именно четыре, а не «пара для проверки»: смысл этапа в различении состояний,
    и набор, где нет `undecided`, ничего важного не проверил бы.
    """
    run_id = open_run(conn)
    ids = {
        "circle": add_media(conn, str(FOLDER / "circle.jpg"), "2020-07-01T10:00:00"),
        "stranger": add_media(conn, str(FOLDER / "strangers.jpg"),
                              "2020-07-02T10:00:00"),
        "undecided": add_media(conn, str(FOLDER / "undecided.jpg"),
                               "2020-07-03T10:00:00"),
        "empty": add_media(conn, str(FOLDER / "landscape.jpg"), "2020-07-04T10:00:00"),
    }
    faces = {
        "circle": store_faces(conn, config, ids["circle"], 2, run_id=run_id),
        "stranger": store_faces(conn, config, ids["stranger"], 2, run_id=run_id),
        "undecided": store_faces(conn, config, ids["undecided"], 2, run_id=run_id),
    }
    conn.commit()
    return {"media": ids, "faces": faces}


def verdicts(conn) -> dict[int, str]:
    return {row["media_id"]: row["verdict"]
            for row in conn.execute("SELECT media_id, verdict FROM media_significance")}


# --- вердикт ----------------------------------------------------------------

def test_frame_without_faces_is_outside_the_rule(conn, archive):
    assert verdicts(conn)[archive["media"]["empty"]] == significance.NO_FACES


def test_undecided_until_every_face_has_a_decision(conn, config, handle, archive):
    """Половина решённых лиц кандидатом кадр не делает.

    Это и есть отличие правила от наивной формулы: «нет подтверждённого лица из
    круга» истинно и тогда, когда на кадр просто ещё не смотрели.
    """
    outsider = add_person(conn, handle, "Прохожий")
    people_mod.confirm(conn, archive["faces"]["stranger"][0], outsider)
    conn.commit()

    row = significance.verdict_of(conn, archive["media"]["stranger"])
    assert row["verdict"] == significance.UNDECIDED
    assert row["faces"] == 2
    assert row["decided_faces"] == 1


def test_all_faces_decided_and_none_from_the_circle(conn, config, handle, archive):
    outsider = add_person(conn, handle, "Прохожий")
    people_mod.confirm(conn, archive["faces"]["stranger"][0], outsider)
    people_mod.mark_not_in_directory(conn, archive["faces"]["stranger"][1])
    conn.commit()

    assert verdicts(conn)[archive["media"]["stranger"]] == significance.NO_CIRCLE


def test_one_confirmed_face_from_the_circle_protects_the_frame(conn, handle, archive):
    """Даже если по второму лицу решения нет: кадр со «своим» не предлагается."""
    son = add_person(conn, handle, "Сын", circle=True)
    people_mod.confirm(conn, archive["faces"]["circle"][0], son)
    conn.commit()

    assert verdicts(conn)[archive["media"]["circle"]] == significance.HAS_CIRCLE


def test_circle_confirmation_survives_loss_of_a_detection(conn, handle, archive):
    son = add_person(conn, handle, "Сын", circle=True)
    old, surviving = archive["faces"]["circle"]
    people_mod.confirm(conn, old, son)
    people_mod.mark_not_in_directory(conn, surviving)
    conn.execute("UPDATE face_assignments SET face_id=NULL WHERE face_id=?", (old,))
    conn.execute("DELETE FROM face_detections WHERE id=?", (old,))
    media_id = archive["media"]["circle"]
    row = significance.verdict_of(conn, media_id)
    assert row["verdict"] == significance.HAS_CIRCLE
    assert row["circle_faces"] == 1
    with pytest.raises(ReviewError):
        significance.guard(conn, [media_id])


def test_suggestion_never_makes_a_frame_a_candidate(conn, handle, archive):
    """Предположение системы не осуждает кадр и не спасает его.

    Лицо с предложением остаётся нерешённым, поэтому кадр `undecided`. Счётчик
    предположений о своих существует только затем, чтобы человек видел, почему
    ему предлагают посмотреть именно сюда.
    """
    son = add_person(conn, handle, "Сын", circle=True)
    run_id = open_run(conn)
    conn.execute(
        "INSERT INTO face_suggestions (face_id, analysis_run_id, person_id, "
        "similarity, margin, votes, zone, created_at) "
        "VALUES (?,?,?,0.7,0.2,3,'batch','2026-08-06T00:00:00+00:00')",
        (archive["faces"]["undecided"][0], run_id, son))
    conn.commit()

    row = significance.verdict_of(conn, archive["media"]["undecided"])
    assert row["verdict"] == significance.UNDECIDED
    assert row["circle_suggested"] == 1
    assert any("предположение" in text for text in significance.reasons_of(row))


def test_verdict_follows_a_decision_immediately(conn, handle, archive):
    """Вердикт — представление, а не снимок: пересчитывать его нечем и незачем."""
    son = add_person(conn, handle, "Сын", circle=True)
    people_mod.confirm(conn, archive["faces"]["circle"][0], son)
    people_mod.mark_not_in_directory(conn, archive["faces"]["circle"][1])
    conn.commit()
    assert verdicts(conn)[archive["media"]["circle"]] == significance.HAS_CIRCLE

    # Человек передумал: «свой» снят с круга — и кадр немедленно перестал быть
    # защищённым, без единой команды пересчёта.
    directory.update_person(handle, son, inner_circle=0)
    handle.commit()
    directory.project(handle, conn)
    conn.commit()

    assert verdicts(conn)[archive["media"]["circle"]] == significance.NO_CIRCLE


# --- запрет удаления --------------------------------------------------------

def test_undecided_frame_cannot_be_deleted_by_significance(conn, handle, archive):
    add_person(conn, handle, "Сын", circle=True)
    with pytest.raises(ReviewError, match="по каждому лицу"):
        significance.guard(conn, [archive["media"]["undecided"]])


def test_empty_circle_blocks_deletion_entirely(conn, handle, archive):
    """Пока круг не назван, «никого из круга» истинно у каждого решённого кадра."""
    outsider = add_person(conn, handle, "Прохожий")
    people_mod.confirm(conn, archive["faces"]["stranger"][0], outsider)
    people_mod.mark_not_in_directory(conn, archive["faces"]["stranger"][1])
    conn.commit()
    assert verdicts(conn)[archive["media"]["stranger"]] == significance.NO_CIRCLE

    with pytest.raises(ReviewError, match="круг пуст"):
        significance.guard(conn, [archive["media"]["stranger"]])


def test_candidates_are_not_listed_until_the_circle_is_named(conn, handle, archive):
    """Пустой круг закрывает не только удаление, но и сам перечень кандидатов.

    Отказ в выдаче — то же правило, что в `guard`, на шаг раньше: пока круг не
    назван, `no-circle` отмечает разобранные кадры, и показывать их списком
    «можно предлагать» значит предлагать удалить работу человека.
    """
    outsider = add_person(conn, handle, "Прохожий")
    people_mod.confirm(conn, archive["faces"]["stranger"][0], outsider)
    people_mod.mark_not_in_directory(conn, archive["faces"]["stranger"][1])
    conn.commit()
    assert verdicts(conn)[archive["media"]["stranger"]] == significance.NO_CIRCLE

    with pytest.raises(ReviewError, match="круг пуст"):
        significance.media(conn, verdict=significance.NO_CIRCLE)

    # Остальные состояния говорят о ходе разметки и от состава круга не зависят.
    assert archive["media"]["undecided"] in {row["id"] for row in significance.media(
        conn, verdict=significance.UNDECIDED)}

    directory.update_person(handle, add_person(conn, handle, "Сын"), inner_circle=1)
    handle.commit()
    directory.project(handle, conn)
    conn.commit()
    assert [row["id"] for row in significance.media(
        conn, verdict=significance.NO_CIRCLE)] == [archive["media"]["stranger"]]


def test_trash_refuses_the_same_way_as_the_page(conn, config, handle, archive):
    """Правило общее для CLI и интерфейса: оно живёт в самой корзине."""
    add_person(conn, handle, "Сын", circle=True)
    with pytest.raises(ReviewError, match="по каждому лицу"):
        trash.send(config, conn, [archive["media"]["undecided"]],
                   reason=significance.REASON)


# --- справочник -------------------------------------------------------------

def test_circle_flag_is_projected_into_the_archive(conn, handle, archive):
    """Владелец признака — справочник; в архиве лежит его проекция."""
    son = add_person(conn, handle, "Сын", circle=True)
    assert [row["id"] for row in significance.circle(conn)] == [son]

    directory.update_person(handle, son, inner_circle=0)
    handle.commit()
    directory.project(handle, conn)
    conn.commit()
    assert significance.circle(conn) == []


def test_directory_created_before_the_circle_gets_the_column(tmp_path: Path):
    """Справочник прежней версии открывается и получает колонку, а не отказ."""
    path = tmp_path / "people.sqlite3"
    handle = directory.connect(path)
    try:
        handle.execute("ALTER TABLE directory_people DROP COLUMN inner_circle")
        handle.commit()
    finally:
        handle.close()

    reopened = directory.connect(path)
    try:
        columns = {row["name"] for row in reopened.execute(
            "PRAGMA table_info(directory_people)")}
        assert "inner_circle" in columns
    finally:
        reopened.close()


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


def test_page_names_every_state(client):
    status, _, payload = client.get("/significance")
    text = payload.decode("utf-8")
    assert status == 200
    # Круг в этом архиве пуст, поэтому состояния названы так, как их называет
    # `titles(0)`: подпись «можно предлагать» здесь была бы неправдой.
    for title in significance.titles(0).values():
        assert title in text


def test_page_refuses_the_button_until_the_circle_is_named(client):
    status, _, payload = client.get("/significance?verdict=no-circle")
    text = payload.decode("utf-8")
    assert status == 200
    assert "близкий круг пуст" in text.lower()
    assert "В корзину" not in text


def test_page_shows_no_candidate_list_while_the_circle_is_empty(
        client, conn, handle, archive):
    """Страница остаётся открытой, но кадров не перечисляет и говорит почему."""
    outsider = add_person(conn, handle, "Прохожий")
    people_mod.confirm(conn, archive["faces"]["stranger"][0], outsider)
    people_mod.mark_not_in_directory(conn, archive["faces"]["stranger"][1])
    conn.commit()

    status, _, payload = client.get("/significance?verdict=no-circle")
    text = payload.decode("utf-8")
    assert status == 200
    assert f'/media/{archive["media"]["stranger"]}"' not in text
    assert "Список не показывается" in text
    assert significance.NO_CIRCLE_UNNAMED in text


def test_deleting_an_undecided_frame_through_the_page_is_refused(
        client, conn, handle, archive, archive_dir, jpeg_factory):
    add_person(conn, handle, "Сын", circle=True)
    media_id = archive["media"]["undecided"]
    source = jpeg_factory(archive_dir / FOLDER / "undecided.jpg")
    info = source.stat()
    conn.execute("UPDATE media_files SET size = ?, mtime_ns = ? WHERE id = ?",
                 (info.st_size, info.st_mtime_ns, media_id))
    conn.commit()
    fields = {"media": [str(media_id)], "reason": significance.REASON}
    status, _, payload = client.post("/trash/send", fields)
    assert status == 200
    signature = re.search(rb'name="preview_signature" value="([a-f0-9]+)"', payload)
    assert signature
    status, _, payload = client.post("/trash/send", {
        **fields, "confirm": "1", "preview_signature": signature[1].decode()})
    assert status == 409
    assert "по каждому лицу" in payload.decode("utf-8")
    assert source.is_file()


def test_gallery_filter_selects_by_verdict(client, conn, handle, archive):
    son = add_person(conn, handle, "Сын", circle=True)
    people_mod.confirm(conn, archive["faces"]["circle"][0], son)
    conn.commit()

    status, _, payload = client.get("/gallery?significance=has-circle")
    text = payload.decode("utf-8")
    assert status == 200
    assert "circle.jpg" in text
    assert "landscape.jpg" not in text
