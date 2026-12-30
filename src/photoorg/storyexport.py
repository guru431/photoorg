r"""Выпуск подборки наружу: локальная HTML-галерея и PDF contact sheet.

Оба формата **самодостаточны**. Галерея несёт кадры внутри себя `data:`-ссылками,
а не путями к `data/cache`: файл, который перестаёт показывать фотографии при
переносе на другую машину, показать семье нельзя, а именно ради этого подборка и
собиралась. Цена известна и невелика — миниатюра весит десятки килобайт, и
двадцать четыре кадра дают файл около мегабайта.

Ни одного внешнего ресурса, ни одной строки JavaScript: галерея открывается в
браузере без сети, как и весь остальной интерфейс (раздел 6.1 PLAN.md).

PDF собирается Pillow, уже стоящим ради миниатюр: страница — сетка миниатюр с
подписью. Отдельная библиотека вёрстки ради контактного листа не нужна, а лишняя
зависимость в проекте с закреплёнными хешами стоит дороже красивых полей.

Оригиналы не читаются ни здесь, ни где-либо в этом модуле: источник — готовые
миниатюры или явно выбранные превью. Кадр без миниатюры попадает в подборку как пустое место с именем файла;
молчаливый пропуск сделал бы подборку короче обещанного, ничего об этом не сказав.
Вариант из превью требует полный набор, явные подписи и бюджет перед публикацией.
"""

from __future__ import annotations

import base64
import io
import logging
from contextlib import closing
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape
from itertools import count
from pathlib import Path

from . import exports, fileops
from . import logging as applog
from .media import cache, decode
from .review import ReviewError

log = applog.get("stories")

#: Сетка контактного листа и размер клетки в точках при 72 dpi. A4 — 595×842.
SHEET_COLUMNS = 3
SHEET_ROWS = 4
PAGE_SIZE = (1240, 1754)          # A4 при 150 dpi — читаемо и не тяжело
MARGIN = 60
CAPTION_HEIGHT = 34

#: Системные шрифты с кириллицей, по порядку. Встроенный шрифт Pillow (Aileron
#: при FreeType, иначе битовый) кириллицы не содержит: русские имена файлов и
#: «миниатюры нет» выходили в PDF квадратами (проверено 2026-10-04, Pillow
#: 12.3: глифы «Ж» и «Ю» совпадают с глифом отсутствующего символа). Свой TTF в
#: пакете — лишний бинарник ради одной подписи; системный есть на обеих
#: платформах: на debian пакет fonts-dejavu-core, на Windows — штатные шрифты.
CAPTION_FONTS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "arial.ttf"),
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "segoeui.ttf"),
)
#: Встроенный шрифт был 10 px, при 150 dpi это мелко. Подпись шире клетки
#: подрезается по её ширине, а не по числу знаков.
CAPTION_FONT_SIZE = 14


def _publish(config, target: Path, write, *, kind: str, binary: bool = False,
             policy: dict | None = None) -> Path:
    """Выбирает имя в момент публикации, когда файл уже целиком записан."""
    candidate = target
    digest = None

    def publish(temporary):
        nonlocal candidate, digest
        if policy is not None:
            digest, _ = fileops.sha256_of(temporary)
        # Имя до секунды может совпасть у двух готовых выпусков. О наличии
        # предыдущего файла сообщает само переименование, без окна для гонки.
        for index in count(1):
            try:
                fileops.rename_noreplace(temporary, candidate)
            except FileExistsError:
                candidate = target.with_name(f"{target.stem}-{index}{target.suffix}")
            else:
                return

    with fileops.publishing(target, binary=binary, publish=publish,
                            encoding=None if binary else "utf-8",
                            newline=None if binary else "\n", durable=True) as handle:
        write(handle)
    if policy is not None:
        exports.record_release(config, candidate, kind=kind, sha256=digest, **policy)
    return candidate


def sharing_view(conn, manifest: dict, items: list[dict]) -> tuple[dict, list[dict]]:
    """Подборка для передачи без скрытых кадров и идентифицирующих подписей."""
    from .geo import zones  # noqa: PLC0415

    rules = zones.load(conn)
    kept = []
    for item in items:
        point = conn.execute(
            "SELECT gp.latitude, gp.longitude, p.center_lat, p.center_lon "
            "FROM media_files f LEFT JOIN geo_points gp ON gp.media_id = f.id "
            "LEFT JOIN place_memberships m ON m.media_id = f.id AND m.status='confirmed' "
            "LEFT JOIN places p ON p.id = m.place_id WHERE f.id = ?",
            (item["media_id"],)).fetchone()
        if point and any(zone is not None and zone.policy == zones.POLICY_HIDE for zone in (
                zones.zone_for(rules, point["latitude"], point["longitude"]),
                zones.zone_for(rules, point["center_lat"], point["center_lon"]))):
            continue
        kept.append({**item, "position": len(kept) + 1, "rel_path": "",
                     "taken_at": None, "reason": "", "source": "auto"})
    return {**manifest, "title": "Семейная история", "scope_type": "story",
            "scope_value": "sharing", "for_sharing": True}, kept


def _slug(value: str) -> str:
    """Имя файла из области. Разделители и двоеточия — в дефис."""
    text = "".join(char if char.isalnum() or char in "-_" else "-"
                   for char in (value or "story"))
    return "-".join(part for part in text.split("-") if part)[:60] or "story"


def _stamp() -> str:
    return datetime.now(tz=timezone.utc).strftime("%Y%m%d-%H%M%S")


def _thumbnail(config, item: dict) -> bytes | None:
    if not item.get("cache_key"):
        return None
    return cache.read(cache.thumbnails_root(config.storage.cache),
                      item["cache_key"])


def _name_of(item: dict) -> str:
    return (item.get("rel_path") or "").rsplit("\\", 1)[-1]


HTML_HEAD = """<!doctype html>
<html lang="ru"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font: 15px/1.5 system-ui, sans-serif; margin: 2rem auto; max-width: 1100px;
        padding: 0 1rem; }}
h1 {{ font-size: 1.4rem; margin-bottom: .2rem; }}
p.about {{ color: #777; margin-top: 0; }}
.grid {{ display: grid; gap: 1rem;
         grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); }}
figure {{ margin: 0; }}
img {{ width: 100%; height: auto; border-radius: 4px; display: block; }}
figcaption {{ font-size: .85rem; color: #777; margin-top: .3rem; }}
.empty {{ border: 1px dashed #999; border-radius: 4px; padding: 2rem 1rem;
          text-align: center; color: #777; }}
.pill {{ font-size: .75rem; border: 1px solid currentColor; border-radius: 999px;
         padding: 0 .4rem; }}
</style>
</head><body>
<h1>{title}</h1>
<p class="about">{about}</p>
<div class="grid">
"""

HTML_TAIL = """</div>
<p class="about">{footer}</p>
</body></html>
"""

PREVIEW_STYLE = """<style>
.zoom .close { display: none; }
.zoom:target { position: fixed; inset: 0; z-index: 2; overflow: auto;
  background: Canvas; padding: 1rem; display: flex; flex-direction: column;
  align-items: center; justify-content: start; }
.zoom:target .close { display: block; margin-bottom: .5rem; }
.zoom:target img { width: auto; max-width: 100%; max-height: 82vh; }
.zoom:target figcaption { max-width: 70ch; }
</style>"""
CAPTIONS = ("date", "name", "reason", "manual")


@dataclass(frozen=True)
class HtmlPlan:
    """Размер считается по готовым байтам: base64 и подписи тоже занимают место."""

    body: str
    missing: tuple[int, ...]

    @property
    def size_bytes(self) -> int:
        return len(self.body.encode("utf-8"))


def _clean_preview(data: bytes) -> bytes:
    """Повторное кодирование не переносит EXIF/GPS даже из чужого кэша."""
    from PIL import Image  # noqa: PLC0415

    try:
        source = Image.open(io.BytesIO(data))
    except Image.DecompressionBombError as exc:
        raise ValueError("размер повреждённого превью превышает предел декодера") from exc
    with source:
        if max(source.size) > decode.PREVIEW_SIZE:
            raise ValueError("превью больше допустимого размера")
        frame = Image.new("RGB", source.size)
        try:
            with source.convert("RGB") as pixels:
                frame.paste(pixels)
            with io.BytesIO() as target:
                frame.save(target, "JPEG", quality=decode.JPEG_QUALITY)
                return target.getvalue()
        finally:
            frame.close()


def preview_plan(config, manifest: dict, items: list[dict], *,
                 captions: tuple[str, ...]) -> HtmlPlan:
    """Выпуск готовится без записи; отсутствующие кадры известны до публикации."""
    if not items:
        raise ReviewError("подборка пуста — выпускать нечего")
    if captions == ("none",):
        captions = ()
    if set(captions) - set(CAPTIONS):
        raise ReviewError("неизвестные подписи: выберите date,name,reason,manual или только none")
    title = escape(manifest["title"])
    parts = [HTML_HEAD.format(
        title=title,
        about=escape(f"{len(items)} кадров из превью. Оригиналы не изменялись."))
        .replace("</head>", PREVIEW_STYLE + "</head>")
        .replace('<div class="grid">', '<div class="grid" id="gallery">')]
    missing = []
    for index, item in enumerate(items, start=1):
        key = item.get("cache_key")
        data = (cache.read(config.storage.previews, key)
                if key and config.storage.previews else None)
        try:
            data = _clean_preview(data) if data is not None else None
        except (OSError, ValueError):
            data = None
        if data is None:
            media_id = item.get("media_id")
            missing.append(int(media_id) if media_id is not None else index)
            continue
        labels = []
        if "date" in captions and item.get("taken_at"):
            labels.append(item["taken_at"][:19].replace("T", " "))
        if "name" in captions:
            labels.append(_name_of(item))
        if "reason" in captions and item.get("reason"):
            labels.append(item["reason"])
        if "manual" in captions and item.get("source") == "manual":
            labels.append("выбран человеком")
        caption = "<br>".join(escape(label) for label in labels)
        encoded = base64.b64encode(data).decode("ascii")
        parts.append(
            f'<figure class="zoom" id="frame-{index}">'
            '<a class="close" href="#gallery">Закрыть увеличение</a>'
            f'<a href="#frame-{index}" aria-label="Увеличить кадр {index}">'
            f'<img src="data:image/jpeg;base64,{encoded}" alt="Кадр {index}" '
            f'loading="lazy"></a><figcaption>{caption}</figcaption></figure>')
    parts.append(HTML_TAIL.format(footer="Для увеличения выберите фотографию. "
                                 "Подборка открывается без сети."))
    return HtmlPlan("".join(parts), tuple(missing))


def publish_previews(config, manifest: dict, plan: HtmlPlan, *, max_bytes: int,
                     path: Path | None = None, policy: dict | None = None) -> Path:
    if max_bytes <= 0:
        raise ReviewError("бюджет HTML должен быть положительным")
    if plan.missing:
        raise ReviewError("нет исправных превью кадров: "
                          + ", ".join(map(str, plan.missing))
                          + "; сначала выполните thumbnails repair")
    if plan.size_bytes > max_bytes:
        raise ReviewError(f"HTML займёт {plan.size_bytes} байт при бюджете "
                          f"{max_bytes}; увеличьте --budget-mb или сократите подборку")
    target = Path(path) if path else (
        Path(config.storage.exports)
        / f"story-{_slug(manifest['scope_value'])}-{_stamp()}-previews.html")
    return _publish(config, target, lambda handle: handle.write(plan.body), kind="story-previews",
                    policy=policy)


def html(config, manifest: dict, items: list[dict], *,
         path: Path | None = None, policy: dict | None = None) -> Path:
    """Локальная галерея одним файлом. Кадры внутри, сеть не нужна."""
    if not items:
        raise ReviewError("подборка пуста — выпускать нечего")
    target = Path(path) if path else (
        Path(config.storage.exports)
        / f"story-{_slug(manifest['scope_value'])}-{_stamp()}.html")

    missing = 0
    parts = [HTML_HEAD.format(
        title=escape(manifest["title"]),
        about=escape(f"{manifest['scope_type']} {manifest['scope_value']}, "
                     f"{len(items)} кадров. Оригиналы не изменялись."))]
    for item in items:
        data = _thumbnail(config, item)
        if data is not None and manifest.get("for_sharing"):
            try:
                data = _clean_preview(data)
            except (OSError, ValueError):
                data = None
        if data is None:
            missing += 1
            picture = (f'<div class="empty">миниатюры нет: '
                       f"{escape(_name_of(item))}</div>")
        else:
            encoded = base64.b64encode(data).decode("ascii")
            picture = (f'<img src="data:image/jpeg;base64,{encoded}" '
                       f'alt="{escape(_name_of(item))}" loading="lazy">')
        mark = ('<span class="pill">выбран человеком</span> '
                if item.get("source") == "manual" else "")
        parts.append(
            f"<figure>{picture}<figcaption>{mark}"
            f'{escape((item.get("taken_at") or "")[:19].replace("T", " "))}<br>'
            f'{escape(item.get("reason") or "")}</figcaption></figure>')

    footer = ("Подборка собрана из индекса; невыбранные кадры остались на месте "
              "и ничем не помечены.")
    if missing:
        footer += (f" Кадров без миниатюры: {missing} — они показаны рамкой с "
                   "именем файла, а не пропущены.")
    parts.append(HTML_TAIL.format(footer=escape(footer)))
    body = "".join(parts)
    return _publish(config, target, lambda handle: handle.write(body), kind="story-html",
                    policy=policy)


def _caption_font():
    """Первый доступный шрифт с кириллицей; без него — встроенный и предупреждение.

    Отказ выпускать лист из-за шрифта был бы хуже квадратов в подписи: кадры на
    листе остаются, а имена файлов есть и в галерее.
    """
    from PIL import ImageFont  # noqa: PLC0415

    for candidate in CAPTION_FONTS:
        if os.path.isfile(candidate):
            try:
                return ImageFont.truetype(candidate, CAPTION_FONT_SIZE)
            except OSError:
                continue
    applog.event(log, logging.WARNING, "contact sheet font without cyrillic",
                 hint="системного шрифта с кириллицей не нашлось: подписи "
                      "выйдут квадратами; на debian — apt install fonts-dejavu-core")
    return ImageFont.load_default()


def contact_sheet(config, manifest: dict, items: list[dict], *,
                  path: Path | None = None, policy: dict | None = None) -> Path:
    """PDF-лист: страницы сеткой миниатюр с подписью под каждой."""
    from PIL import Image, ImageDraw  # noqa: PLC0415 — Pillow тянется ради декодера

    if not items:
        raise ReviewError("подборка пуста — выпускать нечего")
    target = Path(path) if path else (
        Path(config.storage.exports)
        / f"story-{_slug(manifest['scope_value'])}-{_stamp()}.pdf")

    per_page = SHEET_COLUMNS * SHEET_ROWS
    cell_width = (PAGE_SIZE[0] - MARGIN * 2) // SHEET_COLUMNS
    cell_height = (PAGE_SIZE[1] - MARGIN * 2) // SHEET_ROWS
    box = (cell_width - 20, cell_height - CAPTION_HEIGHT - 20)
    font = _caption_font()

    pages = []
    for start in range(0, len(items), per_page):
        page = Image.new("RGB", PAGE_SIZE, "white")
        draw = ImageDraw.Draw(page)
        for index, item in enumerate(items[start:start + per_page]):
            column, row = index % SHEET_COLUMNS, index // SHEET_COLUMNS
            left = MARGIN + column * cell_width
            top = MARGIN + row * cell_height
            data = _thumbnail(config, item)
            if data is None:
                draw.rectangle((left + 10, top + 10, left + box[0], top + box[1]),
                               outline="#999999")
                draw.text((left + 20, top + 20), "миниатюры нет", fill="#777777",
                          font=font)
            else:
                with (Image.open(io.BytesIO(data)) as picture,
                      closing(picture.convert("RGB")) as frame):
                    frame.thumbnail(box)
                    page.paste(frame, (left + 10, top + 10))
            caption = f"{item['position']}. {_name_of(item)}"[:48]
            # Системный шрифт шире встроенного: 48 знаков кириллицы заезжали бы
            # на соседнюю клетку, поэтому подпись подрезается по ширине клетки.
            while len(caption) > 1 and draw.textlength(caption, font=font) > box[0]:
                caption = caption[:-1]
            draw.text((left + 10, top + cell_height - CAPTION_HEIGHT),
                      caption, fill="#333333", font=font)
        pages.append(page)

    head, rest = pages[0], pages[1:]

    def write(handle):
        head.save(handle, "PDF", save_all=True, append_images=rest, title=manifest["title"])

    try:
        return _publish(config, target, write, kind="story-pdf", binary=True, policy=policy)
    finally:
        for page in pages:
            page.close()
