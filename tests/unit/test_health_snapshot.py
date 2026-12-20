"""Карточка из снимка `doctor`: незнакомый статус — «не проверялось», а не зелёный.

`worst()` ранжирует незнакомое значение нулём, вровень с «в порядке»: старый
формат снимка или ручная правка `app_state` давали карточку с чужим статусом,
которая не поднимала сводку страницы (FINDINGS, 2026-10-17).
"""

from __future__ import annotations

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
