"""Перцептивный хеш, поиск близких пар и правила формирования групп копий.

Фикстуры синтетические: персональные фотографии в тестах не используются
(раздел 12.4 плана).
"""

from __future__ import annotations

import io

import numpy as np
import pytest
from PIL import Image

from photoorg.dedup import groups as gr
from photoorg.dedup import phash as ph


# --- вспомогательное --------------------------------------------------------

def photo_like(width: int = 800, height: int = 600, seed: int = 7) -> Image.Image:
    """Похожий на фотографию кадр: градиент, пятна и слабый шум.

    Ровная заливка для перцептивного хеша бессодержательна — у неё нет высоких
    частот, и любые два таких кадра совпадут.

    Пятно — произведение столбца на строку, а не экспонента по всей сетке:
    гауссиана разделима, и 600 + 800 экспонент вместо 480 000 на пятно. Синтез
    был на порядок дороже самой проверки: полсекунды на кадр, а на машине,
    занятой соседними сессиями, секунда — тесты хеша и резкости выходили за
    порог в 1 с (FINDINGS, 2026-10-21). Замер 2026-10-21 на десяти `seed`,
    которые зовут тесты: 0.34–0.92 → 0.11–0.30 с, кадр побайтно тот же —
    разница округления гасится приведением к uint8.
    """
    rng = np.random.default_rng(seed)
    ys = np.arange(height, dtype=np.float64)[:, None]
    xs = np.arange(width, dtype=np.float64)[None, :]
    frame = 40 + 120 * (xs / width) + 60 * (ys / height)
    for _ in range(12):
        cx, cy = rng.uniform(0, width), rng.uniform(0, height)
        radius = rng.uniform(width / 20, width / 6)
        amplitude = rng.uniform(-90, 90)
        frame += amplitude * (np.exp(-(ys - cy) ** 2 / (2 * radius ** 2))
                              * np.exp(-(xs - cx) ** 2 / (2 * radius ** 2)))
    frame += rng.normal(0, 3, size=frame.shape)
    data = np.clip(frame, 0, 255).astype(np.uint8)
    return Image.fromarray(np.dstack([data, np.roll(data, 5, axis=1),
                                      np.roll(data, 9, axis=0)]))


def jpeg_bytes(image, quality: int = 92) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def candidate(media_id: int, rel_path: str = "a.jpg", *, identity: str | None = None,
              pixels: int = 1000, exif_fields: int = 5, phash: str | None = None,
              taken_at: str | None = None) -> gr.Candidate:
    return gr.Candidate(
        media_id=media_id,
        rel_path=rel_path,
        identity=identity if identity is not None else f"vol:{media_id:x}",
        pixels=pixels,
        exif_fields=exif_fields,
        phash=phash,
        size=pixels,
        content_hash=None,
        taken_at=taken_at,
    )


# --- перцептивный хеш -------------------------------------------------------

def test_hash_is_deterministic():
    data = jpeg_bytes(photo_like())
    assert ph.hash_bytes(data) == ph.hash_bytes(data)
    assert len(ph.hash_bytes(data)) == 16   # 64 бита в hex


def test_different_photos_are_far_apart():
    first = ph.hash_bytes(jpeg_bytes(photo_like(seed=1)))
    second = ph.hash_bytes(jpeg_bytes(photo_like(seed=2)))
    assert ph.hamming(first, second) > 10


def test_downscaled_and_recompressed_copy_stays_close():
    """Уменьшенная и пересохранённая копия — это near-дубликат, а не другой кадр."""
    original = photo_like()
    small = original.resize((400, 300))
    distance = ph.hamming(ph.hash_bytes(jpeg_bytes(original, quality=95)),
                          ph.hash_bytes(jpeg_bytes(small, quality=70)))
    assert distance <= gr.DEFAULT_NEAR_DISTANCE


def test_orientation_is_applied_before_hashing():
    """Копия с EXIF Orientation обязана совпасть с уже повёрнутым кадром."""
    from PIL import Image  # noqa: PLC0415

    original = photo_like()
    rotated = original.transpose(Image.Transpose.ROTATE_270)   # как показывает вьюер

    exif = Image.Exif()
    exif[0x0112] = 6        # «повернуть на 90° по часовой при показе»
    buffer = io.BytesIO()
    original.save(buffer, format="JPEG", quality=92, exif=exif.tobytes())

    distance = ph.hamming(ph.hash_bytes(buffer.getvalue()),
                          ph.hash_bytes(jpeg_bytes(rotated)))
    assert distance <= gr.DEFAULT_NEAR_DISTANCE


def test_flat_image_is_rejected():
    """У однотонного кадра нет высоких частот: хеш бессодержателен и не выдаётся."""
    from PIL import Image  # noqa: PLC0415

    flat = Image.new("RGB", (256, 256), (128, 128, 128))
    assert ph.hash_bytes(jpeg_bytes(flat)) is None


def test_hamming_counts_bits():
    assert ph.hamming("0000000000000000", "0000000000000000") == 0
    assert ph.hamming("0000000000000000", "000000000000000f") == 4
    assert ph.hamming("ffffffffffffffff", "0000000000000000") == 64


def test_hamming_rejects_malformed_hash():
    with pytest.raises(ValueError):
        ph.hamming("00", "0000000000000000")


# --- поиск близких пар ------------------------------------------------------

def test_near_pairs_finds_close_and_ignores_far():
    hashes = [
        "0000000000000000",
        "0000000000000003",   # 2 бита от первого
        "ffffffffffffffff",   # 64 бита от первого
    ]
    pairs = ph.near_pairs(hashes, max_distance=4)
    assert pairs == [(0, 1, 2)]


def test_near_pairs_respects_block_size():
    """Разбиение на блоки — деталь экономии памяти, результат от неё не зависит."""
    hashes = [f"{value:016x}" for value in (0, 1, 3, 0xFF00, 0xFF01)]
    whole = ph.near_pairs(hashes, max_distance=3)
    blocked = ph.near_pairs(hashes, max_distance=3, block=2)
    assert whole == blocked
    assert (0, 1, 1) in whole and (3, 4, 1) in whole


def test_near_pairs_on_empty_input():
    assert ph.near_pairs([], max_distance=4) == []


# --- копия против соседнего кадра серии -------------------------------------

def test_identical_hashes_lose_to_capture_time():
    """64 бита совпадают и у двух кадров статичной сцены, снятых подряд."""
    first = candidate(1, taken_at="2024-08-27T18:45:59")
    second = candidate(2, taken_at="2024-08-27T18:46:03")
    assert gr.classify_pair(first, second, 0) == gr.CLASS_SERIES


def test_identical_hashes_decide_when_there_is_no_trusted_time():
    """Без достоверной даты точное совпадение хеша — единственное свидетельство."""
    first = candidate(1, taken_at=None)
    second = candidate(2, taken_at=None)
    assert gr.classify_pair(first, second, 0) == gr.CLASS_COPY


@pytest.mark.parametrize("distance, expected", [(0, gr.CLASS_COPY), (6, gr.CLASS_SERIES)])
def test_same_capture_time_with_different_hashes_is_a_series(distance, expected):
    """Два кадра серии могут иметь одно время EXIF с точностью до секунды."""
    first = candidate(1, "20250424_104245.jpg", taken_at="2025-04-24T10:42:45")
    second = candidate(2, "20250424_104245 (2).jpg", taken_at="2025-04-24T10:42:45")
    assert gr.classify_pair(first, second, distance) == expected


def test_neighbouring_frames_are_a_series():
    """Соседние кадры съёмки визуально близки, но это разные снимки."""
    first = candidate(1, taken_at="2024-08-27T18:45:59")
    second = candidate(2, taken_at="2024-08-27T18:46:03")
    assert gr.classify_pair(first, second, 4) == gr.CLASS_SERIES


def test_frames_far_apart_in_time_are_different():
    """За пределами окна съёмки близкий хеш — совпадение сюжета, а не копия."""
    first = candidate(1, taken_at="2024-08-27T18:45:59")
    second = candidate(2, taken_at="2024-08-27T19:20:00")
    assert gr.classify_pair(first, second, 4) == gr.CLASS_DIFFERENT


def test_untrusted_date_gives_its_own_class():
    """Дата из имени папки у всей папки одинакова: пара не подтверждена и не
    опровергнута, поэтому и не выбрасывается — её смотрит человек."""
    first = candidate(1, taken_at=None)
    second = candidate(2, taken_at=None)
    assert gr.classify_pair(first, second, 2) == gr.CLASS_UNDATED


def test_series_and_copies_do_not_share_a_group():
    """Класс пары — разное утверждение: цепочка не должна их склеивать."""
    items = [candidate(1, taken_at="2024-08-27T18:45:59"),
             candidate(2, taken_at="2024-08-27T18:45:59"),
             candidate(3, taken_at="2024-08-27T18:46:03")]
    found = gr.components_by_class(items, [(0, 1, 0), (1, 2, 4)])
    assert found == [(gr.CLASS_COPY, [0, 1]), (gr.CLASS_SERIES, [1, 2])]


# --- группировка ------------------------------------------------------------

def test_connected_groups_merges_chain():
    """a≈b и b≈c — одна группа, даже если a и c далеки друг от друга."""
    result = gr.connected_groups(4, [(0, 1, 2), (1, 2, 3)])
    assert result == [[0, 1, 2]]


def test_preferred_takes_highest_resolution():
    members = [candidate(1, "big.jpg", pixels=4000), candidate(2, "small.jpg", pixels=100)]
    chosen, reason = gr.preferred(members)
    assert chosen.media_id == 1
    assert "разрешение" in reason


def test_preferred_falls_back_to_exif_completeness():
    members = [candidate(1, "bare.jpg", exif_fields=1), candidate(2, "full.jpg", exif_fields=9)]
    chosen, reason = gr.preferred(members)
    assert chosen.media_id == 2
    assert "EXIF" in reason


def test_preferred_falls_back_to_shortest_path():
    members = [candidate(1, "2020\\копия\\a.jpg"), candidate(2, "2020\\a.jpg")]
    chosen, reason = gr.preferred(members)
    assert chosen.media_id == 2
    assert "путь" in reason


def test_preferred_is_deterministic_when_all_equal():
    members = [candidate(7, "b.jpg"), candidate(3, "a.jpg")]
    assert gr.preferred(members)[0].media_id == gr.preferred(list(reversed(members)))[0].media_id


def test_hardlinks_do_not_form_a_group():
    """Два пути к одному физическому файлу — не дубликат к удалению."""
    members = [candidate(1, "a.jpg", identity="vol:1"),
               candidate(2, "b.jpg", identity="vol:1")]
    assert gr.make_group("exact", "hash", members) is None


def test_hardlink_is_dropped_but_group_survives():
    members = [candidate(1, "a.jpg", identity="vol:1"),
               candidate(2, "b.jpg", identity="vol:1"),
               candidate(3, "c.jpg", identity="vol:2")]
    group = gr.make_group("exact", "hash", members)
    assert group is not None
    assert {member.media_id for member in group.members} == {1, 3}
    assert group.hardlinks_collapsed == 1


def test_unknown_identity_never_collapses():
    """Отсутствие идентичности не повод считать файлы одним и тем же."""
    members = [candidate(1, "a.jpg", identity=None), candidate(2, "b.jpg", identity=None)]
    group = gr.make_group("exact", "hash", members)
    assert group is not None
    assert len(group.members) == 2


def test_single_file_is_not_a_group():
    assert gr.make_group("exact", "hash", [candidate(1)]) is None


def test_a_file_grown_since_the_scan_is_still_hashed(tmp_path, monkeypatch):
    """Размер из индекса занижен — сумма считается потоком, а не ошибкой.

    `read_all` держит предел памяти сам (FINDINGS, 2026-09-26), и файл, выросший
    после скана за предел, уходил в ошибки этапа копий.
    """
    import hashlib

    from photoorg.dedup import runner
    from photoorg.scanner import content

    path = tmp_path / "grown.jpg"
    path.write_bytes(b"x" * 100)
    monkeypatch.setattr(content, "MAX_IN_MEMORY_BYTES", 10)

    signature = runner.read_signature(str(path), 5)

    assert signature.content_hash == hashlib.sha256(b"x" * 100).hexdigest()
    assert signature.phash is None


def test_interrupted_signature_block_rolls_back_before_final_commit(tmp_path, monkeypatch):
    from contextlib import closing
    from types import SimpleNamespace

    from photoorg import db
    from photoorg.dedup import runner

    def interrupting_results():
        yield 1, "a.jpg", runner.Signature("test-hash", "0")
        raise KeyboardInterrupt

    def exact_phase(self, run_id):
        self._write_signatures(run_id, interrupting_results(), with_phash=True)

    with closing(db.connect(tmp_path / "catalog.sqlite3")) as conn:
        db.apply_migrations(conn)
        conn.execute("INSERT INTO archive_roots (id, unc_path, created_at) "
                     "VALUES (1, 'synthetic', 'then')")
        conn.execute("INSERT INTO media_files (id, archive_root_id, rel_path, rel_path_key, "
                     "state, first_seen_at) VALUES (1, 1, 'a.jpg', 'a.jpg', 'indexed', 'then')")
        conn.commit()
        monkeypatch.setattr(runner.Deduplicator, "exact_phase", exact_phase)
        config = SimpleNamespace(archive=SimpleNamespace(path=tmp_path))

        with pytest.raises(KeyboardInterrupt):
            runner.Deduplicator(config, conn).run(near=False, near_distance=0, restart=False)

        assert tuple(conn.execute("SELECT content_hash, phash FROM media_files").fetchone()) == (None, None)
        assert conn.execute("SELECT status FROM analysis_runs").fetchone()[0] == "interrupted"
