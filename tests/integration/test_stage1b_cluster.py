"""Приёмка этапа 1b.1: кластеризация лиц и разметка кластеров.

Проверки плана (PLAN-dashboard.md, разделы 5.2 и 11):

* блочный kNN совпадает с наивным перебором — это проверка реализации;
* разбиение не зависит от порядка входа: номера кластеров меняются, состав нет;
* граф взаимный — одностороннее соседство не создаёт ребра, потому что один
  ошибочный мост склеивает двух людей целиком;
* лицо нижнего бина качества не может быть ядром и потому не связывает
  соседние кластеры через себя;
* полный прогон отказывается работать с порогом, для которого не считалась
  развёртка;
* пересчёт кластеров не трогает ни одного решения человека;
* лица, подтверждённые за разных людей, не оказываются в одном кластере;
* матрица эмбеддингов на диске числится биометрией: `purge derived` её уносит;
* разметка кластера в интерфейсе отклоняется, пока проверочная выборка не
  зафиксирована. Это единственное необратимое свойство проекта, и защищает его
  отказ, а не предупреждение.

Модель здесь не запускается: эмбеддинги задаются синтетическими векторами.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from photoorg import db, purge
from photoorg.config import load, writable_dirs
from photoorg.faces import cluster, embcache, identity, people as people_mod, \
    runner, validation
from photoorg.media import cache
from photoorg.review import ReviewError

from ..conftest import Client, serve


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
        "VALUES ('\\\\\\\\host\\\\share', 1, '2026-08-06T00:00:00+00:00')")
    connection.commit()
    yield connection
    connection.close()


def unit(values) -> np.ndarray:
    vector = np.asarray(values, dtype=np.float32)
    return (vector / np.linalg.norm(vector)).astype(np.float32)


def person_vector(seed: int, *, noise: float = 0.0, size: int = 16) -> np.ndarray:
    base = np.zeros(size, dtype=np.float32)
    base[seed % size] = 1.0
    if noise:
        drift = np.zeros(size, dtype=np.float32)
        drift[(seed + 1) % size] = noise
        base = base + drift
    return unit(base)


def add_media(conn, rel_path: str, taken: str) -> int:
    cursor = conn.execute(
        "INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, size, "
        "state, format, first_seen_at) VALUES (1, ?, ?, 1000, 'indexed', 'jpeg', ?)",
        (rel_path, rel_path.lower(), taken))
    media_id = int(cursor.lastrowid)
    conn.execute(
        "INSERT INTO media_metadata (media_id, datetime_original, updated_at) "
        "VALUES (?, ?, ?)", (media_id, taken, taken))
    return media_id


def open_run(conn) -> int:
    cursor = conn.execute(
        "INSERT INTO analysis_runs (stage, app_version, model_name, started_at, "
        "status) VALUES ('faces', '0', ?, '2026-08-06T00:00:00+00:00', 'completed')",
        (runner.signature(),))
    return int(cursor.lastrowid)


def face_payload(ordinal: int, vector: np.ndarray, *,
                 quality_bin: str = identity.BIN_HIGH) -> dict:
    box = (0.1 + ordinal * 0.2, 0.1, 0.15, 0.15)
    return {
        "ordinal": ordinal, "bbox": box, "geom_key": identity.geom_key(*box),
        "landmarks": json.dumps([[0.1, 0.1]] * 5), "det_score": 0.9,
        "face_px": 200.0, "sharpness": 120.0, "frontality": 1.0,
        "quality": 0.9 if quality_bin == identity.BIN_HIGH else 0.2,
        "quality_bin": quality_bin, "truncated": 0, "vector": vector,
        "crop": b"crop",
    }


def store_face(conn, config, media_id: int, vector: np.ndarray, *, run_id: int,
               quality_bin: str = identity.BIN_HIGH) -> int:
    counters, staged = runner.FaceCounters(), []
    crops = cache.face_crops_root(config.storage.cache)
    ids = runner.replace_faces(
        conn, run_id, media_id, [face_payload(0, vector, quality_bin=quality_bin)],
        crops_root=crops, model_name="test.onnx", model_sha256="0" * 64,
        counters=counters, staged=staged)
    conn.commit()
    runner.publish_crops(conn, crops, staged, counters=counters)
    return ids[0]


@pytest.fixture
def archive(conn, config):
    """Два человека по шесть кадров: каждый кадр — своя папка-событие."""
    faces: dict[str, list[int]] = {"anna": [], "boris": []}
    run_id = open_run(conn)
    for index in range(6):
        media_id = add_media(conn, f"2020\\anna-{index}\\IMG.jpg",
                             f"2020-05-{index + 1:02d}T10:00:00")
        faces["anna"].append(store_face(
            conn, config, media_id, person_vector(1, noise=0.02 * index),
            run_id=run_id))
    for index in range(6):
        media_id = add_media(conn, f"2020\\boris-{index}\\IMG.jpg",
                             f"2020-06-{index + 1:02d}T10:00:00")
        faces["boris"].append(store_face(
            conn, config, media_id, person_vector(5, noise=0.02 * index),
            run_id=run_id))
    validation.freeze(conn)
    conn.commit()
    return faces


def sweep_first(config, conn, eps: float) -> None:
    """Развёртка — предусловие полного прогона, а не украшение отчёта."""
    cluster.sweep(config, conn, eps_values=(eps,))


# --- арифметика -------------------------------------------------------------

def test_block_knn_matches_the_naive_search():
    """Проверка реализации, а не качества кластеров: качество меряется метками."""
    rng = np.random.default_rng(20260806)
    vectors = rng.normal(size=(300, 16)).astype(np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)

    index, score = cluster.neighbors(vectors, k=7, eps=-1.0, block=64)
    similarity = (vectors @ vectors.T).astype(np.float32)
    np.fill_diagonal(similarity, -2.0)
    expected = np.argsort(-similarity, axis=1, kind="stable")[:, :7]

    assert (index == expected).all()
    assert np.allclose(score[0], similarity[0][expected[0]], atol=1e-6)


def partition_of(labels: list[int]) -> set[frozenset[int]]:
    groups: dict[int, set[int]] = {}
    for node, label in enumerate(labels):
        if label != cluster.NOISE:
            groups.setdefault(label, set()).add(node)
    return {frozenset(item) for item in groups.values()}


def test_partition_does_not_depend_on_the_order_of_input():
    """Номера кластеров при перестановке меняются, состав групп — нет."""
    rng = np.random.default_rng(7)
    blocks = []
    for seed in range(4):
        center = person_vector(seed * 3, size=16)
        for step in range(5):
            noise = rng.normal(scale=0.05, size=16).astype(np.float32)
            blocks.append(unit(center + noise * (step + 1) * 0.2))
    vectors = np.stack(blocks)

    straight = cluster.partition(vectors, eps=0.8, min_samples=3)
    order = rng.permutation(len(vectors))
    shuffled = cluster.partition(vectors[order], eps=0.8, min_samples=3)

    back = {frozenset(int(order[node]) for node in group)
            for group in partition_of(shuffled.labels)}
    assert back == partition_of(straight.labels)


def test_one_sided_neighbourhood_does_not_create_an_edge():
    """Мост, который считает соседями, но соседом не считается, кластер не склеивает."""
    core = [unit(person_vector(1) + person_vector(2) * 0.01 * step)
            for step in range(5)]
    # Лицо на равном расстоянии от всех членов группы: их собственные соседи
    # ближе, поэтому в их список оно не попадает, а они в его — попадают.
    bridge = unit(person_vector(1) + person_vector(9) * 0.6)
    vectors = np.stack([*core, bridge])

    index, _ = cluster.neighbors(vectors, k=3, eps=0.5)
    adjacency = cluster.mutual_graph(index, _)
    assert adjacency[5] == []

    found = cluster.partition(vectors, eps=0.5, min_samples=3, k=3)
    assert found.labels[5] == cluster.NOISE
    assert len(found.clusters) == 1


def test_low_quality_face_cannot_bridge_two_groups():
    """Нижний бин может примкнуть к кластеру, но не связать через себя два."""
    left = [unit(person_vector(1) + person_vector(3) * 0.02 * step) for step in range(3)]
    right = [unit(person_vector(2) + person_vector(3) * 0.02 * step) for step in range(3)]
    bridge = unit(person_vector(1) + person_vector(2))
    vectors = np.stack([*left, *right, bridge])

    allowed = np.array([True] * 6 + [False])
    guarded = cluster.partition(vectors, eps=0.6, min_samples=3, core_allowed=allowed)
    assert len(guarded.clusters) == 2

    # Без ограничения тот же мост делает из двух людей одного — ровно та ошибка,
    # ради которой ограничение и введено.
    merged = cluster.partition(vectors, eps=0.6, min_samples=3)
    assert len(merged.clusters) == 1


def test_shared_neighbourhood_gives_the_same_partition_as_a_fresh_one():
    """Развёртка считает соседство один раз — результат обязан быть тот же.

    Отбор двадцати ближайших от порога не зависит, порог лишь отсекает рёбра. Но
    «обязан» — это утверждение о коде, а не о намерении, поэтому оно проверено.
    """
    rng = np.random.default_rng(11)
    vectors = rng.normal(size=(120, 16)).astype(np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    shared = cluster.neighbors(vectors, eps=0.1)

    for eps in (0.1, 0.25, 0.4):
        fresh = cluster.partition(vectors, eps=eps, min_samples=3)
        reused = cluster.partition(vectors, eps=eps, min_samples=3,
                                   precomputed=shared)
        assert partition_of(reused.labels) == partition_of(fresh.labels)


def test_pairwise_metrics_count_the_same_pairs_as_the_brute_force():
    labels = [0, 0, 1, 1, 1, cluster.NOISE]
    truth = {0: 10, 1: 10, 2: 20, 3: 20, 4: 10, 5: 30}
    result = cluster.evaluate(labels, truth)

    marked = [node for node in sorted(truth) if labels[node] != cluster.NOISE]
    together = same = both = 0
    for left in range(len(marked)):
        for right in range(left + 1, len(marked)):
            first, second = marked[left], marked[right]
            together += labels[first] == labels[second]
            same += truth[first] == truth[second]
            both += (labels[first] == labels[second]
                     and truth[first] == truth[second])
    assert result["precision"] == pytest.approx(both / together)
    assert result["recall"] == pytest.approx(both / same)
    assert result["merges"] == 1 and result["splits"] == 1


# --- прогон по базе ---------------------------------------------------------

def test_full_run_refuses_a_threshold_that_was_never_measured(config, conn, archive):
    with pytest.raises(ReviewError) as error:
        cluster.run(config, conn, eps=0.9)
    assert "развёртка не считалась" in str(error.value)

    sweep_first(config, conn, 0.9)
    result = cluster.run(config, conn, eps=0.9)
    assert result.status == "completed"


def test_run_refuses_a_database_without_the_cluster_tables(config, conn, archive):
    """Отказ приходит до счёта, а не после четырёх минут полного перебора."""
    sweep_first(config, conn, 0.9)
    conn.execute("DROP TABLE face_cluster_members")
    conn.execute("DROP TABLE face_clusters")
    conn.commit()

    with pytest.raises(ReviewError) as error:
        cluster.run(config, conn, eps=0.9)
    assert "photoorg init" in str(error.value)


def test_reclustering_does_not_touch_manual_decisions(config, conn, archive):
    person_id = people_mod.add_person(conn, "Анна")
    people_mod.confirm(conn, archive["anna"][0], person_id,
                       crops_root=cache.face_crops_root(config.storage.cache),
                       keep_crops=True)
    conn.commit()
    before = [dict(row) for row in conn.execute(
        "SELECT media_id, geom_key, person_id, status, source FROM face_assignments "
        "ORDER BY id")]

    sweep_first(config, conn, 0.9)
    first = cluster.run(config, conn, eps=0.9)
    second = cluster.run(config, conn, eps=0.9)

    after = [dict(row) for row in conn.execute(
        "SELECT media_id, geom_key, person_id, status, source FROM face_assignments "
        "ORDER BY id")]
    assert after == before
    assert first.counters.clusters == second.counters.clusters
    # Прежние строки кластеров удалены целиком: у них нет состояния, которое
    # стоило бы переносить между прогонами.
    runs = {row["analysis_run_id"] for row in conn.execute(
        "SELECT DISTINCT analysis_run_id FROM face_clusters")}
    assert runs == {second.run_id}


def test_manual_decision_removes_the_direct_edge(config, conn, archive):
    """Запрет связи действует на ребро — и ровно это здесь и проверяется."""
    anna = people_mod.add_person(conn, "Анна")
    boris = people_mod.add_person(conn, "Борис")
    crops = cache.face_crops_root(config.storage.cache)
    people_mod.confirm(conn, archive["anna"][0], anna, crops_root=crops,
                       keep_crops=True)
    people_mod.confirm(conn, archive["anna"][1], boris, crops_root=crops,
                       keep_crops=True)
    conn.commit()

    matrix = embcache.load(conn, config.storage.cache)
    forbidden = cluster.constraints(conn, matrix.face_ids)
    positions = matrix.position_of()
    left = positions[archive["anna"][0]]
    right = positions[archive["anna"][1]]
    assert forbidden(left, right)

    index, score = cluster.neighbors(matrix.vectors, k=5, eps=0.5)
    assert right not in cluster.mutual_graph(index, score, forbidden=forbidden)[left]


def test_a_cluster_holding_two_confirmed_people_is_called_mixed(config, conn,
                                                                archive):
    """Транзитивную склейку алгоритм не предотвращает — он обязан её назвать."""
    anna = people_mod.add_person(conn, "Анна")
    boris = people_mod.add_person(conn, "Борис")
    crops = cache.face_crops_root(config.storage.cache)
    people_mod.confirm(conn, archive["anna"][0], anna, crops_root=crops,
                       keep_crops=True)
    people_mod.confirm(conn, archive["anna"][1], boris, crops_root=crops,
                       keep_crops=True)
    conn.commit()

    sweep_first(config, conn, 0.5)
    cluster.run(config, conn, eps=0.5)

    mixed = conn.execute(
        "SELECT people_inside FROM face_clusters WHERE id = ("
        " SELECT cluster_id FROM face_cluster_members WHERE face_id = ?)",
        (archive["anna"][0],)).fetchone()
    assert mixed["people_inside"] == 2


def cluster_of(conn, face_id: int) -> int:
    return int(conn.execute(
        "SELECT cluster_id FROM face_cluster_members WHERE face_id = ?",
        (face_id,)).fetchone()["cluster_id"])


def members_of(conn, cluster_id: int) -> list[int]:
    return [int(row["face_id"]) for row in conn.execute(
        "SELECT face_id FROM face_cluster_members WHERE cluster_id = ?",
        (cluster_id,))]


def test_confirming_a_cluster_names_it_without_reclustering(config, conn, archive):
    """Подсказка обязана следовать за разметкой, а не за прогоном.

    Иначе человек подтверждает кластер, возвращается к списку и видит там
    «человек не назван» — экран сообщает состояние на момент кластеризации и тем
    самым отрицает только что сделанную работу.
    """
    sweep_first(config, conn, 0.9)
    cluster.run(config, conn, eps=0.9)
    anna = people_mod.add_person(conn, "Анна")
    cluster_id = cluster_of(conn, archive["anna"][0])

    people_mod.confirm_batch(conn, members_of(conn, cluster_id), anna,
                             crops_root=cache.face_crops_root(config.storage.cache),
                             keep_crops=True)
    conn.commit()

    row = conn.execute(
        "SELECT likely_person_id, likely_votes, people_inside FROM face_clusters "
        "WHERE id = ?", (cluster_id,)).fetchone()
    assert row["likely_person_id"] == anna
    assert row["likely_votes"] > 0
    assert row["people_inside"] == 1


def test_single_decision_renames_the_cluster_it_belongs_to(config, conn, archive):
    """Тот же кэш обязан обновляться и с очереди лиц, где решают по одному."""
    sweep_first(config, conn, 0.9)
    cluster.run(config, conn, eps=0.9)
    boris = people_mod.add_person(conn, "Борис")
    cluster_id = cluster_of(conn, archive["boris"][0])

    people_mod.confirm(conn, archive["boris"][0], boris,
                       crops_root=cache.face_crops_root(config.storage.cache),
                       keep_crops=True)
    conn.commit()

    row = conn.execute("SELECT likely_person_id, people_inside FROM face_clusters "
                       "WHERE id = ?", (cluster_id,)).fetchone()
    assert row["likely_person_id"] == boris
    assert row["people_inside"] == 1


def test_undoing_a_batch_takes_the_name_off_the_cluster(config, conn, archive):
    """Отмена пакета возвращает и подсказку: имя без решений — ложь экрана."""
    sweep_first(config, conn, 0.9)
    cluster.run(config, conn, eps=0.9)
    anna = people_mod.add_person(conn, "Анна")
    cluster_id = cluster_of(conn, archive["anna"][0])
    batch_id, _ = people_mod.confirm_batch(
        conn, members_of(conn, cluster_id), anna,
        crops_root=cache.face_crops_root(config.storage.cache), keep_crops=True)
    conn.commit()

    people_mod.undo_batch(conn, batch_id)
    conn.commit()

    row = conn.execute("SELECT likely_person_id, likely_votes, people_inside "
                       "FROM face_clusters WHERE id = ?", (cluster_id,)).fetchone()
    assert row["likely_person_id"] is None
    assert row["likely_votes"] == 0
    assert row["people_inside"] == 0


def test_cluster_members_and_report_describe_the_same_run(config, conn, archive):
    sweep_first(config, conn, 0.9)
    result = cluster.run(config, conn, eps=0.9)
    report = cluster.write_report(config, result).read_text(encoding="utf-8")

    total = conn.execute(
        "SELECT COUNT(*) AS n FROM face_cluster_members").fetchone()["n"]
    assert total == result.counters.clustered
    assert f"| clusters | {result.counters.clusters} |" in report
    assert "Чистота не измерена: ручных меток нет" in report


def test_sweep_report_says_when_purity_was_not_measured(config, conn, archive):
    result = cluster.sweep(config, conn, eps_values=(0.7, 0.9))
    text = cluster.write_sweep_report(config, result).read_text(encoding="utf-8")
    assert result.labelled == 0
    assert "чистота не измерена" in text.lower()
    assert cluster.calibrated_eps(conn) == [0.7, 0.9]


# --- кэш эмбеддингов --------------------------------------------------------

def test_embedding_matrix_is_cached_and_purged_as_biometry(config, conn, archive):
    matrix = embcache.load(conn, config.storage.cache)
    assert len(matrix) == 12 and not matrix.from_cache
    again = embcache.load(conn, config.storage.cache)
    assert again.from_cache and (np.asarray(again.vectors) == matrix.vectors).all()

    root = Path(embcache.root(config.storage.cache))
    assert list(root.glob("*.npy"))

    result = purge.everything(config, conn, embeddings=True)
    conn.commit()
    purge.finalize(config, conn, result)
    assert result.embedding_cache >= 1
    assert not list(root.glob("*.npy"))


def test_stale_matrix_is_replaced_when_the_set_of_faces_changes(config, conn, archive):
    embcache.load(conn, config.storage.cache)
    media_id = add_media(conn, "2020\\extra\\IMG.jpg", "2020-07-01T10:00:00")
    store_face(conn, config, media_id, person_vector(3), run_id=open_run(conn))
    conn.commit()

    matrix = embcache.load(conn, config.storage.cache)
    assert len(matrix) == 13 and not matrix.from_cache
    root = Path(embcache.root(config.storage.cache))
    assert len(list(root.glob("vectors-*.npy"))) == 1


# --- интерфейс --------------------------------------------------------------

@pytest.fixture
def clustered(config, conn, archive):
    sweep_first(config, conn, 0.9)
    result = cluster.run(config, conn, eps=0.9)
    conn.commit()
    return result


@pytest.fixture
def client(config, conn, clustered):
    conn.commit()
    for server in serve(config):
        session = Client(server, face_conn=conn)
        session.login()
        yield session


def first_cluster(conn) -> int:
    return int(conn.execute(
        "SELECT id FROM face_clusters ORDER BY size DESC, id LIMIT 1").fetchone()["id"])


def test_cluster_pages_show_groups_and_their_faces(client, conn):
    status, _, payload = client.get("/faces/clusters")
    assert status == 200
    text = payload.decode("utf-8")
    assert "Кластеры лиц" in text and "лиц в кластерах" in text

    status, _, payload = client.get(f"/faces/cluster/{first_cluster(conn)}")
    assert status == 200
    assert "Это он" in payload.decode("utf-8")


def test_last_full_cluster_page_has_no_next_link(client, conn, monkeypatch):
    from photoorg.web.routes import pages

    total = conn.execute("SELECT COUNT(*) FROM face_clusters").fetchone()[0]
    assert total > 1
    monkeypatch.setattr(pages, "CLUSTERS_PAGE", total)
    status, _, payload = client.get("/faces/clusters?all=1")
    assert status == 200
    assert "следующие →" not in payload.decode("utf-8")

    monkeypatch.setattr(pages, "CLUSTERS_PAGE", 1)
    status, _, payload = client.get("/faces/clusters?all=1")
    assert status == 200
    assert "следующие →" in payload.decode("utf-8")


def test_new_person_is_created_from_a_cluster_and_faces_confirmed(client, conn):
    cluster_id = first_cluster(conn)
    faces = [str(row["face_id"]) for row in conn.execute(
        "SELECT face_id FROM face_cluster_members WHERE cluster_id = ?", (cluster_id,))]

    status, _, _ = client.post(f"/faces/cluster/{cluster_id}",
                               {"action": "new", "name": "Анна", "face": faces})
    assert status == 303

    person = conn.execute("SELECT id, name FROM people").fetchone()
    assert person["name"] == "Анна"
    confirmed = conn.execute(
        "SELECT COUNT(*) AS n FROM face_assignments WHERE status = 'confirmed' "
        "AND person_id = ? AND source = 'batch'", (person["id"],)).fetchone()["n"]
    assert confirmed == len(faces)


def test_whole_cluster_can_be_declared_absent_from_the_directory(client, conn):
    cluster_id = first_cluster(conn)
    faces = [str(row["face_id"]) for row in conn.execute(
        "SELECT face_id FROM face_cluster_members WHERE cluster_id = ?", (cluster_id,))]

    status, _, _ = client.post(f"/faces/cluster/{cluster_id}",
                               {"action": "none", "face": faces})
    assert status == 303
    distractors = conn.execute(
        "SELECT COUNT(*) AS n FROM face_assignments "
        "WHERE status = 'not-in-directory'").fetchone()["n"]
    assert distractors == len(faces)
    batches = [row[0] for row in conn.execute(
        "SELECT DISTINCT batch_id FROM face_assignments WHERE status = 'not-in-directory'")]
    assert len(batches) == 1
    assert client.post("/session/decide", {"kind": "faces", "action": "undo", "batch": batches[0]})[0] == 303
    assert conn.execute("SELECT 1 FROM face_assignments WHERE status = 'not-in-directory'").fetchone() is None


def test_new_cluster_person_reuses_the_directory_entry_after_archive_commit_failure(client, conn, monkeypatch):
    from photoorg.web.routes import actions

    cluster_id = first_cluster(conn)
    faces = [row["face_id"] for row in conn.execute(
        "SELECT face_id FROM face_cluster_members WHERE cluster_id = ?", (cluster_id,))]
    write = actions.write

    def interrupt(item, operation):
        def fail_before_catalog_commit(handle):
            operation(handle)
            raise actions.Denied(503, "Прерван коммит каталога")

        return write(item, fail_before_catalog_commit)

    fields = {"action": "new", "name": "Анна", "face": faces}
    with monkeypatch.context() as patch:
        patch.setattr(actions, "write", interrupt)
        assert client.post(f"/faces/cluster/{cluster_id}", fields)[0] == 503
    assert conn.execute("SELECT COUNT(*) FROM people").fetchone()[0] == 0
    assert client.post(f"/faces/cluster/{cluster_id}", fields)[0] == 303
    assert conn.execute("SELECT COUNT(*) FROM people").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM face_assignments").fetchone()[0] == len(faces)


def test_undo_reject_refuses_to_restore_an_exclusive_face_on_top_of_a_new_person(conn, archive):
    face = archive["anna"][0]
    first, second = people_mod.add_person(conn, "Анна"), people_mod.add_person(conn, "Борис")
    people_mod.confirm(conn, face, first)
    people_mod.reject(conn, face, first, batch_id="before-new-confirmation")
    people_mod.confirm(conn, face, second)
    with pytest.raises(ReviewError, match="рамку.*занимает"):
        people_mod.undo_batch(conn, "before-new-confirmation")
    current = conn.execute("SELECT person_id FROM face_assignments WHERE face_id = ? "
                           "AND status = 'confirmed'", (face,)).fetchall()
    assert [row[0] for row in current] == [second]


def test_mixed_cluster_can_be_split_without_touching_decisions(client, conn):
    cluster_id = first_cluster(conn)
    faces = [str(row["face_id"]) for row in conn.execute(
        "SELECT face_id FROM face_cluster_members WHERE cluster_id = ? "
        "ORDER BY face_id", (cluster_id,))]
    assert len(faces) > 2

    status, _, _ = client.post(f"/faces/cluster/{cluster_id}",
                               {"action": "split", "face": faces[:2]})
    assert status == 303

    rows = {row["id"]: dict(row) for row in conn.execute(
        "SELECT id, size, split_from FROM face_clusters")}
    child = [row for row in rows.values() if row["split_from"] == cluster_id]
    assert len(child) == 1 and child[0]["size"] == 2
    assert rows[cluster_id]["size"] == len(faces) - 2
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM face_assignments").fetchone()["n"] == 0


def test_both_parts_of_a_split_show_their_own_medoid(conn, archive, clustered):
    """Представителем отделённой группы становился первый отмеченный кадр, а
    исходная, отдав свой медоид, показывала лицо, которого в ней больше нет."""
    from photoorg.web.routes import actions  # noqa: PLC0415 — тянет FastAPI

    anna = sorted(archive["anna"])  # дрейф вектора растёт с номером кадра
    cluster_id = int(conn.execute(
        "SELECT cluster_id FROM face_cluster_members WHERE face_id = ?",
        (anna[0],)).fetchone()["cluster_id"])
    medoid = conn.execute("SELECT medoid_face_id FROM face_clusters WHERE id = ?",
                          (cluster_id,)).fetchone()["medoid_face_id"]
    moved = [anna[5], anna[2], anna[3]]
    assert medoid in moved, "проверка требует, чтобы медоид ушёл в отделённые"

    conn.execute("BEGIN IMMEDIATE")
    actions._split_cluster(conn, cluster_id, moved)
    conn.commit()

    rows = {row["split_from"]: row["medoid_face_id"] for row in conn.execute(
        "SELECT split_from, medoid_face_id FROM face_clusters "
        "WHERE id = ? OR split_from = ?", (cluster_id, cluster_id))}
    assert rows[cluster_id] == anna[3], "отделённой группе — её середину"
    assert rows[None] == anna[1], "исходной — медоид из оставшихся лиц"


def test_splitting_the_whole_cluster_is_refused(client, conn):
    cluster_id = first_cluster(conn)
    faces = [str(row["face_id"]) for row in conn.execute(
        "SELECT face_id FROM face_cluster_members WHERE cluster_id = ?", (cluster_id,))]
    status, _, payload = client.post(f"/faces/cluster/{cluster_id}",
                                     {"action": "split", "face": faces})
    assert status == 400
    assert "ничего не разделяет" in payload.decode("utf-8")


# --- поиск по образцу и по лицу ---------------------------------------------

def test_similar_faces_are_ranked_and_exclude_the_face_itself(config, conn, archive):
    from photoorg.faces import probe  # noqa: PLC0415

    matches = probe.similar_to(config, conn, archive["anna"][0], limit=5)
    assert archive["anna"][0] not in {row["face_id"] for row in matches}
    # Лица того же человека похожи сильнее, чем чужие: порядок обязан это
    # показывать, иначе список бесполезен.
    assert matches[0]["face_id"] in archive["anna"]
    assert matches[0]["similarity"] > matches[-1]["similarity"]


def test_probe_leaves_no_trace_of_the_uploaded_photo(config, conn, archive,
                                                     jpeg_factory, tmp_path):
    """«Не сохраняется нигде» — проверяемое утверждение, а не обещание."""
    from photoorg.faces import probe  # noqa: PLC0415

    class FakePipeline:
        """Модель не запускается: проверяется хранение, а не распознавание."""

        def faces(self, frame, *, with_embeddings=True):
            from photoorg.faces.detect import Detection  # noqa: PLC0415

            landmarks = np.array([[10.0, 10.0], [30.0, 10.0], [20.0, 20.0],
                                  [12.0, 30.0], [28.0, 30.0]], dtype=np.float32)
            detection = Detection(x1=5.0, y1=5.0, x2=40.0, y2=45.0, score=0.9,
                                  landmarks=landmarks)
            return [_FakeFace(detection, person_vector(1), frame[5:45, 5:40])]

    data = jpeg_factory(tmp_path / "sample.jpg", size=(120, 90)).read_bytes()
    # Матрица эмбеддингов собирается из архива при первом же поиске и следом
    # загруженной фотографии не является: снимок берётся после неё.
    embcache.load(conn, config.storage.cache)
    before = _snapshot(conn, config)

    result = probe.from_image(config, conn, data, pipeline=FakePipeline())
    assert result.faces_found == 1
    assert result.crop.startswith("data:image/jpeg;base64,")
    assert result.matches and result.matches[0]["face_id"] in archive["anna"]
    assert _snapshot(conn, config) == before


class _FakeFace:
    def __init__(self, detection, embedding, aligned):
        self.detection = detection
        self.embedding = embedding
        self.aligned = np.ascontiguousarray(aligned)


def _snapshot(conn, config) -> tuple:
    """Всё, что могло бы стать следом загруженной фотографии."""
    counts = tuple(conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
                   for table in ("media_files", "face_detections", "face_embeddings",
                                 "face_assignments", "face_suggestions", "audit_log"))
    files = tuple(sorted(str(item) for item in
                         Path(config.storage.cache).rglob("*") if item.is_file()))
    return counts, files


def test_probe_refuses_a_file_over_the_limit(config, conn, archive):
    from photoorg.faces import probe  # noqa: PLC0415

    with pytest.raises(ReviewError) as error:
        probe.from_image(config, conn, b"x" * (probe.MAX_UPLOAD + 1))
    assert "МБ" in str(error.value)


def test_probe_refuses_a_file_that_is_not_a_jpeg(config, conn, archive):
    from photoorg.faces import probe  # noqa: PLC0415
    from photoorg.media import decode  # noqa: PLC0415

    # Проверка идёт по содержимому: PNG с расширением .jpg отвергается так же.
    png = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    with pytest.raises((decode.UnsupportedFormat, decode.CorruptImage)):
        probe.from_image(config, conn, png)


def test_probe_page_and_similar_page_open(client, conn, archive):
    status, _, payload = client.get("/faces/probe")
    assert status == 200
    assert "не сохраняется нигде" in payload.decode("utf-8")

    status, _, payload = client.get(f"/faces/similar/{archive['anna'][0]}")
    assert status == 200
    assert "Похожие на лицо" in payload.decode("utf-8")


@pytest.fixture
def probe_client(config, conn, clustered, jpeg_factory, tmp_path):
    """Клиент с подменённым конвейером: ONNX в тестах не запускается."""
    conn.commit()
    for server in serve(config):
        session = Client(server)
        session.login()
        # Конвейер кешируется по архиву, а не один на процесс: у каждого архива
        # свой `[storage].models`, и единственный экземпляр достался бы тому,
        # чью страницу открыли первой.
        server.app._pipelines[server.app.default_id] = _FakePipeline()
        yield session


class _FakePipeline:
    def faces(self, frame, *, with_embeddings=True):
        from photoorg.faces.detect import Detection  # noqa: PLC0415

        landmarks = np.array([[10.0, 10.0], [30.0, 10.0], [20.0, 20.0],
                              [12.0, 30.0], [28.0, 30.0]], dtype=np.float32)
        return [_FakeFace(Detection(x1=5.0, y1=5.0, x2=40.0, y2=45.0, score=0.9,
                                    landmarks=landmarks),
                          person_vector(1), frame[5:45, 5:40])]


def multipart(session, data: bytes) -> tuple[bytes, str]:
    boundary = "----photoorgtest"
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"csrf\"\r\n\r\n"
        f"{session.session.csrf}\r\n".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; "
        "filename=\"sample.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n".encode(),
        data, b"\r\n", f"--{boundary}--\r\n".encode(),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def test_uploaded_photo_search_records_only_the_fact_of_searching(
        probe_client, conn, config, jpeg_factory, tmp_path):
    data = jpeg_factory(tmp_path / "probe.jpg", size=(120, 90)).read_bytes()
    body, content_type = multipart(probe_client, data)

    status, _, payload = probe_client.request(
        "POST", "/faces/probe", body=body,
        headers={"Content-Type": content_type,
                 "Origin": f"http://127.0.0.1:{probe_client.port}"})
    assert status == 200
    assert "Найдено:" in payload.decode("utf-8")

    row = conn.execute(
        "SELECT action, object_type, old_value, new_value FROM audit_log "
        "WHERE action = 'face-probe'").fetchone()
    assert row["old_value"] == "upload"
    # Ни имени файла, ни сходств, ни идентификаторов найденных лиц в журнале.
    assert "sample.jpg" not in str(dict(row))


def test_uploaded_photo_search_reports_a_busy_catalog(
        probe_client, conn, jpeg_factory, tmp_path, monkeypatch):
    from photoorg.web.deps import Archive  # noqa: PLC0415

    writable = Archive.writable

    def without_wait(archive):
        handle = writable(archive)
        handle.execute("PRAGMA busy_timeout = 0")
        return handle

    monkeypatch.setattr(Archive, "writable", without_wait)
    data = jpeg_factory(tmp_path / "busy.jpg", size=(120, 90)).read_bytes()
    body, content_type = multipart(probe_client, data)
    conn.execute("BEGIN IMMEDIATE")
    try:
        status, _, payload = probe_client.request(
            "POST", "/faces/probe", body=body,
            headers={"Content-Type": content_type,
                     "Origin": f"http://127.0.0.1:{probe_client.port}"})
    finally:
        conn.rollback()

    assert status == 503
    assert "База занята" in payload.decode("utf-8")
    assert conn.execute("SELECT 1 FROM audit_log WHERE action = 'face-probe'").fetchone() is None


def padded(data: bytes, target: int) -> bytes:
    """JPEG, дополненный до нужного размера комментарием APP-сегмента.

    Дополнять хвостом нельзя: разбор должен дойти до конца файла, а не
    остановиться на первом маркере конца изображения. Проще и надёжнее —
    повторить содержимое: тесту важен объём тела, а не сама картинка.
    """
    return data + b"\x00" * max(0, target - len(data))


def test_a_photo_larger_than_a_form_still_reaches_the_handler(
        probe_client, conn, config, jpeg_factory, tmp_path):
    """Обычная фотография весит больше 256 КиБ — общий предел форм отклонял её.

    Заявленная загрузка до 30 МиБ не доходила до обработчика вовсе: посредник
    отвечал 413 по `Content-Length` раньше, чем кто-либо смотрел на файл.
    """
    from photoorg.web import app as web_app  # noqa: PLC0415

    data = jpeg_factory(tmp_path / "big.jpg", size=(120, 90)).read_bytes()
    body, content_type = multipart(probe_client,
                                   padded(data, 2 * web_app.MAX_BODY_BYTES))
    assert len(body) > web_app.MAX_BODY_BYTES

    status, _, _ = probe_client.request(
        "POST", "/faces/probe", body=body,
        headers={"Content-Type": content_type,
                 "Origin": f"http://127.0.0.1:{probe_client.port}"})
    assert status == 200


def test_a_photo_beyond_the_upload_limit_is_refused(probe_client, jpeg_factory,
                                                    tmp_path):
    from photoorg.web import app as web_app  # noqa: PLC0415

    data = jpeg_factory(tmp_path / "huge.jpg", size=(120, 90)).read_bytes()
    body, content_type = multipart(probe_client,
                                   padded(data, web_app.MAX_UPLOAD_BODY_BYTES + 1))

    status, _, _ = probe_client.request(
        "POST", "/faces/probe", body=body,
        headers={"Content-Type": content_type,
                 "Origin": f"http://127.0.0.1:{probe_client.port}"})
    assert status == 413


def test_a_chunked_body_does_not_walk_around_the_limit(probe_client):
    """Заголовка длины у chunked-тела нет — предел обязан считать сами байты."""
    import http.client  # noqa: PLC0415

    from photoorg.web import app as web_app  # noqa: PLC0415

    connection = http.client.HTTPConnection("127.0.0.1", probe_client.port,
                                            timeout=30)
    try:
        # `skip_host`: без него `putrequest` добавляет свой `Host`, и в запросе
        # их оказывается два. h11 такой запрос отвергает целиком — сервер
        # отвечает 400 «Invalid HTTP request received» ещё до предела тела, то
        # есть проверка ловила бы разметку вместо размера.
        connection.putrequest("POST", "/a/main/faces/probe", skip_host=True)
        connection.putheader("Host", f"127.0.0.1:{probe_client.port}")
        connection.putheader("Origin", f"http://127.0.0.1:{probe_client.port}")
        connection.putheader("Cookie", probe_client.cookie)
        boundary = "----photoorgchunked"
        connection.putheader("Content-Type",
                             f"multipart/form-data; boundary={boundary}")
        connection.putheader("Transfer-Encoding", "chunked")
        connection.endheaders()
        head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; "
                "filename=\"huge.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n").encode()
        chunk = b"x" * (1 << 16)
        try:
            connection.send(b"%x\r\n" % len(head) + head + b"\r\n")
            for _ in range(web_app.MAX_UPLOAD_BODY_BYTES // len(chunk) + 2):
                connection.send(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
            connection.send(b"0\r\n\r\n")
        except OSError:
            # Сервер закрыл приём, не дочитав тело, — это и есть срабатывание.
            pass
        response = connection.getresponse()
        status, text = response.status, response.read()
    finally:
        connection.close()
    assert status == 413, text


def test_a_body_cut_by_a_disconnect_never_reaches_the_handler():
    """Оборванное тело — не короче форма, а другая форма.

    Посредник передавал обработчику всё, что успело прийти: хвост
    `media=123` становился `media=12`, то есть подтверждённое удаление в
    корзину называло кадр, которого человек не выбирал (FINDINGS, 2026-09-26).
    """
    import asyncio  # noqa: PLC0415

    from photoorg.web import app as web_app  # noqa: PLC0415

    reached = []

    async def handler(scope, receive, send):
        reached.append(await receive())

    messages = iter([
        {"type": "http.request", "body": b"csrf=x&confirm=1&media=12",
         "more_body": True},
        {"type": "http.disconnect"},
    ])

    async def receive():
        return next(messages)

    async def send(message):
        pass

    scope = {"type": "http", "method": "POST", "path": "/a/main/trash/send",
             "headers": []}
    asyncio.run(web_app.BodyLimit(handler)(scope, receive, send))
    assert reached == []


@pytest.mark.parametrize("body,label", [
    (b"--other-boundary\r\nnot a part at all\r\n", "чужая граница"),
    (b"----photoorgtest\r\nContent-Disposition: form-data\r\n", "нет ведущих дефисов"),
    (b"--" + b"a" * 4000 + b"\r\n", "граница длиннее объявленной"),
    (b"------photoorgtest\r\n" + b"Content-Disposition: form-data; "
     b'name="photo"; filename="x.jpg"\r\n' * 200, "двести заголовков одной части"),
    (b"", "пустое тело"),
])
def test_a_hostile_multipart_body_is_answered_not_swallowed(probe_client, body, label):
    """Разбор враждебного тела обязан кончаться ответом, а не работой парсера.

    Регрессия к обновлению `python-multipart` 0.0.22 → 0.0.32: шесть действующих
    advisory на этой версии — исчерпание CPU и памяти парсером
    (`api.osv.dev`, 2026-08-12). Проверяется наблюдаемое свойство, а не номер
    версии: конечный ответ за отведённое время и никаких 500.
    """
    status, _, _ = probe_client.request(
        "POST", "/faces/probe", body=body,
        headers={"Content-Type": "multipart/form-data; boundary=--photoorgtest",
                 "Origin": f"http://127.0.0.1:{probe_client.port}"})
    assert status in (400, 403, 413, 422), f"{label}: {status}"


def test_the_transport_limit_covers_the_domain_limit():
    """Два числа в разных слоях расходятся молча — поэтому они сверяются здесь."""
    from photoorg.faces import probe  # noqa: PLC0415
    from photoorg.web import app as web_app  # noqa: PLC0415

    assert web_app.MAX_UPLOAD_BODY_BYTES > probe.MAX_UPLOAD


def test_the_uploaded_photo_never_becomes_a_file_on_disk(
        probe_client, jpeg_factory, tmp_path, monkeypatch):
    """«Не пишется на диск даже временно» — про файл больше мегабайта.

    Разбор multipart в Starlette переводит файловую часть в `SpooledTemporaryFile`
    и после первого мегабайта сбрасывает её в каталог временных файлов. Тест на
    JPEG 120×90 этого не замечал: он не доходил до порога.
    """
    import tempfile  # noqa: PLC0415

    from photoorg.web import app as web_app  # noqa: PLC0415

    spy = tmp_path / "tempdir"
    spy.mkdir()
    monkeypatch.setenv("TMP", str(spy))
    monkeypatch.setenv("TEMP", str(spy))
    monkeypatch.setattr(tempfile, "tempdir", str(spy))

    data = jpeg_factory(tmp_path / "spool.jpg", size=(120, 90)).read_bytes()
    body, content_type = multipart(probe_client, padded(data, 4 * 1024 * 1024))

    status, _, _ = probe_client.request(
        "POST", "/faces/probe", body=body,
        headers={"Content-Type": content_type,
                 "Origin": f"http://127.0.0.1:{probe_client.port}"})
    assert status == 200
    assert list(spy.iterdir()) == []
    assert web_app.MultiPartParser.spool_max_size >= web_app.MAX_UPLOAD_BODY_BYTES


def test_people_page_searches_by_name(client, conn, config, archive):
    people_mod.add_person(conn, "Анна")
    people_mod.add_person(conn, "Борис")
    conn.commit()

    status, _, payload = client.post("/people", {"q": "бор"}, raw=True)
    assert status == 200
    text = payload.decode("utf-8")
    assert "Борис" in text and "Анна" not in text


# --- защита проверочной выборки ---------------------------------------------

@pytest.fixture
def unfrozen_client(config, conn):
    """Тот же архив, но без замороженного манифеста."""
    run_id = open_run(conn)
    for index in range(6):
        media_id = add_media(conn, f"2020\\anna-{index}\\IMG.jpg",
                             f"2020-05-{index + 1:02d}T10:00:00")
        store_face(conn, config, media_id, person_vector(1, noise=0.02 * index),
                   run_id=run_id)
    conn.commit()
    sweep_first(config, conn, 0.9)
    cluster.run(config, conn, eps=0.9)
    conn.commit()
    for server in serve(config):
        session = Client(server)
        session.login()
        yield session


def test_markup_is_refused_until_the_validation_set_is_frozen(unfrozen_client, conn):
    """Единственный необратимый риск плана закрывается отказом, а не текстом."""
    cluster_id = first_cluster(conn)
    faces = [str(row["face_id"]) for row in conn.execute(
        "SELECT face_id FROM face_cluster_members WHERE cluster_id = ?", (cluster_id,))]

    status, _, payload = unfrozen_client.post(
        f"/faces/cluster/{cluster_id}", {"action": "new", "name": "Анна",
                                         "face": faces})
    assert status == 409
    assert "Проверочная выборка не зафиксирована" in payload.decode("utf-8")
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM face_assignments").fetchone()["n"] == 0

    status, _, payload = unfrozen_client.get(f"/faces/cluster/{cluster_id}")
    assert status == 200
    assert "Разметка отклоняется" in payload.decode("utf-8")


def test_a_refused_decision_leaves_no_person_in_the_directory(unfrozen_client, conn):
    """Отклонённая разметка не оставляет за собой заведённого человека.

    Человек заводится в общем справочнике своей транзакцией и сразу проецируется
    во все архивы, а откат архивной записи её не отменяет. Пока проверки шли
    после `add_person`, каждая отклонённая отправка формы добавляла в справочник
    ещё одну «Анну» (FINDINGS, 2026-09-19).
    """
    cluster_id = first_cluster(conn)
    faces = [str(row["face_id"]) for row in conn.execute(
        "SELECT face_id FROM face_cluster_members WHERE cluster_id = ?", (cluster_id,))]

    for _ in range(2):
        status, _, _ = unfrozen_client.post(
            f"/faces/cluster/{cluster_id}", {"action": "new", "name": "Анна",
                                             "face": faces})
        assert status == 409
    assert conn.execute("SELECT COUNT(*) AS n FROM people").fetchone()["n"] == 0
