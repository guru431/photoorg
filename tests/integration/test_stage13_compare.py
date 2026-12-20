"""Приёмка сравнения копий: решение об удалении принимается по различиям.

Экран сравнения ничего не удаляет — в корзину ведёт прежний двухшаговый путь.
Проверяется то, что он обязан показать до этого шага:

* строка, где значения кадров расходятся, помечена, а совпадающие строки
  остаются: «камера одинаковая» — это тоже ответ;
* выбор лучшего объяснён списком доводов, а не выдан приговором, и
  предпочтительная копия группы побеждает при ничьей;
* освобождаемый объём считается до действия и относится ровно к тем кадрам,
  которые уйдут;
* кадр, уже лежащий в корзине, ни в доводы, ни в экономию не попадает;
* страница остаётся работоспособной без JavaScript: отметки и формы — обычный
  HTML, скрипт лишь синхронизирует масштаб.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import compare, db
from photoorg.config import load, writable_dirs

from ..conftest import Client, serve

NOW = "2026-08-07T00:00:00+00:00"


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    make_config(root / "config.toml", archive_dir, root)
    return root


@pytest.fixture
def config(project_dir: Path):
    value = load(project_dir / "config.toml", project_root=project_dir)
    for path in writable_dirs(value):
        path.mkdir(parents=True, exist_ok=True)
    return value


@pytest.fixture
def conn(config):
    connection = db.connect(config.storage.database)
    db.apply_migrations(connection)
    connection.execute(
        "INSERT INTO archive_roots (unc_path, read_only, created_at) "
        "VALUES ('\\\\\\\\host\\\\share', 1, ?)", (NOW,))
    connection.commit()
    yield connection
    connection.close()


def add(conn, name: str, *, size: int, width: int, height: int,
        camera: str = "Canon", state: str = "indexed",
        source: str = "exif") -> int:
    rel_path = f"2020\\копии\\{name}"
    cursor = conn.execute(
        "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
        "state, format, first_seen_at) VALUES (1, ?, ?, ?, ?, 'jpeg', ?)",
        (rel_path, rel_path.lower(), size, state, NOW))
    media_id = int(cursor.lastrowid)
    conn.execute(
        "INSERT INTO media_metadata (media_id, width, height, camera_model, "
        "datetime_original, datetime_source, updated_at) "
        "VALUES (?,?,?,?,'2020-07-01T10:00:00',?,?)",
        (media_id, width, height, camera, source, NOW))
    conn.commit()
    return media_id


def score(conn, media_id: int, value: float) -> None:
    cursor = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, started_at, status) "
        "VALUES ('quality', '1', ?, 'completed')", (NOW,))
    conn.execute(
        "INSERT INTO quality_results (media_id, analysis_run_id, score, updated_at) "
        "VALUES (?,?,?,?)", (media_id, int(cursor.lastrowid), value, NOW))
    conn.commit()


def row_of(result: compare.Comparison, label: str) -> compare.Row:
    found = {row.label: row for row in result.rows}
    assert label in found, sorted(found)
    return found[label]


# --- таблица различий ---------------------------------------------------------

def test_differing_rows_are_marked_and_equal_ones_kept(conn):
    big = add(conn, "a.jpg", size=4_000_000, width=4000, height=3000)
    small = add(conn, "b.jpg", size=900_000, width=1600, height=1200)

    result = compare.compare(conn, [big, small])
    assert row_of(result, "Разрешение").differs
    assert row_of(result, "Размер").differs
    # Совпадающая строка не выброшена: её отсутствие пришлось бы проверять глазами.
    assert not row_of(result, "Камера").differs
    assert row_of(result, "Камера").values == ("Canon", "Canon")


def test_one_frame_is_not_a_comparison(conn):
    only = add(conn, "a.jpg", size=1000, width=100, height=100)
    result = compare.compare(conn, [only])
    assert result.rows == []
    assert result.best_id is None


def test_order_follows_the_request(conn):
    first = add(conn, "a.jpg", size=1000, width=100, height=100)
    second = add(conn, "b.jpg", size=1000, width=100, height=100)
    result = compare.compare(conn, [second, first])
    assert [item["id"] for item in result.frames] == [second, first]


def test_more_than_four_frames_are_cut(conn):
    ids = [add(conn, f"{index}.jpg", size=1000, width=100, height=100)
           for index in range(6)]
    assert len(compare.compare(conn, ids).frames) == compare.MAX_FRAMES


# --- объяснимый выбор ---------------------------------------------------------

def test_reasons_are_listed_separately_not_summed_into_a_verdict(conn):
    big = add(conn, "a.jpg", size=4_000_000, width=4000, height=3000)
    small = add(conn, "b.jpg", size=900_000, width=1600, height=1200)
    score(conn, big, 0.4)
    score(conn, small, -0.9)

    result = compare.compare(conn, [big, small])
    texts = {reason.text for reason in result.reasons if reason.media_id == big}
    assert "разрешение выше остальных" in texts
    assert "резкость выше остальных" in texts
    assert result.best_id == big


def test_preferred_copy_wins_a_tie(conn):
    """Ничья решается в пользу предпочтительной копии группы, а не первой строки."""
    first = add(conn, "a.jpg", size=1000, width=100, height=100)
    second = add(conn, "b.jpg", size=1000, width=100, height=100)

    result = compare.compare(conn, [first, second], preferred_id=second)
    assert result.reasons == []
    assert result.best_id == second


def test_identical_frames_produce_no_reasons(conn):
    first = add(conn, "a.jpg", size=1000, width=100, height=100)
    second = add(conn, "b.jpg", size=1000, width=100, height=100)
    assert compare.compare(conn, [first, second]).reasons == []


def test_deleted_frame_is_shown_but_not_judged(conn):
    alive = add(conn, "a.jpg", size=1000, width=100, height=100)
    gone = add(conn, "b.jpg", size=9_000_000, width=9000, height=9000,
               state="deleted")

    result = compare.compare(conn, [alive, gone])
    assert len(result.frames) == 2
    # Кадр в корзине не выигрывает сравнение и не попадает в экономию.
    assert result.best_id == alive
    assert [item["id"] for item in result.going] == []
    assert result.savings == 0


# --- цена решения -------------------------------------------------------------

def test_savings_count_exactly_what_goes_away(conn):
    keep = add(conn, "a.jpg", size=4_000_000, width=4000, height=3000)
    drop1 = add(conn, "b.jpg", size=1_000_000, width=1000, height=1000)
    drop2 = add(conn, "c.jpg", size=2_000_000, width=1000, height=1000)

    result = compare.compare(conn, [keep, drop1, drop2])
    assert result.best_id == keep
    assert result.savings == 3_000_000
    assert {item["id"] for item in result.going} == {drop1, drop2}
    assert [item["id"] for item in result.staying] == [keep]


# --- серия --------------------------------------------------------------------

def test_series_frames_come_in_shooting_order(conn):
    ids = [add(conn, f"{index}.jpg", size=1000, width=100, height=100)
           for index in range(3)]
    run = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, started_at, status) "
        "VALUES ('quality', '1', ?, 'completed')", (NOW,)).lastrowid
    series = conn.execute(
        "INSERT INTO series (analysis_run_id, member_count, best_media_id, "
        "created_at) VALUES (?,?,?,?)", (int(run), 3, ids[0], NOW)).lastrowid
    conn.executemany(
        "INSERT INTO series_members (series_id, media_id, rank) VALUES (?,?,?)",
        [(int(series), media_id, index + 1) for index, media_id in enumerate(ids)])
    conn.commit()

    assert compare.series_frames(conn, int(series)) == ids


# --- интерфейс ----------------------------------------------------------------

@pytest.fixture
def server(config, conn):
    conn.commit()
    yield from serve(config)


@pytest.fixture
def client(server) -> Client:
    handle = Client(server)
    handle.login()
    return handle


def test_page_explains_the_choice_and_the_cost(client, conn):
    keep = add(conn, "a.jpg", size=4_000_000, width=4000, height=3000)
    drop = add(conn, "b.jpg", size=1_000_000, width=1600, height=1200)

    status, _, payload = client.get(f"/compare?media={keep}&media={drop}")
    text = payload.decode("utf-8")
    assert status == 200
    assert "разрешение выше остальных" in text
    assert "Освободится" in text
    # В корзину ведёт прежняя форма, а не отдельный путь.
    assert "/trash/send" in text


def test_page_works_without_javascript(client, conn):
    """Скрипт — улучшение: отметки и формы остаются обычным HTML."""
    keep = add(conn, "a.jpg", size=4_000_000, width=4000, height=3000)
    drop = add(conn, "b.jpg", size=1_000_000, width=1600, height=1200)

    _, _, payload = client.get(f"/compare?media={keep}&media={drop}")
    text = payload.decode("utf-8")
    assert f'name="media" value="{drop}"' in text
    assert "checked" in text
    # Встроенных скриптов нет ни одного: CSP остаётся script-src 'self'.
    assert "<script>" not in text


def test_too_few_frames_is_explained_not_crashed(client, conn):
    only = add(conn, "a.jpg", size=1000, width=100, height=100)
    status, _, payload = client.get(f"/compare?media={only}")
    assert status == 200
    assert "от двух до четырёх" in payload.decode("utf-8")


def test_unknown_group_is_a_404_page(client):
    status, _, _ = client.get("/compare?group=999")
    assert status == 404


def test_group_compare_puts_live_copies_before_trashed_ones(client, conn):
    """Без `?media=` кадры группы берутся живыми вперёд.

    Порядок `duplicate_group_members` — `ORDER BY f.state`, и `deleted` идёт раньше
    `indexed`: в группе, где четыре копии уже в корзине, все четыре места экрана
    занимали удалённые, а выбирать было не из чего (FINDINGS, 2026-10-25).
    """
    trashed = [add(conn, f"t{index}.jpg", size=1000, width=100, height=100,
                   state="deleted") for index in range(4)]
    alive = [add(conn, f"a{index}.jpg", size=1000, width=100, height=100)
             for index in range(2)]
    run = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, started_at, status) "
        "VALUES ('dups', '1', ?, 'completed')", (NOW,)).lastrowid
    group = int(conn.execute(
        "INSERT INTO duplicate_groups (analysis_run_id, kind, signature, "
        "member_count, group_class, preferred_media_id, created_at) "
        "VALUES (?, 'exact', 'sig', 6, 'copy', ?, ?)",
        (int(run), alive[0], NOW)).lastrowid)
    conn.executemany("INSERT INTO duplicate_members (group_id, media_id) VALUES (?, ?)",
                     [(group, media_id) for media_id in trashed + alive])
    conn.commit()

    status, _, payload = client.get(f"/compare?group={group}")
    text = payload.decode("utf-8")
    assert status == 200
    for media_id in alive:
        assert f"/media/{media_id}\"" in text
    shown_trashed = [media_id for media_id in trashed
                     if f"/media/{media_id}\"" in text]
    assert len(shown_trashed) == compare.MAX_FRAMES - len(alive)


def test_marks_arrive_by_post_and_the_token_stays_out_of_the_address(client, conn):
    """Кнопка «Сравнить отмеченные» отправляет форму POST'ом.

    При GET в строку запроса уходили все скрытые поля формы страницы копий,
    включая CSRF-токен сессии: он оседал в истории браузера и в журнале
    обращений Apache (FINDINGS, 2026-09-20). Обработчик ничего не меняет и
    отвечает редиректом на обычный GET — страница остаётся адресуемой.
    """
    keep = add(conn, "a.jpg", size=4_000_000, width=4000, height=3000)
    drop = add(conn, "b.jpg", size=1_000_000, width=1600, height=1200)

    status, headers, _ = client.post("/compare", {"media": [str(keep), str(drop)]})
    location = headers["Location"]
    assert status == 303, status
    assert f"media={keep}" in location and f"media={drop}" in location
    assert "csrf" not in location


def test_compare_without_a_token_is_refused(client, conn):
    """Токен не нужен для чтения, но раз поле есть — оно проверяется."""
    only = add(conn, "a.jpg", size=1000, width=100, height=100)
    status, _, _ = client.post("/compare", {"media": [str(only)]}, csrf=False)
    assert status == 403


def test_compare_script_is_served(client):
    status, headers, payload = client.get("/static/compare.js")
    assert status == 200
    assert headers["Content-Type"].startswith("text/javascript")
    assert b"compare" in payload
