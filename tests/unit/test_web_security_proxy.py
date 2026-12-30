"""Рубеж `Host` за обратным прокси.

За unix-сокетом порта нет вовсе, и сравнивать с ним нечего. Рубеж при этом не
исчезает: имя из заголовка обязано быть в списке, а до сокета браузер не
дотянется в принципе — DNS rebinding работает через TCP на loopback.
"""

from __future__ import annotations

import pytest

from photoorg.web import security


@pytest.mark.parametrize("header,port", [
    ("127.0.0.1:", 80), ("[::1]:", 443), ("[::1]::80", 80),
    ("[::1]80", None), ("[::1", None), ("localhost:abc", None),
    ("localhost:99999", None), ("localhost:８０", None),
])
def test_malformed_host_ports_are_refused(header, port):
    assert security.host_allowed(header, port) is False


@pytest.mark.parametrize("header,port", [
    ("127.0.0.1", 80), ("localhost:443", 443), ("[::1]", 443),
    ("[::1]:8765", 8765), ("localhost:8765", None),
])
def test_well_formed_authorities_are_allowed(header, port):
    assert security.host_allowed(header, port) is True


def test_allowed_name_without_port_passes():
    assert security.host_allowed("192.0.2.10", None, ("192.0.2.10",)) is True


def test_foreign_name_is_refused():
    assert security.host_allowed("evil.example", None, ("192.0.2.10",)) is False


def test_empty_host_is_refused():
    assert security.host_allowed(None, None, ("192.0.2.10",)) is False
    assert security.host_allowed("", None, ("192.0.2.10",)) is False


def test_loopback_still_allowed_behind_proxy():
    """`ProxyPreserveHost Off` присылает `Host: localhost` — это свой запрос."""
    assert security.host_allowed("localhost", None, ("192.0.2.10",)) is True


def test_an_empty_list_behind_the_socket_admits_no_outside_name():
    """Пустой список имён — не «проверка выключена».

    `serve --socket` поверх секции без `[web].socket` минует требование
    `[web].allowed_hosts` и приносит сюда пустой кортеж. Рубеж при этом обязан
    остаться закрытым: проходят только loopback-имена, а любое внешнее — и
    чужое, и собственный адрес сервера — получает отказ. Прочти кто-нибудь
    пустой список как «имён не ограничивать», за Apache не осталось бы защиты
    от DNS rebinding вовсе.
    """
    for name in ("192.0.2.10", "evil.example", "192.0.2.10:80"):
        assert security.host_allowed(name, None, ()) is False, name
    assert security.origin_allowed("http://192.0.2.10", None, ()) is False
    assert security.host_allowed("localhost", None, ()) is True


def test_tcp_mode_still_compares_the_port():
    assert security.host_allowed("127.0.0.1:8765", 8765) is True
    assert security.host_allowed("127.0.0.1:9999", 8765) is False


def test_origin_behind_proxy():
    names = ("192.0.2.10",)
    assert security.origin_allowed("https://192.0.2.10", None, names,
                                   host="192.0.2.10:443")
    for origin in ("http://192.0.2.10", "https://192.0.2.10:8443",
                   "https://127.0.0.1", "null"):
        assert not security.origin_allowed(origin, None, names, host="192.0.2.10")


# --- область действия cookie --------------------------------------------------
#
# Интерфейс смонтирован путём `/photos/` того же origin, что `/zabbix`, `/pac` и
# adblock-заглушка. При `Path=/` браузер отправлял сессионный токен архива и их
# backend'ам тоже: `SameSite=Strict` разделяет сайты, а не пути одного сайта.

def test_cookie_is_limited_to_the_mount_prefix():
    session = security.Session("x" * 43)
    assert "Path=/photos/;" in session.cookie_header("/photos")
    assert "; Secure" in session.cookie_header("/photos", secure=True)
    assert "; Secure" not in session.cookie_header("/photos")


def test_cookie_without_a_prefix_stays_at_the_root():
    session = security.Session("x" * 43)
    assert "Path=/;" in session.cookie_header("")


def test_cookie_prefix_is_normalized():
    """`root_path` записывают и со слэшем, и без — область одна и та же."""
    session = security.Session("x" * 43)
    identifier = session.issue()
    assert (session.cookie_header("/photos/", identifier=identifier)
            == session.cookie_header("/photos", identifier=identifier))


def test_proxy_login_and_logout_use_https_and_the_same_host(config):
    import asyncio

    import httpx

    from photoorg import workspace
    from photoorg.web.app import create_app
    from photoorg.web.deps import build

    token = "x" * 43
    app = build(workspace.of_config(config), port=None, token=token,
                allowed_hosts=("photos.example",))
    async def verify():
        transport = httpx.ASGITransport(app=create_app(app))
        async with httpx.AsyncClient(transport=transport, base_url="https://photos.example",
                                     follow_redirects=False) as client:
            path = "/"
            origin = {"Origin": "https://photos.example"}
            result = await client.post(path, headers=origin, data={"token": token})
            assert result.status_code == 303
            assert "; Secure" in result.headers["set-cookie"]
            rejected = await client.post("/logout", headers={"Origin": "http://photos.example"},
                                         data={"csrf": app.session.csrf})
            assert rejected.status_code == 403
            result = await client.post("/logout", headers=origin, data={"csrf": app.session.csrf})
            assert result.status_code == 303
            assert "Max-Age=0" in result.headers["set-cookie"]
    try:
        asyncio.run(verify())
    finally:
        app.close()
