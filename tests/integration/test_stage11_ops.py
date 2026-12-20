r"""Приёмка этапа 11: материальные результаты и эксплуатация.

Проверяется то, ради чего индекс вообще существует (раздел 1.1 плана):
`timeline.csv`, экспорт подтверждённых меток и мест, — и то, чем этот индекс
обслуживается: удаление производных, включая биометрию и превью на сетевом
каталоге.

Отдельно фиксируются два правила приватности:

* экспорт по умолчанию идёт **без точных координат**; точные — только явным
  флагом;
* недоступность сетевого каталога превью — отказ команды очистки, а не
  молчаливый пропуск.
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

from photoorg import cli, db, privacy, purge
from photoorg.config import load

from ..conftest import make_jpeg

MOSCOW = (55.756, 37.617)


def run_cli(project: Path, *args: str) -> int:
    return cli.main(["--config", str(project / "config.toml"), "--quiet", *args])


def query(config, sql, params=()):
    conn = db.connect(config.storage.database, read_only=True)
    try:
        return [dict(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


def read_csv(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle, delimiter=";"))


@pytest.fixture
def project_dir(tmp_path: Path, archive_dir: Path, make_config) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    previews = tmp_path / "previews"
    previews.mkdir()
    make_config(root / "config.toml", archive_dir, root, previews=previews)
    return root


@pytest.fixture
def indexed(archive_dir: Path, project_dir: Path, exiftool_path):
    trip = archive_dir / "2020" / "Поездка (лето) & дача"
    for index in range(5):
        make_jpeg(trip / f"IMG_{index}.jpg", size=(160, 120),
                  datetime_original=f"2020:07:0{index + 1} 12:00:00",
                  camera="Canon EOS 5D",
                  gps=(MOSCOW[0] + index * 2e-4, MOSCOW[1] + index * 1e-4))
    make_jpeg(archive_dir / "2021" / "Зима" / "IMG_9.jpg", size=(160, 120),
              datetime_original="2021:01:01 10:00:00", camera="NIKON D300")

    assert run_cli(project_dir, "init") == cli.EXIT_OK
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    assert run_cli(project_dir, "thumbnails", "build") == cli.EXIT_OK
    assert run_cli(project_dir, "geo", "extract") == cli.EXIT_OK
    assert run_cli(project_dir, "geo", "cluster", "--min-samples", "3") == cli.EXIT_OK
    return load(project_dir / "config.toml", project_root=project_dir)


# --- timeline.csv -------------------------------------------------------------

def test_timeline_has_a_row_for_every_indexed_file(indexed, project_dir):
    assert run_cli(project_dir, "export", "timeline") == cli.EXIT_OK
    rows = read_csv(project_dir / "data" / "exports" / "timeline.csv")
    assert len(rows) == 6
    assert {row["event"] for row in rows} == {"Поездка (лето) & дача", "Зима"}
    assert all(row["taken_at"] for row in rows)


def test_timeline_hides_exact_coordinates_by_default(indexed, project_dir):
    assert run_cli(project_dir, "export", "timeline") == cli.EXIT_OK
    rows = [row for row in read_csv(project_dir / "data" / "exports" / "timeline.csv")
            if row["latitude"]]
    assert rows
    # Два знака — около километра: город виден, дом нет.
    assert all(len(row["latitude"].split(".")[1]) == 2 for row in rows)
    assert {row["latitude"] for row in rows} == {"55.76"}


def test_exact_coordinates_require_an_explicit_flag(indexed, project_dir, tmp_path):
    target = tmp_path / "exact.csv"
    assert run_cli(project_dir, "export", "timeline", "--include-exact-gps",
                   "--output", str(target)) == cli.EXIT_OK
    rows = [row for row in read_csv(target) if row["latitude"]]
    assert len({row["latitude"] for row in rows}) == 5


def test_timeline_marks_the_place_and_its_status(indexed, project_dir):
    assert run_cli(project_dir, "export", "timeline") == cli.EXIT_OK
    rows = [row for row in read_csv(project_dir / "data" / "exports" / "timeline.csv")
            if row["place"]]
    assert rows
    # Привязка кластеризацией — предположение, и в выгрузке это видно.
    assert {row["place_status"] for row in rows} == {"suggested"}


# --- экспорт ручных решений ---------------------------------------------------

def test_labels_export_carries_only_human_decisions(indexed, project_dir):
    assert run_cli(project_dir, "person", "add", "Аня") == cli.EXIT_OK
    place_id = query(indexed, "SELECT id FROM places WHERE active = 1")[0]["id"]
    assert run_cli(project_dir, "places", "rename", str(place_id),
                   "Набережная") == cli.EXIT_OK
    assert run_cli(project_dir, "export", "labels") == cli.EXIT_OK

    payload = json.loads((project_dir / "data" / "exports" / "labels.json")
                         .read_text(encoding="utf-8"))
    assert [person["name"] for person in payload["people"]] == ["Аня"]
    assert any(place["name"] == "Набережная" for place in payload["places"])
    assert payload["face_decisions"] == []
    assert "confirmed_faces" not in payload
    assert payload["gps_precision"] == 2


def test_labels_export_rounds_coordinates_too(indexed, project_dir):
    assert run_cli(project_dir, "export", "labels") == cli.EXIT_OK
    payload = json.loads((project_dir / "data" / "exports" / "labels.json")
                         .read_text(encoding="utf-8"))
    for place in payload["places"]:
        assert place["center_lat"] == pytest.approx(round(place["center_lat"], 2))


def test_places_export_lists_photo_counts(indexed, project_dir):
    assert run_cli(project_dir, "export", "places") == cli.EXIT_OK
    rows = read_csv(project_dir / "data" / "exports" / "places.csv")
    assert rows
    assert int(rows[0]["photos"]) == 5


# --- очистка производных ------------------------------------------------------

def test_purge_requires_an_explicit_scope(indexed, project_dir):
    assert run_cli(project_dir, "purge", "derived") == cli.EXIT_ERROR


def test_purge_deleted_removes_derivatives_but_keeps_the_record(indexed, project_dir,
                                                                archive_dir):
    victim = archive_dir / "2021" / "Зима" / "IMG_9.jpg"
    media_id = query(indexed, "SELECT id FROM media_files WHERE rel_path LIKE "
                              "'%IMG_9.jpg'")[0]["id"]
    key = query(indexed, "SELECT cache_key FROM media_derivatives WHERE media_id = ?",
                (media_id,))[0]["cache_key"]
    thumbnail = Path(indexed.storage.cache) / "thumbnails" / key
    preview = Path(indexed.storage.previews) / key
    assert thumbnail.is_file() and preview.is_file()

    victim.unlink()
    for _ in range(3):          # три прохода подряд переводят файл в deleted
        assert run_cli(project_dir, "scan") == cli.EXIT_OK
    assert query(indexed, "SELECT state FROM media_files WHERE id = ?",
                 (media_id,))[0]["state"] == "deleted"

    assert run_cli(project_dir, "purge", "derived", "--deleted") == cli.EXIT_OK
    assert not thumbnail.is_file()
    assert not preview.is_file(), "превью на сетевом каталоге обязано исчезнуть"
    assert query(indexed, "SELECT COUNT(*) AS n FROM media_derivatives "
                          "WHERE media_id = ?", (media_id,))[0]["n"] == 0
    # Запись о файле остаётся: без неё счётчики «было / стало» не сходятся.
    assert query(indexed, "SELECT COUNT(*) AS n FROM media_files "
                          "WHERE id = ?", (media_id,))[0]["n"] == 1


def test_dry_run_changes_nothing(indexed, project_dir):
    before = query(indexed, "SELECT COUNT(*) AS n FROM media_derivatives")[0]["n"]
    assert run_cli(project_dir, "purge", "derived", "--all",
                   "--dry-run") == cli.EXIT_OK
    after = query(indexed, "SELECT COUNT(*) AS n FROM media_derivatives")[0]["n"]
    assert after == before
    assert list(Path(indexed.storage.cache).joinpath("thumbnails").rglob("*.jpg"))


def test_purge_all_clears_cache_and_previews(indexed, project_dir):
    assert run_cli(project_dir, "purge", "derived", "--all") == cli.EXIT_OK
    assert not list(Path(indexed.storage.cache).joinpath("thumbnails").rglob("*.jpg"))
    assert not list(Path(indexed.storage.previews).rglob("*.jpg"))
    assert query(indexed, "SELECT COUNT(*) AS n FROM media_derivatives")[0]["n"] == 0


def test_cache_rebuild_gives_a_functionally_equal_index(indexed, project_dir):
    before = query(indexed, "SELECT media_id, cache_key FROM media_derivatives "
                            "ORDER BY media_id")
    assert run_cli(project_dir, "purge", "derived", "--all") == cli.EXIT_OK
    assert run_cli(project_dir, "thumbnails", "build") == cli.EXIT_OK
    after = query(indexed, "SELECT media_id, cache_key FROM media_derivatives "
                           "ORDER BY media_id")
    assert [row["media_id"] for row in after] == [row["media_id"] for row in before]
    assert [row["cache_key"] for row in after] == [row["cache_key"] for row in before]


def test_unreachable_preview_directory_is_a_refusal(indexed, project_dir, tmp_path):
    """Молчаливый пропуск оставил бы превью удалённой фотографии на сервере."""
    previews = Path(indexed.storage.previews)
    previews.rename(previews.with_name("previews-gone"))
    try:
        assert run_cli(project_dir, "purge", "derived", "--all") == cli.EXIT_ERROR
        with pytest.raises(purge.PurgeError):
            purge.preview_root_check(indexed)
    finally:
        previews.with_name("previews-gone").rename(previews)


@pytest.mark.skipif(sys.platform != "win32",
                    reason="удержание файла открытым блокирует удаление только в Windows")
def test_purge_all_does_not_report_files_it_could_not_delete(indexed, project_dir):
    """Отчёт «удалено N», посчитанный до операции, — ложное свидетельство очистки."""
    thumbnails = Path(indexed.storage.cache) / "thumbnails"
    hostage = next(iter(thumbnails.rglob("*.jpg")))
    rows_before = query(indexed, "SELECT COUNT(*) AS n FROM media_derivatives")[0]["n"]
    assert rows_before

    with open(hostage, "rb"):     # открытый дескриптор не даёт удалить файл
        assert run_cli(project_dir, "purge", "derived", "--all") == cli.EXIT_ERROR

    assert hostage.is_file(), "файл остался — очистка не могла отчитаться об успехе"
    # Ссылки в базе — единственный след, по которому остаток можно найти.
    assert query(indexed,
                 "SELECT COUNT(*) AS n FROM media_derivatives")[0]["n"] == rows_before
    assert query(indexed, "SELECT COUNT(*) AS n FROM audit_log "
                          "WHERE action = 'purge-derived-all'")[0]["n"] == 0


@pytest.mark.skipif(sys.platform != "win32",
                    reason="удержание файла открытым блокирует удаление только в Windows")
def test_purge_deleted_keeps_rows_of_files_it_could_not_clean(indexed, project_dir,
                                                              archive_dir):
    victim = archive_dir / "2021" / "Зима" / "IMG_9.jpg"
    media_id = query(indexed, "SELECT id FROM media_files WHERE rel_path LIKE "
                              "'%IMG_9.jpg'")[0]["id"]
    key = query(indexed, "SELECT cache_key FROM media_derivatives WHERE media_id = ?",
                (media_id,))[0]["cache_key"]
    thumbnail = Path(indexed.storage.cache) / "thumbnails" / key

    victim.unlink()
    for _ in range(3):
        assert run_cli(project_dir, "scan") == cli.EXIT_OK

    with open(thumbnail, "rb"):
        assert run_cli(project_dir, "purge", "derived", "--deleted") == cli.EXIT_ERROR

    assert thumbnail.is_file()
    assert query(indexed, "SELECT COUNT(*) AS n FROM media_derivatives "
                          "WHERE media_id = ?", (media_id,))[0]["n"] == 1


def test_purge_names_the_active_database_and_known_replicas(indexed):
    remainders = purge.external_remainders(indexed, embeddings=True)
    text = "\n".join(remainders)
    assert str(indexed.storage.database) in text, "активная база обязана быть в списке"
    assert "[privacy].replicas" in text or "копия вне этой машины" in text


def test_purge_is_recorded_in_the_audit_log(indexed, project_dir):
    assert run_cli(project_dir, "purge", "derived", "--all") == cli.EXIT_OK
    assert query(indexed, "SELECT COUNT(*) AS n FROM audit_log "
                          "WHERE action = 'purge-derived-all'")[0]["n"] == 1


# --- подготовка машины к передаче ---------------------------------------------

def test_privacy_audit_measures_places_and_changes_nothing(indexed, project_dir):
    before = query(indexed, "SELECT COUNT(*) AS n FROM media_files")[0]["n"]
    assert run_cli(project_dir, "privacy", "audit") == cli.EXIT_OK
    assert indexed.storage.database.is_file()
    assert query(indexed, "SELECT COUNT(*) AS n FROM media_files")[0]["n"] == before

    names = {item.name for item in privacy.inventory(indexed)}
    assert "[storage].database" in names
    assert "[storage].previews" in names


def test_privacy_wipe_requires_scope_and_confirmation(indexed, project_dir):
    assert run_cli(project_dir, "privacy", "wipe") == cli.EXIT_ERROR
    assert run_cli(project_dir, "privacy", "wipe", "--machine") == cli.EXIT_ERROR
    assert indexed.storage.database.is_file(), "без --yes ничего удаляться не должно"


def test_privacy_wipe_dry_run_keeps_everything(indexed, project_dir):
    assert run_cli(project_dir, "privacy", "wipe", "--machine",
                   "--dry-run") == cli.EXIT_OK
    assert indexed.storage.database.is_file()
    assert list(Path(indexed.storage.cache).joinpath("thumbnails").rglob("*.jpg"))


def test_privacy_wipe_removes_the_active_database(indexed, project_dir):
    """`purge derived` базу не удаляет — проверка её отсутствия требовала команды."""
    assert indexed.storage.database.is_file()
    assert run_cli(project_dir, "privacy", "wipe", "--machine", "--yes") == cli.EXIT_OK

    assert not indexed.storage.database.is_file()
    assert not Path(str(indexed.storage.database) + "-wal").exists()
    assert not list(Path(indexed.storage.cache).joinpath("thumbnails").rglob("*.jpg"))
    assert not list(Path(indexed.storage.previews).rglob("*.jpg"))
    assert not [item for item in privacy.inventory(indexed) if item.files]
    # Публичные данные не трогаются: их удаление ничего не защищает.
    assert Path(indexed.storage.models).is_dir()


# --- карта хранения по человеку и квитанция удаления (раздел 12.6) ------------

@pytest.fixture
def with_person(indexed, project_dir):
    """Человек в справочнике. Лиц в этом наборе нет, и это нормально: карта
    отвечает про места хранения, а не про содержимое кадров."""
    assert run_cli(project_dir, "person", "add", "Аня") == cli.EXIT_OK
    return indexed


def person_id_of(config) -> int:
    return query(config, "SELECT id FROM people ORDER BY id")[0]["id"]


def receipts_in(config) -> list[Path]:
    return sorted(Path(config.storage.reports).glob("forget-receipt-*.json"))


def forget_completely(config, project_dir: Path) -> int:
    """Удаление до конца, включая ручное закрытие внешней реплики.

    `person forget` завершается отказом, пока цель `replica:1` открыта, и это не
    сбой: копию `data/` на другой машине приложение не видит, и закрыть её может
    только человек. Полный путь состоит из двух команд, и тесты обязаны ходить
    им же — иначе они проверяли бы состояние, которого в эксплуатации нет.
    """
    person_id = person_id_of(config)
    assert run_cli(project_dir, "person", "forget", str(person_id),
                   "--purge") == cli.EXIT_ERROR
    assert run_cli(project_dir, "person", "confirm-forget", str(person_id),
                   "replica:1") == cli.EXIT_OK
    return person_id


def test_person_map_names_places_not_directories(with_person):
    """Карта по типам отвечает «где лежат вырезки лиц», карта по человеку —
    «сколько там его вырезок и где он есть ещё»."""
    from photoorg import workspace                                # noqa: PLC0415

    found = privacy.person_map(workspace.of_config(with_person),
                               person_id_of(with_person))
    assert found.known and found.alias
    places = {(item.where, item.what) for item in found.places}
    assert any(where == "справочник" for where, _ in places)
    assert any(where.startswith("архив ") for where, _ in places)
    assert any("вырезок лиц" in what for _, what in places)


def test_person_map_keeps_the_unaddressable_out_of_the_counted_places(with_person):
    """Матрица эмбеддингов собирается по всем лицам сразу — одного человека из
    неё не вынуть, и обещать это списком мест нельзя."""
    from photoorg import workspace                                # noqa: PLC0415

    found = privacy.person_map(workspace.of_config(with_person),
                               person_id_of(with_person))
    assert any("матрица эмбеддингов" in item for item in found.unaddressable)
    assert not any("матрица эмбеддингов" in item.what for item in found.places)
    assert any("резервные копии" in item for item in found.unaddressable)


def test_forget_writes_a_receipt_without_a_name(with_person, project_dir):
    person_id = person_id_of(with_person)
    assert run_cli(project_dir, "person", "forget", str(person_id),
                   "--purge") == cli.EXIT_ERROR   # внешняя реплика ещё открыта

    files = receipts_in(with_person)
    assert len(files) == 1
    payload = privacy.read_receipt(files[0])
    assert payload["kind"] == "person-forget"
    assert payload["person_id"] == person_id
    assert payload["fingerprint"]
    # Ни настоящего имени, ни координат, ни лиц: счётчики, места, отпечаток.
    assert "Аня" not in files[0].read_text(encoding="utf-8")
    assert set(payload["removed"]) >= {"assignments", "embeddings", "crops"}
    assert all(item["confirmed_by"] in ("человеком", "проверкой")
               for item in payload["places"])
    # Квитанция незавершённого удаления честно перечисляет открытое место.
    pending = [item for item in payload["places"] if item["state"] != "done"]
    assert [item["target"] for item in pending] == ["replica:1"]
    assert pending[0]["confirmed_by"] == "человеком"


def test_the_receipt_is_reissued_when_the_human_closes_the_last_place(with_person,
                                                                     project_dir):
    """Квитанция от `person forget` перечисляет ещё открытые места, поэтому
    завершённое удаление подтверждает не она, а перевыпущенная."""
    forget_completely(with_person, project_dir)
    payload = privacy.latest_receipt(with_person, 1)
    assert payload is not None
    assert all(item["state"] == "done" for item in payload["places"])
    # Счётчики измерялись один раз — при техническом удалении, и время измерения
    # осталось прежним, а не подтянулось к перевыпуску.
    assert payload["measured_at"] <= payload["created_at"]
    assert set(payload["removed"]) >= {"assignments", "embeddings", "crops"}


def test_a_changed_receipt_stops_being_evidence(with_person, project_dir):
    forget_completely(with_person, project_dir)
    path = receipts_in(with_person)[0]
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["removed"]["embeddings"] = 999
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(purge.PurgeError):
        privacy.read_receipt(path)
    assert run_cli(project_dir, "privacy", "verify", str(path)) == cli.EXIT_ERROR


def test_verify_passes_when_nothing_came_back(with_person, project_dir):
    forget_completely(with_person, project_dir)
    path = receipts_in(with_person)[0]
    assert run_cli(project_dir, "privacy", "verify", str(path)) == cli.EXIT_OK


def test_verify_does_not_mistake_the_journals_for_a_residue(with_person, project_dir):
    """Журнал удаления и обезличенный журнал решений остаются намеренно.

    Считать их возвратом данных значило бы объявлять невыполненным каждое
    успешное удаление — то есть сделать проверку бесполезной с первого же раза.
    """
    from photoorg import workspace                                # noqa: PLC0415

    person_id = forget_completely(with_person, project_dir)

    found = privacy.person_map(workspace.of_config(with_person), person_id)
    assert not found.known
    assert found.residue == 0
    assert found.total > 0, "журналы обязаны остаться и быть видны в карте"


def test_verify_notices_data_that_came_back(with_person, project_dir):
    """Реплика синхронизации возвращает файлы молча — заметить это можно только
    пересчётом. Возврат имитируется восстановлением строки справочника."""
    from photoorg import directory as directory_mod                # noqa: PLC0415
    from photoorg import workspace                                 # noqa: PLC0415

    person_id = forget_completely(with_person, project_dir)
    path = receipts_in(with_person)[0]
    assert run_cli(project_dir, "privacy", "verify", str(path)) == cli.EXIT_OK

    space = workspace.of_config(with_person)
    handle = directory_mod.connect(space.directory)
    try:
        # Именно тот же идентификатор: реплика возвращает прежнюю строку, а не
        # заводит нового человека.
        now = db.utcnow()
        handle.execute("INSERT INTO directory_people (id, name, alias, "
                       "created_at, updated_at) VALUES (?,?,?,?,?)",
                       (person_id, "Аня", "P01", now, now))
        handle.commit()
    finally:
        handle.close()

    assert run_cli(project_dir, "privacy", "verify", str(path)) == cli.EXIT_ERROR


# --- инкрементальность --------------------------------------------------------

def test_second_scan_touches_nothing(indexed, project_dir):
    # Суммировать mtime_ns нельзя: наносекунды эпохи складываются за пределы
    # знакового 64-битного числа уже на шести файлах.
    fingerprint = query(indexed, "SELECT id, mtime_ns, content_hash FROM media_files "
                                 "ORDER BY id")
    assert run_cli(project_dir, "scan") == cli.EXIT_OK
    rows = query(indexed, "SELECT counters_json FROM scan_runs ORDER BY id DESC LIMIT 1")
    counters = json.loads(rows[0]["counters_json"])
    assert counters["unchanged"] == 6
    assert counters["indexed"] == 0
    assert query(indexed, "SELECT id, mtime_ns, content_hash FROM media_files "
                          "ORDER BY id") == fingerprint
