"""Приёмка раздела 12.5: лаборатория качества распознавания.

Выбор порога по одному числу скрывает ровно то, ради чего порог существует.
Поэтому проверяется не «метрики считаются», а свойства, без которых лаборатория
вводила бы в заблуждение:

* без замороженной проверочной выборки не считается ничего — отказ, а не нули;
* правило зон одно на проект: лаборатория двигает пороги через
  `identity.decide`, а не воспроизводит его второй копией;
* высокий порог уменьшает пакетную зону, низкий — увеличивает, и обе стороны
  этой сделки видны в одной строке развёртки;
* дистрактор, попавший в пакетную зону, считается ложным принятием чужого:
  без таких лиц FAR не измеряется вовсе;
* решение о порогах записывается журналом с метриками до и после и с отпечатком
  манифеста, становится действующим для предложений — и не включает при этом
  автоматическое подтверждение;
* в журнал попадают только числа: ни лиц, ни идентификаторов кадров.

Модель здесь не запускается: эмбеддинги задаются синтетическими векторами.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from photoorg import db, directory
from photoorg.config import load, writable_dirs
from photoorg.faces import identity, lab, people as people_mod, runner, suggest, \
    validation
from photoorg.media import cache
from photoorg.review import ReviewError

from ..conftest import Client, serve


# --- подготовка -------------------------------------------------------------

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


@pytest.fixture
def handle(config):
    connection = directory.connect(directory.path_beside(config.storage.database))
    yield connection
    connection.close()


def unit(values) -> np.ndarray:
    vector = np.asarray(values, dtype=np.float32)
    return (vector / np.linalg.norm(vector)).astype(np.float32)


def person_vector(seed: int, *, noise: float = 0.0, size: int = 16) -> np.ndarray:
    base = np.zeros(size, dtype=np.float32)
    base[seed % size] = 1.0
    if noise:
        drift = np.zeros(size, dtype=np.float32)
        drift[(seed + 1) % size] = noise
        base = base + drift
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


def store_face(conn, config, media_id: int, vector: np.ndarray, *, run_id: int) -> int:
    box = (0.1, 0.1, 0.15, 0.15)
    payload = {
        "ordinal": 0, "bbox": box, "geom_key": identity.geom_key(*box),
        "landmarks": json.dumps([[0.1, 0.1]] * 5), "det_score": 0.9,
        "face_px": 200.0, "sharpness": 120.0, "frontality": 1.0, "quality": 0.9,
        "quality_bin": identity.BIN_HIGH, "truncated": 0, "vector": vector,
        "crop": b"crop",
    }
    counters, staged = runner.FaceCounters(), []
    crops = cache.face_crops_root(config.storage.cache)
    ids = runner.replace_faces(
        conn, run_id, media_id, [payload], crops_root=crops,
        model_name="test.onnx", model_sha256="0" * 64,
        counters=counters, staged=staged)
    conn.commit()
    runner.publish_crops(conn, crops, staged, counters=counters)
    return ids[0]


@pytest.fixture
def measured(conn, config, handle):
    """Двое похожих людей, их эталоны, отложенные лица и дистракторы.

    Похожих намеренно: на непересекающихся векторах любой порог выглядит
    отличным, и лаборатория не показала бы ничего из того, ради чего она есть.
    """
    run_id = open_run(conn)
    anna = directory.add_person(handle, "Анна")
    boris = directory.add_person(handle, "Борис")
    handle.commit()
    directory.project(handle, conn)

    faces: dict[str, list[int]] = {"anna": [], "boris": [], "stranger": []}
    for index in range(8):
        media_id = add_media(conn, f"2020\\anna-{index}\\IMG.jpg",
                             f"2020-05-{index + 1:02d}T10:00:00")
        faces["anna"].append(store_face(
            conn, config, media_id, person_vector(1, noise=0.05 * index),
            run_id=run_id))
    for index in range(8):
        media_id = add_media(conn, f"2010\\boris-{index}\\IMG.jpg",
                             f"2010-06-{index + 1:02d}T10:00:00")
        faces["boris"].append(store_face(
            conn, config, media_id, person_vector(1, noise=0.35 + 0.05 * index),
            run_id=run_id))
    for index in range(4):
        media_id = add_media(conn, f"2020\\street-{index}\\IMG.jpg",
                             f"2020-07-{index + 1:02d}T10:00:00")
        faces["stranger"].append(store_face(
            conn, config, media_id, person_vector(1, noise=0.6 + 0.05 * index),
            run_id=run_id))

    validation.freeze(conn)
    for face_id in faces["anna"]:
        people_mod.confirm(conn, face_id, anna)
    for face_id in faces["boris"]:
        people_mod.confirm(conn, face_id, boris)
    for face_id in faces["stranger"]:
        people_mod.mark_not_in_directory(conn, face_id)
    conn.commit()

    # Эталоны строятся из подтверждений, кроме отложенных: именно на отложенных
    # лаборатория и меряет.
    suggest.rebuild_prototypes(conn, open_run(conn), suggest.SuggestCounters())
    conn.commit()
    return {"anna": anna, "boris": boris, "faces": faces}


# --- отказы -----------------------------------------------------------------

def test_refuses_without_a_frozen_manifest(conn):
    found = lab.measure(conn)
    assert found["manifest_hash"] is None
    assert "не зафиксирована" in found["refused"]
    assert found["holdout"] == 0


def test_decision_refuses_without_a_frozen_manifest(conn):
    with pytest.raises(ReviewError, match="не зафиксирована"):
        lab.decide(conn, similarity_high=0.6, margin_min=0.1)


def test_refuses_when_there_are_no_prototypes(conn, config):
    run_id = open_run(conn)
    store_face(conn, config, add_media(conn, "2020\\a\\IMG.jpg",
                                       "2020-01-01T10:00:00"),
               person_vector(1), run_id=run_id)
    validation.freeze(conn)
    conn.commit()

    found = lab.measure(conn)
    assert "эталонов нет" in found["refused"]


def test_decision_refuses_when_there_is_nothing_to_measure(conn, config):
    """Манифест есть, эталонов нет — решение не записывается.

    Строка с пустыми метриками становилась действующим порогом, хотя измерение
    отказалось считать (ревью 2026-10-04).
    """
    run_id = open_run(conn)
    store_face(conn, config, add_media(conn, "2020\\a\\IMG.jpg",
                                       "2020-01-01T10:00:00"),
               person_vector(1), run_id=run_id)
    validation.freeze(conn)
    conn.commit()

    with pytest.raises(ReviewError, match="эталонов нет"):
        lab.decide(conn, similarity_high=0.6, margin_min=0.1)
    assert lab.history(conn) == []
    assert lab.active(conn).default


# --- измерение --------------------------------------------------------------

def test_holdout_is_the_only_thing_measured(conn, measured):
    found = lab.measure(conn)
    held = conn.execute(
        "SELECT COUNT(*) AS n FROM face_assignments WHERE validation_hold = 1 "
        "AND status = 'confirmed'").fetchone()["n"]
    assert found["holdout"] == held
    assert found["manifest_hash"] == validation.manifest_hash(conn)


def test_higher_threshold_shrinks_the_batch_zone(conn, measured):
    low = lab.measure(conn, similarity_high=0.30, margin_min=0.0)
    high = lab.measure(conn, similarity_high=0.95, margin_min=0.0)
    assert low["batch"] >= high["batch"]
    assert high["batch"] == 0 or high["precision"] >= (low["precision"] or 0)


def test_sweep_shows_both_sides_of_the_trade(conn, measured):
    rows = lab.sweep(conn, values=[0.30, 0.50, 0.70, 0.95])
    assert [row["similarity_high"] for row in rows] == [0.30, 0.50, 0.70, 0.95]
    batches = [row["batch"] for row in rows]
    assert batches == sorted(batches, reverse=True)


def test_distractor_in_the_batch_zone_is_a_false_accept(conn, measured):
    found = lab.measure(conn, similarity_high=0.05, margin_min=0.0)
    assert found["distractors"] == 4
    assert found["far"] is not None
    assert any(item["truth"] == "нет в справочнике"
               for item in found["false_accept"])


def test_filters_narrow_what_is_measured(conn, measured):
    everything = lab.measure(conn)
    only_anna = lab.measure(conn, person_id=measured["anna"])
    assert only_anna["holdout"] <= everything["holdout"]
    assert only_anna["filters"]["person_id"] == measured["anna"]

    assert "2010" in lab.decades(conn) or "2020" in lab.decades(conn)
    by_decade = lab.measure(conn, decade="2010")
    assert by_decade["holdout"] <= everything["holdout"]


def test_low_quality_faces_never_enter_the_batch_zone(conn, config, measured):
    """Правило зон применяется целиком, а не только порогом сходства."""
    conn.execute("UPDATE face_detections SET quality_bin = 'low'")
    conn.commit()
    found = lab.measure(conn, similarity_high=0.05, margin_min=0.0)
    assert found["batch"] == 0


# --- решение ----------------------------------------------------------------

def test_decision_records_before_and_after(conn, measured):
    before = lab.measure(conn, worst=0)
    result = lab.decide(conn, similarity_high=0.80, margin_min=0.10,
                        note="проверка на 16 лицах")
    conn.commit()

    assert result["manifest_hash"] == validation.manifest_hash(conn)
    assert result["before"]["batch"] == before["batch"]
    rows = lab.history(conn)
    assert rows[0]["similarity_high"] == pytest.approx(0.80)
    assert rows[0]["note"] == "проверка на 16 лицах"
    assert rows[0]["active"] == 1


def test_decision_becomes_the_working_threshold(conn, measured):
    assert lab.active(conn).default
    lab.decide(conn, similarity_high=0.80, margin_min=0.10)
    conn.commit()

    thresholds = lab.active(conn)
    assert not thresholds.default
    assert thresholds.similarity_high == pytest.approx(0.80)
    # Матчер берёт пороги оттуда же: иначе решение осталось бы записью в
    # журнале, ни на что не влияющей.
    assert suggest.Matcher(conn).thresholds.similarity_high == pytest.approx(0.80)


def test_only_the_last_decision_is_active(conn, measured):
    lab.decide(conn, similarity_high=0.80, margin_min=0.10)
    lab.decide(conn, similarity_high=0.60, margin_min=0.05)
    conn.commit()

    assert lab.active(conn).similarity_high == pytest.approx(0.60)
    assert sum(row["active"] for row in lab.history(conn)) == 1


def test_journal_holds_numbers_only(conn, measured):
    lab.decide(conn, similarity_high=0.80, margin_min=0.10)
    conn.commit()
    row = lab.history(conn)[0]
    assert set(row["metrics_after"]) == set(lab.SNAPSHOT_KEYS)
    text = json.dumps(row["metrics_after"], ensure_ascii=False)
    assert "face_id" not in text and "media_id" not in text


def test_decision_does_not_enable_auto_confirm(conn, measured):
    """Планка автоматического подтверждения своя, и решение о порогах её не трогает."""
    lab.decide(conn, similarity_high=0.30, margin_min=0.0)
    conn.commit()
    found = lab.measure(conn)
    assert found["auto_confirm_allowed"] is False


def test_impossible_thresholds_are_refused(conn, measured):
    with pytest.raises(ReviewError, match="между 0 и 1"):
        lab.decide(conn, similarity_high=1.5, margin_min=0.1)


# --- интерфейс --------------------------------------------------------------

@pytest.fixture
def server(config, conn, measured):
    conn.commit()
    yield from serve(config)


@pytest.fixture
def client(server) -> Client:
    handle = Client(server)
    handle.login()
    return handle


def test_page_shows_the_manifest_and_the_sweep(client, conn):
    status, _, payload = client.get("/faces/lab")
    text = payload.decode("utf-8")
    assert status == 200
    assert validation.manifest_hash(conn)[:16] in text
    assert "Развёртка по порогу" in text


def test_page_accepts_a_decision(client, conn):
    status, headers, _ = client.post("/faces/lab/decide", {
        "high": "0.72", "margin": "0.08", "note": "с экрана"})
    assert status == 303, headers
    assert lab.active(conn).similarity_high == pytest.approx(0.72)


@pytest.mark.parametrize("high", ["не число", "nan", "inf", "-inf"])
def test_page_refuses_nonsense_thresholds(client, conn, high):
    """`nan` и `inf` — тоже не числа, хотя `float()` их разбирает.

    NaN-порог сохранялся решением лаборатории, после чего все сравнения с ним
    давали ложь и зоны решений схлопывались в «неизвестно» без единой видимой
    ошибки (FINDINGS, 2026-09-19).
    """
    before = lab.active(conn).similarity_high
    status, _, payload = client.post("/faces/lab/decide", {
        "high": high, "margin": "0.08"})
    assert status == 400
    assert "числа" in payload.decode("utf-8")
    assert lab.active(conn).similarity_high == before
