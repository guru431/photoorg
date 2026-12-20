"""Перечень моделей в диагностике называет каждый файл своим путём.

Обход каталога рекурсивный, а ключом служило одно имя файла: сумма одноимённого
файла из подкаталога печаталась под именем того, который этапы загружают из
корня (FINDINGS, 2026-10-10). Отдельный файл, а не `test_doctor_platform.py`:
тот целиком `integration` — опрашивает машину, — а здесь только каталог.
"""

from __future__ import annotations

import hashlib

from photoorg import doctor


def test_a_same_named_file_in_a_subfolder_does_not_replace_the_loaded_one(config):
    models = config.storage.models
    (models / "old").mkdir(parents=True)
    (models / "det.onnx").write_bytes(b"current")
    (models / "old" / "det.onnx").write_bytes(b"previous")

    check = doctor.check_models(config)

    assert check.details["models"] == {
        "det.onnx": hashlib.sha256(b"current").hexdigest(),
        "old/det.onnx": hashlib.sha256(b"previous").hexdigest(),
    }
