r"""Путь unix-сокета — тоже путь, по которому приложение удаляет файл.

Перед `bind` любой существующий `[web].socket` удалялся безусловно, а при
остановке путь удалялся повторно и без сверки: файл, созданный на том же имени
после старта, исчезал вместе с сокетом. Валидатор проверял только
взаимоисключение TCP и сокета, но ни абсолютность пути, ни тип цели.

Рабочий systemd-путь безопасен дисциплиной конфигурации; здесь проверяется, что
его обеспечивает код.
"""

from __future__ import annotations

import os
import socket
from types import SimpleNamespace

import pytest

from photoorg.config import ConfigError
from photoorg.web import app as web_app


def test_server_address_reports_the_bound_transport(tmp_path):
    server = web_app.Server(app=None, asgi=None, sock=SimpleNamespace(),
                            host="127.0.0.1", port=8765)
    assert server.server_address == ("127.0.0.1", 8765)
    server.socket_path = str(tmp_path / "web.sock")
    server.port = 0
    assert server.server_address == server.socket_path


def test_a_relative_socket_path_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="абсолютн"):
        web_app.prepare_socket_path("run/web.sock")


def test_an_ordinary_file_is_never_removed(tmp_path):
    victim = tmp_path / "web.sock"
    victim.write_bytes("не сокет".encode())
    with pytest.raises(ConfigError, match="не сокет"):
        web_app.prepare_socket_path(str(victim))
    assert victim.read_bytes() == "не сокет".encode()


def test_a_missing_path_is_normal(tmp_path):
    target = tmp_path / "web.sock"
    web_app.prepare_socket_path(str(target))
    assert not target.exists()


def test_a_directory_in_place_of_the_socket_is_refused(tmp_path):
    target = tmp_path / "web.sock"
    target.mkdir()
    with pytest.raises(ConfigError, match="не сокет"):
        web_app.prepare_socket_path(str(target))
    assert target.is_dir()


def test_release_removes_only_the_object_it_bound(tmp_path):
    """Файл, появившийся на том же имени после старта, — чужой."""
    target = tmp_path / "web.sock"
    target.write_bytes(b"first")
    identity = web_app.socket_identity(str(target))

    # После unlink ext4 вправе сразу повторно выдать тот же inode. Сохраняем
    # первый объект под другим именем, чтобы проверять именно подмену объекта.
    target.rename(tmp_path / "previous.sock")
    target.write_bytes(b"second")
    assert web_app.socket_identity(str(target)) != identity
    web_app.release_socket_path(str(target), identity)
    assert target.read_bytes() == b"second"


def test_release_removes_its_own_object(tmp_path):
    target = tmp_path / "web.sock"
    target.write_bytes(b"mine")
    web_app.release_socket_path(str(target), web_app.socket_identity(str(target)))
    assert not target.exists()


def test_release_without_an_identity_removes_nothing(tmp_path):
    target = tmp_path / "web.sock"
    target.write_bytes(b"mine")
    web_app.release_socket_path(str(target), None)
    assert target.is_file()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO есть только на POSIX")
def test_a_fifo_in_place_of_the_socket_is_refused(tmp_path):
    target = tmp_path / "web.sock"
    os.mkfifo(target)
    with pytest.raises(ConfigError, match="не сокет"):
        web_app.prepare_socket_path(str(target))


@pytest.mark.parametrize("matching", [True, False])
def test_systemd_socket_must_be_the_configured_listener(monkeypatch, matching):
    endpoint = "/run/photoorg/web.sock"
    unix_family = getattr(socket, "AF_UNIX", 1)
    events = []
    inherited = SimpleNamespace(
        family=unix_family, type=socket.SOCK_STREAM,
        getsockopt=lambda level, option: 1,
        getsockname=lambda: endpoint if matching else "/run/photoorg/other.sock",
        close=lambda: events.append("closed"),
        set_inheritable=lambda value: events.append(value),
    )

    def from_descriptor(*, fileno):
        assert fileno == 3
        return inherited

    environment = {"LISTEN_PID": "123", "LISTEN_FDS": "1", "LISTEN_FDNAMES": "web"}
    monkeypatch.setattr(web_app, "os", SimpleNamespace(
        name="posix", getpid=lambda: 123, environ=environment))
    monkeypatch.setattr(web_app, "socket", SimpleNamespace(
        socket=from_descriptor, AF_UNIX=unix_family, SOCK_STREAM=socket.SOCK_STREAM,
        SOL_SOCKET=socket.SOL_SOCKET, SO_ACCEPTCONN=socket.SO_ACCEPTCONN))
    if matching:
        assert web_app._systemd_listener(endpoint) is inherited
        assert events == [False]
    else:
        with pytest.raises(ConfigError, match="не слушает ожидаемый путь"):
            web_app._systemd_listener(endpoint)
        assert events == [False, "closed"]
    assert environment == {}
