"""Карточка файла берёт действующую дату из `media_effective_dates`.

Прежде она читала `media_dates`, а подстановку даты из метаданных делал шаблон
— вторая формула действующей даты рядом с представлением, которым пользуются
все выборки (FINDINGS, 2026-10-17).
"""

from __future__ import annotations

from photoorg import db
from photoorg.web import queries


def test_card_date_is_the_effective_date(tmp_path):
    conn = db.connect(tmp_path / "catalog.sqlite3")
    try:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                     "VALUES (1, 'X:\\архив', '2026-10-17')")
        for media_id in (1, 2):
            conn.execute(
                "INSERT INTO media_files (id, archive_root_id, rel_path, "
                "rel_path_key, state, first_seen_at) VALUES (?, 1, ?, ?, "
                "'indexed', '2026-10-17')", (media_id, f"{media_id}.jpg", f"{media_id}.jpg"))
            conn.execute(
                "INSERT INTO media_metadata (media_id, datetime_original, "
                "updated_at) VALUES (?, '2019-05-01T10:00:00', '2026-10-17')",
                (media_id,))
        conn.execute("INSERT INTO media_dates (media_id, effective_at, source, "
                     "updated_at) VALUES (2, '2019-05-02T09:00:00', 'replace', "
                     "'2026-10-17')")
        conn.commit()

        plain, corrected = queries.card(conn, 1), queries.card(conn, 2)
    finally:
        conn.close()

    assert plain["effective_at"] == "2019-05-01T10:00:00"
    assert plain["date_source"] is None
    assert corrected["effective_at"] == "2019-05-02T09:00:00"
    assert corrected["date_source"] == "replace"
