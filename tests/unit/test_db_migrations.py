"""Миграции: применение целиком или никак.

Проверяется не «список миграций применился», а поведение при сбое посреди
миграции. Именно там раньше терялась атомарность: `executescript()` завершает
ожидающую транзакцию перед скриптом, поэтому DDL, выполненный до ошибки,
переживал `rollback()` и оставлял базу в схеме без номера версии.
"""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing

import pytest

from photoorg import db
from photoorg.db.migrations import MIGRATIONS, Migration


def test_migrations_apply(tmp_path):
    conn = db.connect(tmp_path / "catalog.sqlite3")
    applied = db.apply_migrations(conn)
    assert applied
    assert db.schema_version(conn) == applied[-1].version
    assert db.apply_migrations(conn) == []
    conn.close()


def test_upgrade_preserves_deferrals_and_cascades_only_a_deleted_media(tmp_path, monkeypatch):
    with closing(db.connect(tmp_path / "catalog.sqlite3")) as conn:
        with monkeypatch.context() as previous_schema:
            previous_schema.setattr(db, "MIGRATIONS", MIGRATIONS[:40])
            db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                     "VALUES (1, 'synthetic', 'then')")
        conn.execute("INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                     "state, first_seen_at) VALUES (1, 1, 'a', 'a', 'indexed', 'then'), "
                     "(2, 1, 'b', 'b', 'indexed', 'then')")
        conn.execute("INSERT INTO face_deferrals (id, media_id, geom_key, reason, created_at) "
                     "VALUES (3, 1, 'a', 'keep during migration', 'then'), "
                     "(5, 2, 'b', 'keep after deletion', 'then'), (90, 2, 'c', '', 'then')")
        conn.execute("DELETE FROM face_deferrals WHERE id=90")
        conn.commit()

        db.apply_migrations(conn)
        rows = conn.execute("SELECT id, reason FROM face_deferrals ORDER BY id").fetchall()
        assert [tuple(row) for row in rows] == [(3, 'keep during migration'), (5, 'keep after deletion')]
        conn.execute("DELETE FROM media_files WHERE id=1")
        assert [row[0] for row in conn.execute("SELECT id FROM face_deferrals")] == [5]
        new = conn.execute("INSERT INTO face_deferrals (media_id, geom_key, created_at) "
                           "VALUES (2, 'c', 'then') RETURNING id").fetchone()
        assert new[0] > 90
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_upgrade_reclassifies_only_old_near_copies_with_different_hashes(tmp_path, monkeypatch):
    with closing(db.connect(tmp_path / "catalog.sqlite3")) as conn:
        with monkeypatch.context() as previous_schema:
            previous_schema.setattr(db, "MIGRATIONS", MIGRATIONS[:39])
            db.apply_migrations(conn)
        conn.execute(
            "INSERT INTO archive_roots (id, unc_path, created_at) VALUES (1, 'x', 'now')")
        conn.execute(
            "INSERT INTO analysis_runs (id, stage, app_version, started_at, status) "
            "VALUES (1, 'dups', 'old', 'now', 'completed')")
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
            "state, first_seen_at) VALUES (1, 1, 'a', 'a', 'indexed', 'now'), "
            "(2, 1, 'b', 'b', 'indexed', 'now')")
        for group_id, kind, group_class, distance in (
            (1, "near", "copy", 4),
            (2, "near", "copy", 0),
            (3, "exact", "copy", 0),
            (4, "near", "undated", 2),
        ):
            conn.execute(
                "INSERT INTO duplicate_groups (id, analysis_run_id, kind, group_class, "
                "member_count, preferred_media_id, created_at) VALUES (?, 1, ?, ?, 2, 1, 'now')",
                (group_id, kind, group_class))
            conn.execute(
                "INSERT INTO duplicate_members (group_id, media_id, distance) "
                "VALUES (?, 1, 0), (?, 2, ?)", (group_id, group_id, distance))
        conn.commit()

        assert [item.version for item in db.apply_migrations(conn) if item.version <= 40] == [40]
        assert [row[0] for row in conn.execute(
            "SELECT group_class FROM duplicate_groups ORDER BY id"
        )] == ["series", "copy", "copy", "undated"]
        assert conn.execute("SELECT COUNT(*) FROM duplicate_members").fetchone()[0] == 8
        assert not db.apply_migrations(conn)


def test_upgrade_reopens_only_incomplete_exif_rollbacks(tmp_path, monkeypatch):
    with closing(db.connect(tmp_path / "catalog.sqlite3")) as conn:
        with monkeypatch.context() as previous_schema:
            previous_schema.setattr(db, "MIGRATIONS", tuple(m for m in MIGRATIONS if m.version < 42))
            db.apply_migrations(conn)
        cases = [("partial", "tags", "mismatched"),
                 ("complete", "tags", "rolled-back"),
                 ("file-date", "file-date", "mismatched")]
        for batch, kind, status in cases:
            conn.execute(
                "INSERT INTO exif_write_batches (batch_id, archive_id, kind, root, requested, "
                "status, author, created_at, rolled_back_at) "
                "VALUES (?, 'main', ?, 'copies', 1, 'rolled-back', 'test', 'then', 'then')",
                (batch, kind))
            conn.execute(
                "INSERT INTO exif_write_items (batch_id, rel_path, tags_before, tags_after, "
                "status, created_at) VALUES (?, 'frame.jpg', '{}', '{}', ?, 'then')",
                (batch, status))
        conn.commit()

        assert [item.version for item in db.apply_migrations(conn)
                if item.version <= 42] == [42]
        batches = conn.execute("SELECT batch_id, status, rolled_back_at FROM exif_write_batches")
        assert {row[0]: tuple(row)[1:] for row in batches} == {
            "partial": ("failed", None),
            "complete": ("rolled-back", "then"),
            "file-date": ("rolled-back", "then"),
        }


def test_failed_migration_leaves_nothing_behind(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "catalog.sqlite3")
    db.apply_migrations(conn)
    version_before = db.schema_version(conn)
    tables_before = {row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}

    broken = Migration(
        version_before + 1,
        "broken",
        "CREATE TABLE half_applied (id INTEGER PRIMARY KEY);\n"
        "SELECT nonexistent_function();\n",
    )
    monkeypatch.setattr(db, "MIGRATIONS", (*db.MIGRATIONS, broken))

    with pytest.raises(sqlite3.Error):
        db.apply_migrations(conn)

    tables_after = {row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "half_applied" not in tables_after
    assert tables_after == tables_before
    assert db.schema_version(conn) == version_before
    conn.close()


# --- «миграции только пополняются» ------------------------------------------
#
# Инвариант проекта до сих пор ничем не охранялся: `pending()` отбирает миграции
# по одному номеру версии, а `schema_migrations` хранит имя без хеша. Колонка,
# дописанная внутрь существующей `Migration(14, ...)` вместо новой, не меняет ни
# количества, ни номеров — все тесты остаются зелёными, потому что каждая
# тестовая база строится с нуля. На рабочей же базе `schema_version` уже равен
# последнему номеру, `pending()` пусто, `init` печатает «схема актуальна», и
# расхождение всплывает первым запросом к несуществующей колонке.
#
# Отсюда таблица «версия → SHA-256(имя + SQL)». Новая миграция добавляет строку;
# правка существующей роняет тест — и это ровно то, чего от него ждут.

CHECKSUMS = {
    1: "229973a116acf221ae942bff9a9f4c21945a23443ba27dd8b01a45d3d3ff087e",
    2: "0515f4b3588a390a74284d14e8b4bbbdca800dd611b1a3285a27897d32910a4c",
    3: "53bd0f7f96fef3979ba30ecf7f6237baee9170e4a46d93ab97625955c9d84fdc",
    4: "b5070757488cbd3639046d680af0ca0219a269347701f9694c88e127f909c496",
    5: "9c0e9b06ecb8ce8e42181eee26d5ab40cc3c13c62239533f8e2b38b393240c01",
    6: "3795ad081e37e316795acfd29d37599e6fa21c9b0def19e32430af4f462a4e94",
    7: "7656070f7f7e88b74aa2c3d7a3b410d45750a0a246bbc5bc84d69053e4424a3e",
    8: "a592d61b90d2a80ef56a4ff8ee7fc92ca418daf38ea486a4f030e6b68e623c36",
    9: "44cea1b08e002ba46cdcfda1662f1b31f2b9dc39074bbb20c7753463a8730017",
    10: "8adb7c9a6ed8a355f5db0c8cc530b009e5625e80f429a5e245638186350087d6",
    11: "3f2f6acad41a5b0e32e1c03ac0737cade0b8cb150fb1482c496d164ae8620c57",
    12: "5ae60f8dc656894d56abb10d43e65ad3243652bf40cf6cb758a39ba8a7ba03cb",
    13: "c889c2b52387ea2aae46be4b7ed7b9f5200019419a4e826de6baa72e4ce798e1",
    14: "b1934a95507b7ca76309d9ee11d7ff5cc2fae19b4cd4ec7af055d22a337b497b",
    15: "2fe5d7ad1b73cb9ea75296bfd6eb7e6cbe96c6d40451c69ad685413c959ce9d2",
    16: "bc3f72c611314158a9af16b204d85c72ccef98d77f719af65f08a4850bdd74ae",
    17: "238f24731507d755748b31832c7524b3a9606e1bdc54d6ff950f96a181a33382",
    18: "e4fe6143fe68b6034b06c4460a699a6afa02b1ead5eb7446d6699ef31d88b507",
    19: "60626fd5234ef8c279a3d1f110d7ba9610fb16d067bf8c93aaa7b5b23544039a",
    20: "d5864d3233149e4905e18615773dcb2080094e71e5163b80101f0b193049d37e",
    21: "75575abdfc01e2ef25890ad3c1d810283fcae3335be1c3addcfb0395c5a4cd71",
    22: "8e5c1399eee694d6cea51cd136e30d7370f5ec1afd580162aee4068bd45152bc",
    23: "b396e22f276f86e1bcc1dfa26604e12bdbcd2238f1d6ca053bb15e5612ba6d13",
    24: "82412116e4ca6cb4c4b1dc8e857cdcf0df5c9a840407bfb43ae7c82a0e63a863",
    25: "67e512141230dcc55f37ea1b159fd541f75d3c32fa2be65a031e8a3bea7ad75f",
    26: "659b7403146b34691d5a0dcb8b80038922807fd61e72614bfaaa191751153f21",
    27: "9993feda541891bdcbacc2847ca4c71fa4057f970375953687960ccefc420b90",
    28: "835fe0b631b3b9b4a7c54d8ef49966ac41a35461f2d4d69dce943fbf46f6789e",
    29: "2785d617deaa167ffdd0167d07d69951cefc0f8d7608a11f25ebf8e19c6f331f",
    30: "e9eea35117086fd4fdd9ead334041268048cf636ca06cdcd7f7cc12f369bf9b8",
    31: "df807c393cbe469ce6f1ace7f1c185feb4413886073df7c920e2c83ee93e0394",
    32: "e89449023f12053f68580508bb6ecac9a15803d4d589be4acb9046f2d304e622",
    33: "a17da618c95d14ccab1a887d504fd556df462b5bcd745b3f6c0131193e6d15d7",
    34: "5323bfef6c6290c4af8353fb95f99f8e50ba81ca7427e674c6f20e6f641861d9",
    35: "2e3f448ff572b655092d619a86d94a0abe3c5c0852362b4b68b028817e77947f",
    36: "9831ada88ad2fac84097298cc59327a752b6283dc0ae785986c64bdda75881be",
    37: "74aa257859dc78b10cbd183d95437e32f8e8a12ab38e7d7c45c05f0fd622522f",
    38: "c74e5b48ccb5c9d0ed7c17c23bf36e1f4555945bff5126d9f6528721221c1353",
    39: "993af86fcdcebcfa3af3ce7e0c8739d5ccdd26562cf99faa82581dc3a39b2d6d",
    40: "be5a74633a4ef0f5556868b1fc92767e6120b17276639cae02e50e95f304b95b",
    41: "3ca6b6679721edc5ea8d84b96d54e5ad90e9c8f00edaa456e2ba8121fd42172e",
    42: "581c0b256e57a8d9255ad5cadfaf1acf865c9a7575c39c27a844c51151de9ffc",
    43: "fc4e99714f806fe7416636b250473604f371ecf5ec4cfba5577a7852e3bc0348",
    44: "a7822a5178d58eec4cebae8a99a95ccf5510b98a79c9668534942e4a3b654640",
    45: "769e47ba2afbf87a06c2dcf3950504349833acbf03110b909b72dd396b7aedc8",
    46: "4c3733eb2bb2ca474c649aa22a368b7506c6042b7c9eb6588efc5a1af4c735a3",
    47: "400cbec03e2953a2b1a8c96da220598fd21adf6737ab3ed8cc8c45c68d85a7a2",
    48: "8953cffcf5eff7362f0a6badbbe7a81a066dd5964bebddbf2a1019fe3caceccd",
    49: "ed2628608d260ddb6c55913d3dd6e3c5c37d3094445c73cbfcdc1e92b6cee4e2",
    50: "504fd3d9bfb003cef800f5a4ac2fa0b680956910755275f3ca500b6af93367e1",
    51: "6edb305fba02f1948b673409296dad933dba8ee12f50ba1acd23540efe2e38fc",
}


def digest(migration: Migration) -> str:
    return hashlib.sha256(
        f"{migration.name}\n{migration.sql}".encode("utf-8")).hexdigest()


def test_applied_migrations_are_never_edited():
    assert [item.version for item in MIGRATIONS] == list(range(1, len(MIGRATIONS) + 1))
    actual = {item.version: digest(item) for item in MIGRATIONS}
    changed = sorted(version for version, value in actual.items()
                     if version in CHECKSUMS and CHECKSUMS[version] != value)
    assert changed == [], (
        f"миграции {changed} изменены задним числом. Схема меняется только новой "
        "Migration(N, ...) в конце списка: базы, где прежняя версия уже "
        "применена, правку не увидят никогда")
    assert sorted(set(CHECKSUMS) - set(actual)) == [], "миграция удалена из списка"

    added = sorted(set(actual) - set(CHECKSUMS))
    assert added == [], (
        f"новые миграции {added} — впишите их суммы в CHECKSUMS: "
        + ", ".join(f"{version}: {actual[version]!r}" for version in added))


def test_versions_are_consecutive_from_one():
    """Пропуск номера означал бы, что миграция удалена, а не добавлена."""
    assert [item.version for item in MIGRATIONS] == list(range(1, len(MIGRATIONS) + 1))


def test_migration_name_with_quote_is_escaped(tmp_path, monkeypatch):
    """Имя миграции идёт в скрипт литералом — апостроф не должен ломать его."""
    conn = db.connect(tmp_path / "catalog.sqlite3")
    db.apply_migrations(conn)
    version = db.schema_version(conn) + 1
    tricky = Migration(version, "it's fine", "CREATE TABLE quoted (id INTEGER PRIMARY KEY);")
    monkeypatch.setattr(db, "MIGRATIONS", (*db.MIGRATIONS, tricky))

    db.apply_migrations(conn)

    assert db.schema_version(conn) == version
    name = conn.execute(
        "SELECT name FROM schema_migrations WHERE version = ?", (version,)).fetchone()["name"]
    assert name == "it's fine"
    conn.close()


def test_a_connection_that_fails_on_its_pragmas_is_closed(tmp_path, monkeypatch):
    """Отказ после `sqlite3.connect` не оставляет открытого дескриптора.

    SQLite открывает файл лениво: `connect` проходит и на файле, который базой
    не является, а отказ приходит на `PRAGMA journal_mode`. Соединение при этом
    не закрывалось и жило, пока жив объект исключения: на Windows файл нельзя
    было ни переименовать, ни удалить (воспроизведение 2026-10-12), а закрывал
    его сборщик мусора с `ResourceWarning`.
    """
    closed: list[bool] = []

    class Tracked(sqlite3.Connection):
        def close(self) -> None:
            closed.append(True)
            super().close()

    real = sqlite3.connect
    monkeypatch.setattr(
        db.sqlite3, "connect",
        lambda *args, **kwargs: real(*args, factory=Tracked, **kwargs))

    broken = tmp_path / "catalog.sqlite3"
    broken.write_bytes(b"this is not a database, " * 200)
    with pytest.raises(sqlite3.DatabaseError):
        db.connect(broken)
    assert closed == [True]
