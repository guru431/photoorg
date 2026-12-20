"""Приёмка этапа 4в: face-aware уточнение резкости.

Проверки плана: резкость области каждого лица измеряется, отношение
«лицо / фон» сохраняется, уточнение сдвигает сводную оценку в
правильную сторону, а кадр без лиц остаётся с оценкой этапа 4a. Отдельно
проверяется версионность: уточнение — «отдельная версия результата», и оно
пересчитывается при новой детекции и при пересчёте основания.

Детектор здесь не запускается: рамки задаются напрямую, как в приёмке этапа 6.
Проверяются признаки и правила, а не ONNX.
"""

from __future__ import annotations

from pathlib import Path, PureWindowsPath

# `rel_path` хранится в каноне базы — с обратным слэшем на любой платформе,
# поэтому имя файла из него достаёт `PureWindowsPath`, а не `Path`: на Linux
# обычный `Path` вернул бы всю строку целиком.

import pytest
from PIL import Image, ImageFilter

from photoorg import cli, db, quality
from photoorg.config import load
from photoorg.quality import faceaware
from photoorg.web import queries

from .test_stage4a_quality import query, run_cli, save, textured

# Рамка «лица» в нормализованных координатах — четверть кадра.
FACE_BOX = (0.375, 0.3, 0.25, 0.34)


def composed(*, face_blur: float, background_blur: float) -> Image.Image:
    """Кадр, у которого область лица и фон размыты по-разному."""
    base = textured(seed=5)
    face = base.filter(ImageFilter.GaussianBlur(face_blur)) if face_blur else base
    scene = (base.filter(ImageFilter.GaussianBlur(background_blur))
             if background_blur else base.copy())

    width, height = base.size
    left, top = int(FACE_BOX[0] * width), int(FACE_BOX[1] * height)
    right = int((FACE_BOX[0] + FACE_BOX[2]) * width)
    bottom = int((FACE_BOX[1] + FACE_BOX[3]) * height)
    scene.paste(face.crop((left, top, right, bottom)), (left, top))
    return scene


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    (tmp_path / "previews").mkdir()
    make_config(root / "config.toml", archive_dir, root, previews=tmp_path / "previews")
    return root


def add_faces(config, name: str, boxes, *, run_id: int | None = None) -> int:
    """Рамки лиц для кадра. Возвращает id прогона детекции."""
    conn = db.connect(config.storage.database)
    try:
        if run_id is None:
            cursor = conn.execute(
                "INSERT INTO analysis_runs (stage, app_version, model_name, "
                "started_at, status) VALUES ('faces', '0', 'test-detector', "
                "'2026-08-04T00:00:00+00:00', 'completed')")
            run_id = int(cursor.lastrowid)
        media_id = query(config, "SELECT id FROM media_files WHERE rel_path LIKE ?",
                         (f"%{name}",))[0]["id"]
        conn.execute("DELETE FROM face_detections WHERE media_id = ?", (media_id,))
        for ordinal, box in enumerate(boxes):
            conn.execute(
                "INSERT INTO face_detections (media_id, analysis_run_id, ordinal, "
                "bbox_x, bbox_y, bbox_w, bbox_h, landmarks, det_score, face_px, "
                "quality, quality_bin, truncated, created_at) "
                "VALUES (?,?,?,?,?,?,?,'[]',0.9,?,0.8,'good',0,"
                "'2026-08-04T00:00:00+00:00')",
                (media_id, run_id, ordinal, *box, box[2] * 800))
        conn.commit()
    finally:
        conn.close()
    return run_id


@pytest.fixture
def analyzed(archive_dir: Path, project_dir: Path, exiftool_path):
    """Три кадра: портрет с боке, промах фокуса и пейзаж без лиц."""
    folder = archive_dir / "2021" / "Съёмка"
    save(folder / "bokeh.jpg", composed(face_blur=0.0, background_blur=4.0),
         taken="2021:05:01 10:00:00")
    save(folder / "missed.jpg", composed(face_blur=4.0, background_blur=0.0),
         taken="2021:05:01 11:00:00")
    save(folder / "landscape.jpg", textured(seed=41), taken="2021:05:01 12:00:00")

    assert run_cli(project_dir, "init") == cli.EXIT_OK
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    assert run_cli(project_dir, "thumbnails", "build") == cli.EXIT_OK
    assert run_cli(project_dir, "quality", "analyze") == cli.EXIT_OK

    config = load(project_dir / "config.toml", project_root=project_dir)
    add_faces(config, "bokeh.jpg", [FACE_BOX])
    add_faces(config, "missed.jpg", [FACE_BOX])
    assert run_cli(project_dir, "quality", "faces") == cli.EXIT_OK
    return config


def refined_of(config, name: str) -> dict:
    return query(config, "SELECT qf.*, q.score AS frame_score "
                         "FROM quality_face_results qf "
                         "JOIN media_files f ON f.id = qf.media_id "
                         "JOIN quality_results q ON q.media_id = qf.media_id "
                         "WHERE f.rel_path LIKE ?", (f"%{name}",))[0]


# --- признаки ---------------------------------------------------------------

def test_only_frames_with_faces_get_a_row(analyzed):
    rows = query(analyzed, "SELECT f.rel_path FROM quality_face_results qf "
                           "JOIN media_files f ON f.id = qf.media_id")
    names = sorted(PureWindowsPath(row["rel_path"]).name for row in rows)
    assert names == ["bokeh.jpg", "missed.jpg"]


def test_face_and_background_are_measured_separately(analyzed):
    bokeh = refined_of(analyzed, "bokeh.jpg")
    missed = refined_of(analyzed, "missed.jpg")

    assert bokeh["measured_faces"] == 1 and missed["measured_faces"] == 1
    assert bokeh["face_bg_ratio"] > 1.0
    assert missed["face_bg_ratio"] < 1.0
    assert bokeh["main_face_energy"] > missed["main_face_energy"]


def test_the_sharp_face_lifts_its_frame_and_the_soft_one_lowers_its_own(analyzed):
    """Ровно та ошибка 4a, ради которой этап существует.

    Уточнение — поправка, а не замена: портрет с намеренно размытым фоном
    остаётся ниже кадра с резким фоном, но разрыв между ними сокращается. Ждать
    полного разворота порядка нельзя — с весом 0.5 он и не должен наступать.
    """
    bokeh = refined_of(analyzed, "bokeh.jpg")
    missed = refined_of(analyzed, "missed.jpg")

    assert bokeh["score"] > bokeh["frame_score"]
    assert missed["score"] < missed["frame_score"]

    before = missed["frame_score"] - bokeh["frame_score"]
    after = missed["score"] - bokeh["score"]
    assert 0 < after < before


def test_a_frame_without_faces_keeps_the_4a_score(analyzed):
    row = query(analyzed, "SELECT q.score, qf.score AS refined "
                          "FROM quality_results q "
                          "JOIN media_files f ON f.id = q.media_id "
                          "LEFT JOIN quality_face_results qf ON qf.media_id = q.media_id "
                          "WHERE f.rel_path LIKE '%landscape.jpg'")[0]
    assert row["refined"] is None
    assert row["score"] is not None


def test_a_tiny_face_is_recorded_but_not_measured(analyzed, project_dir):
    """«Посмотрели и мерить было нечего» отличается от «не смотрели»."""
    add_faces(analyzed, "landscape.jpg", [(0.5, 0.5, 0.01, 0.01)])
    assert run_cli(project_dir, "quality", "faces") == cli.EXIT_OK

    row = refined_of(analyzed, "landscape.jpg")
    assert row["faces"] == 1
    assert row["measured_faces"] == 0
    assert row["score"] is None
    assert row["background_energy"] is not None


def test_pixels_come_from_the_preview(analyzed):
    sources = {row["source"] for row in query(
        analyzed, "SELECT source FROM quality_face_results")}
    assert sources == {"preview"}


# --- версионность и повторный запуск ----------------------------------------

def test_a_repeated_run_does_no_work(analyzed):
    conn = db.connect(analyzed.storage.database)
    try:
        result = quality.analyze_faces(analyzed, conn)
    finally:
        conn.close()
    assert result.counters.pending == 0
    assert result.counters.analyzed == 0
    assert query(analyzed, "SELECT COUNT(*) AS n FROM quality_face_results")[0]["n"] == 2


def test_a_new_detection_invalidates_the_refinement(analyzed):
    """Рамки сдвинулись — прежний замер относится к другой области кадра."""
    before = refined_of(analyzed, "bokeh.jpg")
    add_faces(analyzed, "bokeh.jpg", [(0.05, 0.05, 0.3, 0.3)])

    conn = db.connect(analyzed.storage.database)
    try:
        result = quality.analyze_faces(analyzed, conn)
    finally:
        conn.close()

    after = refined_of(analyzed, "bokeh.jpg")
    assert result.counters.analyzed == 1
    assert after["faces_run_id"] != before["faces_run_id"]
    assert after["main_face_energy"] != before["main_face_energy"]


def test_a_frame_that_lost_all_faces_loses_its_refinement(analyzed, project_dir):
    """Рамок не осталось — уточнять нечем, действует честная оценка 4a.

    Очередь этапа такой кадр не видит (внутренний JOIN с `face_detections`), а
    `COALESCE(qf.score, q.score)` продолжал бы отдавать устаревшее уточнение
    вечно: кадр навсегда оставался бы не на своём месте в порядке «самые
    размытые сверху».
    """
    add_faces(analyzed, "bokeh.jpg", [])
    assert query(analyzed, "SELECT COUNT(*) AS n FROM quality_face_results"
                 )[0]["n"] == 2

    assert run_cli(project_dir, "quality", "faces") == cli.EXIT_OK

    rows = query(analyzed, "SELECT f.rel_path FROM quality_face_results qf "
                           "JOIN media_files f ON f.id = qf.media_id")
    assert [PureWindowsPath(row["rel_path"]).name for row in rows] == ["missed.jpg"]

    row = query(analyzed, "SELECT q.score, qf.score AS refined FROM quality_results q "
                          "JOIN media_files f ON f.id = q.media_id "
                          "LEFT JOIN quality_face_results qf ON qf.media_id = q.media_id "
                          "WHERE f.rel_path LIKE '%bokeh.jpg'")[0]
    assert row["refined"] is None and row["score"] is not None


def test_recomputing_the_4a_base_refreshes_the_refinement(analyzed, project_dir):
    """Уточнение — надстройка: пересчитав основание, нельзя оставить старую надстройку."""
    assert run_cli(project_dir, "quality", "analyze", "--restart") == cli.EXIT_OK
    rows = query(analyzed, "SELECT score FROM quality_face_results")
    assert [row["score"] for row in rows] == pytest.approx(
        [refined_of(analyzed, "bokeh.jpg")["score"],
         refined_of(analyzed, "missed.jpg")["score"]])
    assert all(row["score"] is not None for row in rows)


def test_the_run_is_recorded_as_its_own_analysis_version(analyzed):
    row = query(analyzed, "SELECT stage, model_name, status, params_json "
                          "FROM analysis_runs WHERE stage = 'quality-faces' "
                          "ORDER BY id DESC LIMIT 1")[0]
    assert row["model_name"] == faceaware.FACE_FEATURES_VERSION
    assert row["status"] == "completed"
    assert "face_share" in row["params_json"]


def test_the_report_is_written_next_to_the_other_reports(analyzed):
    reports = sorted(Path(analyzed.storage.reports).glob("quality-faces-*.md"))
    assert reports
    text = reports[-1].read_text(encoding="utf-8")
    assert "лицо / фон" in text
    assert "не удалён" in text


# --- порядок в интерфейсе ---------------------------------------------------

def test_the_blur_order_uses_the_refined_score(analyzed):
    """«Самые размытые сверху» обязано учитывать уточнение, иначе оно бесполезно."""
    conn = db.connect(analyzed.storage.database, read_only=True)
    try:
        rows = [dict(row) for row in conn.execute(
            queries.BRIEF + " " + queries.order_by(queries.SORT_BLUR))]
    finally:
        conn.close()

    shown = {PureWindowsPath(row["rel_path"]).name: row["score"] for row in rows}
    assert shown["bokeh.jpg"] == pytest.approx(refined_of(analyzed, "bokeh.jpg")["score"])
    assert shown["missed.jpg"] == pytest.approx(
        refined_of(analyzed, "missed.jpg")["score"])
    # Кадр без лиц показывается со своей оценкой 4a, а не с пустым местом.
    frame_score = query(analyzed, "SELECT q.score FROM quality_results q "
                                  "JOIN media_files f ON f.id = q.media_id "
                                  "WHERE f.rel_path LIKE '%landscape.jpg'")[0]["score"]
    assert shown["landscape.jpg"] == pytest.approx(frame_score)

    values = [row["score"] for row in rows]
    assert values == sorted(values)


def test_the_card_shows_both_numbers(analyzed):
    conn = db.connect(analyzed.storage.database, read_only=True)
    try:
        media_id = query(analyzed, "SELECT id FROM media_files "
                                   "WHERE rel_path LIKE '%bokeh.jpg'")[0]["id"]
        values = queries.quality_of(conn, media_id)
    finally:
        conn.close()

    assert values["face_aware"]["measured_faces"] == 1
    assert values["frame_score"] != values["score"]
