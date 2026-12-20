r"""Приёмка этапа 8: полный интерфейс проверки и поиска.

Экраны сверх этапа 3б: сводка, галерея с фильтрами, очередь размытых, список и
экран места, очередь кандидатов координат, список ошибок, история решений.

Требования безопасности проверяются на **новых** маршрутах отдельно: страница,
добавленная после того, как защиту написали, — самый частый способ её обойти.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

import pytest

from photoorg import cli, db
from photoorg.config import load
from photoorg.web import render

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


def text_of(payload: bytes) -> str:
    return payload.decode("utf-8")


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root)
    return root


@pytest.fixture
def indexed(archive_dir: Path, project_dir: Path, exiftool_path):
    """Шесть кадров с координатами в одном месте и три без координат."""
    trip = archive_dir / "2020" / "Поездка (лето) & дача"
    for index in range(6):
        make_jpeg(trip / f"IMG_{index}.jpg", size=(160, 120),
                  datetime_original=f"2020:07:0{index + 1} 12:00:00",
                  camera="Canon EOS 5D",
                  gps=(MOSCOW[0] + index * 2e-4, MOSCOW[1] + index * 1e-4))
    for index in range(3):
        make_jpeg(archive_dir / "2021" / "Зима" / f"IMG_9{index}.jpg", size=(160, 120),
                  datetime_original=f"2021:01:0{index + 1} 10:00:00",
                  camera="NIKON D300")

    assert run_cli(project_dir, "init") == cli.EXIT_OK
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    assert run_cli(project_dir, "thumbnails", "build") == cli.EXIT_OK
    assert run_cli(project_dir, "quality", "analyze") == cli.EXIT_OK
    assert run_cli(project_dir, "geo", "extract") == cli.EXIT_OK
    assert run_cli(project_dir, "geo", "cluster", "--min-samples", "3") == cli.EXIT_OK
    assert run_cli(project_dir, "person", "add", "Аня") == cli.EXIT_OK
    return load(project_dir / "config.toml", project_root=project_dir)


@pytest.fixture
def server(indexed):
    yield from serve(indexed)


@pytest.fixture
def client(server):
    session = Client(server)
    session.login()
    return session


NEW_PAGES = ["/", "/gallery", "/blur", "/places", "/geo/candidates", "/errors",
             "/history", "/timeline"]


# --- безопасность новых страниц ----------------------------------------------

def test_no_new_page_answers_without_a_session(server):
    """Страница, добавленная после написания защиты, обязана быть под ней же."""
    anonymous = Client(server)
    # Иконка вкладки встроена в форму входа `data:` URI, и комментарий её SVG
    # «от 20deg» в процентной записи читается как «%2020deg»: тест краснел на
    # иконке, а не на утечке (полный прогон 2026-10-24). Год ищется вне неё.
    icon = render.environment.globals["favicon"].encode()
    for path in NEW_PAGES:
        status, _, payload = anonymous.get(path)
        assert status == 401, f"{path} → {status}"
        assert b"2020" not in payload.replace(icon, b"")


def test_new_pages_reject_a_foreign_host(client):
    for path in NEW_PAGES:
        status, _, _ = client.get(path, host="attacker.example")
        assert status == 403, path


def test_place_operations_require_a_csrf_token(client, indexed):
    place_id = query(indexed, "SELECT id FROM places WHERE active = 1")[0]["id"]
    status, _, _ = client.post("/place/rename", {"id": place_id, "name": "Взлом"},
                               csrf=False)
    assert status == 403
    assert query(indexed, "SELECT name FROM places WHERE id = ?",
                 (place_id,))[0]["name"] != "Взлом"


def test_cross_origin_post_changes_nothing(client, indexed):
    place_id = query(indexed, "SELECT id FROM places WHERE active = 1")[0]["id"]
    status, _, _ = client.post("/place/rename", {"id": place_id, "name": "Взлом"},
                               origin="http://evil.example")
    assert status == 403
    assert query(indexed, "SELECT name FROM places WHERE id = ?",
                 (place_id,))[0]["name"] != "Взлом"


def test_security_headers_are_present_on_new_pages(client):
    for path in NEW_PAGES:
        _, headers, _ = client.get(path)
        assert headers["Cache-Control"] == "no-store", path
        assert "script-src 'self'" in headers["Content-Security-Policy"], path
        assert headers["X-Frame-Options"] == "DENY", path


# --- сводка -------------------------------------------------------------------

def test_dashboard_counts_every_stage(client, indexed):
    body = text_of(client.get("/")[2])
    assert "Состояние индекса" in body
    assert "Ждёт решения человека" in body
    assert "Происхождение координат" in body
    # Девять файлов проиндексировано, шесть из них с координатами.
    assert ">9<" in body and ">6<" in body


def test_dashboard_separates_coordinate_provenance(client):
    body = text_of(client.get("/")[2])
    assert "показания приёмника — факт" in body
    assert "дописано по треку, не приёмник" in body
    assert "подтверждённое предположение" in body


# --- галерея ------------------------------------------------------------------

def test_gallery_filters_by_year(client):
    body = text_of(client.get("/gallery?year=2021")[2])
    assert body.count('class="cell"') == 3


def test_gallery_filters_by_presence_of_coordinates(client):
    with_gps = text_of(client.get("/gallery?gps=with")[2])
    without = text_of(client.get("/gallery?gps=without")[2])
    assert with_gps.count('class="cell"') == 6
    assert without.count('class="cell"') == 3


def test_gallery_filters_by_place_identifier(client, indexed):
    place_id = query(indexed, "SELECT id FROM places WHERE active = 1 "
                              "ORDER BY member_count DESC")[0]["id"]
    body = text_of(client.get(f"/gallery?place={place_id}")[2])
    assert body.count('class="cell"') == 6


def test_gallery_takes_identifiers_not_names(client, indexed):
    """Имя человека не должно попадать в адресную строку и в историю браузера."""
    person_id = query(indexed, "SELECT id FROM people")[0]["id"]
    status, _, payload = client.get(f"/gallery?person={person_id}")
    assert status == 200
    # Подтверждённых лиц нет — фильтр обязан дать пусто, а не «всё подряд».
    assert text_of(payload).count('class="cell"') == 0
    # Мусор в параметре не роняет страницу и не считается фильтром.
    status, _, _ = client.get(
        f"/gallery?person={quote('Аня')}&year={quote('не-год')}")
    assert status == 200


def test_gallery_sorted_by_blur_shows_the_score(client):
    body = text_of(client.get("/gallery?sort=blur")[2])
    assert "резкость" in body


# --- теги ---------------------------------------------------------------------
#
# Поставить тег форма умела с самого начала, а найти по нему — ничего: сводка
# показывала `COUNT(*) FROM media_tags`, за которым не стояло ни одного списка.

def _tag(client, indexed, name: str, count: int = 2) -> list[int]:
    ids = [row["id"] for row in query(
        indexed, "SELECT id FROM media_files ORDER BY id LIMIT ?", (count,))]
    for media_id in ids:
        status, _, _ = client.post(f"/media/{media_id}/tag",
                                   {"tag": name, "action": "add"})
        assert status == 303
    return ids


def test_tags_page_lists_tags_with_counts(client, indexed):
    _tag(client, indexed, "на печать")
    body = text_of(client.get("/tags")[2])
    assert "на печать" in body
    assert "gallery?tag=" in body


def test_gallery_filters_by_tag(client, indexed):
    _tag(client, indexed, "на печать", count=2)
    body = text_of(client.get(f"/gallery?tag={quote('на печать')}")[2])
    assert body.count('class="cell"') == 2
    assert "Показаны кадры с тегом" in body


def test_a_frame_with_two_tags_is_not_counted_twice(client, indexed):
    ids = _tag(client, indexed, "первый", count=1)
    status, _, _ = client.post(f"/media/{ids[0]}/tag",
                               {"tag": "второй", "action": "add"})
    assert status == 303
    body = text_of(client.get(f"/gallery?tag={quote('первый')}")[2])
    assert body.count('class="cell"') == 1


def test_an_unknown_tag_gives_an_empty_gallery_not_everything(client, indexed):
    body = text_of(client.get(f"/gallery?tag={quote('такого-нет')}")[2])
    assert body.count('class="cell"') == 0


# --- очередь резкости ---------------------------------------------------------

def test_blur_queue_is_ordered_and_explains_itself(client):
    body = text_of(client.get("/blur")[2])
    assert "Вероятно размытые" in body
    assert "не объявляет кадр браком" in body
    assert body.count('class="cell"') == 9


# --- места --------------------------------------------------------------------

def test_places_page_lists_places_and_gaps(client):
    body = text_of(client.get("/places")[2])
    assert "Места" in body
    assert "Фотографии без координат" in body
    assert "2021" in body


def test_place_can_be_renamed_and_the_name_survives(client, indexed):
    place_id = query(indexed, "SELECT id FROM places WHERE active = 1")[0]["id"]
    status, _, _ = client.post("/place/rename", {"id": place_id, "name": "Дача"})
    assert status == 303
    row = query(indexed, "SELECT name, name_source FROM places WHERE id = ?",
                (place_id,))[0]
    assert row["name"] == "Дача"
    assert row["name_source"] == "manual"

    assert run_cli(indexed.project_root, "geo", "cluster",
                   "--min-samples", "3") == cli.EXIT_OK
    assert query(indexed, "SELECT name FROM places WHERE id = ?",
                 (place_id,))[0]["name"] == "Дача"


def test_place_radius_change_is_audited(client, indexed):
    place_id = query(indexed, "SELECT id FROM places WHERE active = 1")[0]["id"]
    status, _, _ = client.post("/place/radius", {"id": place_id, "radius": "700"})
    assert status == 303
    assert query(indexed, "SELECT radius_m FROM places WHERE id = ?",
                 (place_id,))[0]["radius_m"] == pytest.approx(700.0)
    assert query(indexed, "SELECT COUNT(*) AS n FROM audit_log "
                          "WHERE action = 'place-radius'")[0]["n"] == 1


def test_manual_place_can_be_added_from_the_interface(client, indexed):
    status, _, _ = client.post("/place/add", {"name": "Дом", "lat": "55.75",
                                              "lon": "37.61", "radius": "400"})
    assert status == 303
    row = query(indexed, "SELECT kind, exclude_from_clustering FROM places "
                         "WHERE name = 'Дом'")[0]
    assert row["kind"] == "manual"
    assert row["exclude_from_clustering"] == 1


def test_place_add_refuses_an_empty_coordinate(client, indexed):
    status, _, _ = client.post("/place/add", {"name": "Пусто", "lat": "",
                                              "lon": "", "radius": "400"})
    assert status == 400
    assert query(indexed, "SELECT COUNT(*) AS n FROM places "
                          "WHERE name = 'Пусто'")[0]["n"] == 0


def test_place_page_shows_its_photos(client, indexed):
    place_id = query(indexed, "SELECT id FROM places WHERE active = 1 "
                              "ORDER BY member_count DESC")[0]["id"]
    body = text_of(client.get(f"/place/{place_id}")[2])
    assert body.count('class="cell"') == 6
    assert "радиус" in body


def test_unknown_place_gives_404(client):
    status, _, _ = client.get("/place/9999")
    assert status == 404


# --- ручная привязка события --------------------------------------------------

def test_event_page_offers_manual_placement(client):
    body = text_of(client.get(f"/event?dir={quote('2021\Зима')}")[2])
    assert "Привязать всю папку вручную" in body


def test_manual_placement_from_the_interface(client, indexed):
    status, _, _ = client.post("/geo/place-event",
                               {"dir": "2021\\Зима", "lat": "59.94", "lon": "30.31",
                                "radius": "600"})
    assert status == 303
    rows = query(indexed, "SELECT g.source, g.accuracy_m FROM geo_points g "
                          "JOIN media_files f ON f.id = g.media_id "
                          "WHERE f.rel_path LIKE '2021%'")
    assert len(rows) == 3
    assert {row["source"] for row in rows} == {"manual"}
    assert {row["accuracy_m"] for row in rows} == {600.0}


# --- ошибки и история ---------------------------------------------------------

def test_errors_page_separates_transient_from_permanent(client, indexed):
    conn = db.connect(indexed.storage.database)
    try:
        conn.execute(
            "INSERT INTO file_errors (rel_path, stage, category, transient, "
            "message, first_seen_at, last_seen_at) VALUES "
            "('2020\a.jpg', 'scan', 'access', 1, 'сеть недоступна', "
            "'2026-08-04T00:00:00+00:00', '2026-08-04T00:00:00+00:00')")
        conn.commit()
    finally:
        conn.close()

    body = text_of(client.get("/errors")[2])
    assert "Временная ошибка" in body
    assert "массовый брак" in body
    # Повтор — команда, а не кнопка: интерфейс не держит многочасовые проходы.
    assert "photoorg errors retry" in body


def test_history_shows_decisions_with_names_not_identifiers(client, indexed):
    place_id = query(indexed, "SELECT id FROM places WHERE active = 1")[0]["id"]
    client.post("/place/rename", {"id": place_id, "name": "Набережная"})
    body = text_of(client.get("/history")[2])
    assert "переименовано место" in body
    assert "Набережная" in body


def test_history_is_empty_but_valid_before_any_decision(server):
    fresh = Client(server)
    fresh.login()
    body = text_of(fresh.get("/history")[2])
    assert "История ручных решений" in body


# --- кандидаты координат ------------------------------------------------------

def test_candidates_page_explains_that_a_guess_is_a_guess(client):
    body = text_of(client.get("/geo/candidates")[2])
    assert "предположением" in body
    assert "Неопределённость" in body


def test_candidate_decision_requires_a_known_group(client):
    status, _, _ = client.post("/geo/decide", {"key": "нет такой", "action": "confirm"})
    assert status == 400


def test_navigation_links_every_new_screen(client):
    body = text_of(client.get("/")[2])
    for href in ("/gallery", "/blur", "/places", "/geo/candidates", "/errors",
                 "/history", "/timeline"):
        # Навигация ведёт в текущий архив: без префикса ссылка означала бы
        # «галерея вообще», а такой в мультиархиве не существует.
        assert f'href="/a/main{href}"' in body
    assert 'href="/people"' in body           # справочник — общий, без префикса


def test_navigation_is_grouped_and_marks_the_current_page(client):
    dashboard = text_of(client.get("/")[2])
    assert 'class="section-nav"' in dashboard
    for heading in ("Главное", "Смотреть", "Люди", "Места", "Навести порядок",
                    "Система"):
        assert heading in dashboard
    assert 'aria-current="page">Сводка</a>' in dashboard
    assert "Фотографии, люди и места — в понятном порядке" in dashboard

    gallery = text_of(client.get("/gallery")[2])
    assert 'aria-current="page">Галерея</a>' in gallery

    status, _, stylesheet = client.get("/static/app.css")
    assert status == 200
    assert b".nav-section--people" in stylesheet
    assert b"@media (max-width: 820px)" in stylesheet
