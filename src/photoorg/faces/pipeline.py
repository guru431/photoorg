r"""Конвейер лиц целиком: детектор → выравнивание → эмбеддер (этап 5).

Один объект на процесс: сессии ONNX Runtime дорого открывать и незачем плодить.
`describe()` отдаёт всё, что раздел «Этап 5» плана требует записать в
`analysis_runs`: версии рантаймов, provider, контрольные суммы моделей, размер
входа, способ интерполяции и идентификатор препроцессинга.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import detect, embed, models

PIPELINE_VERSION = "faces-v1"


@dataclass(frozen=True)
class Face:
    detection: detect.Detection
    embedding: np.ndarray
    aligned: np.ndarray

    @property
    def score(self) -> float:
        return self.detection.score


class Pipeline:
    def __init__(self, models_dir: Path, *, size: int = detect.INPUT_SIZE,
                 threads: int = 0, verify: bool = True) -> None:
        self.detector_model = models.load(models_dir, models.DETECTOR_FILE,
                                          threads=threads, verify=verify)
        self.embedder_model = models.load(models_dir, models.EMBEDDER_FILE,
                                          threads=threads, verify=verify)
        self.detector = detect.Detector(self.detector_model, size=size)
        self.embedder = embed.Embedder(self.embedder_model)
        self.size = size
        self.threads = threads

    def faces(self, image: np.ndarray, *, with_embeddings: bool = True) -> list[Face]:
        """Кадр BGR → найденные лица с эмбеддингами."""
        found = self.detector.detect(image)
        if not found:
            return []
        aligned = [embed.align(image, item.landmarks) for item in found]
        vectors = (self.embedder.embed(aligned) if with_embeddings
                   else np.zeros((len(found), embed.EMBEDDING_SIZE), dtype=np.float32))
        return [Face(detection=item, embedding=vector, aligned=crop)
                for item, vector, crop in zip(found, vectors, aligned)]

    def describe(self) -> dict:
        """Полный паспорт прогона: без него результат невоспроизводим."""
        return {
            "pipeline": PIPELINE_VERSION,
            "detector": self.detector_model.name,
            "detector_sha256": self.detector_model.sha256,
            "embedder": self.embedder_model.name,
            "embedder_sha256": self.embedder_model.sha256,
            "provider": self.detector_model.provider,
            "detector_id": detect.DETECTOR_ID,
            "preprocessing_id": embed.PREPROCESSING_ID,
            "input_size": self.size,
            "score_threshold": self.detector.score_threshold,
            "nms_threshold": self.detector.nms_threshold,
            "embedding_size": embed.EMBEDDING_SIZE,
            "threads": self.threads or "по умолчанию рантайма",
            "detector_producer": self.detector_model.metadata()["producer"],
            "embedder_producer": self.embedder_model.metadata()["producer"],
            **models.runtime_versions(),
        }
