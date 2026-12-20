r"""Загрузка локальных моделей лиц (этап 5).

Три правила, каждое из которых закрывает конкретный способ обойти раздел 2.2
плана:

* **только локальные файлы по абсолютному пути.** `insightface.app.FaceAnalysis`
  с автоскачиванием model pack запрещён прямо: он ходит в сеть при первом
  вызове, и офлайн-режим превращается в «офлайн, пока не понадобится модель»;
* **только `CPUExecutionProvider`.** Provider ровно один (раздел 21.2), и это не
  умолчание, а список из одного элемента: молчаливый откат на CPU обесценил бы
  любой замер, а пороги привязаны к provider;
* **контрольная сумма считается при загрузке.** Она попадает в `analysis_runs`
  вместе с версиями рантаймов: результат без этого набора невоспроизводим.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

DETECTOR_FILE = "det_10g.onnx"
EMBEDDER_FILE = "w600k_r50.onnx"
GENDERAGE_FILE = "genderage.onnx"

# Суммы зафиксированы в docs/licenses.md. Здесь они нужны, чтобы подмена файла
# на диске не прошла молча.
EXPECTED_SHA256 = {
    DETECTOR_FILE: "5838f7fe053675b1c7a08b633df49e7af5495cee0493c7dcf6697200b85b5b91",
    EMBEDDER_FILE: "4c06341c33c2ca1f86781dab0e829f88ad5b64be9fba56e56bc9ebdefc619e43",
    GENDERAGE_FILE: "4fde69b1c810857b88c64a335084f1c3fe8f01246c9a191b48c7bb756d6652fb",
}

PROVIDERS = ("CPUExecutionProvider",)


class ModelError(Exception):
    """Модель отсутствует, повреждена или не та."""


@dataclass
class LoadedModel:
    name: str
    path: Path
    sha256: str
    session: object
    inputs: list = field(default_factory=list)
    outputs: list = field(default_factory=list)

    @property
    def provider(self) -> str:
        used = self.session.get_providers()
        return used[0] if used else "unknown"

    def describe(self) -> dict:
        return {"model": self.name, "sha256": self.sha256, "provider": self.provider,
                "inputs": [(item.name, item.shape) for item in self.inputs],
                "outputs": [(item.name, item.shape) for item in self.outputs],
                **self.metadata()}

    def metadata(self) -> dict:
        """Паспорт файла модели глазами рантайма.

        Версии opset среди этих полей нет: ONNX Runtime её не отдаёт, а тянуть
        ради одного числа пакет `onnx` или разбирать protobuf руками — цена выше
        пользы. Файл и так зафиксирован контрольной суммой, а она сильнее любой
        отдельной характеристики: другой opset означает другой файл и другую сумму.
        """
        meta = self.session.get_modelmeta()
        return {"producer": meta.producer_name or "", "graph": meta.graph_name or "",
                "model_version": meta.version}


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load(models_dir: Path, name: str, *, threads: int = 0,
         verify: bool = True) -> LoadedModel:
    """Открывает ONNX-модель из локального каталога."""
    import onnxruntime as ort  # noqa: PLC0415

    path = Path(models_dir) / name
    if not path.is_file():
        raise ModelError(
            f"нет файла модели {path}. Загрузите: python scripts/fetch_models.py "
            "--expect-sha256 <сумма из docs/licenses.md>")

    digest = sha256_of(path)
    expected = EXPECTED_SHA256.get(name)
    if verify and expected and digest != expected:
        raise ModelError(
            f"{name}: контрольная сумма не совпала с зафиксированной в "
            f"docs/licenses.md.\n  ожидалось {expected}\n  на диске  {digest}")

    options = ort.SessionOptions()
    options.log_severity_level = 3
    if threads:
        options.intra_op_num_threads = threads
    # Путь абсолютный и локальный; список provider'ов — из одного элемента,
    # чтобы откат было невозможно не заметить.
    session = ort.InferenceSession(str(path.resolve()), sess_options=options,
                                   providers=list(PROVIDERS))

    used = session.get_providers()
    if used != list(PROVIDERS):
        raise ModelError(f"{name}: ожидался {PROVIDERS[0]}, получен {used}")

    return LoadedModel(name=name, path=path, sha256=digest, session=session,
                       inputs=list(session.get_inputs()),
                       outputs=list(session.get_outputs()))


def runtime_versions() -> dict:
    """Версии, без которых результат невоспроизводим (раздел 5 плана, этап 5)."""
    import cv2  # noqa: PLC0415
    import numpy  # noqa: PLC0415
    import onnxruntime as ort  # noqa: PLC0415

    return {"onnxruntime": ort.__version__, "opencv": cv2.__version__,
            "numpy": numpy.__version__}
