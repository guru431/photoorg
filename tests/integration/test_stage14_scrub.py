r"""Проверка целостности: четыре исхода, детерминированная выборка, checkpoint.

Ключевое здесь — что `unverified` не разновидность `ok`. Кадр, у которого в
индексе нет полной суммы, сравнивать не с чем, и называть его исправным значило
бы выдавать отсутствие проверки за её результат.

Второе — выборка. Случайная каждый раз проверяет другое подмножество и никогда
не даёт ответа «этот кусок архива проверен».
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from photoorg import cli, db, scrub
from photoorg.config import load, writable_dirs

from ..conftest import link_dir, make_jpeg, write_config

NOW = "2026-08-09T00:00:00+00:00"


@pytest.fixture
def indexed(tmp_path: Path):
    """Пять кадров: три с суммой, один без суммы, один пропавший."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n",
                                         encoding="utf-8")
    archive = tmp_path / "archive"
    (archive / "2020").mkdir(parents=True)
    write_config(root / "config.toml", archive, root)
    config = load(root / "config.toml", project_root=root)
    for path in writable_dirs(config):
        path.mkdir(parents=True, exist_ok=True)

    conn = db.connect(config.storage.database)
    db.apply_migrations(conn)
    conn.execute("INSERT INTO archive_roots (unc_path, read_only, created_at) "
                 "VALUES (?, 1, ?)", (str(archive), NOW))
    for media_id in range(1, 6):
        rel = f"2020\\IMG_{media_id}.jpg"
        target = archive / "2020" / f"IMG_{media_id}.jpg"
        if media_id != 5:                       # пятый в архив не кладём
            make_jpeg(target, size=(32, 24), pattern=media_id)
        data = target.read_bytes() if target.is_file() else b""
        digest = hashlib.sha256(data).hexdigest() if media_id != 4 else None
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, "
            "rel_path_key, size, content_hash, content_hash_algo, state, "
            "format, first_seen_at) VALUES (?,1,?,?,?,?,?,'indexed','jpeg',?)",
            (media_id, rel, rel.lower(), len(data), digest,
             "sha256" if digest else None, NOW))
    conn.commit()
    yield {"config": config, "conn": conn, "root": root, "archive": archive}
    conn.close()


def test_an_intact_frame_is_ok(indexed):
    found = scrub.originals(indexed["config"], indexed["conn"], limit=5)
    assert found.ok == 3
    assert found.checked == 5


def test_a_frame_without_a_digest_is_not_ok(indexed):
    """«Сравнивать не с чем» — отдельный исход, а не разновидность исправного."""
    found = scrub.originals(indexed["config"], indexed["conn"], limit=5)
    assert found.unverified == 1
    verdicts = {item.media_id: item.verdict for item in found.findings}
    assert verdicts[4] == scrub.UNVERIFIED


def test_a_missing_file_is_named(indexed):
    found = scrub.originals(indexed["config"], indexed["conn"], limit=5)
    assert found.missing == 1
    assert not found.clean


def test_a_changed_byte_is_corruption(indexed):
    target = indexed["archive"] / "2020" / "IMG_1.jpg"
    data = bytearray(target.read_bytes())
    data[len(data) // 2] ^= 0xFF
    target.write_bytes(bytes(data))

    found = scrub.originals(indexed["config"], indexed["conn"], limit=5)
    assert found.corrupt == 1
    assert any(item.verdict == scrub.CORRUPT and "sha256" in item.detail
               for item in found.findings)


def test_the_sample_is_deterministic(indexed):
    """Дважды подряд — те же кадры; больший объём включает прежние."""
    first = scrub.originals(indexed["config"], indexed["conn"], limit=2,
                            resume=False)
    again = scrub.originals(indexed["config"], indexed["conn"], limit=2,
                            resume=False)
    assert first.cursor == again.cursor
    wider = scrub.originals(indexed["config"], indexed["conn"], limit=4,
                            resume=False)
    assert wider.checked == 4
    assert wider.cursor >= first.cursor


def test_the_same_sample_twice_reads_the_same_frames(indexed):
    """`--sample 2` дважды подряд — та же выборка, а не следующие два кадра.

    Обычный запуск продолжал сохранённый checkpoint независимо от режима,
    поэтому повторная выборка читала другие кадры и «этот кусок архива
    проверен» не значило ничего (воспроизведение 2026-08-09).
    """
    conn = indexed["conn"]
    first = scrub.originals(indexed["config"], conn, limit=2)
    again = scrub.originals(indexed["config"], conn, limit=2)
    assert again.checked == first.checked == 2
    assert again.cursor == first.cursor


def test_full_after_a_finished_sample_reads_everything(indexed):
    """`--full` после выборки обязан прочитать все строки, а не её счётчики."""
    conn = indexed["conn"]
    scrub.originals(indexed["config"], conn, limit=2)
    found = scrub.originals(indexed["config"], conn)
    assert found.checked == 5
    assert found.ok + found.missing + found.unverified + found.corrupt == 5


def test_an_interrupted_run_of_the_same_mode_continues(indexed):
    """Прерванный обход того же режима продолжается — ради этого checkpoint и есть."""
    conn = indexed["conn"]
    partial = scrub.originals(indexed["config"], conn, limit=2)
    partial.mode = "full"
    partial.done = False
    scrub.save_checkpoint(conn, partial)

    found = scrub.originals(indexed["config"], conn)
    assert found.checked == 5
    assert found.cursor > partial.cursor


def test_a_resumed_run_remembers_which_frames_were_broken(indexed, archive_dir):
    """Число найденной порчи без её адресов — не результат, а слух.

    Checkpoint сериализовал счётчики и cursor, но не находки: продолженный
    прогон помнил `corrupt=1` и не помнил ни media_id, ни пути, ни причины —
    план восстановления строить было не по чему (FINDINGS, 2026-08-12).
    """
    conn = indexed["conn"]
    target = archive_dir / "2020" / "IMG_1.jpg"
    data = bytearray(target.read_bytes())
    data[-1] ^= 0xFF
    target.write_bytes(bytes(data))

    partial = scrub.originals(indexed["config"], conn, limit=5)
    broken = [item for item in partial.findings if item.verdict == scrub.CORRUPT]
    assert broken, "тест потерял смысл: порча не найдена"
    partial.mode = "full"
    partial.done = False
    scrub.save_checkpoint(conn, partial)

    found = scrub.originals(indexed["config"], conn)
    assert found.corrupt == partial.corrupt
    assert [(item.media_id, item.rel_path, item.verdict) for item in found.findings] \
        == [(item.media_id, item.rel_path, item.verdict) for item in partial.findings]


@pytest.fixture
def colliding(tmp_path: Path):
    """Два кадра с общим ключом порядка: `id` и `id + MODULUS` дают один остаток."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'test'\n",
                                         encoding="utf-8")
    archive = tmp_path / "archive"
    (archive / "2020").mkdir(parents=True)
    write_config(root / "config.toml", archive, root)
    config = load(root / "config.toml", project_root=root)
    for path in writable_dirs(config):
        path.mkdir(parents=True, exist_ok=True)

    conn = db.connect(config.storage.database)
    db.apply_migrations(conn)
    conn.execute("INSERT INTO archive_roots (unc_path, read_only, created_at) "
                 "VALUES (?, 1, ?)", (str(archive), NOW))
    for index, media_id in enumerate((7, 7 + scrub.MODULUS), start=1):
        rel = f"2020\\PAIR_{index}.jpg"
        target = archive / "2020" / f"PAIR_{index}.jpg"
        make_jpeg(target, size=(32, 24), pattern=index)
        data = target.read_bytes()
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
            "size, content_hash, content_hash_algo, state, format, first_seen_at) "
            "VALUES (?,1,?,?,?,?,'sha256','indexed','jpeg',?)",
            (media_id, rel, rel.lower(), len(data),
             hashlib.sha256(data).hexdigest(), NOW))
    conn.commit()
    yield {"config": config, "conn": conn}
    conn.close()


def test_frames_sharing_an_order_key_are_not_skipped(colliding):
    """Продолженный обход обязан дочитать хвост группы с тем же ключом.

    Ключ порядка `(id * SPREAD) % MODULUS` не инъективен, а курсором служило
    одно его значение при строгом `>`: граница пачки внутри группы отсекала её
    остаток, и обход отчитывался «проверено», не прочитав файл — то есть выдавал
    отсутствие проверки за результат (FINDINGS, 2026-09-20).
    """
    conn = colliding["conn"]
    keys = {row["k"] for row in conn.execute(
        f"SELECT DISTINCT {scrub.ORDER} AS k FROM media_files f")}
    assert len(keys) == 1, "тест потерял смысл: ключи кадров разошлись"

    partial = scrub.originals(colliding["config"], conn, limit=1)
    assert partial.checked == 1
    partial.mode = "full"
    partial.done = False
    scrub.save_checkpoint(conn, partial)

    found = scrub.originals(colliding["config"], conn)
    assert found.checked == 2, "второй кадр группы пропущен молча"
    assert found.ok == 2


def test_a_checkpoint_of_another_input_set_is_not_continued(indexed):
    """После скана набор входов другой, и продолжать прежний обход нельзя."""
    conn = indexed["conn"]
    partial = scrub.originals(indexed["config"], conn, limit=2)
    partial.mode = "full"
    partial.done = False
    scrub.save_checkpoint(conn, partial)

    rel = "2020\\IMG_6.jpg"
    conn.execute(
        "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
        "size, state, format, first_seen_at) "
        "VALUES (6,1,?,?,0,'indexed','jpeg',?)", (rel, rel.lower(), NOW))
    conn.commit()

    found = scrub.originals(indexed["config"], conn)
    assert found.checked == 6, "обход начался заново по новому набору"


def test_a_changed_file_invalidates_the_checkpoint(indexed):
    """Воспроизведение находки: прерванный обход продолжался после правки файла.

    Отпечаток состоял из числа строк и максимального `id`, а изменение
    содержимого уже проверенного кадра не трогает ни того ни другого: resume
    заканчивался `clean=True`, подтверждая исправность того, чего уже нет.
    """
    conn = indexed["conn"]
    partial = scrub.originals(indexed["config"], conn, limit=2)
    partial.mode = "full"
    partial.done = False
    scrub.save_checkpoint(conn, partial)

    # Содержимое кадра сменилось, и индекс это уже знает: сумма и быстрый ключ
    # другие. Число строк и максимальный `id` при этом прежние.
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE media_files SET content_hash = ?, quick_key = ? "
                 "WHERE id = 1", ("f" * 64, "изменённый"))
    conn.commit()

    found = scrub.originals(indexed["config"], conn)
    assert found.checked == 5, "обход начался заново по изменившемуся набору"
    assert not found.clean, "изменённый кадр обязан быть перечитан и назван"


def test_a_negative_sample_is_refused(indexed, capsys):
    """`--sample -1` давал нулевой остаток объёма и успех при нуле файлов."""
    with pytest.raises(ValueError, match="больше нуля"):
        scrub.originals(indexed["config"], indexed["conn"], limit=-1)

    indexed["conn"].commit()
    assert cli.main(["--config", str(indexed["root"] / "config.toml"), "--quiet",
                     "scrub", "--sample", "-1"]) == cli.EXIT_ERROR
    assert "больше нуля" in capsys.readouterr().err


def test_a_finished_checkpoint_records_the_mode(indexed):
    conn = indexed["conn"]
    scrub.originals(indexed["config"], conn, limit=2)
    saved = scrub.checkpoint(conn)
    assert saved["mode"] == "sample:2" and saved["done"] is True
    assert saved["fingerprint"] == scrub.fingerprint(conn)


def test_restart_forgets_the_checkpoint(indexed):
    conn = indexed["conn"]
    scrub.originals(indexed["config"], conn, limit=2, resume=False)
    assert scrub.checkpoint(conn)["checked"] == 2

    conn.execute("BEGIN IMMEDIATE")
    scrub.clear_checkpoint(conn)
    conn.commit()
    assert scrub.checkpoint(conn) == {}


def test_the_command_reports_and_repairs_nothing(indexed, capsys):
    indexed["conn"].commit()
    code = cli.main(["--config", str(indexed["root"] / "config.toml"), "--quiet",
                     "scrub", "--full"])
    out = capsys.readouterr().out
    assert "Ничего не исправлено" in out
    assert "сверить нечем" in out
    # Пропавший файл и порча — повод для ненулевого кода возврата.
    assert code == cli.EXIT_ERROR
    assert (indexed["archive"] / "2020" / "IMG_1.jpg").is_file()


def test_an_unverified_frame_makes_the_run_incomplete(indexed, capsys):
    """Успешным прогон с непроверенными кадрами называться не должен."""
    conn = indexed["conn"]
    # Оставляем только кадры без порчи и пропаж: единственная причина неуспеха —
    # кадр, у которого нет полной суммы.
    conn.execute("DELETE FROM media_files WHERE id = 5")
    conn.commit()

    found = scrub.originals(indexed["config"], conn)
    assert found.clean and not found.complete

    code = cli.main(["--config", str(indexed["root"] / "config.toml"), "--quiet",
                     "scrub", "--full", "--restart"])
    assert code == cli.EXIT_ERROR
    assert "Прогон неполный" in capsys.readouterr().out


# --- план восстановления по репликам -------------------------------------------

def test_the_plan_names_the_source_and_copies_nothing(indexed, tmp_path):
    """Повреждение доведено до проверяемого решения: откуда взять байты."""
    conn = indexed["conn"]
    good = tmp_path / "реплика-1"
    bad = tmp_path / "реплика-2"
    source = indexed["archive"] / "2020" / "IMG_1.jpg"
    for root in (good, bad):
        (root / "2020").mkdir(parents=True)
    (good / "2020" / "IMG_1.jpg").write_bytes(source.read_bytes())
    (bad / "2020" / "IMG_1.jpg").write_bytes(b"\xff\xd8 other bytes")

    plan = scrub.recovery_plan(indexed["config"], conn, 1, [good, bad])
    states = {item["path"]: item["state"] for item in plan["replicas"]}
    assert states[str(good / "2020" / "IMG_1.jpg")] == scrub.SAME
    assert states[str(bad / "2020" / "IMG_1.jpg")] == scrub.DIVERGED
    assert plan["sources"] == [str(good / "2020" / "IMG_1.jpg")]
    assert plan["confidence"] == "single"
    # Ни один байт не переписан: план только читает.
    assert (bad / "2020" / "IMG_1.jpg").read_bytes() == b"\xff\xd8 other bytes"


def test_a_missing_replica_is_named_not_guessed(indexed, tmp_path):
    plan = scrub.recovery_plan(indexed["config"], indexed["conn"], 1,
                               [tmp_path / "нет-такой"])
    assert plan["replicas"][0]["state"] == scrub.ABSENT
    assert plan["confidence"] == "none"


def test_the_plan_reads_the_archive_copy_through_the_gate(indexed, tmp_path):
    """Архивный экземпляр за подменённым каталогом не называется целым.

    План читал оригинал сложенной строкой, мимо шлюза: каталог, заменённый
    junction'ом на чужую папку с теми же байтами, давал `same` — то есть
    «восстанавливать нечего» о файле, которого в архиве на самом деле нет.
    """
    archive = indexed["archive"]
    outside = tmp_path / "чужое"
    (archive / "2020").rename(outside)
    link_dir(archive / "2020", outside)

    plan = scrub.recovery_plan(indexed["config"], indexed["conn"], 1, [])
    assert plan["archive"]["state"] == scrub.DIVERGED
    assert plan["archive"]["sha256"] is None


def test_the_plan_names_an_intact_archive_copy(indexed):
    plan = scrub.recovery_plan(indexed["config"], indexed["conn"], 1, [])
    assert plan["archive"]["state"] == scrub.SAME
    assert plan["archive"]["sha256"] == plan["expected_sha256"]


def test_a_frame_without_a_digest_has_no_plan(indexed, tmp_path):
    """Сравнивать не с чем — значит, «эта копия правильная» сказать нечем."""
    plan = scrub.recovery_plan(indexed["config"], indexed["conn"], 4, [tmp_path])
    assert plan["expected_sha256"] is None
    assert plan["sources"] == [] and plan["replicas"] == []


def test_the_plan_command_writes_a_file_and_changes_nothing(indexed, tmp_path,
                                                            capsys):
    conn = indexed["conn"]
    conn.commit()
    replica = tmp_path / "реплика"
    (replica / "2020").mkdir(parents=True)
    (replica / "2020" / "IMG_1.jpg").write_bytes(
        (indexed["archive"] / "2020" / "IMG_1.jpg").read_bytes())

    code = cli.main(["--config", str(indexed["root"] / "config.toml"), "--quiet",
                     "scrub", "--plan", "1", "--replica", str(replica)])
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "Ничего не скопировано" in out

    written = Path(indexed["config"].storage.reports) / "recover-00000001.json"
    assert written.is_file()
    assert written.read_text(encoding="utf-8").startswith(scrub.PLAN_MARKER)


def test_the_plan_needs_an_explicit_replica(indexed, capsys):
    indexed["conn"].commit()
    assert cli.main(["--config", str(indexed["root"] / "config.toml"), "--quiet",
                     "scrub", "--plan", "1"]) == cli.EXIT_ERROR
    assert "--replica" in capsys.readouterr().err


def test_a_scope_is_required(indexed, capsys):
    """Умолчания у обхода, который читает архив часами, быть не должно."""
    assert cli.main(["--config", str(indexed["root"] / "config.toml"), "--quiet",
                     "scrub"]) == cli.EXIT_ERROR
    assert "--sample" in capsys.readouterr().err
