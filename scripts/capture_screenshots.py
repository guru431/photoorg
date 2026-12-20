"""Снимки README с изолированного стенда. Нужны ExifTool, Playwright и Edge.

Рабочий конфиг здесь не нужен даже для чтения. Браузер видит только временный
архив из синтетических JPEG, который проходит обычный скан и построение кэша.
"""

from __future__ import annotations

import os
import random
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from photoorg import config, db, review, stories
from tests.conftest import serve, write_config


# Варианты не зависят от календаря или содержимого рабочих папок. Один и тот же
# пейзаж в двух разрешениях даёт настоящую пару для страницы сравнения.
PALETTES = [
    "284495 f88492 ffd89b c96c86 894276 4d3267 211f4a",
    "0b7597 82d6d2 fdf1c6 5fafad 25828a 175673 0a2c4e",
    "451782 de5484 ffb356 b64b62 7a254f 441943 24113c",
    "111343 4a61a5 92e8f5 3979a1 36598a 283868 0d1747",
    "c3423f ff985c ffdea0 ee8048 ca4931 932439 4b1839",
    "2c4974 e5aea2 ffde9c 8aa8a5 557f87 32546a 192841",
    "0b3950 208b83 fde49f 5d9e7f 176465 134d53 0a293c",
]


def landscape(i: int, *, drift: int = 0) -> Image.Image:
    rng = random.Random(i)
    a, b, c, *hills = [bytes.fromhex(s) for s in PALETTES[i % len(PALETTES)].split()]
    sky = np.array(
        [np.interp(np.arange(768), [0, 255, 480], channel) for channel in zip(a, b, c)]
    ).T
    image = Image.fromarray(np.repeat(sky[:, None, :], 1024, axis=1).astype("uint8"))
    draw = ImageDraw.Draw(image, "RGBA")
    light = (255, 248, 205)
    ink = tuple(hills[-1])
    sun = rng.randint(268, 745) + drift
    y = rng.randint(126, 250)
    if i % 7 == 3:
        for _ in range(300):
            draw.point((rng.randrange(1024), rng.randrange(320)), light)
    for radius, alpha in [(160, 12), (120, 25), (85, 255)]:
        draw.ellipse((sun - radius, y - radius, sun + radius, y + radius), (*light, alpha))
    for _ in range(38):
        x, z = rng.randint(0, 1024), rng.randint(80, 380)
        draw.ellipse((x - 110, z, x + 60, z + rng.randint(1, 9)), (*light, 38))

    lake = i % 3 != 1
    for j, tone in enumerate(hills):
        h = 315 + j * (58 if lake else 100)
        edge = np.full(1024, float(h))
        for steps, scale in [(6, 125), (19, 37), (64, 9), (256, 4)]:
            edge += np.interp(
                np.arange(1024),
                np.linspace(0, 1023, steps),
                [rng.uniform(-scale, scale) for _ in range(steps)],
            )
        coast = edge.clip(0, 522 if lake else 760).astype(int).tolist()
        draw.polygon([*enumerate(coast), (1023, 768), (0, 768)], tuple(tone))
        if j >= 2 and i % 7 != 4:
            for _ in range(145):
                x = rng.randrange(1024)
                base, height = coast[x], rng.randint(8, 48) * (j - 1)
                if base < 519 or not lake:
                    draw.polygon(
                        [
                            (x - height // 4, base + 10),
                            (x, base - height),
                            (x + height // 4, base + 10),
                        ],
                        tuple(tone),
                    )
    if lake:
        for z in range(522, 768):
            row = image.crop((0, 1043 - z, 1024, 1044 - z))
            image.paste(row, (rng.randint(-6, 6), z))
            draw.line((0, z, 1024, z), (*a, 45 + (z - 522) // 2))
        for _ in range(450):
            x, z = rng.randrange(1024), rng.randrange(522, 768)
            draw.line((x, z, x + rng.randint(2, 80), z), (*light, rng.randrange(15, 56)))
        x = 720 if sun < 500 else 320
        x += drift
        draw.polygon([(x - 55, 620), (x + 63, 620), (x + 40, 635), (x - 40, 635)], ink)
        draw.polygon([(x, 510), (x, 612), (x - 45, 612)], light)
        draw.polygon([(x + 6, 534), (x + 6, 612), (x + 42, 612)], (*light, 205))
    else:
        for x, z, r in ((722, 232, 56), (572, 158, 25), (328, 291, 16)):
            draw.polygon([(x - r, z), (x + r, z), (x, z + r * 2)], "#db4d42")
            for width, color in ((r, "#db4d42"), (r * 2 // 3, light), (r // 3, "#f29347")):
                draw.ellipse((x - width, z - r, x + width, z + r), color)
            draw.rectangle((x - r // 6, z + r * 2, x + r // 6, z + r * 2 + r // 3), ink)
    for _ in range(6):
        x, z = rng.randrange(200, 810), rng.randrange(80, 265)
        draw.line((x - 13, z - 5, x, z, x + 12, z - 7), ink, 3)
    return image


def prepare(work: Path):
    archive = work / "archive"
    archive.mkdir()
    # Корень конфигурации ищется вверх по дереву до первого pyproject.toml.
    (work / "pyproject.toml").write_text("[project]\nname='demo'\n")
    (work / "previews").mkdir()
    path = write_config(work / "config.toml", archive, work, previews=work / "previews")
    cfg = config.load(path, project_root=work, archive_title="Путешествия")
    if cfg.project_root != work or cfg.storage.database.resolve().parent != work / "data":
        raise RuntimeError("Ожидалась изолированная база")
    for i in range(26):
        frame = landscape(i if i != 25 else 0, drift=48 if i == 25 else 0)
        meta = Image.Exif()
        meta[0x0110] = "Demo Camera"
        date = f"2025:08:16 {6 + i // 2:02d}:{8 + i % 2 * 30:02d}:00"
        if i >= 18:
            date = f"2025:08:15 {i - 6:02d}:10:00" if i < 25 else "2025:08:17 12:03:00"
        meta.get_ifd(0x8769)[0x9003] = date
        if i == 25:
            frame = frame.resize((640, 480))
        frame.save(archive / f"IMG_{4101 + i}.jpg", exif=meta, quality=93)

    for command in ["init", "scan", "thumbnails build", "quality analyze", "dups scan --near"]:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "photoorg.cli",
                "--config",
                str(path),
                "--quiet",
                *command.split(),
            ],
            cwd=work,
            timeout=60,
            check=True,
            stdout=subprocess.DEVNULL,
        )
    with closing(db.connect(cfg.storage.database)) as conn:
        ids = [row[0] for row in conn.execute("SELECT id FROM media_files ORDER BY rel_path")]
        for tag in ["озеро", "парус", "август"]:
            review.add_tag(conn, ids[0], tag)
        story = stories.build(
            conn, "day", "2025-08-16", title="Под парусом и над облаками", limit=10
        )
        selected = {item["media_id"] for item in stories.items(conn, story.manifest_id)}
        for index in (4, 1, 7, 10, 13, 16):
            if ids[index] not in selected:
                stories.replace(conn, story.manifest_id, 2, ids[index])
                break
        conn.commit()
    return cfg, ids, story.manifest_id


def capture(work: Path, destination: Path) -> None:
    from playwright.sync_api import sync_playwright

    cfg, ids, story = prepare(work)
    with contextmanager(serve)(cfg) as server, sync_playwright() as pw:
        origin = f"http://127.0.0.1:{server.port}"
        browser = pw.chromium.launch(
            channel="msedge",
            args=[
                "--no-proxy-server",
                "--disable-background-networking",
                "--disable-lcd-text",
                "--font-render-hinting=none",
            ],
        )
        try:
            for name, route, theme in [
                ("gallery", "gallery", "dark"),
                ("dashboard", "", "light"),
                ("compare", f"compare?media={ids[0]}&media={ids[-1]}", "dark"),
                ("story", f"story/{story}", "light"),
                ("sharpness", "blur", "dark"),
                ("day-mobile", "day/2025-08-16", "light"),
                ("photo-mobile", f"media/{ids[0]}", "dark"),
            ]:
                mobile = name.endswith("-mobile")
                w, h = (390, 844) if mobile else (1440, 1000)
                h = {"gallery": 966, "story": 847, "sharpness": 912}.get(name, h)
                page = browser.new_page(
                    viewport={"width": w, "height": h},
                    device_scale_factor=2,
                    color_scheme=theme,
                    is_mobile=mobile,
                    has_touch=mobile,
                    locale="ru-RU",
                    reduced_motion="reduce",
                )
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                page.on("response", lambda r: errors.append(r.status) if r.status >= 400 else None)
                page.route(
                    "**/*",
                    lambda r: (
                        r.continue_() if r.request.url.startswith(origin + "/") else r.abort()
                    ),
                )
                page.goto(f"{origin}/?token={server.app.session.token}")
                page.goto(f"{origin}/a/main/{route}")
                page.evaluate("() => document.fonts.ready")
                if mobile:
                    page.locator("main").evaluate("e => e.scrollIntoView()")
                page.wait_for_function(
                    """() => [...document.images].every(i =>
                    i.getBoundingClientRect().top >= innerHeight ||
                    (i.complete && i.naturalWidth > 0))""",
                    timeout=10000,
                )
                if page.evaluate("document.documentElement.scrollWidth > innerWidth"):
                    errors.append("горизонтальная прокрутка")
                if name != "dashboard" and not page.locator("main img").count():
                    errors.append("нет изображений")
                if errors:
                    raise RuntimeError(f"{name}: {errors}")
                page.screenshot(path=destination / f"{name}.png", animations="disabled")
                page.context.close()
        finally:
            browser.close()


if __name__ == "__main__":
    temp = ROOT / ".tmp"
    temp.mkdir(exist_ok=True)
    if temp.resolve().parent != ROOT:
        raise RuntimeError("Временная папка вне проекта")
    with TemporaryDirectory(dir=temp, prefix="screenshots-") as tmp:
        for key in ("TEMP", "TMP", "TMPDIR"):
            os.environ[key] = tmp
        capture(Path(tmp), ROOT / "docs" / "screenshots")
