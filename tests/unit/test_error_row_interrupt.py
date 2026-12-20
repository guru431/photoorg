"""Ctrl+C между результатом кадра и закрытием его ошибки не делит кадр надвое.

Этапы 4в (резкость лиц) и 6в (возраст и пол) пишут блок одной транзакцией:
результат кадра, следом — закрытие его открытой ошибки. Откат стоял только под
`except Exception`, `KeyboardInterrupt` шёл мимо, а `finally` в `run()` коммитил
блок вместе со статусом прогона. Кадр, оборванный между двумя записями,
оказывался выполненным с открытой ошибкой — и навсегда: очередь выполненный
кадр не возвращает, закрыть ошибку больше некому (ревизия 2026-10-12).

Ни модели, ни пиксели здесь не нужны: дефект живёт между `_store` и `finally`,
поэтому чтение и оценка подменены готовыми результатами.
"""

from __future__ import annotations

import pytest

from photoorg import db
from photoorg.faces import attr_runner, attrs
from photoorg.quality import face_runner

RESOLVE = "UPDATE file_errors SET resolved_at"

MEASURED = {"media_id": 1, "source": face_runner.SOURCE_PREVIEW, "faces": 1,
            "measured": 1, "main_face_energy": 10.0, "main_face_reblur": 0.5,
            "main_face_px": 120.0, "faces_energy": 10.0, "background_energy": 5.0,
            "face_bg_ratio": 2.0, "analysis_side": 1024}


class InterruptedAt:
    """Соединение, на котором прерывание приходит перед заданным запросом.

    Обёртка, а не подмена метода: `sqlite3.Connection` — встроенный тип, и
    `execute` у него не переопределить.
    """

    def __init__(self, conn, marker: str) -> None:
        self._conn = conn
        self._marker = marker

    def execute(self, sql, *args):
        if self._marker in sql:
            raise KeyboardInterrupt
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.fixture
def conn(config):
    handle = db.connect(config.storage.database)
    db.apply_migrations(handle)
    handle.execute(
        "INSERT INTO archive_roots (id, unc_path, created_at) VALUES (1, 'x', 'now')")
    handle.execute(
        "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, size, "
        "state, first_seen_at) VALUES (1, 1, '2020\\a.jpg', '2020\\a.jpg', 10, "
        "'indexed', 'now')")
    handle.execute("INSERT INTO analysis_runs (id, stage, app_version, started_at, "
                   "status) VALUES (1, 'faces', 'test', 'now', 'completed')")
    handle.execute(
        "INSERT INTO face_detections (id, media_id, analysis_run_id, ordinal, bbox_x, "
        "bbox_y, bbox_w, bbox_h, landmarks, det_score, face_px, quality_bin, "
        "created_at) VALUES (1, 1, 1, 0, 0.1, 0.1, 0.5, 0.5, '[]', 0.9, 120.0, "
        "'high', 'now')")
    handle.commit()
    yield handle
    handle.close()


def open_error(conn, stage: str) -> None:
    """Временная ошибка прошлого прогона: кадр в очереди, ошибка ждёт успеха."""
    conn.execute(
        "INSERT INTO file_errors (media_id, rel_path, stage, category, transient, "
        "first_seen_at, last_seen_at) VALUES (1, '2020\\a.jpg', ?, 'access', 1, "
        "'now', 'now')", (stage,))
    conn.commit()


def state(conn, table: str, stage: str) -> tuple[int, int]:
    """(строк результата, открытых ошибок этапа)."""
    return (conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM file_errors WHERE stage = ? "
                         "AND resolved_at IS NULL", (stage,)).fetchone()[0])


def test_quality_faces_frame_is_not_stored_with_its_error_left_open(
        config, conn, monkeypatch):
    open_error(conn, face_runner.STAGE)

    def run(handle):
        analyzer = face_runner.FaceAnalyzer(config, handle)
        monkeypatch.setattr(
            analyzer, "_block",
            lambda pool, block: [{**MEASURED, "faces_run_id": item["faces_run_id"]}
                                 for item in block])
        return analyzer.run()

    with pytest.raises(KeyboardInterrupt):
        run(InterruptedAt(conn, RESOLVE))
    assert state(conn, "quality_face_results", face_runner.STAGE) == (0, 1)

    # Кадр остался в очереди: следующий прогон записывает его и закрывает ошибку.
    assert run(conn).counters.analyzed == 1
    assert state(conn, "quality_face_results", face_runner.STAGE) == (1, 0)


def test_face_attrs_frame_is_not_stored_with_its_error_left_open(
        config, conn, monkeypatch):
    open_error(conn, attr_runner.STAGE)

    class Estimator:
        """Веса не загружаются: оценка подменена ниже."""

        def __init__(self, model) -> None:
            pass

        def describe(self) -> dict:
            return {"provider": "test"}

    monkeypatch.setattr(attr_runner.models, "load", lambda *args, **kwargs: None)
    monkeypatch.setattr(attr_runner.attrs, "Estimator", Estimator)
    estimate = attrs.Estimate(gender="male", gender_score=0.9, age=30.0, face_px=120.0)

    def run(handle):
        analyzer = attr_runner.AttrAnalyzer(config, handle)
        monkeypatch.setattr(
            analyzer, "_process",
            lambda pool, block: [{"item": item, "faces": [
                {"face_id": 1, "estimate": estimate, "side": 1024}]}
                for item in block])
        return analyzer.run()

    with pytest.raises(KeyboardInterrupt):
        run(InterruptedAt(conn, RESOLVE))
    assert state(conn, "face_attributes", attr_runner.STAGE) == (0, 1)

    assert run(conn).counters.analyzed == 1
    assert state(conn, "face_attributes", attr_runner.STAGE) == (1, 0)
