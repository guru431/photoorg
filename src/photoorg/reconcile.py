r"""Сверка пропуска календаря с внешней папкой: что там есть, чего нет у нас.

Календарь показывает подозрительный месяц, `scratch open` индексирует
произвольную папку, `copies` отличает точную копию от изменённой. Между «июнь
2011 пуст» и «проверь этот телефонный backup» до сих пор оставался ручной
переход через три независимых экрана — и, что важнее, ни одного места, куда
записать «эту флешку я уже смотрел».

Три решения, каждое против очевидной альтернативы.

**Ничего не импортируется.** Отчёт разделяет кадры на очереди и на этом
останавливается: копирование в архив — операция с синхронизацией на девять
устройств, и делать её побочным следствием сверки нельзя. Список для копирования
человек забирает файлом и выполняет вне photoorg.

**Первый слой сравнивает только по полной сумме.** «Похожий кадр» и «тот же
файл» — разные вопросы; перцептивный хеш соседнего кадра съёмки ближе, чем у
пересохранённой копии, и очередь «вероятно, отредактированная версия» без
калибровки порогов превратилась бы в свалку. Она вводится отдельно и позже,
а пока честно называется незаполненной.

**Пропуск не объявляется закрытым.** Сверка не меняет ни одного числа календаря:
она добавляет отметку «этот источник проверен, найдено столько-то нового». Флаг
«пропуск закрыт» прятал бы строку, и через год никто не вспомнил бы, почему.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

#: Статусы кадра внешней папки. `near` в первом слое не выдаётся никогда —
#: очередь объявлена, но пуста, и это записано отчётом, а не подразумевается.
EXACT = "exact"
NEW = "new"
NEAR = "near"
UNVERIFIABLE = "unverifiable"

# Кадр без действующей даты — обычное состояние внешней папки (снимки без EXIF,
# сканы), и из сверки он не выпадает: «нового нет» и «мы его не смотрели» —
# разные ответы. Держит его не LEFT JOIN — в представлении
# `media_effective_dates` строка есть у каждого кадра, неизвестная дата там
# `effective_at IS NULL` (FINDINGS-archive 2026-09-20), — а `_within`: без
# периода такой кадр сравнивается как все, с периодом уходит в `undated`.
EXTERNAL = """
SELECT f.id, f.rel_path, f.size, f.content_hash, f.content_hash_algo,
       ed.effective_at AS taken_at, mm.camera_model{preview_column}
FROM media_files f
LEFT JOIN media_effective_dates ed ON ed.media_id = f.id
LEFT JOIN media_metadata mm ON mm.media_id = f.id
{preview_join}
WHERE f.state = 'indexed'
ORDER BY ed.effective_at IS NULL, ed.effective_at, f.id
"""

#: Кадры внешней папки без полной суммы. Их достраивает `fill_digests`: scan
#: сохраняет быстрый ключ, а SHA-256 считает только для кандидатов дедупликации,
#: поэтому уникальный внешний кадр так и оставался «сверить нечем», хотя команда
#: советовала просто выполнить scan.
NEEDS_DIGEST = """
SELECT id, rel_path FROM media_files
WHERE state = 'indexed'
  AND (content_hash IS NULL OR content_hash_algo <> 'sha256')
ORDER BY id
"""

OWN = """
SELECT content_hash FROM media_files
WHERE state = 'indexed' AND content_hash IS NOT NULL
  AND content_hash_algo = 'sha256'
"""


@dataclass
class Reconciliation:
    """Итог сверки одной внешней папки с архивами пространства."""
    source: str
    first_day: str | None = None
    last_day: str | None = None
    camera: str | None = None
    exact: list = field(default_factory=list)
    new: list = field(default_factory=list)
    near: list = field(default_factory=list)
    #: Кадры, у которых нет полной суммы: сравнивать нечем. Отдельная очередь,
    #: потому что «нечем проверить» — это не «нового нет».
    unverifiable: list = field(default_factory=list)
    #: Кадры внешней папки, не попавшие в период. Числом: они не ошибка.
    outside: int = 0
    #: Кадры без действующей даты, когда период задан. Отдельная очередь, а не
    #: «вне периода»: про них неизвестно, попадают они в пропуск или нет, и
    #: смешивать это с «точно не попадает» значит терять их молча.
    undated: list = field(default_factory=list)

    @property
    def total(self) -> int:
        return (len(self.exact) + len(self.new) + len(self.near)
                + len(self.unverifiable) + len(self.undated))


def own_hashes(conn) -> set[str]:
    """Полные суммы кадров архива. Строится в момент вопроса и нигде не хранится."""
    return {row["content_hash"] for row in conn.execute(OWN)}


def own_coverage(conn) -> dict:
    """Сколько кадров архива вообще имеет полную сумму.

    Сверка сравнивает по суммам, и архив без них отвечает «это всё новое» на
    материал, который в нём уже лежит. Число печатается рядом с результатом:
    «нового 300» без «а сравнить мы могли только с половиной архива» — вывод,
    которому нельзя верить.
    """
    row = conn.execute(
        "SELECT COUNT(*) AS indexed, "
        "SUM(CASE WHEN content_hash IS NOT NULL AND content_hash_algo = 'sha256' "
        "         THEN 1 ELSE 0 END) AS hashed "
        "FROM media_files WHERE state = 'indexed'").fetchone()
    return {"indexed": int(row["indexed"] or 0), "hashed": int(row["hashed"] or 0)}


#: Сколько сумм пишется одной транзакцией. Компромисс: транзакция на файл стоит
#: fsync на каждый кадр, а одна на весь проход теряет всё при обрыве.
DIGEST_BATCH = 100


def fill_digests(config, conn, *, progress=None) -> dict:
    """Достраивает SHA-256 у кадров внешней папки. Вызывающий держит `WriterLock`.

    Отдельный этап, а не побочное действие сверки: он читает каждый файл
    целиком, то есть стоит времени флешки, и человек должен об этом попросить.
    Без него сверка честно отвечала «сверить нечем» на весь уникальный материал
    — тот самый, ради которого её и запускают.

    Чтение идёт через шлюз архива: сумма, посчитанная по пути, собранному
    сложением строк, описывает не тот файл, который потом переносят.
    """
    from . import archivegate  # noqa: PLC0415 — тянет пути и хеширование
    from .db import utcnow  # noqa: PLC0415

    gate = archivegate.Gate(config.archive.path)
    rows = [dict(row) for row in conn.execute(NEEDS_DIGEST)]
    hashed = 0
    failed: list[tuple[str, str]] = []
    pending: list[tuple[str, str, int]] = []

    def flush() -> None:
        nonlocal hashed
        if not pending:
            return
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(
            "UPDATE media_files SET content_hash = ?, content_hash_algo = 'sha256', "
            "content_hash_at = ? WHERE id = ?", pending)
        conn.commit()
        hashed += len(pending)
        pending.clear()

    for number, row in enumerate(rows, start=1):
        try:
            digest, _, _, _ = gate.digest(row["rel_path"])
        except (OSError, archivegate.UnsafePath) as exc:
            failed.append((row["rel_path"], str(exc)))
            continue
        pending.append((digest, utcnow(), row["id"]))
        if len(pending) >= DIGEST_BATCH:
            flush()
        if progress:
            progress(number, len(rows))
    flush()
    return {"total": len(rows), "hashed": hashed, "failed": failed}


class RangeError(Exception):
    """Период задан непригодно. Текст уходит человеку, а не в трассировку."""


def check_range(first_day: str | None, last_day: str | None) -> None:
    """Границы периода проверяются календарно, а не длиной строки.

    `2011-13-45` состоит из десяти символов и сравнивается с датами
    лексикографически без ошибки, поэтому сверка молча шла по периоду, которого
    не существует, и отвечала «нового нет».
    """
    from datetime import date  # noqa: PLC0415 — нужен только здесь

    for name, value in (("--since", first_day), ("--until", last_day)):
        if not value:
            continue
        try:
            date.fromisoformat(value)
        except ValueError as exc:
            raise RangeError(f"{name} пишется как ГГГГ-ММ-ДД: {value!r}") from exc
    if first_day and last_day and first_day > last_day:
        raise RangeError(f"начало {first_day} позже конца {last_day}")


def _within(taken_at, first_day, last_day) -> bool | None:
    """Попадает ли кадр в период. `None` — даты нет, и ответа тоже."""
    if not first_day and not last_day:
        return True
    day = (taken_at or "")[:10]
    if not day:
        return None
    if first_day and day < first_day:
        return False
    return not (last_day and day > last_day)


def compare(external_conn, known: set[str], *, first_day: str | None = None,
            last_day: str | None = None, camera: str | None = None,
            source: str = "", thumbnails: bool = False) -> Reconciliation:
    """Раскладывает кадры внешней папки по очередям. Ничего не пишет.

    `known` — суммы, уже имеющиеся в архиве. Множество передаётся снаружи,
    потому что архивов в пространстве может быть несколько, а «уже есть»
    означает «есть хоть в одном».
    """
    check_range(first_day, last_day)
    found = Reconciliation(source=source, first_day=first_day,
                           last_day=last_day, camera=camera)
    query = EXTERNAL.format(
        preview_column=", md.cache_key" if thumbnails else "",
        preview_join="LEFT JOIN media_derivatives md ON md.media_id = f.id" if thumbnails else "",
    )
    for row in external_conn.execute(query):
        if camera and (row["camera_model"] or "") != camera:
            found.outside += 1
            continue
        item = {"id": row["id"], "rel_path": row["rel_path"],
                "size": row["size"], "taken_at": row["taken_at"],
                "camera": row["camera_model"], "sha256": row["content_hash"]}
        if thumbnails:
            item["cache_key"] = row["cache_key"]
        inside = _within(row["taken_at"], first_day, last_day)
        if inside is None:
            found.undated.append(item)
            continue
        if not inside:
            found.outside += 1
            continue
        if not row["content_hash"] or row["content_hash_algo"] != "sha256":
            found.unverifiable.append(item)
        elif row["content_hash"] in known:
            found.exact.append(item)
        else:
            found.new.append(item)
    return found


#: Первая строка файла со списком нового. Она же признак нашего выпуска: путь
#: `--output` называет человек, и без такой строки приложение не отличало бы
#: свой прежний список от чужого файла, который замена стёрла бы целиком.
LIST_MARKER = "# photoorg reconcile:"


def as_lines(found: Reconciliation) -> list[str]:
    """Список путей, которые человек может скопировать вне photoorg.

    Именно список путей, а не команда копирования: перенос в архив расходится
    по девяти репликам, и предлагать его готовой строкой значило бы приглашать
    выполнить не глядя.

    Первой идёт строка-комментарий с источником: она делает файл самоописуемым
    (через месяц «список путей» без источника не читается) и служит признаком
    выпуска для проверки цели записи.
    """
    return [f"{LIST_MARKER} новое в {found.source or 'внешней папке'}, "
            f"{len(found.new)} кадров",
            *(item["rel_path"] for item in found.new)]


# --- сеансы сверки --------------------------------------------------------------
#
# Отчёт отвечал на вопрос и исчезал. Сеанс связывает месяц календарного пропуска,
# конкретный носитель и решение человека о нём — то есть превращает разовый ответ
# в проверяемый процесс: повторный запуск показывает **изменения источника**, а
# календарь отличает непроверенный пропуск от документированного отсутствия.

#: Решения человека о сеансе. `None` — сеанс открыт и решения ещё нет.
CHECKED = "checked"
NEEDS_IMPORT = "needs-import"
VERDICTS = (CHECKED, NEEDS_IMPORT)


#: Уровень уверенности отпечатка. `quick` — у каждого кадра есть быстрый ключ,
#: то есть содержимое описано хешем начала и конца файла; `partial` — у части
#: кадров нет и его, и тогда «источник тот же» опирается на путь с размером.
#: Уровень входит в саму строку отпечатка: сравнивать отпечатки разной силы как
#: равные значило бы выдавать более слабое утверждение за прежнее.
LEVEL_QUICK = "quick"
LEVEL_PARTIAL = "partial"


def fingerprint(external_conn) -> tuple[str, int]:
    """Отпечаток снимка внешней папки и число файлов в нём.

    Считается по содержимому, а не по времени изменения: носитель, подключённый
    заново, меняет и mtime, и путь, оставаясь тем же самым.

    В отпечаток идёт `quick_key`, а не полная сумма, и это два исправления
    сразу. Полная сумма — величина **производная**: она появляется у прежнего
    файла после `--hash`, и её появление ложно объявляло источник изменившимся.
    Одного же пути с размером не хватало в обратную сторону: правка содержимого
    без изменения длины не меняла ничего, и сверка отвечала «источник тот же»
    (оба перехода воспроизведены 2026-08-09). Быстрый ключ считается сканом для
    каждого кадра и меняется вместе с содержимым.
    """
    sha = hashlib.sha256()
    count = 0
    weak = 0
    for row in external_conn.execute(
            "SELECT rel_path, size, quick_key FROM media_files "
            "WHERE state = 'indexed' ORDER BY rel_path"):
        count += 1
        if not row["quick_key"]:
            weak += 1
        sha.update(f"{row['rel_path']}|{row['size']}|"
                   f"{row['quick_key'] or ''}\n".encode())
    level = LEVEL_PARTIAL if weak else LEVEL_QUICK
    return f"{level}:{sha.hexdigest()}", count


def manifest_lines(found: Reconciliation) -> list[str]:
    """Состав снимка источника построчно: очередь, сумма, путь."""
    lines = [f"{LIST_MARKER} сеанс сверки {found.source or 'внешней папки'}"]
    for queue, items in (("exact", found.exact), ("new", found.new),
                         ("unverifiable", found.unverifiable),
                         ("undated", found.undated)):
        for item in items:
            lines.append(f"{queue}\t{(item['sha256'] or '-')[:16]}\t"
                         f"{item['rel_path']}")
    return lines


def check_month(month: str) -> str:
    """Месяц сеанса разбирается календарно и **до** любой файловой операции.

    Прежняя проверка смотрела длину строки и позицию дефиса, поэтому принимала
    несуществующий `2026-99`. Хуже того, она стояла позже, чем значение попадало
    в путь манифеста отчётов: `--session x/../../victim` уже записывал файл вне
    каталога отчётов и лишь затем получал отказ (воспроизведение 2026-08-09).
    Поэтому разбор здесь строгий и возвращает канонический `ГГГГ-ММ` — именно он,
    а не сырой ввод, и уходит в имя файла.
    """
    from datetime import date  # noqa: PLC0415 — нужен только здесь

    text = (month or "").strip()
    try:
        year, _, tail = text.partition("-")
        parsed = date(int(year), int(tail), 1)
    except (TypeError, ValueError) as exc:
        raise RangeError(
            f"месяц сеанса пишется как ГГГГ-ММ и обязан существовать: "
            f"{month!r}") from exc
    if len(text) != 7 or f"{parsed.year:04d}-{parsed.month:02d}" != text:
        raise RangeError(f"месяц сеанса пишется как ГГГГ-ММ: {month!r}")
    return text


def open_session(conn, found: Reconciliation, *, month: str, scratch_id: str,
                 stamp: str, manifest: str | None = None,
                 verdict: str | None = None, note: str | None = None,
                 author: str = "human") -> dict:
    """Заводит или обновляет сеанс месяца. Вызывающий держит транзакцию.

    Обновляет, а не добавляет второй: один носитель на один месяц описывается
    одним сеансом, иначе на один вопрос было бы два ответа. Прежние числа
    заменяются новыми — сеанс описывает **текущее** состояние источника, а
    история решений и без того лежит в журнале.
    """
    from .db import utcnow  # noqa: PLC0415

    month = check_month(month)
    if verdict is not None and verdict not in VERDICTS:
        raise RangeError(f"решение сеанса — одно из {', '.join(VERDICTS)}")

    now = utcnow()
    conn.execute(
        "INSERT INTO reconcile_sessions (month, scratch_id, source_path, "
        "fingerprint, files, exact_count, new_count, unverifiable, undated, "
        "verdict, note, manifest, author, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(month, scratch_id) DO UPDATE SET "
        "source_path = excluded.source_path, fingerprint = excluded.fingerprint, "
        "files = excluded.files, exact_count = excluded.exact_count, "
        "new_count = excluded.new_count, unverifiable = excluded.unverifiable, "
        "undated = excluded.undated, "
        "verdict = COALESCE(excluded.verdict, reconcile_sessions.verdict), "
        "note = COALESCE(excluded.note, reconcile_sessions.note), "
        "manifest = COALESCE(excluded.manifest, reconcile_sessions.manifest), "
        "updated_at = excluded.updated_at",
        (month, scratch_id, found.source, stamp, found.total, len(found.exact),
         len(found.new), len(found.unverifiable), len(found.undated), verdict,
         note, manifest, author, now, now))
    return session_of(conn, month, scratch_id)


def session_of(conn, month: str, scratch_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM reconcile_sessions WHERE month = ? AND scratch_id = ?",
        (month, scratch_id)).fetchone()
    return dict(row) if row else None


def sessions(conn, month: str | None = None) -> list[dict]:
    """Сеансы месяца либо все, от свежих к старым."""
    if month:
        rows = conn.execute(
            "SELECT * FROM reconcile_sessions WHERE month = ? "
            "ORDER BY updated_at DESC", (month,))
    else:
        rows = conn.execute(
            "SELECT * FROM reconcile_sessions ORDER BY month DESC, updated_at DESC")
    return [dict(row) for row in rows]


def changed_since(session: dict | None, stamp: str) -> bool:
    """Изменился ли источник со времени сеанса."""
    return bool(session) and session.get("fingerprint") != stamp


def note_text(found: Reconciliation) -> str:
    """Текст отметки «источник проверен» для календаря.

    Отметка объясняет пропуск, а не закрывает его: числа календаря она не
    меняет, и строка пропуска остаётся на месте.
    """
    return (f"источник проверен: {found.source or 'внешняя папка'} — "
            f"совпало {len(found.exact)}, нового {len(found.new)}, "
            f"без суммы {len(found.unverifiable)}")
