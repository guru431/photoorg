"""Ctrl+C в этапе поправок часов закрывает прогон, а не оставляет его `running`.

Строка прогона коммитится до начала работы, а ветки ниже ловили только
`Exception`: прерывание уходило мимо `close_run`, и прогон числился идущим до
следующего запуска (ревизия 2026-10-12). Проверяются все три места, где этап
проводит время: чтение восстановленных сдвигов, их запись и численный подбор.

Треки и кадры не нужны: дефект живёт в обработке прерывания, поэтому чтение
подменено готовой группой.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from photoorg import db
from photoorg.geo import offsets, trackruns

GROUP = SimpleNamespace(native_gps=False, scope_value="2018\\trip|2018-07-01|X",
                        seconds=3600, camera="X", day="2018-07-01", samples=3,
                        spread=0)


@pytest.fixture
def conn(config):
    handle = db.connect(config.storage.database)
    db.apply_migrations(handle)
    yield handle
    handle.close()


def interrupted(*args, **kwargs):
    raise KeyboardInterrupt


@pytest.mark.parametrize("where", ["recover", "save", "solve"])
def test_ctrl_c_closes_the_offsets_run(config, conn, monkeypatch, where):
    monkeypatch.setattr(offsets, "recover", lambda handle: [GROUP])
    if where == "recover":
        monkeypatch.setattr(offsets, "recover", interrupted)
    elif where == "save":
        save = offsets.save

        def saved_then_interrupted(handle, **kwargs):
            # Строка поправки уже в транзакции: прерывание приходит после неё.
            save(handle, **kwargs)
            raise KeyboardInterrupt

        monkeypatch.setattr(offsets, "save", saved_then_interrupted)
    else:
        # Первое, что делает подбор; восстановленная поправка к этому моменту
        # закоммичена и обязана остаться.
        monkeypatch.setattr(offsets, "active", interrupted)

    with pytest.raises(KeyboardInterrupt):
        trackruns.build_offsets(config, conn)

    run = conn.execute("SELECT status, finished_at FROM analysis_runs "
                       "WHERE stage = ?", (trackruns.STAGE_OFFSETS,)).fetchone()
    assert run["status"] == "interrupted" and run["finished_at"]
    assert not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM geo_time_offsets").fetchone()[0] \
        == (1 if where == "solve" else 0)
