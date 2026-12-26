"""Карточка из снимка `doctor`: незнакомый статус — «не проверялось», а не зелёный.

`worst()` ранжирует незнакомое значение нулём, вровень с «в порядке»: старый
формат снимка или ручная правка `app_state` давали карточку с чужим статусом,
которая не поднимала сводку страницы (FINDINGS, 2026-10-17).
"""

from __future__ import annotations

from datetime import datetime
import json

import pytest

from photoorg import health


def card_with(status) -> health.Card:
    entry = {"message": "проверка"}
    if status is not None:
        entry["status"] = status
    return health._from_snapshot({"checks": {"права": entry}}, "права", key="k",
                                 group="data", title="Права", action="")


@pytest.mark.parametrize("status", ["green", "FAIL", "", None])
def test_an_unknown_status_is_unknown(status):
    card = card_with(status)
    assert card.status == health.UNKNOWN
    assert health.worst([card]) == health.UNKNOWN
    assert health.summary([card])[health.UNKNOWN] == 1


@pytest.mark.parametrize("status", [health.OK, health.WARN, health.FAIL])
def test_known_statuses_pass_through(status):
    assert card_with(status).status == status


@pytest.mark.parametrize("checks", [[], ["legacy"], {"права": "ok"}])
def test_malformed_saved_checks_are_unknown(monkeypatch, checks):
    raw = json.dumps({"checked_at": "2026-01-01T12:00:00", "checks": checks})
    monkeypatch.setattr(health.db, "get_state", lambda *_: raw)
    card = health._from_snapshot(health.load_snapshot(None), "права", key="k",
                                 group="data", title="Права", action="")
    assert card.status == health.UNKNOWN


def test_malformed_saved_timestamps_and_drill_details_are_unknown(monkeypatch):
    monkeypatch.setattr(health.db, "get_state", lambda *_: '{"checked_at": 4, "checks": {}}')
    assert health.snapshot_age_card(health.load_snapshot(None)).status == health.UNKNOWN
    monkeypatch.setattr(health.db, "get_state", lambda *_: '{"ok": false, "problems": [4]}')
    assert health.drill_card(health.load_drill(None)).status == health.UNKNOWN


def test_offset_timestamp_in_saved_health_cards(monkeypatch):
    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, 12, 0, 0, tzinfo=tz)

    monkeypatch.setattr(health, "datetime", FrozenClock)
    saved = {"checked_at": "2026-01-01T11:00:00+03:00", "ok": True}
    assert health.snapshot_age_card(saved).status == health.OK
    assert health.drill_card(saved).status == health.OK
