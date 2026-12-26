r"""Кто и когда попадал в кадр вместе. Только чтение, только по индексу.

Интерфейс до сих пор отвечал на вопрос «где этот человек»: галерея с фильтром,
карта, лента. Вопрос «кто часто был вместе и когда это изменилось» задаётся про
**пару**, и ответить на него перебором двух галерей нельзя — глазами не сойдётся
уже на третьем годе.

Три решения, каждое против очевидной альтернативы.

**Считаются только подтверждённые присвоения.** Предположения (`suggested`)
сюда не входят вовсе: пара, собранная из догадок системы, читалась бы как факт
жизни, а исправлять её человек будет по одному кадру. Отказы (`rejected`) тем
более: они говорят, что человека на кадре нет.

**Никаких выводов о родстве и никаких названий связей.** Считаются кадры,
события и годы — и ничего сверх. «Часто вместе» это статистика разметки, а не
семейная роль, и подписывать её словами значит выдавать одно за другое.

**Покрытие разметки печатается рядом с результатом.** Пустая матрица у архива,
где размечено полпроцента кадров, означает «мы почти не размечали», а выглядит
как «эти люди не пересекались». Поэтому доля размеченных кадров возвращается
вместе с парами, а не выясняется отдельным вопросом.

Графовых алгоритмов здесь нет намеренно: сообщества, центральности и кластеры
пар — это уже интерпретация, а первый слой обязан быть счётчиком, который можно
проверить руками.
"""

from __future__ import annotations

#: Кадры с подтверждённым человеком: пара «человек — кадр», по одной строке.
#:
#: Берётся `face_assignments.media_id`, а не `face_detections` через `face_id`:
#: решение человека держится за геометрию рамки и переживает пересчёт детекции,
#: а `face_id` при этом обнуляется до следующего `faces/identity.relink`. Кадр,
#: у которого связь ещё не восстановлена, — это по-прежнему кадр с человеком.
#:
#: `DISTINCT` обязателен: на кадре бывает два лица одного человека (отражение,
#: фотография в кадре), и без него такой кадр считался бы дважды. `person_id IS
#: NOT NULL` отсекает `not-in-directory` — решение «этот человек не из
#: справочника» пары не образует.
CONFIRMED = """
SELECT DISTINCT a.person_id AS person_id, a.media_id AS media_id
FROM face_assignments a
JOIN media_files f ON f.id = a.media_id
WHERE a.status = 'confirmed' AND a.person_id IS NOT NULL
  AND f.state = 'indexed'
"""

#: Каталог кадра — он же ключ события. Выражение то же, что в `web/queries.py`:
#: два разных способа получить папку события разошлись бы на первом же пути с
#: необычным символом.
REL_DIR = "rtrim(rtrim(f.rel_path, replace(f.rel_path, '\\', '')), '\\')"

# Дата присоединяется **слева** во всех трёх запросах — это запись намерения, на
# результат она не влияет: в представлении `media_effective_dates` строка есть у
# каждого кадра, неизвестная дата — это `effective_at IS NULL`, и INNER JOIN не
# отсекал бы ничего (проверено на настоящей схеме, FINDINGS-archive 2026-09-20;
# запись о «воспроизведении 2026-08-09» этой проверкой не подтвердилась). Кадр
# без даты — это по-прежнему кадр, где люди вместе; неизвестен у него только
# год, и неизвестность живёт в годовом разрезе, а не в самом факте.
PAIRS = f"""
WITH confirmed AS ({CONFIRMED})
SELECT x.person_id AS first_id, y.person_id AS second_id,
       COUNT(DISTINCT x.media_id) AS media,
       COUNT(DISTINCT {REL_DIR}) AS events,
       MIN(substr(ed.effective_at, 1, 4)) AS first_year,
       MAX(substr(ed.effective_at, 1, 4)) AS last_year,
       SUM(CASE WHEN ed.effective_at IS NULL THEN 1 ELSE 0 END) AS undated
FROM confirmed x
JOIN confirmed y ON y.media_id = x.media_id AND y.person_id > x.person_id
JOIN media_files f ON f.id = x.media_id
LEFT JOIN media_effective_dates ed ON ed.media_id = x.media_id
GROUP BY first_id, second_id
HAVING media >= ?
ORDER BY media DESC, events DESC, first_id, second_id
LIMIT ?
"""

BY_YEAR = f"""
WITH confirmed AS ({CONFIRMED})
SELECT substr(ed.effective_at, 1, 4) AS year,
       COUNT(DISTINCT x.media_id) AS media,
       COUNT(DISTINCT {REL_DIR}) AS events
FROM confirmed x
JOIN confirmed y ON y.media_id = x.media_id AND y.person_id = ?
JOIN media_files f ON f.id = x.media_id
LEFT JOIN media_effective_dates ed ON ed.media_id = x.media_id
WHERE x.person_id = ?
GROUP BY year
ORDER BY year IS NULL, year
"""

BY_EVENT = f"""
WITH confirmed AS ({CONFIRMED})
SELECT {REL_DIR} AS rel_dir,
       COUNT(DISTINCT x.media_id) AS media,
       MIN(ed.effective_at) AS first_at, MAX(ed.effective_at) AS last_at,
       MIN(x.media_id) AS sample_id
FROM confirmed x
JOIN confirmed y ON y.media_id = x.media_id AND y.person_id = ?
JOIN media_files f ON f.id = x.media_id
LEFT JOIN media_effective_dates ed ON ed.media_id = x.media_id
WHERE x.person_id = ?
GROUP BY rel_dir
ORDER BY first_at IS NULL, first_at, rel_dir
LIMIT ?
"""

#: Общее число совместных кадров пары. Считается запросом, а не суммой годовых
#: строк: год — это разрез, и итог, выведенный из разреза, повторяет любую его
#: неполноту.
PAIR_MEDIA = f"""
WITH confirmed AS ({CONFIRMED})
SELECT COUNT(DISTINCT x.media_id) AS media
FROM confirmed x
JOIN confirmed y ON y.media_id = x.media_id AND y.person_id = ?
WHERE x.person_id = ?
"""


def _ordered(first: int, second: int) -> tuple[int, int]:
    """Пара всегда в одном порядке: (меньший id, больший).

    Иначе «Аня и Борис» и «Борис и Аня» были бы двумя разными строками с
    одинаковыми числами, и сумма по матрице удвоилась бы.
    """
    return (first, second) if first <= second else (second, first)


def coverage(conn) -> dict:
    """Сколько кадров архива вообще имеет подтверждённого человека.

    Возвращается вместе с матрицей и печатается рядом с ней. Без этого числа
    пустая матрица читается как утверждение о людях, хотя говорит о разметке.
    """
    total = int(conn.execute(
        "SELECT COUNT(*) AS n FROM media_files WHERE state = 'indexed'"
    ).fetchone()["n"])
    marked = int(conn.execute(
        "SELECT COUNT(DISTINCT a.media_id) AS n FROM face_assignments a "
        "JOIN media_files f ON f.id = a.media_id "
        "WHERE a.status = 'confirmed' AND a.person_id IS NOT NULL "
        "AND f.state = 'indexed'").fetchone()["n"])
    people = int(conn.execute(
        "SELECT COUNT(DISTINCT person_id) AS n FROM face_assignments "
        "WHERE status = 'confirmed' AND person_id IS NOT NULL"
    ).fetchone()["n"])
    return {"indexed": total, "marked": marked, "people": people,
            "share": (marked / total) if total else 0.0}


def pairs(conn, *, min_media: int = 1, limit: int = 200) -> list[dict]:
    """Пары людей, попавших в один кадр, от частых к редким."""
    return [dict(row) for row in conn.execute(PAIRS, (min_media, limit))]


def names(conn, ids) -> dict[int, str]:
    """Имена по проекции справочника в этой базе. Неизвестный id — `#N`."""
    wanted = sorted({int(value) for value in ids})
    if not wanted:
        return {}
    marks = ",".join("?" * len(wanted))
    found = {int(row["id"]): row["name"] for row in conn.execute(
        f"SELECT id, name FROM people WHERE id IN ({marks})", wanted)}
    return {value: found.get(value, f"#{value}") for value in wanted}


def pair_years(conn, first: int, second: int) -> list[dict]:
    """Совместные кадры пары по годам — временная лента без сглаживания."""
    first, second = _ordered(first, second)
    return [dict(row) for row in conn.execute(BY_YEAR, (second, first))]


PAIR_EVENT_LIMIT = 200


def pair_events(conn, first: int, second: int, *, limit: int = PAIR_EVENT_LIMIT) -> list[dict]:
    """Совместные кадры пары по событиям (папкам).

    Ключ события считается в Python, а не выражением `lower()` SQLite: то
    работает только с ASCII, и `2020\\Лето` осталось бы с заглавной буквой —
    то есть ключ не совпал бы с тем, по которому событие ищет весь остальной
    код.
    """
    from .review import folder_key  # noqa: PLC0415 — review тянет базу целиком

    first, second = _ordered(first, second)
    rows = [dict(row) for row in conn.execute(BY_EVENT, (second, first, limit))]
    for row in rows:
        row["rel_dir_key"] = folder_key(row["rel_dir"])
    return rows


def pair_media(conn, first: int, second: int) -> int:
    """Сколько кадров у пары всего — включая недатированные."""
    first, second = _ordered(first, second)
    return int(conn.execute(PAIR_MEDIA, (second, first)).fetchone()["media"])


def summary(conn, first: int, second: int) -> dict:
    """Годы, имена и ограниченный список событий с отметкой об усечении."""
    first, second = _ordered(first, second)
    years = pair_years(conn, first, second)
    events = pair_events(conn, first, second, limit=PAIR_EVENT_LIMIT + 1)
    return {
        "first_id": first, "second_id": second,
        "names": names(conn, (first, second)),
        "years": years,
        "events": events[:PAIR_EVENT_LIMIT],
        "events_truncated": len(events) > PAIR_EVENT_LIMIT,
        "media": pair_media(conn, first, second),
        "undated": sum(int(row["media"]) for row in years if not row["year"]),
    }
