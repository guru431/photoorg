"""`cache pack` при отказе ввода-вывода: отказ с объяснением, а не трассировка.

Команда ловила только `PackError`. Обрыв шары или кончившееся место посреди
дописки — это `OSError`, и он уходил мимо: человек видел трассировку Python, а
ночной запуск — код возврата интерпретатора вместо `EXIT_ERROR` (воспроизведение
2026-10-12 через `cli.main`).
"""

from __future__ import annotations

import pytest

from photoorg import cli, db
from photoorg.config import load, writable_dirs
from photoorg.media import cache as cache_mod
from photoorg.media import packstore


@pytest.fixture
def workspace(tmp_path, archive_dir, make_config):
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n",
                                         encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root)
    config = load(root / "config.toml", project_root=root)
    for path in writable_dirs(config):
        path.mkdir(parents=True, exist_ok=True)
    conn = db.connect(config.storage.database)
    db.apply_migrations(conn)
    conn.close()
    yield root, config
    cache_mod.set_store(None)


def test_a_failed_container_write_is_a_refusal_not_a_traceback(
        workspace, capsys, monkeypatch):
    root, config = workspace
    loose = cache_mod.thumbnails_root(config.storage.cache) / "aa" / "1.jpg"
    loose.parent.mkdir(parents=True, exist_ok=True)
    loose.write_bytes(b"a" * 100)

    def refuse(self, kind, items, **kwargs):
        raise OSError(28, "No space left on device")

    argv = ["--config", str(root / "config.toml"), "--quiet", "cache", "pack"]
    with monkeypatch.context() as patch:
        patch.setattr(packstore.PackStore, "add_many", refuse)
        code = cli.main([*argv, "build"])

    assert code == cli.EXIT_ERROR
    refusal = capsys.readouterr().err
    assert "Отказ" in refusal and "No space left on device" in refusal
    assert "photoorg cache fsck" in refusal
    # Источник не тронут, а `catalog.lock` отпущен: повтор идёт, а не `EXIT_BUSY`.
    assert loose.read_bytes() == b"a" * 100
    assert cli.main([*argv, "build"]) == cli.EXIT_OK


def test_the_diverged_flag_brings_packing_back_after_a_torn_write(
        workspace, capsys, monkeypatch):
    """Сквозной путь человека: обрыв → отказ с названным флагом → флаг → упаковка.

    Плотный контейнер с хвостом оборванной записи не брала ни одна команда, и
    упаковка вида останавливалась навсегда. Проверяется весь путь, а не только
    метод: сообщение отказа обязано называть то, что затем действительно
    выводит из состояния, а отчёт — то, что при этом исчезло.
    """
    root, config = workspace
    kind = packstore.KIND_THUMBNAILS
    thumbnails = cache_mod.thumbnails_root(config.storage.cache)
    packed = {f"aa/{number}.jpg": bytes([65 + number]) * 1000
              for number in range(4)}
    late = {"bb/9.jpg": b"N" * 300}

    def scatter(objects) -> None:
        for key, data in objects.items():
            path = thumbnails / key
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    argv = ["--config", str(root / "config.toml"), "--quiet", "cache"]
    scatter(packed)
    assert cli.main([*argv, "pack", "build"]) == cli.EXIT_OK

    original = packstore.PackStore.add_many

    def torn(self, kind, items, **kwargs):
        def partial():
            yield "zz/partial.jpg", b"P" * 700
            raise OSError(28, "No space left on device")
        return original(self, kind, partial(), **kwargs)

    scatter(late)
    with monkeypatch.context() as patch:
        patch.setattr(packstore.PackStore, "add_many", torn)
        assert cli.main([*argv, "pack", "build"]) == cli.EXIT_ERROR
    capsys.readouterr()

    assert cli.main([*argv, "pack", "build"]) == cli.EXIT_ERROR
    assert "photoorg cache pack compact --diverged" in capsys.readouterr().err

    # Без флага компактирование плотный контейнер по-прежнему не берёт.
    assert cli.main([*argv, "pack", "compact"]) == cli.EXIT_OK
    assert cli.main([*argv, "pack", "build"]) == cli.EXIT_ERROR
    # А флаг у упаковки — не молчаливое «сделано», а отказ.
    assert cli.main([*argv, "pack", "build", "--diverged"]) == cli.EXIT_ERROR
    capsys.readouterr()

    assert cli.main([*argv, "pack", "compact", "--diverged"]) == cli.EXIT_OK
    report = capsys.readouterr().out
    assert "разошедшихся контейнеров: 1" in report
    assert "700 байт" in report

    assert cli.main([*argv, "pack", "build"]) == cli.EXIT_OK
    assert cli.main([*argv, "fsck"]) == cli.EXIT_OK
    cache_mod.set_store(None)
    reader = packstore.PackStore(config.storage.cache,
                                 packstore.index_path(config), read_only=True)
    try:
        for key, data in {**packed, **late}.items():
            assert reader.read(kind, key) == data, key
        assert reader.locate(kind, "zz/partial.jpg") is None
    finally:
        reader.close()
    assert not list(thumbnails.rglob("*.jpg")), "россыпь осталась неупакованной"
