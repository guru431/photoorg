"""Повреждённая форма должна отказывать до изменения каталога или запуска ExifTool."""

from html.parser import HTMLParser
from urllib.parse import quote

import pytest

from photoorg import db
from photoorg.config import writable_dirs
from photoorg.web.routes import actions

from ..conftest import Client, serve


@pytest.fixture
def client(config):
    for path in writable_dirs(config):
        path.mkdir(parents=True, exist_ok=True)
    conn = db.connect(config.storage.database)
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                     "VALUES (1, 'test', 'fixed')")
        conn.execute("INSERT INTO media_files (id, archive_root_id, rel_path, "
                     "rel_path_key, state, first_seen_at) "
                     "VALUES (1, 1, 'a.jpg', 'a.jpg', 'indexed', 'fixed')")
        conn.commit()
    finally:
        conn.close()
    for server in serve(config):
        session = Client(server)
        session.login()
        yield session


def test_unknown_tag_action_preserves_the_tag(client):
    assert client.post("/media/1/tag", {"tag": "семья", "action": "add"})[0] == 303
    status, _, _ = client.post("/media/1/tag", {"tag": "семья", "action": "typo"})
    assert status == 400
    assert "семья" in client.get("/media/1")[2].decode()
    assert client.post("/media/1/tag", {"tag": "семья", "action": "remove"})[0] == 303
    assert "семья" not in client.get("/media/1")[2].decode()


def test_year_route_accepts_only_four_ascii_digits(client):
    assert client.get("/year/2020")[0] == 200
    for year in ("²²²²", "٢٠٢٠", "２０２０", "202", "20200"):
        assert client.get("/year/" + quote(year))[0] == 404


class FormTargets(HTMLParser):
    def __init__(self, payload):
        super().__init__()
        self.origins = []
        self.links = []
        self.feed(payload.decode())

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and attrs.get("name") == "origin":
            self.origins.append(attrs.get("value"))
        if tag == "a":
            self.links.append(attrs.get("href"))


def test_exif_origin_is_validated_in_both_preview_pages(client, monkeypatch):
    monkeypatch.setattr(actions.exifwrite, "plan", lambda *args, kind, **kwargs:
                        actions.exifwrite.WritePlan(kind))
    # Эмулируем внешний префикс прокси, сохраняя настоящий HTTP и middleware.
    from photoorg.web import render
    monkeypatch.setattr(render, "root_of", lambda request: "/photos")
    monkeypatch.setattr(actions, "root_of", lambda request: "/photos")
    for origin, expected in (
            ("https://example.invalid/", "/photos/a/main/gallery"),
            ("//example.invalid/", "/photos/a/main/gallery"),
            ("/photos/a/main/media/1", "/photos/a/main/media/1")):
        fields = {"media": ["1"], "kind": "tags", "origin": origin}
        status, _, payload = client.post("/exif/plan", fields)
        assert status == 200
        assert FormTargets(payload).origins == [expected]
        fields["values"] = "1"
        status, _, payload = client.post("/exif/plan", fields)
        assert status == 200
        assert expected in FormTargets(payload).links
        assert origin == expected or origin not in FormTargets(payload).links
