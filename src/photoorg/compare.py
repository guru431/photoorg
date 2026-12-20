r"""Сравнение 2–4 кадров перед тем, как один из них уедет в корзину.

Решение «какую копию оставить» сейчас собирается из трёх мест: миниатюры в
группе дубликатов, строчки «предпочтительная: причина» и отдельного экрана
подтверждения. Между ними теряется ровно то, ради чего человек и открыл группу,
— чем эти файлы отличаются. Разрешение, дата, камера и координата лежат на
карточках, а карточки открываются по одной.

Модуль отвечает тремя вещами.

**Таблица различий.** Одни и те же поля у всех кадров рядом, и строка, где
значения расходятся, помечена. Совпадающие строки не выбрасываются: «камера
одинаковая» — это тоже ответ, и его отсутствие пришлось бы проверять глазами.

**Объяснимый выбор лучшего.** Не «система решила», а список признаков с
направлением: разрешение больше, резкость выше, координата есть, дата надёжнее,
файл крупнее. Каждый признак виден отдельно, и человек может не согласиться с
любым — в корзину всё равно уходит то, что он отметил сам.

**Цена решения в байтах.** Сколько освободится, если оставить выбранный кадр, и
кто именно уйдёт. Число считается до действия, а не показывается после.

Пути в корзину этот модуль не открывает: он только читает. Удаление идёт прежним
двухшаговым путём `trash/send` → подтверждение, и другого пути в корзину в
проекте нет.
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: Сколько кадров помещается на экран сравнения. Двух мало (серия из трёх
#: почти-дублей — обычный случай), пять уже нечитаемы на одном экране.
MIN_FRAMES = 2
MAX_FRAMES = 4


@dataclass(frozen=True)
class Row:
    """Одна строка таблицы сравнения."""
    label: str
    values: tuple[str, ...]
    differs: bool
    #: Пояснение, зачем эта строка при выборе копии.
    note: str = ""


@dataclass(frozen=True)
class Reason:
    """Один довод за конкретный кадр. Доводы не складываются в приговор."""
    media_id: int
    text: str


@dataclass
class Comparison:
    frames: list[dict] = field(default_factory=list)
    rows: list[Row] = field(default_factory=list)
    reasons: list[Reason] = field(default_factory=list)
    best_id: int | None = None
    #: Освободится байт, если оставить `best_id` и унести остальные живые кадры.
    savings: int = 0

    @property
    def going(self) -> list[dict]:
        return [item for item in self.frames
                if item["id"] != self.best_id and item["state"] == "indexed"]

    @property
    def staying(self) -> list[dict]:
        return [item for item in self.frames if item["id"] == self.best_id]


SELECT = """
SELECT f.id, f.rel_path, f.size, f.state, f.content_hash, f.phash,
       mm.width, mm.height, mm.camera_make, mm.camera_model, mm.lens, mm.iso,
       mm.exposure_time, mm.f_number, mm.focal_length, mm.orientation,
       mm.datetime_original, mm.datetime_source, mm.datetime_confidence,
       md.cache_key, md.preview_state,
       ed.effective_at, ed.confidence AS date_confidence,
       COALESCE(qf.score, q.score) AS score,
       q.score AS frame_score, qf.score AS face_score, qf.main_face_px,
       gp.latitude, gp.longitude, gp.source AS geo_source,
       (SELECT COUNT(*) FROM face_detections d WHERE d.media_id = f.id) AS faces
FROM media_files f
LEFT JOIN media_metadata mm ON mm.media_id = f.id
LEFT JOIN media_derivatives md ON md.media_id = f.id
JOIN media_effective_dates ed ON ed.media_id = f.id
LEFT JOIN quality_results q ON q.media_id = f.id
LEFT JOIN quality_face_results qf ON qf.media_id = f.id
LEFT JOIN geo_points gp ON gp.media_id = f.id
WHERE f.id IN ({placeholders})
"""


def frames(conn, media_ids: list[int]) -> list[dict]:
    """Кадры в том порядке, в каком их назвал человек, без повторов."""
    ids = list(dict.fromkeys(int(value) for value in media_ids))[:MAX_FRAMES]
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    rows = {int(row["id"]): dict(row) for row in conn.execute(
        SELECT.format(placeholders=placeholders), ids)}
    return [rows[key] for key in ids if key in rows]


def series_frames(conn, series_id: int, *, limit: int = MAX_FRAMES) -> list[int]:
    """Кадры серии по порядку съёмки — вход для быстрого просмотра flipbook."""
    return [int(row["media_id"]) for row in conn.execute(
        "SELECT media_id FROM series_members WHERE series_id = ? "
        "ORDER BY rank LIMIT ?", (series_id, limit))]


# --- таблица различий ---------------------------------------------------------

def _pixels(item: dict) -> int:
    return int(item["width"] or 0) * int(item["height"] or 0)


def _text(value, *, fmt: str = "{}") -> str:
    return "—" if value is None or value == "" else fmt.format(value)


def _row(label: str, values: list[str], *, note: str = "") -> Row:
    return Row(label=label, values=tuple(values),
               differs=len(set(values)) > 1, note=note)


def rows(items: list[dict]) -> list[Row]:
    """Одни и те же поля у всех кадров рядом. Совпадающие строки остаются."""
    return [
        _row("Файл", [item["rel_path"].rsplit("\\", 1)[-1] for item in items]),
        _row("Папка", [item["rel_path"].rsplit("\\", 1)[0]
                       if "\\" in item["rel_path"] else "корень" for item in items]),
        _row("Состояние", ["в архиве" if item["state"] == "indexed"
                           else ("в корзине" if item["state"] == "deleted"
                                 else item["state"]) for item in items]),
        _row("Разрешение", [f"{item['width'] or '?'}×{item['height'] or '?'}"
                            for item in items],
             note="меньшее разрешение почти всегда означает пересохранённую копию"),
        _row("Мегапикселей", [f"{_pixels(item) / 1e6:.1f}" if _pixels(item) else "—"
                              for item in items]),
        _row("Размер", [f"{item['size'] / 1048576:.2f} МБ" for item in items],
             note="при равном разрешении меньший файл — сильнее пережат"),
        _row("Резкость", [_text(item["score"], fmt="{:+.2f}") for item in items],
             note="действующая: уточнение по лицам, а где его нет — оценка кадра"),
        _row("Лиц найдено", [str(item["faces"]) for item in items]),
        _row("Действующая дата", [_text((item["effective_at"] or "")[:19])
                                  for item in items]),
        _row("Откуда дата", [_text(item["datetime_source"]) for item in items],
             note="дата из EXIF надёжнее выведенной из имени папки или mtime"),
        _row("Камера", [" ".join(filter(None, (item["camera_make"],
                                               item["camera_model"]))) or "—"
                        for item in items]),
        _row("Объектив", [_text(item["lens"]) for item in items]),
        _row("ISO", [_text(item["iso"]) for item in items]),
        _row("Выдержка", [_text(item["exposure_time"]) for item in items]),
        _row("Диафрагма", [_text(item["f_number"], fmt="f/{}") for item in items]),
        _row("Ориентация", [_text(item["orientation"]) for item in items]),
        _row("Координата", [f"{item['latitude']:.5f}, {item['longitude']:.5f}"
                            if item["latitude"] is not None else "нет"
                            for item in items],
             note="координата есть не у всех копий: потерять её вместе с файлом легко"),
        _row("Контрольная сумма", [(item["content_hash"] or "")[:12] or "—"
                                   for item in items],
             note="совпала — файлы побитово одинаковы, и выбирать можно по пути"),
    ]


# --- объяснимый выбор ---------------------------------------------------------

def reasons(items: list[dict]) -> list[Reason]:
    """Доводы за конкретные кадры. Каждый — отдельная проверяемая строка."""
    found: list[Reason] = []
    alive = [item for item in items if item["state"] == "indexed"]
    if len(alive) < 2:
        return found

    def leader(key, better, text: str) -> None:
        values = [(key(item), item) for item in alive if key(item) is not None]
        if len(values) < 2:
            return
        top = better(value for value, _ in values)
        winners = [item for value, item in values if value == top]
        if len(winners) == 1 and len({value for value, _ in values}) > 1:
            found.append(Reason(winners[0]["id"], text))

    leader(_pixels, max, "разрешение выше остальных")
    leader(lambda item: item["score"], max, "резкость выше остальных")
    leader(lambda item: item["size"], max,
           "файл крупнее — при равном разрешении это меньшее сжатие")
    leader(lambda item: 1 if item["latitude"] is not None else 0, max,
           "единственный с координатой")
    leader(lambda item: 1 if item["datetime_source"] in ("exif", "xmp") else 0, max,
           "единственный, у кого дата пришла из самого файла")
    leader(lambda item: item["faces"], max, "на нём найдено больше лиц")
    return found


def best(items: list[dict], found: list[Reason],
         *, preferred_id: int | None = None) -> int | None:
    """Кадр с наибольшим числом доводов. Ничья решается в пользу preferred.

    «Наибольшее число доводов» — правило слабое, и это осознанно: сильное
    правило (взвешенная сумма) выглядело бы приговором, а обосновать веса нечем.
    Здесь оно нужно только чтобы отметить строку по умолчанию; отметку человек
    меняет одним нажатием, и в корзину уходит то, что отмечено им.
    """
    alive = [item for item in items if item["state"] == "indexed"]
    if not alive:
        return None
    votes: dict[int, int] = {item["id"]: 0 for item in alive}
    for reason in found:
        if reason.media_id in votes:
            votes[reason.media_id] += 1
    top = max(votes.values())
    winners = [key for key, value in votes.items() if value == top]
    if preferred_id in winners:
        return preferred_id
    if len(winners) == 1:
        return winners[0]
    return preferred_id if preferred_id in votes else winners[0]


def compare(conn, media_ids: list[int], *,
            preferred_id: int | None = None) -> Comparison:
    items = frames(conn, media_ids)
    if len(items) < MIN_FRAMES:
        return Comparison(frames=items)
    found = reasons(items)
    keep = best(items, found, preferred_id=preferred_id)
    result = Comparison(frames=items, rows=rows(items), reasons=found, best_id=keep)
    result.savings = sum(int(item["size"] or 0) for item in result.going)
    return result
