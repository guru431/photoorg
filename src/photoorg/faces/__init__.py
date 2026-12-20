"""Конвейер лиц: детектор SCRFD, выравнивание, эмбеддер ArcFace (этап 5),
обнаружение лиц, справочник людей и предложения (этап 6)."""

from . import (attr_runner, attrs, cluster, detect, embcache, embed, identity,
               lab, models, people, runner, suggest, validation)
from .detect import Detection, Detector
from .embed import Embedder, PREPROCESSING_ID, align, cosine, normalize
from .identity import Verdict
from .models import ModelError, load
from .pipeline import Face, Pipeline, PIPELINE_VERSION
from .runner import detect_faces

__all__ = ["Detection", "Detector", "Embedder", "Face", "ModelError",
           "PIPELINE_VERSION", "PREPROCESSING_ID", "Pipeline", "Verdict", "align",
           "attr_runner", "attrs", "cluster", "cosine", "detect", "detect_faces",
           "embcache", "embed", "identity", "lab", "load", "models", "normalize",
           "people", "runner", "suggest", "validation"]
