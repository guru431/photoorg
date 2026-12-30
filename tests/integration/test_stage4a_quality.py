"""Приёмка этапа 4a: ранжирование по резкости и серии кадров.

Проверки плана: порядок соответствует восприятию (на синтетике — известной
степени размытия), серия не склеивает разные сюжеты, худшие кадры серий попадают
в `candidates-to-drop.csv`, и **ни одна фотография не удаляется**.
"""

from __future__ import annotations

from pathlib import Path, PureWindowsPath

# `rel_path` хранится в каноне базы — с обратным слэшем на любой платформе,
# поэтому имя файла из него достаёт `PureWindowsPath`, а не `Path`: на Linux
# обычный `Path` вернул бы всю строку целиком.
from urllib.parse import urlencode

import pytest
from PIL import Image, ImageDraw, ImageFilter

from photoorg import cli, db, quality
from photoorg.config import load

from ..conftest import Client, serve
from ..unit.test_dedup import photo_like


def run_cli(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


def query(config, sql, params=()):
    conn = db.connect(config.storage.database, read_only=True)
    try:
        return [dict(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


def textured(seed: int = 3) -> Image.Image:
    base = photo_like(seed=seed)
    draw = ImageDraw.Draw(base)
    import numpy as np  # noqa: PLC0415

    rng = np.random.default_rng(seed + 2)
    for _ in range(400):
        x, y = rng.uniform(0, 800), rng.uniform(0, 600)
        draw.line([x, y, x + rng.uniform(-25, 25), y + rng.uniform(-25, 25)],
                  fill=(240, 230, 210), width=1)
    return base


def save(path: Path, image: Image.Image, *, taken: str,
         camera: str = "Canon EOS 5D") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    exif = Image.Exif()
    exif[0x010F] = camera
    exif[0x0110] = camera
    exif.get_ifd(0x8769)[0x9003] = taken
    image.save(path, format="JPEG", quality=92, exif=exif.tobytes())
    return path


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    (tmp_path / "previews").mkdir()
    make_config(root / "config.toml", archive_dir, root, previews=tmp_path / "previews")
    return root


@pytest.fixture
def analyzed(archive_dir: Path, project_dir: Path, exiftool_path):
    """Серия из двух кадров (резкий и смазанный) плюс отдельный сюжет."""
    folder = archive_dir / "2020" / "Съёмка"
    scene = textured(seed=3)
    save(folder / "burst_1.jpg", scene, taken="2020:07:04 12:30:45")
    save(folder / "burst_2.jpg", scene.filter(ImageFilter.GaussianBlur(4)),
         taken="2020:07:04 12:30:48")
    # Другой сюжет через две секунды — та же камера, но серия склеиться не должна.
    save(folder / "other.jpg", textured(seed=77), taken="2020:07:04 12:30:50")

    assert run_cli(project_dir, "init") == cli.EXIT_OK
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    assert run_cli(project_dir, "thumbnails", "build") == cli.EXIT_OK
    assert run_cli(project_dir, "quality", "analyze") == cli.EXIT_OK
    return load(project_dir / "config.toml", project_root=project_dir)


def score_of(config, name: str) -> float:
    rows = query(config, "SELECT q.score FROM quality_results q "
                         "JOIN media_files f ON f.id = q.media_id "
                         "WHERE f.rel_path LIKE ?", (f"%{name}",))
    return rows[0]["score"]


def media_id_of(config, name: str) -> int:
    return query(config, "SELECT id FROM media_files WHERE rel_path LIKE ?",
                 (f"%{name}",))[0]["id"]


# --- признаки ---------------------------------------------------------------

def test_every_frame_gets_features_and_a_score(analyzed):
    rows = query(analyzed, "SELECT media_id, score, tenengrad, reblur_ratio, "
                           "informative, source FROM quality_results")
    assert len(rows) == 3
    assert all(row["score"] is not None for row in rows)
    assert all(row["tenengrad"] > 0 for row in rows)


def test_the_blurred_frame_ranks_below_the_sharp_one(analyzed):
    assert score_of(analyzed, "burst_2.jpg") < score_of(analyzed, "burst_1.jpg")


def test_covariates_are_stored_next_to_the_features(analyzed):
    row = query(analyzed, "SELECT camera_model, source_pixels, analysis_side, "
                          "is_scan, detail_ratio, source FROM quality_results "
                          "LIMIT 1")[0]
    assert row["camera_model"] == "Canon EOS 5D"
    assert row["source_pixels"] == 800 * 600
    assert row["analysis_side"] > 0
    assert row["is_scan"] == 0
    assert row["detail_ratio"] is not None


def test_pixels_come_from_the_preview_not_the_original(analyzed):
    """Превью — это и есть «кадр, приведённый к фиксированной стороне»."""
    sources = {row["source"] for row in query(
        analyzed, "SELECT source FROM quality_results")}
    assert sources == {"preview"}


def test_second_run_analyzes_nothing(analyzed):
    conn = db.connect(analyzed.storage.database)
    try:
        again = quality.analyze(analyzed, conn)
    finally:
        conn.close()
    assert again.counters.pending == 0
    assert again.counters.analyzed == 0


def test_new_features_version_returns_frames_to_the_queue(analyzed, monkeypatch):
    """Результат прежней версии признаков несравним с новыми числами."""
    from photoorg.quality import features as feat  # noqa: PLC0415
    from photoorg.quality import runner            # noqa: PLC0415

    monkeypatch.setattr(feat, "FEATURES_VERSION", "sharpness-test-v2")
    monkeypatch.setattr(runner.feat, "FEATURES_VERSION", "sharpness-test-v2")

    conn = db.connect(analyzed.storage.database)
    try:
        again = quality.analyze(analyzed, conn)
    finally:
        conn.close()
    assert again.counters.pending == 3
    assert again.counters.analyzed == 3


def test_analysis_reads_no_originals(analyzed):
    """Признаки берутся из превью: архив может быть недоступен."""
    archive = Path(analyzed.archive.path)
    archive.rename(archive.with_name("archive-gone"))
    try:
        conn = db.connect(analyzed.storage.database)
        try:
            result = quality.analyze(analyzed, conn, restart=True)
        finally:
            conn.close()
        assert result.status == "completed"
        assert result.counters.errors == 0
        assert result.counters.from_original == 0
    finally:
        archive.with_name("archive-gone").rename(archive)


# --- серии ------------------------------------------------------------------

@pytest.fixture
def with_series(analyzed):
    assert run_cli(Path(analyzed.project_root), "quality", "series") == cli.EXIT_OK
    return analyzed


def test_series_groups_the_burst_only(with_series):
    """Разные сюжеты, снятые подряд, в одну серию не склеиваются."""
    rows = query(with_series, "SELECT id, member_count FROM series")
    assert len(rows) == 1
    assert rows[0]["member_count"] == 2

    members = query(with_series,
                    "SELECT f.rel_path FROM series_members m "
                    "JOIN media_files f ON f.id = m.media_id ORDER BY m.rank")
    names = [PureWindowsPath(row["rel_path"]).name for row in members]
    assert names == ["burst_1.jpg", "burst_2.jpg"]
    assert "other.jpg" not in names


def test_best_frame_of_the_series_is_the_sharp_one(with_series):
    row = query(with_series, "SELECT best_media_id, best_source FROM series")[0]
    assert row["best_media_id"] == media_id_of(with_series, "burst_1.jpg")
    assert row["best_source"] == "score"


def test_series_needs_visual_proximity(analyzed):
    """Без перцептивного хеша соседние по времени разные кадры склеились бы."""
    conn = db.connect(analyzed.storage.database, read_only=True)
    try:
        groups = quality.find_series(conn, window=60)
    finally:
        conn.close()
    assert len(groups) == 1
    assert {PureWindowsPath(row["rel_path"]).name for row in groups[0]} == {"burst_1.jpg",
                                                                 "burst_2.jpg"}


@pytest.mark.parametrize("state", [None, "deleted", "missing"])
def test_manual_best_survives_a_rebuild(with_series, state):
    series_id = query(with_series, "SELECT id FROM series")[0]["id"]
    worse = media_id_of(with_series, "burst_2.jpg")

    conn = db.connect(with_series.storage.database)
    try:
        quality.set_best(conn, series_id, worse)
        if state:
            removed = conn.execute(
                "SELECT id FROM media_files WHERE id NOT IN "
                "(SELECT media_id FROM series_members)").fetchone()[0]
            conn.execute("INSERT INTO series_members (series_id, media_id, rank) VALUES (?,?,3)",
                         (series_id, removed))
            conn.execute("UPDATE series SET member_count = 3 WHERE id = ?", (series_id,))
            conn.execute("UPDATE media_files SET state = ? WHERE id = ?",
                         (state, removed))
        conn.commit()
        quality.build_series(with_series, conn)
    finally:
        conn.close()

    row = query(with_series, "SELECT best_media_id, best_source FROM series")[0]
    assert row["best_media_id"] == worse
    assert row["best_source"] == "manual"


def test_manual_best_renumbers_the_whole_series(with_series):
    """После ручной смены лучшего ранги остаются 1..N — без дырок и без N+1.

    Прежний сдвиг «всем +1, новому 1» оставлял одному из членов номер за
    пределом серии и дырку на месте, откуда ушёл новый лучший
    (FINDINGS, 2026-08-15).
    """
    series_id = query(with_series, "SELECT id FROM series")[0]["id"]
    conn = db.connect(with_series.storage.database)
    try:
        # Третий член нужен, чтобы сдвиг было видно: на двух кадрах он случайно
        # даёт ту же нумерацию, что и пересчёт.
        conn.execute("INSERT INTO series_members (series_id, media_id, rank) "
                     "VALUES (?,?,3)",
                     (series_id, media_id_of(with_series, "other.jpg")))
        conn.commit()
        quality.set_best(conn, series_id, media_id_of(with_series, "burst_2.jpg"))
        conn.commit()
    finally:
        conn.close()

    ranks = {row["media_id"]: row["rank"] for row in query(
        with_series, "SELECT media_id, rank FROM series_members")}
    assert sorted(ranks.values()) == [1, 2, 3]
    assert ranks[media_id_of(with_series, "burst_2.jpg")] == 1


def test_zero_score_is_not_treated_as_missing(with_series):
    """Ноль — законная оценка, а не «оценки нет».

    Сводная оценка нормирована по медиане набора, и у медианного кадра она
    равна нулю ровно. Подстановка `score or -99.0` считала такой кадр пустым, и
    он оказывался хуже кадров с отрицательной оценкой (FINDINGS, 2026-09-19).
    """
    series_id = query(with_series, "SELECT id FROM series")[0]["id"]
    zero = media_id_of(with_series, "burst_1.jpg")
    below = media_id_of(with_series, "burst_2.jpg")
    other = media_id_of(with_series, "other.jpg")

    conn = db.connect(with_series.storage.database)
    try:
        conn.execute("INSERT INTO series_members (series_id, media_id, rank) "
                     "VALUES (?,?,3)", (series_id, other))
        conn.execute("UPDATE quality_results SET score = 0.0 WHERE media_id = ?",
                     (zero,))
        conn.execute("UPDATE quality_results SET score = -1.0 WHERE media_id = ?",
                     (below,))
        conn.commit()
        quality.set_best(conn, series_id, other)
        conn.commit()
    finally:
        conn.close()

    ranks = {row["media_id"]: row["rank"] for row in query(
        with_series, "SELECT media_id, rank FROM series_members")}
    assert ranks[other] == 1
    assert ranks[zero] == 2
    assert ranks[below] == 3


def test_series_runs_are_recorded_under_their_own_stage(with_series):
    """Пересборка серий — не проход резкости, и в журнале прогонов она своя.

    `build_series` открывал прогон через `open_run` этапа 4a, и серии числились в
    `analysis_runs` как `quality`: интерфейс и карточка незавершённых прогонов
    называли пересборку серий проходом резкости, `series.analysis_run_id` и
    отметка реестра зависимостей ссылались на прогон чужого этапа, а старт
    одного этапа закрывал «идущий» прогон другого (FINDINGS, 2026-09-26).
    """
    stages = query(with_series, "SELECT DISTINCT r.stage FROM series s "
                                "JOIN analysis_runs r ON r.id = s.analysis_run_id")
    assert stages == [{"stage": "series"}]
    stamped = query(with_series, "SELECT r.stage FROM artifact_state a "
                                 "JOIN analysis_runs r ON r.id = a.run_id "
                                 "WHERE a.artifact = 'series'")
    assert stamped == [{"stage": "series"}]

    conn = db.connect(with_series.storage.database)
    try:
        cursor = conn.execute(
            "INSERT INTO analysis_runs (stage, app_version, started_at, status) "
            "VALUES ('quality', '0', '2026-09-26T00:00:00+00:00', 'running')")
        conn.commit()
        quality.build_series(with_series, conn)
        status = conn.execute("SELECT status FROM analysis_runs WHERE id = ?",
                              (cursor.lastrowid,)).fetchone()["status"]
    finally:
        conn.close()
    assert status == "running", "серии закрывают только свои прогоны"


def test_set_best_refuses_a_stranger(with_series):
    series_id = query(with_series, "SELECT id FROM series")[0]["id"]
    conn = db.connect(with_series.storage.database)
    try:
        with pytest.raises(ValueError):
            quality.set_best(conn, series_id, media_id_of(with_series, "other.jpg"))
    finally:
        conn.close()


# --- экспорт ----------------------------------------------------------------

def test_candidates_list_the_worst_frames_and_nothing_is_deleted(with_series):
    archive = Path(with_series.archive.path)
    before = sorted(path.name for path in archive.rglob("*.jpg"))

    assert run_cli(Path(with_series.project_root), "export", "candidates") == cli.EXIT_OK
    target = Path(with_series.storage.exports) / "candidates-to-drop.csv"
    text = target.read_text(encoding="utf-8-sig")
    header, *rows = [line for line in text.splitlines() if line.strip()]

    assert header.startswith("reason;media_id;rel_path")
    worst = [line for line in rows if "burst_2.jpg" in line]
    assert len(worst) == 1
    assert "худший кадр серии" in worst[0]
    assert "burst_1.jpg" in worst[0]          # что предлагается оставить взамен
    assert not [line for line in rows if "other.jpg" in line]

    assert sorted(path.name for path in archive.rglob("*.jpg")) == before


# --- интерфейс --------------------------------------------------------------

@pytest.fixture
def client(with_series):
    for server in serve(with_series):
        session = Client(server)
        session.login()

        def request(method: str, path: str, body=None):
            headers = ({"Origin": f"http://127.0.0.1:{session.port}"}
                       if body is not None else None)
            return session.request(method, path, body=body, headers=headers)

        def post(path: str, fields: dict):
            return session.post(path, fields)

        yield request, post, with_series


def test_blur_sorting_puts_the_worst_first(client):
    request, _, config = client
    _, _, payload = request("GET", "/day/2020-07-04?sort=blur")
    body = payload.decode("utf-8")
    assert "самые размытые сверху" in body

    # В этом порядке серии не сворачиваются: иначе смазанный кадр был бы скрыт
    # за лучшим кадром своей серии — ровно тот, ради которого список открывают.
    positions = {name: body.find(name) for name in ("burst_1.jpg", "burst_2.jpg",
                                                    "other.jpg")}
    assert all(position >= 0 for position in positions.values())
    assert positions["burst_2.jpg"] < positions["burst_1.jpg"]
    assert positions["burst_2.jpg"] < positions["other.jpg"]


def test_series_is_collapsed_in_the_grid(client):
    request, _, config = client
    _, _, payload = request("GET", "/day/2020-07-04")
    body = payload.decode("utf-8")
    # Три файла, но серия свёрнута: ячеек две, и показан лучший кадр серии.
    assert body.count('class="cell"') == 2
    assert "серия из 2" in body
    assert "burst_1.jpg" in body


def test_card_shows_the_series_and_lets_you_change_the_best(client):
    request, post, config = client
    worse = media_id_of(config, "burst_2.jpg")

    _, _, payload = request("GET", f"/media/{worse}")
    body = payload.decode("utf-8")
    assert "Серия из 2" in body
    assert "сделать лучшим" in body
    assert "Резкость" in body

    series_id = query(config, "SELECT id FROM series")[0]["id"]
    status, _, _ = post("/series/best", {"series": str(series_id),
                                         "media": str(worse)})
    assert status == 303
    row = query(config, "SELECT best_media_id, best_source FROM series")[0]
    assert row["best_media_id"] == worse
    assert row["best_source"] == "manual"


def test_changing_the_best_frame_requires_csrf(client):
    request, _, config = client
    series_id = query(config, "SELECT id FROM series")[0]["id"]
    worse = media_id_of(config, "burst_2.jpg")
    status, _, _ = request("POST", "/series/best",
                           urlencode({"series": series_id, "media": worse}))
    assert status == 403
    assert query(config, "SELECT best_source FROM series")[0]["best_source"] == "score"
