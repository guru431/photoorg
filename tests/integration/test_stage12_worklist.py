"""Приёмка раздела 12.1: очередь «лучший следующий час».

Проверяется то, из-за чего очередь устроена именно так:

* приоритет — кадры на секунду просмотра, и порядок списка ему подчиняется:
  иначе «по отдаче за минуту» осталось бы словом в документации;
* бюджет не превышается, но и не бросается недоиспользованным: короткая работа
  после длинной ещё влезает;
* кластеры лиц не предлагаются, пока проверочная выборка не заморожена — иначе
  очередь вела бы человека к отказу с кодом 409, а в худшем случае к
  необратимой потере возможности измерить качество распознавания;
* разобранная работа исчезает: кластер, где решено всё, и группа копий,
  унесённая в корзину, из очереди уходят;
* устаревшие после коррекции даты кандидаты координат не предлагаются;
* очередь ничего не меняет — она только читает;
* итог сеанса считается по журналу решений, а не по нажатиям.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import db, worklist
from photoorg.config import load, writable_dirs

from ..conftest import Client, serve

FROZEN = "2026-08-06T00:00:00+00:00"


# --- подготовка -------------------------------------------------------------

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
        "VALUES ('\\\\\\\\host\\\\share', 1, ?)", (FROZEN,))
    connection.commit()
    yield connection
    connection.close()


def add_media(conn, rel_path: str, *, taken: str = "2020-05-01T10:00:00",
              size: int = 1000, state: str = "indexed") -> int:
    cursor = conn.execute(
        "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
        "state, format, first_seen_at) VALUES (1, ?, ?, ?, ?, 'jpeg', ?)",
        (rel_path, rel_path.lower(), size, state, FROZEN))
    media_id = int(cursor.lastrowid)
    conn.execute(
        "INSERT INTO media_metadata (media_id, datetime_original, updated_at) "
        "VALUES (?, ?, ?)", (media_id, taken, FROZEN))
    return media_id


def open_run(conn, stage: str) -> int:
    cursor = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, started_at, status) "
        "VALUES (?, '0', ?, 'completed')", (stage, FROZEN))
    return int(cursor.lastrowid)


def add_cluster(conn, run_id: int, label: int, media_ids: list[int], *,
                core: int | None = None, people_inside: int = 0) -> int:
    """Кластер с лицами по одному на кадр.

    Лица заводятся прямой вставкой: очередь читает готовые таблицы и о том, как
    они построены, ничего не знает. Гонять ради неё кластеризацию значило бы
    измерять чужую работу.
    """
    faces = []
    for ordinal, media_id in enumerate(media_ids):
        cursor = conn.execute(
            "INSERT INTO face_detections (media_id, analysis_run_id, ordinal, "
            "bbox_x, bbox_y, bbox_w, bbox_h, landmarks, det_score, quality, "
            "quality_bin, created_at) "
            "VALUES (?, ?, ?, 0.1, 0.1, 0.2, 0.2, '[]', 0.9, 0.9, 'high', ?)",
            (media_id, run_id, ordinal, FROZEN))
        faces.append(int(cursor.lastrowid))

    cursor = conn.execute(
        "INSERT INTO face_clusters (analysis_run_id, label, size, core_size, "
        "medoid_face_id, eps, min_samples, people_inside, created_at) "
        "VALUES (?, ?, ?, ?, ?, 0.75, 3, ?, ?)",
        (run_id, label, len(faces), core if core is not None else len(faces),
         faces[0], people_inside, FROZEN))
    cluster_id = int(cursor.lastrowid)
    for face_id in faces:
        conn.execute(
            "INSERT INTO face_cluster_members (cluster_id, face_id, similarity, "
            "is_core) VALUES (?, ?, 0.8, 1)", (cluster_id, face_id))
    return cluster_id


def decide_all(conn, cluster_id: int) -> None:
    """Все лица кластера получают человеческое решение «нет в справочнике»."""
    rows = conn.execute(
        "SELECT d.id, d.media_id FROM face_cluster_members m "
        "JOIN face_detections d ON d.id = m.face_id WHERE m.cluster_id = ?",
        (cluster_id,)).fetchall()
    for index, row in enumerate(rows):
        conn.execute(
            "INSERT INTO face_assignments (media_id, geom_key, person_id, "
            "person_key, status, source, author, created_at, updated_at, face_id) "
            "VALUES (?, ?, NULL, 0, 'not-in-directory', 'manual', 'local', ?, ?, ?)",
            (row["media_id"], f"g{index}", FROZEN, FROZEN, row["id"]))


def freeze_manifest(conn) -> None:
    conn.execute(
        "INSERT INTO validation_manifest (media_id, group_key, held, frozen_at, "
        "manifest_hash) SELECT id, rel_path_key, 0, ?, 'abc' FROM media_files "
        "LIMIT 1", (FROZEN,))


def add_candidates(conn, run_id: int, group_key: str, media_ids: list[int], *,
                   uncertainty: float = 200.0, stale: int = 0) -> None:
    for media_id in media_ids:
        conn.execute(
            "INSERT INTO geo_candidates (media_id, analysis_run_id, latitude, "
            "longitude, uncertainty_m, method, group_key, status, date_stale, "
            "created_at) VALUES (?, ?, 55.75, 37.61, ?, 'interpolated', ?, "
            "'suggested', ?, ?)",
            (media_id, run_id, uncertainty, group_key, stale, FROZEN))


def add_copies(conn, run_id: int, media_ids: list[int]) -> int:
    cursor = conn.execute(
        "INSERT INTO duplicate_groups (analysis_run_id, kind, signature, "
        "member_count, group_class, preferred_media_id, created_at) "
        "VALUES (?, 'exact', 'sig', ?, 'copy', ?, ?)",
        (run_id, len(media_ids), media_ids[0], FROZEN))
    group_id = int(cursor.lastrowid)
    for media_id in media_ids:
        conn.execute("INSERT INTO duplicate_members (group_id, media_id) "
                     "VALUES (?, ?)", (group_id, media_id))
    return group_id


def add_series(conn, run_id: int, media_ids: list[int], *,
               best_source: str = "score") -> int:
    cursor = conn.execute(
        "INSERT INTO series (analysis_run_id, member_count, best_media_id, "
        "best_source, started_at, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, len(media_ids), media_ids[0], best_source,
         "2020-05-01T10:00:00", FROZEN))
    series_id = int(cursor.lastrowid)
    for rank, media_id in enumerate(media_ids, start=1):
        conn.execute("INSERT INTO series_members (series_id, media_id, rank) "
                     "VALUES (?, ?, ?)", (series_id, media_id, rank))
    return series_id


@pytest.fixture
def archive(conn):
    """Работа всех четырёх видов сразу — иначе порядок не на чем проверять."""
    faces_run = open_run(conn, "faces")
    geo_run = open_run(conn, "geo")
    dups_run = open_run(conn, "dups")
    quality_run = open_run(conn, "quality")

    big = add_cluster(conn, faces_run, 1,
                      [add_media(conn, f"2020\\люди\\big-{i}.jpg") for i in range(20)])
    small = add_cluster(conn, faces_run, 2,
                        [add_media(conn, f"2020\\люди\\small-{i}.jpg")
                         for i in range(4)])
    freeze_manifest(conn)

    add_candidates(conn, geo_run, "2019\\дача|2019-07-01|Canon",
                   [add_media(conn, f"2019\\дача\\geo-{i}.jpg") for i in range(10)])
    add_candidates(conn, geo_run, "2019\\город|2019-08-01|Canon",
                   [add_media(conn, f"2019\\город\\stale-{i}.jpg") for i in range(30)],
                   stale=1)

    copies = add_copies(conn, dups_run,
                        [add_media(conn, f"2018\\копии\\dup-{i}.jpg", size=5_000_000)
                         for i in range(3)])
    series_id = add_series(conn, quality_run,
                           [add_media(conn, f"2018\\серия\\ser-{i}.jpg")
                            for i in range(5)])
    conn.commit()
    return {"big": big, "small": small, "copies": copies, "series": series_id}


# --- приоритет и бюджет -----------------------------------------------------

def test_order_follows_frames_per_second(conn, archive):
    result = worklist.plan(conn)
    assert result["tasks"], "работа есть, а очередь пуста"

    priorities = [task.priority for task in result["tasks"]]
    assert priorities == sorted(priorities, reverse=True)
    for task in result["tasks"]:
        assert task.priority == pytest.approx(task.frames / task.seconds)
        # Приоритет обязан быть объясним: без строк рядом список бесполезен.
        assert task.reasons and all(text.strip() for text in task.reasons)


def test_budget_is_respected_and_not_left_unused(conn, archive):
    short = worklist.plan(conn, minutes=15)
    assert short["seconds"] <= short["budget_seconds"]

    long = worklist.plan(conn, minutes=60)
    assert len(long["tasks"]) >= len(short["tasks"])

    # Бюджет, которого хватает на одну самую тяжёлую работу, не отбрасывает
    # следующие за ней короткие: перебор идёт до конца списка.
    tiny = worklist.plan(conn, minutes=15, focus=worklist.FOCUS_CLEANUP)
    assert len(tiny["tasks"]) >= 2


def test_focus_limits_the_kind_of_work(conn, archive):
    faces = worklist.plan(conn, focus=worklist.FOCUS_FACES)
    assert {task.kind for task in faces["tasks"]} == {worklist.KIND_CLUSTER}

    places = worklist.plan(conn, focus=worklist.FOCUS_PLACES)
    assert {task.kind for task in places["tasks"]} == {worklist.KIND_GEO}

    cleanup = worklist.plan(conn, focus=worklist.FOCUS_CLEANUP)
    assert {task.kind for task in cleanup["tasks"]} <= {worklist.KIND_COPIES,
                                                        worklist.KIND_SERIES}


# --- что в очередь не попадает ----------------------------------------------

def test_clusters_are_not_offered_without_a_frozen_manifest(conn, archive):
    conn.execute("DELETE FROM validation_manifest")
    conn.commit()

    result = worklist.plan(conn)
    assert not [task for task in result["tasks"]
                if task.kind == worklist.KIND_CLUSTER]
    assert result["blocked"] and "validation freeze" in result["blocked"][0]


def test_a_fully_decided_cluster_leaves_the_queue(conn, archive):
    before = {task.url for task in worklist.plan(conn)["tasks"]}
    assert f'/faces/cluster/{archive["small"]}' in before

    decide_all(conn, archive["small"])
    conn.commit()

    after = {task.url for task in worklist.plan(conn)["tasks"]}
    assert f'/faces/cluster/{archive["small"]}' not in after
    assert f'/faces/cluster/{archive["big"]}' in after


def test_stale_candidates_are_not_offered(conn, archive):
    urls = [task.url for task in worklist.plan(conn)["tasks"]
            if task.kind == worklist.KIND_GEO]
    assert len(urls) == 1
    assert "%D0%B4%D0%B0%D1%87%D0%B0" in urls[0] or "дача" in urls[0]

    # Тридцать кадров устаревшей съёмки возглавили бы список, будь они учтены:
    # это самая большая группа в базе.
    assert all(task.frames != 30 for task in worklist.plan(conn)["tasks"])


def test_copies_moved_to_trash_leave_the_queue(conn, archive):
    task = next(task for task in worklist.plan(conn)["tasks"]
                if task.kind == worklist.KIND_COPIES)
    # Три файла по 5 МБ: лишних два, освободится ровно два файла.
    assert task.frames == 2
    assert task.bytes_freed == 10_000_000

    conn.execute(
        "UPDATE media_files SET state = 'deleted' WHERE id IN "
        "(SELECT media_id FROM duplicate_members WHERE group_id = ? LIMIT 2)",
        (archive["copies"],))
    conn.commit()

    assert not [task for task in worklist.plan(conn)["tasks"]
                if task.kind == worklist.KIND_COPIES]


def test_faces_of_trashed_frames_are_not_counted_as_remaining_work(conn, archive):
    """Итог «осталось» считает те же лица, что предлагает очередь.

    `clusters` берёт только лица проиндексированных кадров, а `totals` считал
    все: кадры, унесённые в корзину, оставались в итоге работой, которую
    очередь никогда не предложит (ревью 2026-10-03).
    """
    before = worklist.totals(conn)[worklist.KIND_CLUSTER]
    assert before == {"items": 2, "frames": 24}

    conn.execute(
        "UPDATE media_files SET state = 'deleted' WHERE id IN "
        "(SELECT d.media_id FROM face_cluster_members m "
        " JOIN face_detections d ON d.id = m.face_id WHERE m.cluster_id = ?)",
        (archive["small"],))
    conn.commit()

    assert worklist.totals(conn)[worklist.KIND_CLUSTER] == {"items": 1, "frames": 20}


def test_faces_remaining_are_counted_in_frames_not_faces(conn, archive):
    """Столбец итога — «кадров», как и у предложений очереди.

    `COUNT(*)` считал лица: снимок с тремя нерешёнными лицами давал три «кадра»,
    тогда как `clusters` считает его одним (ревью 2026-10-03).
    """
    group = add_media(conn, "2020\\люди\\group.jpg")
    add_cluster(conn, open_run(conn, "faces"), 3, [group, group, group])
    conn.commit()

    assert worklist.totals(conn)[worklist.KIND_CLUSTER] == {"items": 3, "frames": 25}


def test_series_remaining_are_counted_by_frames_still_indexed(conn, archive):
    """Итог серий считает живых членов, как и `series`.

    Прежде шла сумма `member_count` по всем сериям: кадры в корзине оставались
    работой, а серия, от которой остался один кадр, — выбором «из одного»
    (ревью 2026-10-03).
    """
    run_id = open_run(conn, "quality")
    shrunk = [add_media(conn, f"2018\\вторая\\s-{i}.jpg") for i in range(3)]
    add_series(conn, run_id, shrunk)
    # Длинная серия в очередь не попадает, но работой остаётся.
    add_series(conn, run_id,
               [add_media(conn, f"2017\\длинная\\long-{i}.jpg")
                for i in range(worklist.SERIES_MAX_MEMBERS + 5)])
    conn.commit()
    long_frames = worklist.SERIES_MAX_MEMBERS + 5
    assert worklist.totals(conn)[worklist.KIND_SERIES] == {
        "items": 3, "frames": 5 + 3 + long_frames}

    conn.execute("UPDATE media_files SET state = 'deleted' WHERE id IN (?, ?)",
                 tuple(shrunk[:2]))
    conn.execute(
        "UPDATE media_files SET state = 'deleted' WHERE id = "
        "(SELECT MAX(media_id) FROM series_members WHERE series_id = ?)",
        (archive["series"],))
    conn.commit()

    assert worklist.totals(conn)[worklist.KIND_SERIES] == {
        "items": 2, "frames": 4 + long_frames}


def test_series_chosen_by_a_human_leaves_the_queue(conn, archive):
    assert [task for task in worklist.plan(conn)["tasks"]
            if task.kind == worklist.KIND_SERIES]

    conn.execute("UPDATE series SET best_source = 'manual' WHERE id = ?",
                 (archive["series"],))
    conn.commit()

    assert not [task for task in worklist.plan(conn)["tasks"]
                if task.kind == worklist.KIND_SERIES]


def test_long_series_are_not_offered(conn, archive):
    run_id = open_run(conn, "quality")
    add_series(conn, run_id,
               [add_media(conn, f"2017\\длинная\\long-{i}.jpg")
                for i in range(worklist.SERIES_MAX_MEMBERS + 5)])
    conn.commit()

    frames = {task.frames for task in worklist.plan(conn)["tasks"]
              if task.kind == worklist.KIND_SERIES}
    assert worklist.SERIES_MAX_MEMBERS + 5 not in frames


# --- очередь ничего не меняет -----------------------------------------------

def test_the_queue_only_reads(conn, archive):
    tables = ("media_files", "face_assignments", "face_clusters", "geo_candidates",
              "duplicate_groups", "series", "audit_log")

    def snapshot() -> dict:
        return {name: conn.execute(f"SELECT COUNT(*) AS n FROM {name}"
                                   ).fetchone()["n"] for name in tables}

    before = snapshot()
    worklist.plan(conn, minutes=60)
    worklist.plan(conn, minutes=15, focus=worklist.FOCUS_CLEANUP)
    worklist.totals(conn)
    assert snapshot() == before


# --- итог сеанса ------------------------------------------------------------

def test_progress_counts_decisions_from_the_journal(conn, archive):
    for action, value in (("face-confirm", "1"), ("face-confirm", "1"),
                          ("face-not-in-directory", None),
                          ("person-add", "Анна"),
                          ("geo-candidates-confirm", "10"),
                          ("series-best", "5"),
                          ("trash-send", "2/3")):
        conn.execute(
            "INSERT INTO audit_log (action, object_type, object_id, old_value, "
            "new_value, author, created_at) VALUES (?, 'x', NULL, NULL, ?, "
            "'local', ?)", (action, value, "2026-08-06T12:00:00+00:00"))
    # Решение прошлого года в сегодняшний итог не попадает.
    conn.execute(
        "INSERT INTO audit_log (action, object_type, object_id, old_value, "
        "new_value, author, created_at) VALUES ('face-confirm', 'x', NULL, NULL, "
        "'1', 'local', '2025-01-01T00:00:00+00:00')")
    conn.commit()

    done = worklist.progress(conn, since="2026-08-06T00:00:00+00:00")
    assert done["faces"] == 3
    assert done["people"] == 1
    assert done["geo"] == 1 and done["geo_frames"] == 10
    assert done["series"] == 1 and done["trash"] == 1


# --- страницы ---------------------------------------------------------------

@pytest.fixture
def client(config, conn, archive):
    conn.commit()
    for server in serve(config):
        session = Client(server)
        session.login()
        yield session


def test_next_page_shows_the_queue_with_its_reasons(client):
    status, _, payload = client.get("/next")
    assert status == 200
    text = payload.decode("utf-8")
    assert "Что делать в ближайшие" in text
    assert "кадров получат решение" in text
    assert "Сколько работы осталось всего" in text
    # Время названо оценкой, а не расписанием.
    assert "оценка, а не замер" in text


def test_next_page_accepts_only_known_budgets_and_focuses(client):
    status, _, payload = client.get("/next?minutes=999&focus=nonsense")
    assert status == 200
    assert f"ближайшие {worklist.DEFAULT_MINUTES} минут" in payload.decode("utf-8")


def test_the_sample_of_a_group_is_a_frame_with_a_thumbnail(conn):
    """Образец группы и признак «миниатюра есть» — об одном и том же кадре.

    `MIN(f.id)` и `MIN(md.cache_key)` — два независимых агрегата: первый брал
    кадр без миниатюры, второй находил её у соседа, и страница копий рисовала
    битую картинку (FINDINGS, 2026-09-26; тот же дефект в очереди — 2026-09-20).
    """
    from photoorg.web import queries  # noqa: PLC0415

    run_id = open_run(conn, "thumbnails")
    bare = add_media(conn, "2016\\пара\\a.jpg", size=4000)
    drawn = add_media(conn, "2016\\пара\\b.jpg", size=4000)
    add_copies(conn, open_run(conn, "dups"), [bare, drawn])
    conn.execute(
        "INSERT INTO media_derivatives (media_id, analysis_run_id, pipeline_version, "
        "cache_key, preview_state, updated_at) VALUES (?, ?, '1', 'ab/cd', 'done', ?)",
        (drawn, run_id, FROZEN))
    conn.commit()

    assert [row["sample_id"] for row in queries.copy_groups(conn)] == [drawn]
    folder = next(row for row in queries.events(conn) if row["rel_dir"] == "2016\\пара")
    assert folder["sample_id"] == drawn


def test_a_series_card_shows_a_frame_that_has_a_thumbnail(conn):
    """Картинка серии — кадр с миниатюрой; ссылка по-прежнему ведёт на лучший.

    `series` подставлял `/thumb/<лучший кадр>`, не глядя, есть ли у того
    производная: серии строятся по перцептивному хешу и дате, миниатюра для
    членства не нужна, а после пересканирования изменившегося файла она
    удаляется. Карточка очереди показывала битую картинку — тот же дефект, что
    у съёмок и копий (FINDINGS, 2026-09-20), оставшийся в третьем коллекторе
    (FINDINGS, 2026-10-10).
    """
    quality_run = open_run(conn, "quality")
    thumbs_run = open_run(conn, "thumbnails")

    def draw(media_id: int) -> None:
        conn.execute(
            "INSERT INTO media_derivatives (media_id, analysis_run_id, "
            "pipeline_version, cache_key, preview_state, updated_at) "
            "VALUES (?, ?, '1', ?, 'done', ?)",
            (media_id, thumbs_run, f"ab/{media_id}", FROZEN))

    # Лучший кадр без миниатюры, она есть у соседа по серии.
    lost = [add_media(conn, f"2015\\потеря\\l-{i}.jpg") for i in range(3)]
    add_series(conn, quality_run, lost)
    draw(lost[2])
    # Миниатюры нет ни у кого: рисовать нечего.
    bare = [add_media(conn, f"2015\\голая\\b-{i}.jpg") for i in range(2)]
    add_series(conn, quality_run, bare)
    # Миниатюры есть у всех: показывается лучший кадр, а не первый по номеру.
    whole = [add_media(conn, f"2015\\целая\\w-{i}.jpg") for i in range(2)]
    add_series(conn, quality_run, [whole[1], whole[0]])
    draw(whole[0])
    draw(whole[1])
    conn.commit()

    tasks = {task.url: task for task in worklist.series(conn)}
    assert tasks[f"/media/{lost[0]}"].thumb == f"/thumb/{lost[2]}"
    assert tasks[f"/media/{bare[0]}"].thumb is None
    assert tasks[f"/media/{whole[1]}"].thumb == f"/thumb/{whole[1]}"


def test_a_series_whose_best_frame_left_the_index_links_to_a_living_one(conn):
    """Ссылка карточки ведёт на кадр, который ещё в индексе.

    Лучший кадр серии уносится в корзину со снятым предупреждением
    (`trash.problems`, код `series-best`) либо пропадает с диска, а
    `series.best_media_id` при этом не меняется до следующего `quality analyze`.
    Серия с двумя живыми кадрами остаётся работой, и её карточка вела на кадр
    из корзины.
    """
    frames = [add_media(conn, f"2014\\серия\\t-{i}.jpg") for i in range(3)]
    add_series(conn, open_run(conn, "quality"), frames)
    conn.commit()
    assert [task.url for task in worklist.series(conn)] == [f"/media/{frames[0]}"]

    conn.execute("UPDATE media_files SET state = 'deleted' WHERE id = ?",
                 (frames[0],))
    conn.commit()

    assert [task.url for task in worklist.series(conn)] == [f"/media/{frames[1]}"]


def test_duplicate_group_page_lists_copies_and_offers_the_trash(client, archive):
    status, _, payload = client.get("/dups")
    assert status == 200
    assert "Точные копии" in payload.decode("utf-8")

    status, _, payload = client.get(f'/dups/{archive["copies"]}')
    assert status == 200
    text = payload.decode("utf-8")
    assert "В корзину" in text and "предпочтительная" in text

    status, _, _ = client.get("/dups/9999")
    assert status == 404
