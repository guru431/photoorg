"""Юнит-тесты этапа 3б: арифметика коррекций даты, ключи папок, выражение поиска."""

from __future__ import annotations

import pytest

from photoorg import review, search
from photoorg.web import security


# --- разбор ввода -----------------------------------------------------------

@pytest.mark.parametrize("text,seconds", [
    ("+1:30", 5400),
    ("1:30", 5400),
    ("-02:15:30", -8130),
    ("+0:00:07", 7),
    ("900", 900),
    ("-900", -900),
    # Сканы 1905 года, оцифрованные в 2015-м: предел сдвига не должен мешать.
    ("-963600:00:00", -963600 * 3600),
])
def test_offset_parsing(text, seconds):
    assert review.parse_offset(text) == seconds


@pytest.mark.parametrize("text", ["", "два часа", "1:2:3:4", "+1:xx",
                                  # Цифра для `isdigit`, но не для `int` — был
                                  # `ValueError` мимо `ReviewError`, то есть 500.
                                  "+²", "1:²",
                                  # Тысячи цифр и сдвиг в тысячелетия: `int()` и
                                  # `shift_iso` падали, а не отказывали
                                  # (FINDINGS, 2026-09-26).
                                  pytest.param("9" * 5000, id="5000-digits"),
                                  "+99999999:00:00",
                                  f"-{301 * 366 * 24 * 3600}"])
def test_bad_offset_is_refused(text):
    with pytest.raises(review.ReviewError):
        review.parse_offset(text)


def test_offset_roundtrip():
    assert review.parse_offset(review.format_offset(-8130)) == -8130


def test_invalid_media_scope_is_a_review_error():
    with pytest.raises(review.ReviewError, match="идентификатор"):
        review.media_in_scope(None, review.SCOPE_MEDIA, "не число")


@pytest.mark.parametrize("text,expected", [
    ("2020-05-01", "2020-05-01T00:00:00"),
    ("2020-05-01 10:00", "2020-05-01T10:00:00"),
    ("2020/05/01 10:00:30", "2020-05-01T10:00:30"),
    ("2020-05-01T10:00:30", "2020-05-01T10:00:30"),
])
def test_datetime_parsing(text, expected):
    assert review.parse_datetime(text) == expected


def test_bad_datetime_is_refused():
    with pytest.raises(review.ReviewError):
        review.parse_datetime("вчера вечером")


# --- применение коррекций ---------------------------------------------------

def override(id_, kind, *, seconds=None, value=None):
    return review.Override(id_, review.SCOPE_MEDIA, "1", kind, seconds, value)


def test_shift_preserves_the_naive_form():
    assert review.shift_iso("2020-05-01T10:00:00", 3600) == "2020-05-01T11:00:00"


def test_shift_keeps_the_timezone_when_it_is_known():
    assert review.shift_iso("2020-05-01T10:00:00+03:00", -3600) \
        == "2020-05-01T09:00:00+03:00"


def test_overrides_apply_in_order():
    value, source, origin = review.apply_overrides("2020-05-01T10:00:00", [
        override(1, review.KIND_SHIFT, seconds=3600),
        override(2, review.KIND_REPLACE, value="2019-01-01T00:00:00"),
        override(3, review.KIND_SHIFT, seconds=-60),
    ])
    assert value == "2018-12-31T23:59:00"
    assert source == review.KIND_SHIFT
    assert origin == 3


def test_shift_of_a_missing_date_stays_missing():
    """Сдвиг относителен: без базовой даты он означал бы выдуманную."""
    value, source, _ = review.apply_overrides(None, [
        override(1, review.KIND_SHIFT, seconds=3600)])
    assert value is None
    assert source == review.SOURCE_METADATA


def test_applying_and_dropping_a_shift_returns_the_original():
    base = "2020-05-01T10:00:00"
    shifted, _, _ = review.apply_overrides(base, [
        override(1, review.KIND_SHIFT, seconds=7200)])
    assert shifted != base
    assert review.apply_overrides(base, [])[0] == base


# --- ключ папки -------------------------------------------------------------

def test_folder_key_ends_with_a_separator():
    """Иначе `2020\\Май` захватило бы и `2020\\Майка`."""
    key = review.folder_key("2020\\Май")
    assert key == "2020\\май\\"
    assert not "2020\\майка\\img.jpg".startswith(key)
    assert "2020\\май\\img.jpg".startswith(key)


def test_folder_key_normalizes_separators_and_case():
    assert review.folder_key("2020/Поездка/") == review.folder_key("2020\\ПОЕЗДКА")


# --- дата из времени файла ---------------------------------------------------

def test_dates_from_mtime_takes_a_selection_above_the_sqlite_variable_limit():
    """Выбор длиннее 32 766 кадров — это `dates from-mtime --limit` на весь архив.

    Список уходил в один `IN (...)`, и команда падала `OperationalError: too
    many SQL variables`, хотя `recompute` тот же список режет порциями
    (FINDINGS, 2026-10-10).
    """
    from photoorg import db                                      # noqa: PLC0415

    conn = db.connect(":memory:")
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                     "VALUES (1, 'X:\\архив', '2026-09-28')")
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
            "state, mtime_ns, first_seen_at) VALUES (33000, 1, 'a.jpg', 'a.jpg', "
            "'indexed', 1600000000000000000, '2026-09-28')")

        assert review.dates_from_mtime(conn, range(1, 33001)) == 1
        assert conn.execute(
            "SELECT scope_value FROM date_overrides").fetchall()[0][0] == "33000"
    finally:
        conn.close()


# --- выражение поиска -------------------------------------------------------

def test_search_expression_quotes_every_term():
    expression = search.match_expression("Поездка (лето) & дача")
    assert expression == '"Поездка" * "лето" * "дача" *'


def test_search_expression_neutralizes_query_language():
    """`NOT` и `*` в тексте человека — это текст, а не операторы FTS5."""
    assert search.match_expression("NOT OR") == '"NOT" * "OR" *'
    assert search.match_expression("   ") is None


def test_directory_of():
    assert search.directory_of("2020\\Поездка\\img.jpg") == "2020\\Поездка"
    assert search.directory_of("img.jpg") == ""      # файл в корне архива


def test_the_index_follows_a_renamed_folder(tmp_path):
    """Переименование папки не меняет числа строк — индекс обязан заметить и его.

    Сканер ключует строку по пути: переименованный файл получает новую строку
    `indexed`, прежняя становится `missing`. Счётчики сходятся, и сверка только
    по ним оставляла индекс со старыми путями — по новому имени папки поиск не
    находил ничего (FINDINGS, 2026-09-26).
    """
    from photoorg import db                                      # noqa: PLC0415

    conn = db.connect(tmp_path / "catalog.sqlite3")
    db.apply_migrations(conn)
    conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                 "VALUES (1, 'X:\\архив', '2026-09-28')")

    def add(media_id: int, rel_path: str) -> None:
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
            "state, first_seen_at) VALUES (?, 1, ?, ?, 'indexed', '2026-09-28')",
            (media_id, rel_path, rel_path.lower()))

    add(1, "2007\\a.jpg")
    add(2, "2007\\b.jpg")
    conn.commit()
    assert search.ensure(conn) == 2

    conn.execute("UPDATE media_files SET state = 'missing' WHERE id IN (1, 2)")
    add(3, "2007 - Крым\\a.jpg")
    add(4, "2007 - Крым\\b.jpg")
    conn.commit()

    assert search.ensure(conn) == 2
    assert sorted(search.find(conn, "Крым")) == [3, 4]
    assert search.ensure(conn) == 0        # сошедшийся индекс не перестраивается
    conn.close()


def test_search_notices_event_rename_after_reopen(tmp_path):
    from photoorg import db

    catalog = tmp_path / "catalog.sqlite3"
    conn = db.connect(catalog)
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                     "VALUES (1, 'archive', '2026-11-18')")
        conn.execute("INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, "
                     "state, first_seen_at) VALUES (1, ?, ?, 'indexed', '2026-11-18')",
                     ("folder\\frame.jpg", "folder\\frame.jpg"))
        conn.commit()
        assert search.ensure(conn) == 1
        review.set_event_name(conn, "folder", "Поездка")
        conn.commit()
    finally:
        conn.close()

    conn = db.connect(catalog)
    try:
        assert search.ensure(conn) == 1
        assert search.find(conn, "Поездка") == [1]
    finally:
        conn.close()


def test_a_broken_index_is_an_error_not_an_empty_answer():
    """Пустой результат — только отказ синтаксиса FTS5. Остальные отказы базы
    страница показывала как «ничего не найдено» (FINDINGS, 2026-10-17)."""
    import sqlite3                                               # noqa: PLC0415

    conn = sqlite3.connect(":memory:")
    try:
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            search.find(conn, "Крым")
    finally:
        conn.close()


def test_person_suggestion_counts_only_indexed_photos(tmp_path):
    from photoorg import db

    conn = db.connect(tmp_path / "catalog.sqlite3")
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                     "VALUES (1, 'archive', '2026-11-18')")
        conn.execute("INSERT INTO media_files (archive_root_id, rel_path, rel_path_key, "
                     "state, first_seen_at) VALUES (1, 'frame.jpg', 'frame.jpg', "
                     "'missing', '2026-11-18')")
        conn.execute("INSERT INTO people (id, name, alias, created_at, updated_at) "
                     "VALUES (1, 'Имя человека', 'P01', '2026-11-18', '2026-11-18')")
        conn.execute("INSERT INTO face_assignments (media_id, geom_key, person_id, person_key, "
                     "status, source, author, created_at, updated_at) "
                     "VALUES (1, 'box', 1, 1, 'confirmed', 'manual', 'test', "
                     "'2026-11-18', '2026-11-18')")
        assert search.entities(conn, "человека")[0]["files"] == 0
        conn.execute("UPDATE media_files SET state = 'indexed'")
        assert search.entities(conn, "человека")[0]["files"] == 1
    finally:
        conn.close()


def test_preview_that_could_not_count_does_not_claim_zero():
    """Ноль при отказе запроса читался как «зависимостей нет» (FINDINGS, 2026-10-17)."""
    import sqlite3                                               # noqa: PLC0415

    from photoorg import dependencies                            # noqa: PLC0415

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        impacts = dependencies.preview_dates(conn, [1, 2])
    finally:
        conn.close()
    assert impacts and all(item.affected is None for item in impacts)
    assert all(item.detail.startswith("не посчитано") for item in impacts)


# --- защита -----------------------------------------------------------------

@pytest.mark.parametrize("host,ok", [
    ("127.0.0.1:8765", True),
    ("localhost:8765", True),
    ("[::1]:8765", True),
    ("127.0.0.1:9999", False),
    ("attacker.example:8765", False),
    ("127.0.0.1.attacker.example:8765", False),
    ("", False),
    (None, False),
])
def test_host_header_check(host, ok):
    assert security.host_allowed(host, 8765) is ok


@pytest.mark.parametrize("origin,site,ok", [
    ("http://127.0.0.1:8765", None, True),
    ("http://evil.example", None, False),
    ("null", None, False),
    (None, "same-origin", True),
    (None, "cross-site", False),
    (None, None, False),
])
def test_same_origin_request(origin, site, ok):
    assert security.same_origin_request(origin, site, 8765, host="127.0.0.1:8765") is ok


@pytest.mark.parametrize("host,ok", [
    ("192.0.2.7:8765", True),        # адрес привязки
    ("127.0.0.1:8765", True),          # loopback остаётся допустимым всегда
    ("192.0.2.7:9999", False),       # тот же адрес, чужой порт
    ("192.0.2.8:8765", False),       # соседняя машина той же сети
    ("photos.example:8765", False),    # имя, ведущее на адрес привязки — рибиндинг
])
def test_host_header_check_with_bound_address(host, ok):
    """Привязка к LAN-адресу расширяет список ровно на этот адрес."""
    assert security.host_allowed(host, 8765, ("192.0.2.7",)) is ok


def test_bound_address_reaches_origin_check():
    """Иначе страницы открывались бы, а любой POST отвечал 403."""
    assert security.same_origin_request("http://192.0.2.7:8765", None, 8765,
                                        ("192.0.2.7",), host="192.0.2.7:8765") is True
    assert security.same_origin_request("http://192.0.2.7:8765", None, 8765) is False


def test_session_tokens_differ_and_compare_safely():
    first, second = security.Session(), security.Session()
    assert first.token != second.token
    assert first.csrf != second.csrf
    assert first.matches(first.issue())
    assert not first.matches(second.issue())
    assert first.csrf_ok(first.csrf)
    assert not first.csrf_ok(first.token)
    assert not first.matches(None)


def test_loopback_detection():
    assert security.is_loopback("127.0.0.1")
    assert security.is_loopback("::1")
    assert not security.is_loopback("0.0.0.0")
    assert not security.is_loopback("198.51.100.20")


# --- источники даты -----------------------------------------------------------

SOURCES = ("exif", "xmp", "media-created", "folder", "mtime", None)


def dated_catalog(path):
    """Шесть кадров, по одному на каждый источник даты и один без даты."""
    from photoorg import db  # noqa: PLC0415

    now = "2026-10-26T00:00:00+00:00"
    conn = db.connect(path)
    db.apply_migrations(conn)
    conn.execute("INSERT INTO archive_roots (unc_path, read_only, created_at) "
                 "VALUES ('\\\\host\\share', 1, ?)", (now,))
    for number, source in enumerate(SOURCES, start=1):
        conn.execute(
            "INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
            "mtime_ns, state, first_seen_at) VALUES (?, 1, ?, ?, ?, 'indexed', ?)",
            (number, f"a\\{number}.jpg", f"a\\{number}.jpg",
             1_600_000_000 * 10**9, now))
        if source:
            conn.execute(
                "INSERT INTO media_metadata (media_id, datetime_original, "
                "datetime_source, updated_at) VALUES (?, '2020-01-01T10:00:00', ?, ?)",
                (number, source, now))
    conn.commit()
    return conn


def test_container_date_is_not_offered_for_replacement_by_mtime(tmp_path):
    """Дата из `QuickTime:CreateDate` — показание файла, а не вывод приложения.

    Литерал в `MTIME_QUERY` знал только `exif` и `xmp`, и кадр с датой
    контейнера, которую лента происхождения называет фактом, попадал в
    кандидаты на замену временем синхронизации (ревью 2026-10-26).
    """
    conn = dated_catalog(tmp_path / "catalog.sqlite3")
    try:
        offered = {row["id"] for row in review.mtime_candidates(conn)}
    finally:
        conn.close()

    assert offered == {4, 5, 6}, "exif, xmp и media-created — показания файла"


def test_writing_dates_over_a_container_date_needs_consent(tmp_path, config):
    """Запись дат в оригиналы берёт тот же список, что лента и замена по mtime."""
    from photoorg import exifwrite  # noqa: PLC0415

    conn = dated_catalog(tmp_path / "catalog.sqlite3")
    try:
        plan = exifwrite.plan(config, conn, [1, 2, 3], kind=exifwrite.KIND_DATES)
    finally:
        conn.close()

    assert not plan.items
    assert ["показание камеры" in item.reason for item in plan.refused] == [True] * 3
