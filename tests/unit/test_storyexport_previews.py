"""Самодостаточный выпуск без чтения оригиналов, с явным раскрытием подписей."""

from __future__ import annotations

import base64
import io
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from PIL import Image

from photoorg import cli, db, exports, stories, storyexport
from photoorg.media import cache
from photoorg.review import ReviewError

MANIFEST = {"title": "Семейная история", "scope_type": "day", "scope_value": "2020-01-01"}
ITEM = {"media_id": 1, "position": 1, "cache_key": "aa/1.jpg",
        "rel_path": "private\\secret-name.jpg", "source": "manual",
        "reason": "личное объяснение", "taken_at": "2020-01-01T12:00:00"}


@pytest.fixture
def previews(config, tmp_path):
    root = tmp_path / "previews"
    config = replace(config, storage=replace(config.storage, previews=root))
    with io.BytesIO() as output:
        exif = Image.Exif()
        exif[0x010F] = "private-camera"
        image = Image.new("RGB", (1024, 768), "red")
        image.save(output, "JPEG", exif=exif)
        cache.write(root, ITEM["cache_key"], output.getvalue())
    return config


def test_preview_export_has_zoom_and_cleans_metadata_without_implicit_captions(previews, tmp_path):
    plan = storyexport.preview_plan(previews, MANIFEST, [ITEM], captions=())
    target = storyexport.publish_previews(previews, MANIFEST, plan,
                                          max_bytes=plan.size_bytes, path=tmp_path / "s.html")
    body = target.read_text(encoding="utf-8")
    assert len(target.read_bytes()) == plan.size_bytes
    assert 'href="#frame-1"' in body and ".zoom:target" in body
    assert "http://" not in body and "https://" not in body and "<script" not in body
    assert "secret-name" not in body and "личное объяснение" not in body
    assert "выбран человеком" not in body and "2020-01-01" not in body
    encoded = re.search(r'data:image/jpeg;base64,([^" ]+)', body).group(1)
    with Image.open(io.BytesIO(base64.b64decode(encoded))) as image:
        assert image.size == (1024, 768)
        assert not image.getexif()


def test_explicit_captions_are_escaped_and_budget_never_silently_reduces_quality(previews, tmp_path):
    item = {**ITEM, "reason": '<script>alert("private")</script>'}
    plan = storyexport.preview_plan(previews, MANIFEST, [item],
                                     captions=("date", "name", "reason", "manual"))
    assert "secret-name.jpg" in plan.body and "выбран человеком" in plan.body
    assert "&lt;script&gt;" in plan.body and "2020-01-01 12:00:00" in plan.body
    with pytest.raises(ReviewError, match="бюджете"):
        storyexport.publish_previews(previews, MANIFEST, plan,
                                      max_bytes=plan.size_bytes - 1, path=tmp_path / "too-big.html")
    assert not (tmp_path / "too-big.html").exists()


def test_none_is_an_explicit_choice_without_captions(previews):
    plan = storyexport.preview_plan(previews, MANIFEST, [ITEM], captions=("none",))
    assert "<figcaption></figcaption>" in plan.body
    with pytest.raises(ReviewError, match="неизвестные подписи"):
        storyexport.preview_plan(previews, MANIFEST, [ITEM], captions=("none", "date"))


def test_missing_and_corrupt_previews_are_named_before_any_publication(previews, tmp_path):
    cache.write(previews.storage.previews, ITEM["cache_key"], b"broken")
    missing = {**ITEM, "media_id": None, "cache_key": "bb/2.jpg"}
    plan = storyexport.preview_plan(previews, MANIFEST, [ITEM, missing], captions=())
    assert plan.missing == (1, 2)
    with pytest.raises(ReviewError, match="1, 2"):
        storyexport.publish_previews(previews, MANIFEST, plan, max_bytes=100000,
                                      path=tmp_path / "missing.html")
    assert not (tmp_path / "missing.html").exists()


def test_cli_requires_explicit_caption_and_budget_choices_and_can_only_estimate(
        previews, monkeypatch, capsys):
    conn = db.connect(previews.storage.database)
    db.apply_migrations(conn)
    conn.close()
    monkeypatch.setattr(stories, "manifest", lambda conn, media_id: MANIFEST)
    monkeypatch.setattr(stories, "items", lambda conn, media_id: [ITEM])
    parser = cli.build_parser()
    args = parser.parse_args(["story", "export", "1", "--previews"])
    assert cli.cmd_story_export(previews, args) == cli.EXIT_ERROR
    args = parser.parse_args(["story", "export", "1", "--previews", "--captions", "none",
                              "--budget-mb", "1", "--dry-run"])
    assert cli.cmd_story_export(previews, args) == cli.EXIT_OK
    assert "Размер HTML:" in capsys.readouterr().out
    assert not list(previews.storage.exports.glob("*.html"))
    args.dry_run = False
    assert cli.cmd_story_export(previews, args) == cli.EXIT_OK
    assert len(list(previews.storage.exports.glob("*.html"))) == 1


def test_simultaneous_story_exports_preserve_both_files(config, tmp_path, monkeypatch):
    ready = Barrier(2, timeout=5)
    target = tmp_path / "story.html"

    def thumbnail(*_args):
        ready.wait()
        return None

    def publish(title):
        return storyexport.html(config, {**MANIFEST, "title": title}, [ITEM], path=target)

    monkeypatch.setattr(storyexport, "_thumbnail", thumbnail)
    titles = ("Первый выпуск", "Второй выпуск")
    with ThreadPoolExecutor(max_workers=2) as executor:
        files = list(executor.map(publish, titles))

    assert set(files) == {target, tmp_path / "story-1.html"}
    assert set(tmp_path.glob("story*")) == set(files)
    assert not list(tmp_path.glob("*.part"))
    for path, title in zip(files, titles, strict=True):
        assert f"<h1>{title}</h1>" in path.read_text(encoding="utf-8")


def test_sharing_excludes_hidden_place_and_records_release_policy(previews):
    from contextlib import closing

    from photoorg.geo import zones

    with closing(db.connect(previews.storage.database)) as conn:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                     "VALUES (1, 'archive', 'fixed')")
        for media_id in (1, 2):
            conn.execute(
                "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                "state, first_seen_at) VALUES (?, 1, ?, ?, 'indexed', 'fixed')",
                (media_id, str(media_id), str(media_id)))
        conn.execute("INSERT INTO places (id, name, name_source, kind, center_lat, "
                     "center_lon, radius_m, member_count, created_at, updated_at) "
                     "VALUES (1, 'Private', 'manual', 'manual', 55, 37, 100, 1, 'f', 'f')")
        conn.execute("INSERT INTO place_memberships (media_id, place_id, source, status, "
                     "updated_at) VALUES (2, 1, 'manual-place', 'confirmed', 'f')")
        zones.add(conn, name="Private", latitude=55, longitude=37, radius_m=100,
                  policy=zones.POLICY_HIDE)
        manifest, frames = storyexport.sharing_view(
            conn, {**MANIFEST, "title": "Private event"}, [ITEM, {**ITEM, "media_id": 2}])
        assert [row["media_id"] for row in frames] == [1]
        plan = storyexport.preview_plan(previews, manifest, frames, captions=storyexport.CAPTIONS)
        policy = exports.release_policy(conn)
        target = storyexport.publish_previews(previews, manifest, plan,
                                              max_bytes=plan.size_bytes, policy=policy)
    body = target.read_text(encoding="utf-8")
    assert "Private event" not in body and "secret-name" not in body
    assert "личное объяснение" not in body and "2020-01-01" not in body
    record = json.loads(exports.manifest_path(previews).read_text(encoding="utf-8"))
    assert all(record[key] == value for key, value in policy.items())
    assert record["state"] == "complete" and len(record["sha256"]) == 64
