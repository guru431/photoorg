"""Состояние веб-приложения и разбор форм без сервера.

Здесь то, что проверяется вызовом функции: замки `Application` и отказ формы
даты. Поднимать uvicorn ради этого незачем — рубежи безопасности тут не
участвуют.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from photoorg import review
from photoorg.web import deps
from photoorg.web.routes import actions


def test_journal_redirect_preserves_batch_as_a_single_query_parameter():
    batch = "пакет & x=y #2+"
    request = SimpleNamespace(scope={})
    response = actions._journal_result(request, "main", "trash", batch, "", 1, {})
    target = urlsplit(response.headers["location"])
    assert target.path == "/a/main/trash"
    assert parse_qs(target.query) == {"batch": [batch]}
    assert not target.fragment


def test_loading_face_models_does_not_hold_the_shared_lock(monkeypatch, tmp_path):
    """Загрузка ONNX идёт секундами; под общим замком она останавливала
    подложку карты и `close` всех архивов. Двойной загрузки при этом нет."""
    started, release = threading.Event(), threading.Event()
    built: list[object] = []

    class SlowPipeline:
        def __init__(self, models_dir):
            built.append(self)
            started.set()
            release.wait(5)

    monkeypatch.setattr("photoorg.faces.pipeline.Pipeline", SlowPipeline)
    app = deps.Application(workspace=None, archives={}, session=None, port=None)
    settings = SimpleNamespace(storage=SimpleNamespace(models=tmp_path / "models"))
    archives = [SimpleNamespace(id=archive_id, config=settings) for archive_id in ("main", "other")]

    results: list[object] = []
    workers = [threading.Thread(target=lambda item=item: results.append(app.pipeline(item)))
               for item in archives]
    for worker in workers:
        worker.start()
    try:
        assert started.wait(5)
        acquired = app.lock.acquire(timeout=1)
        assert acquired, "общий замок занят на время загрузки моделей"
        app.lock.release()
    finally:
        release.set()
        for worker in workers:
            worker.join(5)

    assert len(built) == 1, "модели загружены дважды"
    assert results == [built[0], built[0]]


def test_a_date_form_with_both_a_date_and_an_offset_is_refused():
    """Сдвиг применялся молча, а введённая дата пропадала без следа."""
    with pytest.raises(review.ReviewError, match="и новая дата, и сдвиг"):
        actions._media_date(None, 1, "2020-05-01 10:00:00", "+1:00", "")


@pytest.mark.parametrize("origin, expected", [
    ("/photos/a/main/media/7", "/a/main/media/7"),
    ("/photos/a/main/gallery?tag=one+two", "/a/main/gallery?tag=one+two"),
    ("/photos/a/secondary/gallery", "/a/main/gallery"),
    ("/significance?verdict=..%20", "/a/main/significance?verdict=..%20"),
    ("/photos/a/main/../media/7", "/a/main/gallery"),
    ("/photos/a/main/%2e%2e/media/7", "/a/main/gallery"),
])
def test_return_origin_keeps_its_route_after_proxy_prefix_removal(origin, expected):
    request = SimpleNamespace(scope={"root_path": "/photos"})
    assert actions.safe_return_to(request, origin, "main") == expected
