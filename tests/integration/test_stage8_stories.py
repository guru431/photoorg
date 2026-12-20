r"""Приёмка этапа 8: семейные истории и контактные листы (раздел 12.3).

Проверяется то, ради чего подборка существует, и то, чем она **не** является.

Ради чего: из тысячи кадров события получается два десятка, в которых нет
десяти почти одинаковых снимков подряд, есть подтверждённые люди и есть кадры из
разных часов события.

Чем не является: приговором остальным фотографиям. Подборка ничего не удаляет,
ничего не помечает и не трогает ни корзину, ни значимость. Это записано в
разделе 12.3 плана прямо, и здесь проверяется, а не подразумевается.

Отдельно — воспроизводимость и ручной выбор: пересборка обязана давать тот же
результат, а заменённый человеком кадр обязан её пережить.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import cli, db, stories, storyexport
from photoorg.config import load

from ..conftest import Client, make_jpeg, serve

MOSCOW = (55.756, 37.617)


def run_cli(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


def query(config, sql, params=()):
    conn = db.connect(config.storage.database, read_only=True)
    try:
        return [dict(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


def opened(config):
    return db.connect(config.storage.database)


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root)
    return root


@pytest.fixture
def indexed(archive_dir: Path, project_dir: Path, exiftool_path):
    """Событие из трёх сцен: по четыре почти одинаковых кадра в каждой.

    Такой набор и есть настоящая задача: подборка обязана взять по кадру от
    сцены, а не четыре подряд из первой — просто потому, что они резче.
    """
    trip = archive_dir / "2020" / "Поездка"
    scenes = [(200, 60, 60), (60, 200, 60), (60, 60, 200)]
    for scene, color in enumerate(scenes):
        for shot in range(4):
            # Час между сценами и секунды внутри — так снимают на самом деле, и
            # так же выглядит вход у любого события архива. Узор общий на сцену:
            # перцептивные хеши соседних кадров обязаны быть близкими, иначе
            # проверять свёртку серий и непохожесть сцен не на чем.
            make_jpeg(trip / f"IMG_{scene}{shot}.jpg", size=(200, 150),
                      color=color, pattern=scene,
                      datetime_original=f"2020:07:04 1{scene}:00:0{shot * 2}",
                      camera="Canon EOS 5D",
                      gps=(MOSCOW[0] + scene * 1e-3, MOSCOW[1]))
    make_jpeg(archive_dir / "2021" / "Зима" / "IMG_9.jpg", size=(200, 150),
              pattern=9, datetime_original="2021:01:01 10:00:00", camera="NIKON D300")

    assert run_cli(project_dir, "init") == cli.EXIT_OK
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    assert run_cli(project_dir, "thumbnails", "build") == cli.EXIT_OK
    assert run_cli(project_dir, "quality", "analyze") == cli.EXIT_OK
    return load(project_dir / "config.toml", project_root=project_dir)


def build(config, **kwargs) -> stories.Story:
    conn = opened(config)
    try:
        conn.execute("BEGIN IMMEDIATE")
        story = stories.build(conn, stories.SCOPE_EVENT, "2020\\Поездка", **kwargs)
        conn.commit()
        return story
    finally:
        conn.close()


# --- отбор --------------------------------------------------------------------

def test_selection_covers_the_event_instead_of_its_first_minutes(indexed):
    """Подборка из шести кадров обязана достать все три сцены.

    Жадный отбор здесь и проверяется: сортировка по резкости взяла бы четыре
    кадра первой сцены, потому что баллы у соседей по сцене почти одинаковы.
    """
    story = build(indexed, limit=6)
    assert len(story.picks) == 6

    hours = [row["taken_at"][11:13] for row in query(
        indexed, "SELECT ed.effective_at AS taken_at FROM media_effective_dates ed "
                 "WHERE ed.media_id IN (%s)"
                 % ",".join(str(item.media_id) for item in story.picks))]
    assert set(hours) == {"10", "11", "12"}, "подборка стянулась в одну сцену"
    # Каждая сцена — четыре почти одинаковых кадра. Больше трёх из одной сцены
    # означало бы, что непохожесть и время проиграли резкости.
    assert max(hours.count(value) for value in set(hours)) <= 3


def test_every_pick_says_why_it_is_here(indexed):
    story = build(indexed, limit=5)
    assert all(pick.reason for pick in story.picks)
    assert all(pick.source == "auto" for pick in story.picks)


def test_rebuilding_gives_the_same_result(indexed):
    """Воспроизводимость — заявленное свойство проекта. Ничья решается номером."""
    first = build(indexed, limit=6)
    second = build(indexed, limit=6)
    assert first.media_ids == second.media_ids


def test_a_series_contributes_only_its_best_frame(indexed, project_dir):
    """Кадры серии — те же секунды той же сцены; подборка из них была бы
    подборкой одного мгновения."""
    assert run_cli(project_dir, "quality", "series") == cli.EXIT_OK
    members = query(indexed, "SELECT series_id, media_id FROM series_members")
    if not members:
        pytest.skip("на этом наборе серии не выделились")

    best = {row["series_id"]: row["best_media_id"] for row in query(
        indexed, "SELECT id AS series_id, best_media_id FROM series")}
    inside = {row["media_id"]: row["series_id"] for row in members}

    conn = db.connect(indexed.storage.database, read_only=True)
    try:
        frames = stories.candidates(conn, stories.SCOPE_EVENT, "2020\\Поездка")
    finally:
        conn.close()
    for frame in frames:
        series_id = inside.get(frame.media_id)
        assert series_id is None or frame.media_id == best[series_id]


def test_the_selection_changes_nothing_in_the_archive(indexed, archive_dir: Path):
    """Подборка не приговор остальным: ни удалений, ни пометок, ни корзины."""
    before = query(indexed, "SELECT id, state FROM media_files ORDER BY id")
    mtimes = {path: path.stat().st_mtime for path in archive_dir.rglob("*.jpg")}

    build(indexed, limit=8)

    assert query(indexed, "SELECT id, state FROM media_files ORDER BY id") == before
    assert {path: path.stat().st_mtime
            for path in archive_dir.rglob("*.jpg")} == mtimes
    assert query(indexed, "SELECT COUNT(*) AS n FROM trash_items")[0]["n"] == 0


# --- ручной выбор -------------------------------------------------------------

def test_a_manual_frame_survives_a_rebuild(indexed):
    story = build(indexed, limit=5)
    outsider = query(
        indexed, "SELECT id FROM media_files WHERE rel_path LIKE '%%Поездка%%' "
                 "AND id NOT IN (%s) ORDER BY id"
                 % ",".join(str(value) for value in story.media_ids))[0]["id"]

    conn = opened(indexed)
    try:
        conn.execute("BEGIN IMMEDIATE")
        stories.replace(conn, story.manifest_id, 3, outsider)
        conn.commit()
    finally:
        conn.close()

    again = build(indexed, limit=5)
    assert outsider in again.media_ids
    manual = [pick for pick in again.picks if pick.source == "manual"]
    assert [pick.media_id for pick in manual] == [outsider]


def test_a_manual_frame_outside_the_candidates_survives_a_rebuild(indexed):
    """Воспроизведение находки: ручной кадр вне кандидатов терялся молча.

    Заменить можно любой проиндексированный кадр — из другой папки, не лучший в
    серии, — а пересборка брала ручные кадры только из кандидатов области и
    остальные выбрасывала без следа (FINDINGS, 2026-09-26). Кадр, ушедший из
    индекса в корзину, выпадает законно: показать его подборка уже не может.
    """
    story = build(indexed, limit=5)
    outsider = query(indexed, "SELECT id FROM media_files "
                              "WHERE rel_path LIKE '%Зима%'")[0]["id"]
    conn = opened(indexed)
    try:
        conn.execute("BEGIN IMMEDIATE")
        stories.replace(conn, story.manifest_id, 2, outsider)
        conn.commit()
    finally:
        conn.close()

    again = build(indexed, limit=5)
    assert [pick.media_id for pick in again.picks
            if pick.source == "manual"] == [outsider]
    assert len(again.picks) == 5

    conn = opened(indexed)
    try:
        conn.execute("UPDATE media_files SET state = 'deleted' WHERE id = ?",
                     (outsider,))
        conn.commit()
    finally:
        conn.close()
    last = build(indexed, limit=5)
    assert outsider not in last.media_ids
    assert len(last.picks) == 5


def test_a_frame_cannot_be_put_into_the_same_selection_twice(indexed):
    story = build(indexed, limit=5)
    conn = opened(indexed)
    try:
        with pytest.raises(Exception):
            stories.replace(conn, story.manifest_id, 2, story.media_ids[0])
    finally:
        conn.close()


def test_dropping_a_selection_touches_no_photographs(indexed):
    story = build(indexed, limit=5)
    before = query(indexed, "SELECT COUNT(*) AS n FROM media_files")[0]["n"]
    conn = opened(indexed)
    try:
        conn.execute("BEGIN IMMEDIATE")
        stories.drop(conn, story.manifest_id)
        conn.commit()
    finally:
        conn.close()
    assert query(indexed, "SELECT COUNT(*) AS n FROM story_manifests")[0]["n"] == 0
    assert query(indexed, "SELECT COUNT(*) AS n FROM media_files")[0]["n"] == before


# --- выпуск -------------------------------------------------------------------

def items_of(config, manifest_id: int):
    conn = db.connect(config.storage.database, read_only=True)
    try:
        return stories.manifest(conn, manifest_id), stories.items(conn, manifest_id)
    finally:
        conn.close()


def test_the_gallery_is_a_single_file_without_external_resources(indexed):
    story = build(indexed, limit=6)
    manifest, rows = items_of(indexed, story.manifest_id)
    target = storyexport.html(indexed, manifest, rows)

    body = target.read_text(encoding="utf-8")
    assert body.count("data:image/jpeg;base64,") == 6
    # Ни сети, ни скриптов: галерею открывают на другой машине и без интернета.
    assert "http://" not in body and "https://" not in body
    assert "<script" not in body


def test_the_contact_sheet_is_a_real_pdf(indexed):
    story = build(indexed, limit=6)
    manifest, rows = items_of(indexed, story.manifest_id)
    target = storyexport.contact_sheet(indexed, manifest, rows)
    assert target.read_bytes().startswith(b"%PDF")


def test_a_frame_without_a_thumbnail_is_named_not_skipped(indexed):
    """Молчаливый пропуск сделал бы подборку короче обещанного, ничего не сказав."""
    story = build(indexed, limit=4)
    manifest, rows = items_of(indexed, story.manifest_id)
    rows[0]["cache_key"] = None
    body = storyexport.html(indexed, manifest, rows).read_text(encoding="utf-8")
    assert "миниатюры нет" in body
    assert body.count("data:image/jpeg;base64,") == 3


# --- интерфейс и CLI ----------------------------------------------------------

def test_cli_builds_lists_and_exports(indexed, project_dir, capsys):
    assert run_cli(project_dir, "story", "build", "--event", "2020\\Поездка",
                   "--limit", "5") == cli.EXIT_OK
    assert run_cli(project_dir, "story", "list") == cli.EXIT_OK
    manifest_id = query(indexed, "SELECT id FROM story_manifests")[0]["id"]
    assert run_cli(project_dir, "story", "export", str(manifest_id)) == cli.EXIT_OK
    assert list(Path(indexed.storage.exports).glob("story-*.html"))


def test_cli_refuses_two_scopes_at_once(project_dir, indexed):
    assert run_cli(project_dir, "story", "build", "--event", "2020\\Поездка",
                   "--day", "2020-07-04") == cli.EXIT_ERROR
    assert query(indexed, "SELECT COUNT(*) AS n FROM story_manifests")[0]["n"] == 0


def test_cli_refuses_an_empty_scope(project_dir, indexed):
    assert run_cli(project_dir, "story", "build", "--day", "1999-01-01") == cli.EXIT_ERROR


@pytest.fixture
def client(indexed):
    for instance in serve(indexed):
        session = Client(instance)
        session.login()
        yield session


def test_the_interface_builds_and_shows_a_selection(client, indexed):
    status, _, _ = client.post("/story/build", {"scope": "event",
                                                "value": "2020\\Поездка",
                                                "limit": "6"})
    assert status == 303
    manifest_id = query(indexed, "SELECT id FROM story_manifests")[0]["id"]

    body = client.get(f"/story/{manifest_id}")[2].decode("utf-8")
    assert body.count('class="cell"') == 6
    # Причина стоит у каждого кадра: без неё заменить в подборке что-то
    # осмысленно нельзя — непонятно, что именно отменяешь.
    assert "лучший кадр серии" in body or "новая сцена" in body \
        or "резкость и непохожесть" in body

    rows = query(indexed, "SELECT media_id, position FROM story_items ORDER BY position LIMIT 2")
    for row in rows:
        assert client.post(f"/story/{manifest_id}/replace", {
            "position": row["position"], "media": row["media_id"],
        })[0] == 303
    rebuild = {"scope": "event", "value": "2020\\Поездка", "limit": "1"}
    assert client.post("/story/build", rebuild)[0] == 409
    assert query(indexed, "SELECT limit_frames FROM story_manifests")[0]["limit_frames"] == 6
    last = rows[1]
    unpin = {"position": last["position"], "media": last["media_id"]}
    assert client.post(f"/story/{manifest_id}/unpin", unpin, csrf=False)[0] == 403
    assert client.post(f"/story/{manifest_id}/unpin", unpin)[0] == 303
    assert client.post("/story/build", rebuild)[0] == 303
    assert query(indexed, "SELECT media_id FROM story_items")[0]["media_id"] == rows[0]["media_id"]


def test_the_interface_refuses_a_selection_without_a_csrf_token(client, indexed):
    status, _, _ = client.post("/story/build", {"scope": "event",
                                                "value": "2020\\Поездка"},
                               csrf=False)
    assert status == 403
    assert query(indexed, "SELECT COUNT(*) AS n FROM story_manifests")[0]["n"] == 0


def test_an_unknown_selection_gives_404(client):
    assert client.get("/story/999")[0] == 404


def test_export_is_a_post_and_never_happens_by_following_a_link(client, indexed):
    """Выпуск создаёт на диске файл с личными кадрами — это не рендер ресурса.

    Ссылка выпускала копию при каждом переходе, prefetch'е браузера и запросе
    соседнего приложения того же origin (FINDINGS, 2026-08-12).
    """
    client.post("/story/build", {"scope": "event", "value": "2020\\Поездка",
                                 "limit": "4"})
    manifest_id = query(indexed, "SELECT id FROM story_manifests")[0]["id"]
    exports = Path(indexed.storage.exports)

    assert client.get(f"/story/{manifest_id}/export")[0] in (404, 405)
    assert not list(exports.glob("story-*.html"))

    assert client.post(f"/story/{manifest_id}/export", {}, csrf=False)[0] == 403
    assert not list(exports.glob("story-*.html"))

    assert client.post(f"/story/{manifest_id}/export", {})[0] == 200
    assert len(list(exports.glob("story-*.html"))) == 1
    # Второй выпуск не перезаписывает первый: метка времени идёт до секунды.
    assert client.post(f"/story/{manifest_id}/export", {})[0] == 200
    assert len(list(exports.glob("story-*.html"))) == 2
