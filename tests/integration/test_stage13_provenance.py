"""Приёмка ленты происхождения: почему у кадра именно эта дата, место и человек.

Лента ничего не вычисляет — она соединяет уже записанное. Проверяется поэтому не
арифметика, а то, ради чего она заведена:

* факт, предположение и решение человека различаются в ленте так же, как во всём
  проекте: «родной GPS камеры» и «подобрано по треку» не выглядят одинаково;
* у расчётного звена стоит версия расчёта — прогон, код, модель и execution
  provider, иначе «похожесть 0.61» не сравнима ни с чем;
* звено, которого нет, показывается словами «не считалось», а не пропускается:
  пропуск читался бы как «здесь всё в порядке»;
* «что станет устаревшим» берётся из реестра зависимостей, а не переписано
  рядом своими словами.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoorg import db, dependencies, provenance
from photoorg.config import load, writable_dirs

from ..conftest import Client, serve

FOLDER = "2020\\поездка\\"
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


def add_media(conn, name="IMG_1.jpg", *, source="exif",
              taken="2020-07-01T10:00:00") -> int:
    rel_path = FOLDER + name
    cursor = conn.execute(
        "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
        "state, format, first_seen_at) VALUES (1, ?, ?, 1000, 'indexed', 'jpeg', ?)",
        (rel_path, rel_path.lower(), NOW))
    media_id = int(cursor.lastrowid)
    conn.execute(
        "INSERT INTO media_metadata (media_id, datetime_original, datetime_source, "
        "datetime_confidence, updated_at) VALUES (?,?,?,'high',?)",
        (media_id, taken, source, NOW))
    conn.commit()
    return media_id


def open_run(conn, stage: str, *, model=None, sha=None, provider=None) -> int:
    cursor = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, model_name, model_sha256, "
        "execution_provider, started_at, status) VALUES (?,'1.2.3',?,?,?,?,'completed')",
        (stage, model, sha, provider, NOW))
    return int(cursor.lastrowid)


def link_of(items, key: str) -> provenance.Link:
    found = {link.key: link for link in items}
    assert key in found, sorted(found)
    return found[key]


def trace(conn, media_id: int):
    key = conn.execute("SELECT rel_path_key FROM media_files WHERE id = ?",
                       (media_id,)).fetchone()["rel_path_key"]
    return provenance.timeline(conn, media_id, key)


# --- дата ---------------------------------------------------------------------

def test_exif_date_is_a_fact_and_mtime_is_an_assumption(conn):
    """Дата из файла и дата, выведенная из времени изменения, — разные вещи."""
    from_exif = add_media(conn, "a.jpg", source="exif")
    from_mtime = add_media(conn, "b.jpg", source="mtime")

    assert link_of(trace(conn, from_exif), "exif-date").kind == provenance.FACT
    assert link_of(trace(conn, from_mtime), "exif-date").kind == provenance.ASSUMPTION


def test_missing_date_is_named_not_skipped(conn):
    cursor = conn.execute(
        "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
        "state, format, first_seen_at) VALUES (1, 'x.jpg', 'x.jpg', 10, 'indexed', "
        "'jpeg', ?)", (NOW,))
    conn.commit()
    link = link_of(trace(conn, int(cursor.lastrowid)), "exif-date")
    assert link.kind == provenance.ABSENT
    assert "даты съёмки нет" in link.summary


def test_correction_is_a_human_decision_and_names_what_goes_stale(conn):
    media_id = add_media(conn)
    conn.execute(
        "INSERT INTO date_overrides (scope_type, scope_value, kind, seconds, "
        "reason, author, created_at) VALUES ('folder', ?, 'shift', 3600, "
        "'часы камеры', 'человек', ?)", (FOLDER.lower(), NOW))
    conn.commit()

    items = trace(conn, media_id)
    correction = next(link for link in items if link.key.startswith("override-"))
    assert correction.kind == provenance.DECISION
    assert correction.author == "человек"
    # Названия производных берутся из реестра, а не пишутся здесь заново.
    assert dependencies.NODE_INDEX["series"].title in correction.stale_if


def test_effective_date_marks_the_override(conn):
    media_id = add_media(conn)
    assert link_of(trace(conn, media_id), "effective-date").kind == provenance.FACT

    conn.execute(
        "INSERT INTO date_overrides (id, scope_type, scope_value, kind, value, "
        "author, created_at) VALUES (7, 'media', ?, 'replace', "
        "'2019-01-01T00:00:00', 'человек', ?)", (str(media_id), NOW))
    conn.execute(
        "INSERT INTO media_dates (media_id, effective_at, source, override_id, "
        "updated_at) VALUES (?, '2019-01-01T00:00:00', 'override', 7, ?)",
        (media_id, NOW))
    conn.commit()

    link = link_of(trace(conn, media_id), "effective-date")
    assert link.kind == provenance.DECISION
    assert "2019-01-01" in link.summary


# --- координата ---------------------------------------------------------------

def add_point(conn, media_id: int, source: str) -> None:
    run_id = open_run(conn, "geo")
    conn.execute(
        "INSERT INTO geo_points (media_id, analysis_run_id, latitude, longitude, "
        "source, status, updated_at) VALUES (?,?,55.75,37.61,?,'confirmed',?)",
        (media_id, run_id, source, NOW))
    conn.commit()


def test_camera_gps_and_track_guess_are_not_shown_alike(conn):
    native = add_media(conn, "a.jpg")
    guessed = add_media(conn, "b.jpg")
    add_point(conn, native, "exif")
    add_point(conn, guessed, "inferred-track")

    assert link_of(trace(conn, native), "geo-point").kind == provenance.FACT
    assert link_of(trace(conn, guessed), "geo-point").kind == provenance.ASSUMPTION
    # Автор подбора по треку — расчёт, а не человек: прежде подпись «человек»
    # стояла у всего, что не `exif` (ревью 2026-10-26).
    assert link_of(trace(conn, native), "geo-point").author == "камера"
    assert link_of(trace(conn, guessed), "geo-point").author.startswith("расчёт")


def test_absent_coordinate_is_named(conn):
    link = link_of(trace(conn, add_media(conn)), "geo-point")
    assert link.kind == provenance.ABSENT


def test_candidate_carries_its_run_and_stale_mark(conn):
    media_id = add_media(conn)
    run_id = open_run(conn, "geo-candidates")
    conn.execute(
        "INSERT INTO geo_candidates (media_id, analysis_run_id, latitude, longitude, "
        "uncertainty_m, method, status, offset_seconds, date_stale, created_at) "
        "VALUES (?,?,55.75,37.61,120.0,'interpolated','suggested',0,1,?)",
        (media_id, run_id, NOW))
    conn.commit()

    link = link_of(trace(conn, media_id), "geo-candidate")
    assert link.kind == provenance.ASSUMPTION
    assert f"прогон #{run_id}" in link.version
    assert "Помечен устаревшим" in link.summary


# --- люди ---------------------------------------------------------------------

def add_face(conn, media_id: int, run_id: int, ordinal: int = 0) -> int:
    cursor = conn.execute(
        "INSERT INTO face_detections (media_id, analysis_run_id, ordinal, bbox_x, "
        "bbox_y, bbox_w, bbox_h, landmarks, det_score, quality, quality_bin, "
        "created_at) VALUES (?,?,?,0.1,0.1,0.2,0.2,'[]',0.93,0.7,'high',?)",
        (media_id, run_id, ordinal, NOW))
    return int(cursor.lastrowid)


def test_face_links_carry_model_version(conn):
    media_id = add_media(conn)
    run_id = open_run(conn, "faces", model="det_10g.onnx", sha="a" * 64,
                      provider="CPUExecutionProvider")
    add_face(conn, media_id, run_id)
    conn.execute(
        "INSERT INTO job_results (stage, media_id, analysis_run_id, status) "
        "VALUES ('faces', ?, ?, 'succeeded')", (media_id, run_id))
    conn.commit()

    link = link_of(trace(conn, media_id), "faces")
    assert link.kind == provenance.FACT
    assert "det_10g.onnx" in link.version
    assert "CPUExecutionProvider" in link.version
    assert dependencies.NODE_INDEX["face-suggestions"].title in link.stale_if


def test_suggestion_is_an_assumption_and_confirmation_is_a_decision(conn):
    media_id = add_media(conn)
    run_id = open_run(conn, "faces")
    face_id = add_face(conn, media_id, run_id)
    conn.execute("INSERT INTO people (id, name, alias, created_at, updated_at) "
                 "VALUES (5, 'Аня', 'anya', ?, ?)", (NOW, NOW))
    conn.execute(
        "INSERT INTO face_suggestions (face_id, analysis_run_id, person_id, "
        "similarity, margin, zone, created_at) VALUES (?,?,5,0.61,0.08,'suggested',?)",
        (face_id, run_id, NOW))
    conn.commit()

    items = trace(conn, media_id)
    assert link_of(items, f"suggest-{face_id}").kind == provenance.ASSUMPTION

    conn.execute(
        "INSERT INTO face_assignments (media_id, geom_key, person_id, person_key, "
        "status, source, author, created_at, updated_at, face_id) "
        "VALUES (?, 'g', 5, 5, 'confirmed', 'manual', 'человек', ?, ?, ?)",
        (media_id, NOW, NOW, face_id))
    conn.commit()

    decision = link_of(trace(conn, media_id), f"assign-{face_id}")
    assert decision.kind == provenance.DECISION
    assert decision.author == "человек"


def test_frame_without_faces_says_so(conn):
    link = link_of(trace(conn, add_media(conn)), "faces")
    assert link.kind == provenance.ABSENT


# --- резкость и значимость ----------------------------------------------------

def test_face_aware_sharpness_is_named_the_effective_one(conn):
    media_id = add_media(conn)
    frame_run = open_run(conn, "quality")
    face_run = open_run(conn, "quality-faces")
    conn.execute(
        "INSERT INTO quality_results (media_id, analysis_run_id, score, "
        "reblur_ratio, tenengrad, laplacian_var, sharp_blocks, informative, "
        "source, analysis_side, updated_at) "
        "VALUES (?,?,-0.4,0.5,100.0,20.0,0.3,0.6,'preview',1024,?)",
        (media_id, frame_run, NOW))
    conn.execute(
        "INSERT INTO quality_face_results (media_id, analysis_run_id, score, faces, "
        "measured_faces, main_face_px, face_bg_ratio, updated_at) "
        "VALUES (?,?,0.8,2,2,180,2.4,?)", (media_id, face_run, NOW))
    conn.commit()

    items = trace(conn, media_id)
    assert link_of(items, "quality").kind == provenance.FACT
    refined = link_of(items, "quality-faces")
    assert "Действующая резкость — именно она" in refined.summary
    assert f"прогон #{face_run}" in refined.version


def test_unscored_quality_is_named_not_formatted(conn):
    """Признаки сняты, оценка ещё не пересчитана — лента обязана открыться.

    Оба этапа резкости пишут строку с `score = NULL` и заполняют оценку одним
    `rescore` в конце прогона; прерванный прогон оставляет NULL до следующего
    запуска этапа.
    Форматирование None роняло всю карточку кадра (FINDINGS, 2026-09-20).
    """
    media_id = add_media(conn)
    frame_run = open_run(conn, "quality")
    face_run = open_run(conn, "quality-faces")
    conn.execute(
        "INSERT INTO quality_results (media_id, analysis_run_id, score, "
        "reblur_ratio, tenengrad, laplacian_var, sharp_blocks, informative, "
        "source, analysis_side, updated_at) "
        "VALUES (?,?,NULL,0.5,100.0,20.0,0.3,0.6,'preview',1024,?)",
        (media_id, frame_run, NOW))
    conn.execute(
        "INSERT INTO quality_face_results (media_id, analysis_run_id, score, faces, "
        "measured_faces, main_face_px, face_bg_ratio, updated_at) "
        "VALUES (?,?,NULL,2,2,180,2.4,?)", (media_id, face_run, NOW))
    conn.commit()

    items = trace(conn, media_id)
    assert "не пересчитана" in link_of(items, "quality").summary
    assert "не пересчитана" in link_of(items, "quality-faces").summary


def test_place_without_a_coordinate_is_named_not_formatted(conn):
    """Ручная привязка к месту законна и для кадра без координаты.

    `places.assign` пишет в этом случае `distance_m = NULL`, а лента
    форматировала его как число и отвечала 500 (FINDINGS, 2026-09-20).
    """
    media_id = add_media(conn)
    conn.execute(
        "INSERT INTO places (id, name, name_source, kind, center_lat, center_lon, "
        "radius_m, created_at, updated_at) "
        "VALUES (1, 'Дача', 'manual', 'place', 55.5, 37.5, 120.0, ?, ?)", (NOW, NOW))
    conn.execute(
        "INSERT INTO place_memberships (media_id, place_id, distance_m, source, "
        "status, updated_at) VALUES (?, 1, NULL, 'manual-assign', 'confirmed', ?)",
        (media_id, NOW))
    conn.commit()

    link = link_of(trace(conn, media_id), "place")
    assert link.kind == provenance.DECISION
    assert "расстояние до центра неизвестно" in link.summary


def test_significance_is_declared_always_fresh(conn):
    link = link_of(trace(conn, add_media(conn)), "significance")
    assert "устареть не может" in link.version
    assert link.summary.startswith("лиц на кадре нет")


def test_counts_split_facts_assumptions_and_decisions(conn):
    media_id = add_media(conn)
    add_point(conn, media_id, "inferred-track")
    found = provenance.counts(trace(conn, media_id))
    assert found[provenance.FACT] >= 1
    assert found[provenance.ASSUMPTION] >= 1
    assert sum(found.values()) == len(trace(conn, media_id))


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


def test_card_shows_the_trace(client, conn):
    media_id = add_media(conn)
    add_point(conn, media_id, "inferred-track")
    status, _, payload = client.get(f"/media/{media_id}")
    text = payload.decode("utf-8")
    assert status == 200
    assert "Откуда это известно" in text
    assert "подобрано по треку" in text
    assert "предположение" in text
