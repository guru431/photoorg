"""Приёмка этапа 6: обнаружение лиц и распознавание людей.

Проверки плана:

* один и тот же анализ не создаёт повторных лиц или эмбеддингов;
* ручные подтверждения и отрицания переживают пересчёт, в том числе смену
  модели, которая пересоздаёт все строки детекции;
* автоматическая догадка не выдаётся за подтверждённый факт;
* самоподтверждение ограничено: интервал без ручных эталонов остаётся пробелом
  покрытия;
* лица нижнего бина недоступны для пакетного подтверждения при любом сходстве;
* удаление человека уносит его эмбеддинги и вырезки лиц и обезличивает журнал.

Модель здесь не запускается: эмбеддинги задаются синтетическими векторами.
Проверяются правила и хранение, а не ONNX — работа самого конвейера измерена
этапом 5.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from photoorg import db
from photoorg.config import load, writable_dirs

from ..conftest import Client, serve
from photoorg.faces import identity, people as people_mod, runner, suggest, \
    validation
from photoorg.media import cache
from photoorg.review import ReviewError


# --- подготовка каталога ----------------------------------------------------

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
        "VALUES ('\\\\\\\\host\\\\share', 1, '2026-08-03T00:00:00+00:00')")
    connection.commit()
    yield connection
    connection.close()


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
        "status) VALUES ('faces', '0', ?, '2026-08-03T00:00:00+00:00', 'completed')",
        (runner.signature(),))
    return int(cursor.lastrowid)


def unit(values) -> np.ndarray:
    vector = np.asarray(values, dtype=np.float32)
    return (vector / np.linalg.norm(vector)).astype(np.float32)


def person_vector(seed: int, *, noise: float = 0.0, size: int = 16) -> np.ndarray:
    """Устойчивый вектор «человека» плюс управляемое отклонение."""
    base = np.zeros(size, dtype=np.float32)
    base[seed % size] = 1.0
    if noise:
        drift = np.zeros(size, dtype=np.float32)
        drift[(seed + 1) % size] = noise
        base = base + drift
    return unit(base)


def face_payload(ordinal: int, vector: np.ndarray, *, shift: float = 0.0,
                 quality_bin: str = identity.BIN_HIGH,
                 crop: bytes = b"crop") -> dict:
    box = (0.1 + shift + ordinal * 0.2, 0.1 + shift, 0.15, 0.15)
    return {
        "ordinal": ordinal,
        "bbox": box,
        "geom_key": identity.geom_key(*box),
        "landmarks": json.dumps([[0.1, 0.1]] * 5),
        "det_score": 0.9,
        "face_px": 200.0,
        "sharpness": 120.0,
        "frontality": 1.0,
        "quality": 0.9 if quality_bin == identity.BIN_HIGH else 0.2,
        "quality_bin": quality_bin,
        "truncated": 0,
        "vector": vector,
        "crop": crop,
    }


def store_faces(conn, config, media_id: int, payload: list[dict], *,
                run_id: int | None = None) -> list[int]:
    counters, staged = runner.FaceCounters(), []
    crops = cache.face_crops_root(config.storage.cache)
    ids = runner.replace_faces(
        conn, run_id or open_run(conn), media_id, payload, crops_root=crops,
        model_name="test.onnx", model_sha256="0" * 64, counters=counters,
        staged=staged)
    conn.commit()
    runner.publish_crops(conn, crops, staged, counters=counters)
    return ids


@pytest.fixture
def archive(conn, config):
    """Десять кадров: у «Анны» четыре, у «Бориса» четыре, два незнакомца.

    Каждый кадр — своё событие (папка). Проверочная выборка замораживается по
    событиям, и весь человек в одной папке означал бы, что он целиком попадает
    либо в калибровку, либо в проверку.
    """
    faces: dict[str, list[int]] = {"anna": [], "boris": [], "stranger": []}
    run_id = open_run(conn)
    for index in range(4):
        media_id = add_media(conn, f"2020\\anna-{index}\\IMG.jpg",
                             f"2020-05-0{index + 1}T10:00:00")
        faces["anna"] += store_faces(
            conn, config, media_id,
            [face_payload(0, person_vector(1, noise=0.05 * index))], run_id=run_id)
    for index in range(4):
        media_id = add_media(conn, f"2020\\boris-{index}\\IMG.jpg",
                             f"2020-06-0{index + 1}T10:00:00")
        faces["boris"] += store_faces(
            conn, config, media_id,
            [face_payload(0, person_vector(5, noise=0.05 * index))], run_id=run_id)
    for index in range(2):
        media_id = add_media(conn, f"2020\\other-{index}\\IMG.jpg",
                             f"2020-07-0{index + 1}T10:00:00")
        faces["stranger"] += store_faces(
            conn, config, media_id,
            [face_payload(0, person_vector(11 + index))], run_id=run_id)
    # Манифест фиксируется до первой разметки — этого требует раздел 12.4.
    validation.freeze(conn)
    conn.commit()
    return faces


def confirm_all(conn, config, face_ids, person_id, *, source=identity.SOURCE_MANUAL):
    for face_id in face_ids:
        people_mod.confirm(conn, face_id, person_id, source=source,
                           crops_root=cache.face_crops_root(config.storage.cache),
                           keep_crops=True)
    conn.commit()


# --- детекция ---------------------------------------------------------------

def test_repeated_analysis_does_not_duplicate_faces(conn, config):
    media_id = add_media(conn, "2020\\a\\IMG.jpg", "2020-05-01T10:00:00")
    payload = [face_payload(0, person_vector(1)), face_payload(1, person_vector(2))]
    store_faces(conn, config, media_id, payload)
    store_faces(conn, config, media_id, payload)

    assert conn.execute("SELECT COUNT(*) AS n FROM face_detections").fetchone()["n"] == 2
    assert conn.execute("SELECT COUNT(*) AS n FROM face_embeddings").fetchone()["n"] == 2


def test_confirmation_survives_model_change(conn, config):
    """Смена модели пересоздаёт строки детекции — подтверждение обязано выжить."""
    media_id = add_media(conn, "2020\\a\\IMG.jpg", "2020-05-01T10:00:00")
    face_id = store_faces(conn, config, media_id, [face_payload(0, person_vector(1))])[0]
    person_id = people_mod.add_person(conn, "Анна")
    people_mod.confirm(conn, face_id, person_id)
    conn.commit()

    # Новая модель: другой вектор, рамка чуть сместилась.
    new_ids = store_faces(conn, config, media_id,
                          [face_payload(0, person_vector(1, noise=0.4), shift=0.004)])

    row = conn.execute(
        "SELECT person_id, status, face_id FROM face_assignments").fetchone()
    assert row["status"] == "confirmed"
    assert row["person_id"] == person_id
    assert row["face_id"] == new_ids[0]


def test_redetection_relinks_both_candidate_rejections(conn, config):
    media_id = add_media(conn, "2020\\a\\IMG.jpg", "2020-05-01T10:00:00")
    previous = [face_payload(0, person_vector(1))]
    face_id, = store_faces(conn, config, media_id, previous)
    first = people_mod.add_person(conn, "Анна")
    second = people_mod.add_person(conn, "Ирина")
    people_mod.reject(conn, face_id, first)
    people_mod.reject(conn, face_id, second)
    conn.commit()

    current, = store_faces(conn, config, media_id, previous)

    decisions = [tuple(row) for row in conn.execute(
        "SELECT person_id, status, face_id FROM face_assignments ORDER BY person_id")]
    assert decisions == [(first, "rejected", current), (second, "rejected", current)]


def test_corrected_name_replaces_moved_confirmation_and_can_be_undone(conn, config):
    media_id = add_media(conn, "2020\\a\\IMG.jpg", "2020-05-01T10:00:00")
    old_face, = store_faces(conn, config, media_id, [face_payload(0, person_vector(1))])
    first = people_mod.add_person(conn, "Анна")
    second = people_mod.add_person(conn, "Ирина")
    people_mod.confirm(conn, old_face, first)
    conn.commit()
    face, = store_faces(conn, config, media_id, [face_payload(0, person_vector(1), shift=.01)])

    batch, _ = people_mod.confirm_batch(conn, [face], second)
    assert [tuple(row) for row in conn.execute(
        "SELECT person_id, face_id FROM face_assignments WHERE status='confirmed'")] == [(second, face)]

    people_mod.undo_batch(conn, batch)
    assert [tuple(row) for row in conn.execute(
        "SELECT person_id, face_id FROM face_assignments WHERE status='confirmed'")] == [(first, face)]


def test_a_failure_while_choosing_work_closes_the_run(conn, config, monkeypatch):
    """Отказ при выборе очереди закрывает прогон, а не оставляет его «идущим».

    `pending` стоял между коммитом строки прогона и `try`: исключение в нём
    оставляло `running`, который карточка здоровья показывает оборванным этапом,
    а следующий запуск закрывает как `interrupted` — не то, что случилось
    (FINDINGS, 2026-09-26). Тот же дефект в `geo/trackruns.py` закрыт 2026-08-15.
    """
    class Pipeline:
        def __init__(self, *args, **kwargs):
            pass

        def describe(self):
            return {"provider": "CPUExecutionProvider"}

    def refuse(self, **kwargs):
        raise RuntimeError("база недоступна")

    monkeypatch.setattr(runner, "Pipeline", Pipeline)
    monkeypatch.setattr(runner.Detector, "pending", refuse)
    with pytest.raises(RuntimeError):
        runner.detect_faces(config, conn, verify_models=False)

    row = conn.execute("SELECT status, finished_at FROM analysis_runs "
                       "WHERE stage = ?", (runner.STAGE,)).fetchone()
    assert row["status"] == "failed"
    assert row["finished_at"] is not None


def test_an_interrupt_mid_block_commits_nothing_of_the_block(conn, config,
                                                             monkeypatch):
    """Ctrl+C посреди записи блока откатывает блок, а статус прогона пишется.

    Откат в `_store` ловил только `Exception`: KeyboardInterrupt проходил мимо, и
    `finally` в `run` коммитил вместе со статусом половину блока — лица без
    вырезок и job_results (ревью 2026-10-04).
    """
    media_id = add_media(conn, "2020\\a\\IMG.jpg", "2020-05-01T10:00:00")
    conn.commit()
    item = {"id": media_id, "rel_path": "2020\\a\\IMG.jpg"}

    class Pipeline:
        embedder_model = type("Model", (), {"name": "test.onnx", "sha256": "0" * 64})

        def __init__(self, *args, **kwargs):
            pass

        def describe(self):
            return {"provider": "CPUExecutionProvider"}

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "Pipeline", Pipeline)
    monkeypatch.setattr(runner.Detector, "pending", lambda self, **kwargs: [item])
    monkeypatch.setattr(runner.Detector, "_process", lambda self, pool, block: [
        {"item": item, "faces": [face_payload(0, person_vector(1))]}])
    # Лица уже вставлены `replace_faces`, прерывание приходит на отметке задания.
    monkeypatch.setattr(runner, "_mark_job", interrupt)
    with pytest.raises(KeyboardInterrupt):
        runner.detect_faces(config, conn, verify_models=False)

    assert conn.execute("SELECT COUNT(*) AS n FROM face_detections").fetchone()["n"] == 0
    row = conn.execute("SELECT status FROM analysis_runs WHERE stage = ?",
                       (runner.STAGE,)).fetchone()
    assert row["status"] == "interrupted"


def _refuse(*args, **kwargs):
    raise RuntimeError("база недоступна")


def _attrs_run(config, conn, monkeypatch):
    from photoorg.faces import attr_runner

    class Estimator:
        def __init__(self, *args, **kwargs):
            pass

        def describe(self):
            return {"provider": "CPUExecutionProvider"}

    monkeypatch.setattr(attr_runner.models, "load", lambda *args, **kwargs: None)
    monkeypatch.setattr(attr_runner.attrs, "Estimator", Estimator)
    monkeypatch.setattr(attr_runner.AttrAnalyzer, "pending", _refuse)
    attr_runner.estimate_attributes(config, conn)


def _quality_run(config, conn, monkeypatch):
    from photoorg.quality import runner as quality_runner

    monkeypatch.setattr(quality_runner.Analyzer, "pending", _refuse)
    quality_runner.analyze(config, conn)


def _series_run(config, conn, monkeypatch):
    from photoorg.quality import runner as quality_runner

    monkeypatch.setattr(quality_runner, "find_series", _refuse)
    quality_runner.build_series(config, conn)


def _face_quality_run(config, conn, monkeypatch):
    from photoorg.quality import face_runner

    monkeypatch.setattr(face_runner.FaceAnalyzer, "pending", _refuse)
    face_runner.analyze_faces(config, conn)


def _thumbnails_run(config, conn, monkeypatch):
    from photoorg.media import runner as media_runner

    monkeypatch.setattr(media_runner.ThumbnailBuilder, "pending", _refuse)
    media_runner.build(config, conn)


def _geo_extract_run(config, conn, monkeypatch):
    from photoorg.geo import runner as geo_runner

    monkeypatch.setattr(geo_runner, "PENDING_QUERY", "SELECT * FROM нет_такой")
    geo_runner.extract(config, conn)


def _geo_cluster_run(config, conn, monkeypatch):
    from photoorg.geo import runner as geo_runner

    monkeypatch.setattr(geo_runner.reverse, "load", _refuse)
    geo_runner.cluster(config, conn)


def _geo_candidates_run(config, conn, monkeypatch):
    from photoorg.geo import trackruns

    monkeypatch.setattr(trackruns.candidates_mod, "group_frames", _refuse)
    trackruns.build_candidates(config, conn)


@pytest.mark.parametrize("launch", [_attrs_run, _quality_run, _series_run,
                                    _face_quality_run, _thumbnails_run,
                                    _geo_extract_run, _geo_cluster_run,
                                    _geo_candidates_run],
                         ids=["attrs", "quality", "series", "face-quality",
                              "thumbnails", "geo-extract", "geo-cluster",
                              "geo-candidates"])
def test_other_stages_close_the_run_when_choosing_work_fails(conn, config,
                                                              monkeypatch, launch):
    """Тот же порядок, что у детекции, был ещё в восьми этапах (FINDINGS, 2026-09-26).

    Выбор очереди стоял между коммитом строки прогона и `try`, и отказ в нём
    оставлял прогон `running`.
    """
    with pytest.raises((RuntimeError, sqlite3.OperationalError)):
        launch(config, conn, monkeypatch)

    row = conn.execute("SELECT status, finished_at FROM analysis_runs "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    assert row["status"] == "failed"
    assert row["finished_at"] is not None


def test_orphaned_label_is_kept_and_counted(conn, config):
    media_id = add_media(conn, "2020\\a\\IMG.jpg", "2020-05-01T10:00:00")
    face_id = store_faces(conn, config, media_id, [face_payload(0, person_vector(1))])[0]
    person_id = people_mod.add_person(conn, "Анна")
    people_mod.confirm(conn, face_id, person_id)
    conn.commit()

    counters = runner.FaceCounters()
    runner.replace_faces(conn, open_run(conn), media_id, [],
                         crops_root=cache.face_crops_root(config.storage.cache),
                         model_name="test.onnx", model_sha256="0" * 64,
                         counters=counters, staged=[])
    conn.commit()

    row = conn.execute("SELECT status, face_id FROM face_assignments").fetchone()
    assert row["status"] == "confirmed" and row["face_id"] is None
    assert counters.orphaned == 1


@pytest.mark.parametrize("shift", [0.0, 0.004])
def test_orphaned_label_reattaches_when_the_frame_returns(conn, config, shift):
    """Осиротение обратимо: прогон N+1 с той же рамкой возвращает метку.

    Метка, оставшаяся без привязки, отбрасывалась перед relink по признаку
    `bbox_x IS NULL` — то есть ровно за то, что она осиротела. Проверяются оба
    прохода: точное совпадение ключа (`shift = 0`) и сопоставление по IoU, где
    рамку приходится восстанавливать из ключа.
    """
    media_id = add_media(conn, "2020\\a\\IMG.jpg", "2020-05-01T10:00:00")
    face_id = store_faces(conn, config, media_id, [face_payload(0, person_vector(1))])[0]
    person_id = people_mod.add_person(conn, "Анна")
    people_mod.confirm(conn, face_id, person_id)
    conn.commit()

    store_faces(conn, config, media_id, [])
    assert conn.execute(
        "SELECT face_id FROM face_assignments").fetchone()["face_id"] is None

    new_ids = store_faces(conn, config, media_id,
                          [face_payload(0, person_vector(1, noise=0.4), shift=shift)])

    row = conn.execute(
        "SELECT person_id, status, face_id FROM face_assignments").fetchone()
    assert row["face_id"] == new_ids[0]
    assert row["status"] == "confirmed" and row["person_id"] == person_id


def test_a_missing_crop_is_counted_and_written_to_the_error_log(conn, config):
    """Пропавшая вырезка не должна выглядеть как след работы человека.

    Пустой результат `crop_bytes` оставлял `crop_key = NULL` молча, и в очереди
    проверки лицо выглядело так, будто вырезку удалили после подтверждения,
    которого не было.
    """
    media_id = add_media(conn, "2020\\a\\IMG.jpg", "2020-05-01T10:00:00")
    counters = runner.FaceCounters()
    runner.replace_faces(
        conn, open_run(conn), media_id,
        [face_payload(0, person_vector(1), crop=b"")],
        crops_root=cache.face_crops_root(config.storage.cache),
        model_name="test.onnx", model_sha256="0" * 64, counters=counters,
        staged=[], rel_path="2020\\a\\IMG.jpg")
    conn.commit()

    assert (counters.crops, counters.crops_missing) == (0, 1)
    row = conn.execute("SELECT stage, transient, resolved_at FROM file_errors").fetchone()
    assert row["stage"] == runner.CROP_STAGE
    # Временная: повтор на тех же файлах даёт нормальные вырезки, и запирать
    # лицо в постоянных ошибках из-за неустановленной причины нельзя.
    assert row["transient"] == 1 and row["resolved_at"] is None


def test_crop_backfill_skips_faces_a_human_already_decided(conn, config, archive_dir):
    """Достройка восстанавливает потерянное и не воскрешает удалённое.

    Вырезка подтверждённого лица удалена намеренно (раздел 2.5 плана), и
    команда, не различающая «пропала» и «стёрта по решению», вернула бы
    биометрию, которую человек велел уничтожить.
    """
    from PIL import Image

    rel_path = "2020\\Поездка (лето) & дача\\IMG.jpg"
    frame = Image.effect_noise((640, 480), 32).convert("RGB")
    frame.save(archive_dir / "2020" / "Поездка (лето) & дача" / "IMG.jpg", "JPEG")

    media_id = add_media(conn, rel_path, "2020-05-01T10:00:00")
    ids = store_faces(conn, config, media_id,
                      [face_payload(0, person_vector(1), crop=b""),
                       face_payload(1, person_vector(2), crop=b"")])
    person_id = people_mod.add_person(conn, "Анна")
    people_mod.confirm(conn, ids[0], person_id,
                       crops_root=cache.face_crops_root(config.storage.cache))
    conn.commit()

    counters = runner.backfill_crops(config, conn)

    assert (counters.faces, counters.media, counters.restored) == (1, 1, 0 + 1)
    keys = {row["id"]: row["crop_key"] for row in conn.execute(
        "SELECT id, crop_key FROM face_detections")}
    assert keys[ids[0]] is None, "решённое лицо вырезку обратно не получает"
    assert keys[ids[1]] is not None


def test_crop_backfill_returns_the_crop_of_a_rejected_face(conn, config, archive_dir):
    """Отказ «это не он» вырезку не стирает — и достройка её возвращает.

    Детекция пишет вырезку всякому неподтверждённому лицу, а достройка брала
    только лица вовсе без решения: отклонённому лицу потерянная вырезка не
    возвращалась, хотя повторная детекция её дала бы (ревью 2026-10-26).
    """
    from PIL import Image

    rel_path = "2020\\Поездка (лето) & дача\\IMG.jpg"
    Image.effect_noise((640, 480), 32).convert("RGB").save(
        archive_dir / "2020" / "Поездка (лето) & дача" / "IMG.jpg", "JPEG")
    media_id = add_media(conn, rel_path, "2020-05-01T10:00:00")
    face_id = store_faces(conn, config, media_id,
                          [face_payload(0, person_vector(1), crop=b"")])[0]
    people_mod.reject(conn, face_id, people_mod.add_person(conn, "Анна"))
    conn.commit()

    counters = runner.backfill_crops(config, conn)

    assert counters.restored == 1
    assert conn.execute("SELECT crop_key FROM face_detections WHERE id = ?",
                        (face_id,)).fetchone()["crop_key"] is not None


def test_crop_backfill_leaves_no_bytes_without_a_reference(
        conn, config, archive_dir, monkeypatch):
    """Отказ записи второй вырезки не оставляет первую на диске без ссылки.

    Достройка писала файл внутри BEGIN IMMEDIATE: исключение на следующем лице
    того же кадра откатывало уже проставленный `crop_key`, а байты оставались.
    Подтверди человек такое лицо — удалять было бы нечего, ключ пуст, и копия
    биометрии жила бы без единой ссылки на неё (FINDINGS, 2026-09-26).
    """
    from PIL import Image

    rel_path = "2020\\Поездка (лето) & дача\\IMG.jpg"
    Image.effect_noise((640, 480), 32).convert("RGB").save(
        archive_dir / "2020" / "Поездка (лето) & дача" / "IMG.jpg", "JPEG")
    media_id = add_media(conn, rel_path, "2020-05-01T10:00:00")
    ids = store_faces(conn, config, media_id,
                      [face_payload(0, person_vector(1), crop=b""),
                       face_payload(1, person_vector(2), crop=b"")])

    crops = cache.face_crops_root(config.storage.cache)
    landed = cache.face_crop_key(media_id, 0, runner.CROP_VERSION)
    refused = cache.face_crop_key(media_id, 1, runner.CROP_VERSION)
    real_write = cache.write

    def write(root, key, data):
        if key == refused:
            raise PermissionError("нет доступа")
        return real_write(root, key, data)

    monkeypatch.setattr(cache, "write", write)
    counters = runner.backfill_crops(config, conn)

    keys = {row["id"]: row["crop_key"] for row in conn.execute(
        "SELECT id, crop_key FROM face_detections")}
    assert cache.exists(crops, landed)
    assert keys[ids[0]] == landed, "файл лёг на диск — ключ обязан быть в базе"
    assert keys[ids[1]] is None and not cache.exists(crops, refused)
    assert (counters.restored, counters.errors) == (1, 1)
    # Отказ записи остаётся открытой ошибкой: закрытие по первой вырезке не
    # должно гасить свежую строку о второй.
    open_errors = [row["message"] for row in conn.execute(
        "SELECT message FROM file_errors WHERE stage = ? AND resolved_at IS NULL",
        (runner.CROP_STAGE,))]
    assert len(open_errors) == 1 and "не записана" in open_errors[0]


def _confirming_write(conn, face_id: int, person_id: int, crops):
    """`cache.write`, во время которого человек подтверждает лицо в вебе."""
    real_write = cache.write

    def write(root, key, data):
        people_mod.confirm(conn, face_id, person_id, crops_root=crops)
        conn.commit()
        return real_write(root, key, data)

    return write


def test_a_face_confirmed_while_its_crop_is_published_gets_no_crop(
        conn, config, monkeypatch):
    """Подтверждение между выбором и записью ключа не оставляет вырезку.

    Условие `crop_key IS NULL` этого не ловило: подтверждение лица без вырезки
    ничего не пишет, ключ остаётся пустым, и публикация проставляла его уже
    подтверждённому лицу — копия биометрии, которую раздел 2.5 велит не хранить
    (FINDINGS, 2026-09-26).
    """
    crops = cache.face_crops_root(config.storage.cache)
    media_id = add_media(conn, "2020\\a\\IMG.jpg", "2020-05-01T10:00:00")
    person_id = people_mod.add_person(conn, "Анна")
    counters, staged = runner.FaceCounters(), []
    face_id = runner.replace_faces(
        conn, open_run(conn), media_id, [face_payload(0, person_vector(1))],
        crops_root=crops, model_name="test.onnx", model_sha256="0" * 64,
        counters=counters, staged=staged)[0]
    conn.commit()

    monkeypatch.setattr(cache, "write",
                        _confirming_write(conn, face_id, person_id, crops))
    assert runner.publish_crops(conn, crops, staged, counters=counters) == 0
    monkeypatch.undo()
    cache.sweep_deletions(conn, config.storage.cache)

    assert conn.execute("SELECT crop_key FROM face_detections WHERE id = ?",
                        (face_id,)).fetchone()["crop_key"] is None
    assert not cache.exists(crops, staged[0][1])


def test_a_face_confirmed_while_its_crop_is_backfilled_gets_no_crop(
        conn, config, archive_dir, monkeypatch):
    """То же у достройки, где окно — весь проход: очередь читается в начале."""
    from PIL import Image

    rel_path = "2020\\Поездка (лето) & дача\\IMG.jpg"
    Image.effect_noise((640, 480), 32).convert("RGB").save(
        archive_dir / "2020" / "Поездка (лето) & дача" / "IMG.jpg", "JPEG")
    media_id = add_media(conn, rel_path, "2020-05-01T10:00:00")
    face_id = store_faces(conn, config, media_id,
                          [face_payload(0, person_vector(1), crop=b"")])[0]
    person_id = people_mod.add_person(conn, "Анна")
    conn.commit()
    crops = cache.face_crops_root(config.storage.cache)

    monkeypatch.setattr(cache, "write",
                        _confirming_write(conn, face_id, person_id, crops))
    counters = runner.backfill_crops(config, conn)

    assert conn.execute("SELECT crop_key FROM face_detections WHERE id = ?",
                        (face_id,)).fetchone()["crop_key"] is None
    key = cache.face_crop_key(media_id, 0, runner.CROP_VERSION)
    assert not cache.exists(crops, key)
    assert counters.restored == 0


def test_confirmation_queues_the_deletion_until_it_actually_happens(
        conn, config, archive, monkeypatch):
    """Отказ удаления оставляет задачу, а не безымянную биометрию на диске.

    Подтверждение коммитит `crop_key = NULL`, и после этого прежний ключ не
    знает уже никто: отказ доступа или гибель процесса означали вырезку,
    удалить которую некому и нечем (FINDINGS, 2026-08-12).
    """
    crops = cache.face_crops_root(config.storage.cache)
    person_id = people_mod.add_person(conn, "Анна")
    face_id = archive["anna"][0]
    key = conn.execute("SELECT crop_key FROM face_detections WHERE id = ?",
                       (face_id,)).fetchone()["crop_key"]

    people_mod.confirm(conn, face_id, person_id, crops_root=crops)
    conn.commit()

    assert cache.pending_deletions(conn) == 1
    assert cache.exists(crops, key), "файл удаляется после коммита, а не в нём"

    def refuse(*args, **kwargs):
        raise PermissionError("нет доступа")

    monkeypatch.setattr(cache, "remove", refuse)
    assert cache.sweep_deletions(conn, config.storage.cache)["failed"] == 1
    assert cache.pending_deletions(conn) == 1, "неудача не теряется"

    monkeypatch.undo()
    assert cache.sweep_deletions(conn, config.storage.cache)["done"] == 1
    assert cache.pending_deletions(conn) == 0
    assert not cache.exists(crops, key)


def test_the_queue_is_not_closed_while_the_containers_are_unreachable(
        conn, config, archive):
    """Строка очереди не закрывается, пока хранилище контейнеров не подключено.

    `kind_of` отвечает `None` и когда вид не упаковывается, и когда `attach`
    вернул `None`: веб запущен до первого `cache pack build`, а упаковали уже
    после. Контейнерный шаг тогда молча пропускался, строка удалялась — и
    вырезка оставалась достижимой в контейнере без единой задачи на её
    удаление (FINDINGS, 2026-08-30).
    """
    from photoorg.media import packstore  # noqa: PLC0415 — только этому тесту

    crops = cache.face_crops_root(config.storage.cache)
    person_id = people_mod.add_person(conn, "Анна")
    face_id = archive["anna"][0]
    people_mod.confirm(conn, face_id, person_id, crops_root=crops)
    conn.commit()

    # Контейнеры на шаре появились, а хранилище к процессу не подключено.
    packs = packstore.packs_root(config.storage.cache)
    packs.mkdir(parents=True, exist_ok=True)
    (packs / "face-crops-0001.pack").write_bytes(b"\x00" * 16)
    cache.set_store(None)

    assert cache.sweep_deletions(conn, config.storage.cache)["failed"] == 1
    assert cache.pending_deletions(conn) == 1, "задача на удаление уничтожена"


def test_a_confirmed_face_does_not_get_its_crop_back_after_redetection(
        conn, config, archive):
    """Пересчёт лиц не возвращает вырезку, которую человек велел стереть.

    `relink` возвращает подтверждение той же рамке, а публикация вырезки шла
    безусловно: биометрическая копия появлялась снова без единого нового
    решения человека (FINDINGS, 2026-08-12).
    """
    crops = cache.face_crops_root(config.storage.cache)
    person_id = people_mod.add_person(conn, "Анна")
    face_id = archive["anna"][0]
    media_id = conn.execute("SELECT media_id FROM face_detections WHERE id = ?",
                            (face_id,)).fetchone()["media_id"]
    people_mod.confirm(conn, face_id, person_id, crops_root=crops)
    conn.commit()
    cache.sweep_deletions(conn, config.storage.cache)

    counters, staged = runner.FaceCounters(), []
    runner.replace_faces(conn, open_run(conn), media_id,
                         [face_payload(0, person_vector(1))],
                         crops_root=crops, model_name="test.onnx",
                         model_sha256="0" * 64, counters=counters, staged=staged)
    conn.commit()
    runner.publish_crops(conn, crops, staged, counters=counters)
    cache.sweep_deletions(conn, config.storage.cache)

    row = conn.execute(
        "SELECT d.crop_key, a.status FROM face_detections d "
        "JOIN face_assignments a ON a.face_id = d.id "
        "WHERE d.media_id = ?", (media_id,)).fetchone()
    assert row["status"] == "confirmed"
    assert row["crop_key"] is None
    assert not any(cache.exists(crops, key) for _, key, _ in staged)


# --- прототипы и предложения ------------------------------------------------

def test_interval_without_manual_references_stays_a_gap(conn, config, archive):
    person_id = people_mod.add_person(conn, "Анна")
    confirm_all(conn, config, archive["anna"], person_id,
                source=identity.SOURCE_BATCH)

    counters = suggest.SuggestCounters()
    suggest.rebuild_prototypes(conn, open_run(conn), counters)
    conn.commit()

    assert counters.prototypes == 0
    assert [item["person_id"] for item in suggest.coverage_gaps(conn)] == [person_id]


def test_vouched_confirmations_become_references_and_unblock_suggestions(
        conn, config, archive):
    """Прямое решение человека открывает пакетным подтверждениям путь в эталоны.

    Разметка кластерами не даёт ни одного прототипа по устройству: такие
    подтверждения считаются догадками системы. При 1 400 сделанных подтверждений
    это означало 0 прототипов и 0 предложений — ручной труд не окупался вовсе
    (IDEAS, 2026-08-30). Флаг ставится командой `photoorg person prototype`.
    """
    person_id = people_mod.add_person(conn, "Анна")
    confirm_all(conn, config, archive["anna"], person_id,
                source=identity.SOURCE_BATCH)
    conn.execute("UPDATE people SET prototypes_from_confirmed = 1 WHERE id = ?",
                 (person_id,))

    counters = suggest.SuggestCounters()
    suggest.rebuild_prototypes(conn, open_run(conn), counters)
    conn.commit()

    assert counters.prototypes > 0
    assert suggest.coverage_gaps(conn) == []


def test_a_face_unlike_the_group_does_not_become_a_reference(conn, config, archive):
    """Чужое лицо, попавшее в названный кластер, эталоном не становится.

    Иначе одна ошибка человека, назвавшего сетку целиком, расходится по всему
    архиву именем этого человека.
    """
    person_id = people_mod.add_person(conn, "Анна")
    confirm_all(conn, config, archive["anna"], person_id,
                source=identity.SOURCE_BATCH)
    # Лицо постороннего, ошибочно попавшее в тот же кластер и получившее имя.
    intruder = archive["stranger"][0]
    people_mod.confirm(conn, intruder, person_id, source=identity.SOURCE_BATCH)
    conn.execute("UPDATE people SET prototypes_from_confirmed = 1 WHERE id = ?",
                 (person_id,))

    counters = suggest.SuggestCounters()
    suggest.rebuild_prototypes(conn, open_run(conn), counters)
    conn.commit()

    chosen = {row["face_id"] for row in conn.execute(
        "SELECT face_id FROM person_prototypes")}
    assert chosen, "эталоны не построены вовсе"
    assert intruder not in chosen


def test_similar_face_reaches_batch_zone_and_stranger_does_not(conn, config, archive):
    anna = people_mod.add_person(conn, "Анна")
    boris = people_mod.add_person(conn, "Борис")
    confirm_all(conn, config, archive["anna"][:3], anna)
    confirm_all(conn, config, archive["boris"][:3], boris)

    result = suggest.run(config, conn)
    # У каждого человека есть прототипы, но кадры проверочной выборки в них не
    # попадают: манифест откладывает по одному событию каждого из двоих.
    assert result.counters.prototypes >= 4
    held = {row["face_id"] for row in conn.execute(
        "SELECT face_id FROM face_assignments WHERE validation_hold = 1")}
    used = {row["face_id"] for row in conn.execute(
        "SELECT face_id FROM person_prototypes")}
    assert held and not (held & used)

    row = conn.execute(
        "SELECT person_id, zone FROM face_suggestions WHERE face_id = ?",
        (archive["anna"][3],)).fetchone()
    assert row["person_id"] == anna
    assert row["zone"] == identity.ZONE_BATCH

    stranger = conn.execute(
        "SELECT zone FROM face_suggestions WHERE face_id = ?",
        (archive["stranger"][0],)).fetchone()
    assert stranger["zone"] == identity.ZONE_UNKNOWN


def test_low_quality_face_is_never_offered_for_batch(conn, config, archive):
    anna = people_mod.add_person(conn, "Анна")
    confirm_all(conn, config, archive["anna"][:3], anna)

    media_id = add_media(conn, "2020\\anna\\SMALL.jpg", "2020-05-09T10:00:00")
    face_id = store_faces(conn, config, media_id,
                          [face_payload(0, person_vector(1),
                                        quality_bin=identity.BIN_LOW)])[0]
    suggest.run(config, conn)

    row = conn.execute("SELECT zone, person_id FROM face_suggestions WHERE face_id = ?",
                       (face_id,)).fetchone()
    assert row["person_id"] == anna
    assert row["zone"] == identity.ZONE_SUGGESTED


def test_rejection_suppresses_only_that_person(conn, config, archive):
    anna = people_mod.add_person(conn, "Анна")
    boris = people_mod.add_person(conn, "Борис")
    confirm_all(conn, config, archive["anna"][:3], anna)
    confirm_all(conn, config, archive["boris"][:3], boris)

    people_mod.reject(conn, archive["anna"][3], anna)
    conn.commit()
    suggest.run(config, conn)

    row = conn.execute("SELECT person_id FROM face_suggestions WHERE face_id = ?",
                       (archive["anna"][3],)).fetchone()
    assert row["person_id"] != anna


def test_not_in_directory_suppresses_everything_and_becomes_a_distractor(
        conn, config, archive):
    anna = people_mod.add_person(conn, "Анна")
    confirm_all(conn, config, archive["anna"][:3], anna)
    people_mod.mark_not_in_directory(conn, archive["stranger"][0])
    conn.commit()

    suggest.run(config, conn)
    assert conn.execute("SELECT COUNT(*) AS n FROM face_suggestions WHERE face_id = ?",
                        (archive["stranger"][0],)).fetchone()["n"] == 0

    data = suggest.validate(conn)
    assert data["distractors"] == 1


def test_confirmation_removes_a_previous_not_in_directory_mark(conn, config, archive):
    anna = people_mod.add_person(conn, "Анна")
    face_id = archive["anna"][0]
    people_mod.mark_not_in_directory(conn, face_id)
    people_mod.confirm(conn, face_id, anna)
    conn.commit()

    rows = [dict(row) for row in conn.execute(
        "SELECT status, person_id FROM face_assignments WHERE face_id = ?", (face_id,))]
    assert rows == [{"status": "confirmed", "person_id": anna}]
    # Снятое решение не исчезает бесследно: журнал помнит, что оно было заменено.
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM audit_log WHERE action = 'face-decision-replaced'"
    ).fetchone()["n"] == 1


def test_batch_confirmation_shares_one_identifier_and_is_undoable(conn, config, archive):
    anna = people_mod.add_person(conn, "Анна")
    confirm_all(conn, config, archive["anna"][:2], anna)
    suggest.run(config, conn)

    batch_id, count = people_mod.confirm_batch(conn, archive["anna"][2:], anna)
    conn.commit()
    assert count == 2
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM face_assignments WHERE batch_id = ?",
        (batch_id,)).fetchone()["n"] == 2

    assert people_mod.undo_batch(conn, batch_id) == 2
    conn.commit()
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM face_assignments WHERE status = 'confirmed'"
    ).fetchone()["n"] == 2


def decisions(conn, face_id: int) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT status, person_id FROM face_assignments WHERE face_id = ? "
        "ORDER BY person_key", (face_id,))]


def test_undo_restores_a_confirmation_the_batch_replaced(conn, config, archive):
    """Пакет, перекрывший ручное решение, обязан вернуть его при отмене.

    Иначе отмена оставляла лицо вообще без решения — терялась ручная разметка.
    """
    anna = people_mod.add_person(conn, "Анна")
    boris = people_mod.add_person(conn, "Борис")
    face_id = archive["anna"][0]
    people_mod.confirm(conn, face_id, boris,
                       crops_root=cache.face_crops_root(config.storage.cache),
                       keep_crops=True)
    conn.commit()

    batch_id, _ = people_mod.confirm_batch(conn, [face_id], anna, keep_crops=True)
    conn.commit()
    assert decisions(conn, face_id) == [{"status": "confirmed", "person_id": anna}]

    people_mod.undo_batch(conn, batch_id)
    conn.commit()
    assert decisions(conn, face_id) == [{"status": "confirmed", "person_id": boris}]


def test_undo_restores_a_not_in_directory_mark(conn, config, archive):
    anna = people_mod.add_person(conn, "Анна")
    face_id = archive["stranger"][0]
    people_mod.mark_not_in_directory(conn, face_id)
    conn.commit()

    batch_id, _ = people_mod.confirm_batch(conn, [face_id], anna, keep_crops=True)
    conn.commit()
    people_mod.undo_batch(conn, batch_id)
    conn.commit()
    assert decisions(conn, face_id) == [{"status": "not-in-directory",
                                         "person_id": None}]


def test_undo_restores_a_rejection_for_the_same_person(conn, config, archive):
    """`rejected` по тому же человеку — та же строка: пакет её переписывает."""
    anna = people_mod.add_person(conn, "Анна")
    face_id = archive["anna"][0]
    people_mod.reject(conn, face_id, anna)
    conn.commit()

    batch_id, _ = people_mod.confirm_batch(conn, [face_id], anna, keep_crops=True)
    conn.commit()
    assert decisions(conn, face_id) == [{"status": "confirmed", "person_id": anna}]

    people_mod.undo_batch(conn, batch_id)
    conn.commit()
    assert decisions(conn, face_id) == [{"status": "rejected", "person_id": anna}]


def test_undo_of_a_mixed_batch_restores_every_kind(conn, config, archive):
    anna = people_mod.add_person(conn, "Анна")
    boris = people_mod.add_person(conn, "Борис")
    replaced, marked, fresh = archive["anna"][0], archive["anna"][1], archive["anna"][2]
    people_mod.confirm(conn, replaced, boris,
                       crops_root=cache.face_crops_root(config.storage.cache),
                       keep_crops=True)
    people_mod.mark_not_in_directory(conn, marked)
    conn.commit()

    batch_id, count = people_mod.confirm_batch(conn, [replaced, marked, fresh], anna,
                                               keep_crops=True)
    conn.commit()
    assert count == 3

    people_mod.undo_batch(conn, batch_id)
    conn.commit()
    assert decisions(conn, replaced) == [{"status": "confirmed", "person_id": boris}]
    assert decisions(conn, marked) == [{"status": "not-in-directory",
                                        "person_id": None}]
    assert decisions(conn, fresh) == []


def test_undo_is_refused_after_a_later_manual_change(conn, config, archive):
    """Частичная отмена опаснее отказа: она вернула бы часть прежних решений и
    молча оставила поверх них более поздние."""
    anna = people_mod.add_person(conn, "Анна")
    boris = people_mod.add_person(conn, "Борис")
    first, second = archive["anna"][0], archive["anna"][1]
    batch_id, _ = people_mod.confirm_batch(conn, [first, second], anna,
                                           keep_crops=True)
    conn.commit()

    people_mod.confirm(conn, second, boris,
                       crops_root=cache.face_crops_root(config.storage.cache),
                       keep_crops=True)
    conn.commit()

    with pytest.raises(ReviewError, match="изменяли после него"):
        people_mod.undo_batch(conn, batch_id)
    # Ничего не тронуто: первое решение пакета осталось на месте.
    assert decisions(conn, first) == [{"status": "confirmed", "person_id": anna}]


def test_holdout_faces_do_not_become_prototypes(conn, config, archive):
    anna = people_mod.add_person(conn, "Анна")
    confirm_all(conn, config, archive["anna"], anna)
    suggest.run(config, conn)

    held = {row["face_id"] for row in conn.execute(
        "SELECT face_id FROM face_assignments WHERE validation_hold = 1")}
    used = {row["face_id"] for row in conn.execute(
        "SELECT face_id FROM person_prototypes")}
    assert not (held & used)


# --- пороги -----------------------------------------------------------------

def test_personal_threshold_requires_enough_measurements(conn, config, archive):
    anna = people_mod.add_person(conn, "Анна")
    confirm_all(conn, config, archive["anna"], anna)
    with pytest.raises(ReviewError, match="проверенных решений"):
        people_mod.set_threshold_delta(conn, anna, 0.05)


# --- удаление ---------------------------------------------------------------

def test_forget_purges_biometrics_and_anonymises_the_journal(conn, config, archive):
    crops = cache.face_crops_root(config.storage.cache)
    anna = people_mod.add_person(conn, "Анна")
    confirm_all(conn, config, archive["anna"], anna)
    keys = [row["crop_key"] for row in conn.execute(
        "SELECT crop_key FROM face_detections WHERE id IN "
        f"({','.join('?' * len(archive['anna']))})", archive["anna"])]
    assert all(cache.exists(crops, key) for key in keys)

    # Оценка возраста и пола — производное от биометрии этого человека: она
    # обязана уйти вместе с ней, хотя каскад по face_detections сюда не доходит.
    conn.execute("INSERT INTO analysis_runs (stage, app_version, started_at, status) "
                 "VALUES ('faces-attrs', '0', '2026-08-07T00:00:00+00:00', 'completed')")
    run_id = int(conn.execute("SELECT MAX(id) AS id FROM analysis_runs").fetchone()["id"])
    for face_id in archive["anna"]:
        conn.execute(
            "INSERT INTO face_attributes (face_id, analysis_run_id, gender, "
            "gender_score, age, face_px, analysis_side, updated_at) "
            "VALUES (?,?,'female',0.9,34.0,200.0,2560,'2026-08-07T00:00:00+00:00')",
            (face_id, run_id))
    conn.commit()

    result = people_mod.forget(conn, anna, purge=True, crops_root=crops)
    conn.commit()

    assert result.embeddings == len(archive["anna"])
    assert result.crops == len(archive["anna"])
    assert result.attributes == len(archive["anna"])
    assert conn.execute("SELECT COUNT(*) AS n FROM face_attributes").fetchone()["n"] == 0
    assert not any(cache.exists(crops, key) for key in keys)
    assert conn.execute("SELECT COUNT(*) AS n FROM face_assignments").fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) AS n FROM person_prototypes").fetchone()["n"] == 0
    # В журнале не осталось ни имени, ни псевдонима удалённого человека.
    values = [row["new_value"] for row in conn.execute(
        "SELECT new_value FROM audit_log WHERE object_type = 'person'")]
    assert all(value is None for value in values)
    assert result.external


def test_age_bias_is_the_true_median_of_an_even_sample(conn, config, archive):
    """«Медианный сдвиг» на чётном числе лиц — середина двух центральных.

    `errors[len // 2]` брал верхний из них: на двух лицах с ошибками −2 и +4
    отчёт печатал «+4.0», то есть худшее из двух, а не медиану
    (FINDINGS, 2026-09-26).
    """
    from photoorg.faces import attr_runner  # noqa: PLC0415 — только этому тесту

    anna = people_mod.add_person(conn, "Анна", birth_year=1990)
    confirm_all(conn, config, archive["anna"][:2], anna)
    conn.execute("INSERT INTO analysis_runs (stage, app_version, started_at, status) "
                 "VALUES ('faces-attrs', '0', '2026-08-07T00:00:00+00:00', 'completed')")
    run_id = int(conn.execute("SELECT MAX(id) AS id FROM analysis_runs").fetchone()["id"])
    # Кадры 2020 года, человек 1990-го: настоящий возраст 30.
    for face_id, age in zip(archive["anna"][:2], (28.0, 34.0)):
        conn.execute(
            "INSERT INTO face_attributes (face_id, analysis_run_id, gender, "
            "gender_score, age, face_px, analysis_side, updated_at) "
            "VALUES (?,?,'female',0.9,?,200.0,2560,'2026-08-07T00:00:00+00:00')",
            (face_id, run_id, age))
    conn.commit()

    measured = attr_runner.accuracy(conn)

    assert measured["samples"] == 2
    assert measured["bias"] == pytest.approx(1.0)


def test_forget_lists_artefacts_it_cannot_reach(conn, config, archive):
    anna = people_mod.add_person(conn, "Анна")
    confirm_all(conn, config, archive["anna"][:1], anna)
    result = people_mod.forget(conn, anna, purge=True,
                               crops_root=cache.face_crops_root(config.storage.cache))
    assert any("backup" in item or "reports" in item or "exports" in item
               for item in result.external)


# --- отчёт ------------------------------------------------------------------

def test_report_states_that_far_is_not_measured_without_distractors(
        conn, config, archive):
    anna = people_mod.add_person(conn, "Анна")
    confirm_all(conn, config, archive["anna"], anna)
    result = suggest.run(config, conn)
    path = suggest.write_report(config, conn, result)

    text = path.read_text(encoding="utf-8")
    assert "FAR не оценивается вообще" in text
    assert "Анна" not in text          # в отчёт идут только псевдонимы
    assert "P01" in text


def test_report_refuses_automatic_confirmation_without_measurements(
        conn, config, archive):
    anna = people_mod.add_person(conn, "Анна")
    confirm_all(conn, config, archive["anna"], anna)
    result = suggest.run(config, conn)
    text = suggest.write_report(config, conn, result).read_text(encoding="utf-8")
    assert "**Не разрешено.**" in text


# --- интерфейс --------------------------------------------------------------

@pytest.fixture
def client(config, conn, archive):
    conn.commit()
    for server in serve(config):
        session = Client(server, face_conn=conn)
        session.login()
        yield session


def test_people_and_queue_pages_open(client, conn, archive):
    status, _, payload = client.get("/people")
    assert status == 200
    assert "В справочнике никого нет".encode() in payload

    status, _, payload = client.get("/faces/queue")
    assert status == 200
    assert "Очередь лиц".encode() in payload


def test_person_can_be_added_and_face_confirmed_through_the_interface(
        client, conn, config, archive):
    status, _, _ = client.post("/people/add", {"name": "Анна", "birth_year": "1985"})
    assert status == 303

    person_id = conn.execute("SELECT id FROM people").fetchone()["id"]
    status, _, _ = client.post("/face/label", {"face": str(archive["anna"][0]),
                                               "person": str(person_id),
                                               "action": "confirm"})
    assert status == 303
    row = conn.execute("SELECT person_id, status, source FROM face_assignments"
                       ).fetchone()
    assert (row["person_id"], row["status"]) == (person_id, "confirmed")

    status, _, payload = client.get(f"/person/{person_id}")
    assert status == 200
    assert "Пробелы покрытия".encode() in payload or "Эталонов нет".encode() in payload


def test_a_rejected_batch_does_not_destroy_a_crop(client, conn, config, archive):
    """Откат транзакции обязан оставлять вырезку на диске.

    `confirm` удалял её до конца транзакции: отказ на втором лице пакета
    откатывал первое, но байтов уже не было, а `faces crops` их не достраивает —
    очередь достройки берёт только `crop_key IS NULL`. Список лиц в
    `/faces/confirm-batch` ни с чем не сверяется, поэтому пакет «существующее
    лицо плюс несуществующее» доступен любому.
    """
    person_id = people_mod.add_person(conn, "Анна")
    conn.commit()
    face_id = archive["anna"][0]
    crop_key = conn.execute("SELECT crop_key FROM face_detections WHERE id = ?",
                            (face_id,)).fetchone()["crop_key"]
    crops_root = cache.face_crops_root(config.storage.cache)
    assert cache.exists(crops_root, crop_key)

    status, _, _ = client.post("/faces/confirm-batch",
                               {"person": str(person_id),
                                "face": [str(face_id), "999999"]})
    assert status >= 400

    assert conn.execute("SELECT COUNT(*) AS n FROM face_assignments"
                        ).fetchone()["n"] == 0
    assert conn.execute("SELECT crop_key FROM face_detections WHERE id = ?",
                        (face_id,)).fetchone()["crop_key"] == crop_key
    assert cache.exists(crops_root, crop_key)


def test_person_page_links_to_his_photos_and_years(client, conn, config, archive):
    """Страница человека была верстаком разметки без единой ссылки на снимки.

    Кадры «Анны» лежат в 2020 году, поэтому распределение по годам обязано
    назвать его и дать ссылку на галерею именно с этим фильтром — по
    идентификатору, а не по имени.
    """
    person_id = people_mod.add_person(conn, "Анна")
    confirm_all(conn, config, archive["anna"], person_id)

    status, _, payload = client.get(f"/person/{person_id}")
    assert status == 200
    text = payload.decode("utf-8")
    assert f"/gallery?person={person_id}" in text
    assert f"/gallery?person={person_id}&amp;year=2020" in text
    assert ">2020</a>&nbsp;(4)" in text
    assert "person=Анна" not in text        # имя человека в адрес не уходит


def test_media_card_separates_confirmed_name_from_a_guess(client, conn, config,
                                                          archive):
    person_id = people_mod.add_person(conn, "Анна")
    confirm_all(conn, config, archive["anna"][:3], person_id)
    suggest.run(config, conn)

    media_id = conn.execute("SELECT media_id FROM face_detections WHERE id = ?",
                            (archive["anna"][3],)).fetchone()["media_id"]
    status, _, payload = client.get(f"/media/{media_id}")
    assert status == 200
    text = payload.decode("utf-8")
    assert "предположение" in text
    assert "возможно Анна" in text


# --- настоящий конвейер -----------------------------------------------------

MODELS_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "models"


@pytest.mark.models
def test_detect_runs_the_real_pipeline_over_the_index(tmp_path, archive_dir,
                                                      make_config, exiftool_path,
                                                      jpeg_factory):
    """Плумбинг детекции целиком: чтение, ориентация, запись, отметка задания.

    Лиц на синтетических кадрах нет, и это ожидаемый результат: проверяется, что
    этап проходит архив, ничего не роняет и помечает файлы обработанными.
    """
    from photoorg import cli, faces  # noqa: PLC0415

    missing = [name for name in (faces.models.DETECTOR_FILE,
                                 faces.models.EMBEDDER_FILE)
               if not (MODELS_DIR / name).is_file()]
    if missing:
        pytest.skip("нет моделей: python scripts/fetch_models.py --expect-sha256 …")

    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text("[project]\nname='t'\n", encoding="utf-8")
    make_config(project / "config.toml", archive_dir, project, models=MODELS_DIR)
    for index in range(3):
        jpeg_factory(archive_dir / "2020" / f"IMG_{index}.jpg", size=(320, 240),
                     datetime_original=f"2020:07:0{index + 1} 10:00:00",
                     orientation=6 if index else None)

    argv = ["--config", str(project / "config.toml"), "--quiet"]
    assert cli.main([*argv, "init"]) == 0
    assert cli.main([*argv, "scan"]) == 0
    assert cli.main([*argv, "faces", "detect"]) == 0

    config = load(project / "config.toml", project_root=project)
    connection = db.connect(config.storage.database, read_only=True)
    try:
        done = connection.execute(
            "SELECT COUNT(*) AS n FROM job_results WHERE stage = 'faces' "
            "AND status = 'succeeded'").fetchone()["n"]
        errors = connection.execute(
            "SELECT COUNT(*) AS n FROM file_errors WHERE stage = 'faces' "
            "AND resolved_at IS NULL").fetchone()["n"]
    finally:
        connection.close()
    assert done == 3 and errors == 0

    # Повторный запуск не переделывает уже сделанное.
    assert cli.main([*argv, "faces", "detect"]) == 0
    connection = db.connect(config.storage.database, read_only=True)
    try:
        attempts = connection.execute(
            "SELECT MAX(attempts) AS n FROM job_results WHERE stage = 'faces'"
        ).fetchone()["n"]
    finally:
        connection.close()
    assert attempts == 1


@pytest.mark.models
def test_frame_is_oriented_before_detection(jpeg_factory, tmp_path):
    """Ориентация применяется к кадру анализа: иначе рамка указывала бы не туда."""
    path = jpeg_factory(tmp_path / "rotated.jpg", size=(320, 240), orientation=6)
    frame = runner.frame_of(path.read_bytes())
    assert frame.shape[:2] == (320, 240)      # поворот на 90° меняет стороны местами


def test_face_crop_is_addressed_by_identifier_not_by_path(client, archive):
    status, headers, payload = client.get(f"/facecrop/{archive['anna'][0]}")
    assert status == 200
    assert headers["Content-Type"] == "image/jpeg"
    assert payload == b"crop"
    assert client.get("/facecrop/999999")[0] == 404
