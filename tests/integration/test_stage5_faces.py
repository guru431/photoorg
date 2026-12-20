"""Приёмка этапа 5: конвейер лиц запускается, считает и не врёт о provider.

Часть проверок требует самих моделей (190 МБ, в репозиторий не входят) — они
помечены `models` и пропускаются, если моделей нет. Проверки на реальных лицах
дополнительно помечены `archive`: синтетический кадр детектор не распознаёт, а
персональные фотографии в репозитории не хранятся (раздел 12.4 плана).

    pytest -m "not models"      # без моделей
    pytest -m "models and not archive"
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from photoorg import cli, faces
from photoorg.config import load
from photoorg.faces import selftest

MODELS_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "models"


@pytest.fixture(scope="module")
def models_dir() -> Path:
    missing = [name for name in (faces.models.DETECTOR_FILE, faces.models.EMBEDDER_FILE)
               if not (MODELS_DIR / name).is_file()]
    if missing:
        pytest.skip("нет моделей: python scripts/fetch_models.py --expect-sha256 …")
    return MODELS_DIR


@pytest.fixture(scope="module")
def pipeline(models_dir: Path):
    return faces.Pipeline(models_dir)


pytestmark = pytest.mark.models


# --- паспорт прогона --------------------------------------------------------

def test_pipeline_reports_everything_needed_to_reproduce(pipeline):
    passport = pipeline.describe()
    for field in ("detector_sha256", "embedder_sha256", "provider", "preprocessing_id",
                  "detector_id", "input_size", "onnxruntime", "opencv"):
        assert passport[field], field
    assert passport["provider"] == "CPUExecutionProvider"
    assert passport["embedding_size"] == 512


def test_checksums_match_the_recorded_ones(pipeline):
    """Подмена файла модели на диске не должна пройти молча."""
    assert pipeline.detector_model.sha256 == \
        faces.models.EXPECTED_SHA256[faces.models.DETECTOR_FILE]
    assert pipeline.embedder_model.sha256 == \
        faces.models.EXPECTED_SHA256[faces.models.EMBEDDER_FILE]


def test_only_the_three_used_models_are_installed(models_dir: Path):
    """На диске лежат ровно те модели, которые вызываются.

    `genderage.onnx` добавлена 2026-08-07: прежнее решение исключить возраст и
    пол отменено явно (`docs/decisions.md`), поэтому её отсутствие больше не
    инвариант. Разметка 106 и 68 точек по-прежнему не ставится — модель,
    которой нет на диске, нельзя вызвать по недосмотру.
    """
    assert (models_dir / faces.models.GENDERAGE_FILE).exists()
    assert faces.models.sha256_of(models_dir / faces.models.GENDERAGE_FILE) == \
        faces.models.EXPECTED_SHA256[faces.models.GENDERAGE_FILE]
    assert not (models_dir / "2d106det.onnx").exists()
    assert not (models_dir / "1k3d68.onnx").exists()


# --- поведение на кадрах без лиц --------------------------------------------

def test_blank_frame_has_no_faces(pipeline):
    assert pipeline.faces(np.zeros((480, 640, 3), dtype=np.uint8)) == []


def test_noise_frame_has_no_faces(pipeline):
    noise = np.random.default_rng(7).integers(0, 255, (600, 800, 3), dtype=np.uint8)
    found = pipeline.faces(noise)
    assert len(found) == 0


# --- замер на индексе без лиц -----------------------------------------------

def test_selftest_writes_a_report(tmp_path, archive_dir, make_config, exiftool_path,
                                  jpeg_factory, models_dir):
    """Плумбинг замера: выборка, отчёт, отсутствие записи в базу."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text("[project]\nname='t'\n", encoding="utf-8")
    make_config(project / "config.toml", archive_dir, project, models=models_dir)

    for index in range(3):
        jpeg_factory(archive_dir / "2020" / f"IMG_{index}.jpg", size=(320, 240),
                     datetime_original=f"2020:07:0{index + 1} 10:00:00")

    assert cli.main(["--config", str(project / "config.toml"), "--quiet", "init"]) == 0
    assert cli.main(["--config", str(project / "config.toml"), "--quiet", "scan"]) == 0

    config = load(project / "config.toml", project_root=project)
    assert Path(config.storage.models) == models_dir

    result, report = selftest.run(config, frames=3)
    assert result["processed"] == 3
    assert result["faces"] == 0                    # синтетических лиц там нет
    assert report.is_file()
    text = report.read_text(encoding="utf-8")
    assert "CPUExecutionProvider" in text
    assert faces.PREPROCESSING_ID in text


# --- реальные лица ----------------------------------------------------------
