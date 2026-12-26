"""Квитанция об удалении человека ложится в отчёты при любом псевдониме.

Псевдоним — свободный ввод (`person add --alias`, пакет восстановления), а
квитанция пишется в конце удаления, когда стирать уже нечего: `/` или `..` в нём
уводили файл из отчётов, `:` на NTFS — в альтернативный поток, `?` — в отказ ОС.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from photoorg import privacy, purge


def test_malformed_receipt_reports_the_file_and_purge_error(tmp_path):
    path = tmp_path / "receipt.json"
    path.write_text('{"version":', encoding="utf-8")
    with pytest.raises(purge.PurgeError, match="receipt.json"):
        privacy.read_receipt(path)


@pytest.mark.parametrize("alias", ["../../outside", "a/b", "a\\b", "P:01", "что?<>|*\""])
def test_receipt_stays_in_reports_and_is_found_again(tmp_path, alias):
    reports = tmp_path / "reports"
    config = SimpleNamespace(storage=SimpleNamespace(reports=reports))
    payload = privacy.receipt(person_id=7, alias=alias, totals={"faces": 1},
                              targets=[], external=[])

    path = privacy.write_receipt(config, payload)

    assert path.parent == reports
    assert [item.name for item in tmp_path.rglob("*") if item.is_file()] == [path.name]
    found = privacy.latest_receipt(config, 7)
    assert found is not None and found["alias"] == alias


def test_receipts_with_colliding_sanitized_aliases_get_unique_paths(tmp_path):
    config = SimpleNamespace(storage=SimpleNamespace(reports=tmp_path))
    first = privacy.receipt(person_id=7, alias="A/B", totals={}, targets=[], external=[])
    second = privacy.receipt(person_id=8, alias="A_B", totals={}, targets=[], external=[])
    second["created_at"] = first["created_at"]
    paths = [privacy.write_receipt(config, payload) for payload in (first, second, first)]
    assert len(set(paths)) == 3
    assert all(path.is_file() for path in paths)


@pytest.mark.parametrize("stage", ["write", "replace"])
def test_failed_publication_removes_temporary_receipt(tmp_path, monkeypatch, stage):
    config = SimpleNamespace(storage=SimpleNamespace(reports=tmp_path))
    payload = privacy.receipt(person_id=7, alias="P01", totals={"faces": 1},
                              targets=[], external=[])
    target = privacy.write_receipt(config, payload)
    previous = target.read_bytes()

    def denied(*args, **kwargs):
        if stage == "write":
            args[0].write_bytes(b"partial receipt")
        raise PermissionError("publication denied")

    if stage == "write":
        monkeypatch.setattr(Path, "write_text", denied)
    else:
        monkeypatch.setattr(privacy.os, "replace", denied)
    with pytest.raises(PermissionError, match="publication denied"):
        privacy.write_receipt(config, payload)

    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == previous


def test_cleanup_failure_preserves_the_publication_error(tmp_path, monkeypatch):
    config = SimpleNamespace(storage=SimpleNamespace(reports=tmp_path))
    payload = privacy.receipt(person_id=7, alias="P01", totals={}, targets=[], external=[])

    def failed_replace(*args):
        raise OSError("replace failed")

    def failed_unlink(*args, **kwargs):
        raise PermissionError("cleanup denied")

    monkeypatch.setattr(privacy.os, "replace", failed_replace)
    monkeypatch.setattr(Path, "unlink", failed_unlink)
    with pytest.raises(OSError, match="replace failed") as caught:
        privacy.write_receipt(config, payload)
    assert "cleanup denied" in caught.value.__notes__[0]
