r"""Подписи контактного листа рисуются шрифтом с кириллицей.

Встроенный шрифт Pillow кириллицы не содержит, и русские имена файлов выходили
в PDF квадратами (ревью 2026-10-03). Пиксели не сверяются: проверяется, каким
шрифтом идёт каждый вызов `draw.text`.
"""

from __future__ import annotations

import logging
import os

import pytest
from PIL import ImageDraw, ImageFont

from photoorg import storyexport

MANIFEST = {"title": "Поездка", "scope_type": "event", "scope_value": "2020\\Поездка"}
ITEMS = [{"position": 1, "rel_path": "2020\\Поездка\\Дача у озера.jpg"}]


def installed_font() -> str:
    for candidate in storyexport.CAPTION_FONTS:
        if os.path.isfile(candidate):
            return candidate
    pytest.skip("системного шрифта с кириллицей на этой машине нет")


def drawn_fonts(monkeypatch) -> list:
    seen: list = []
    original = ImageDraw.ImageDraw.text

    def recording(self, xy, text, *args, **kwargs):
        seen.append((text, kwargs.get("font")))
        return original(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", recording)
    return seen


def test_captions_use_the_first_installed_cyrillic_font(tmp_path, monkeypatch):
    font = installed_font()
    monkeypatch.setattr(storyexport, "CAPTION_FONTS",
                        (str(tmp_path / "нет-такого.ttf"), font))
    seen = drawn_fonts(monkeypatch)

    target = storyexport.contact_sheet(None, MANIFEST, ITEMS, path=tmp_path / "s.pdf")

    assert target.is_file()
    texts = [text for text, _ in seen]
    assert "миниатюры нет" in texts
    assert any("Дача" in text for text in texts)
    assert all(isinstance(used, ImageFont.FreeTypeFont) and used.path == font
               for _, used in seen)


def test_without_a_system_font_the_sheet_is_still_made_and_says_why(tmp_path,
                                                                    monkeypatch,
                                                                    caplog):
    monkeypatch.setattr(storyexport, "CAPTION_FONTS", (str(tmp_path / "нет.ttf"),))
    logger = logging.getLogger("photoorg")
    monkeypatch.setattr(logger, "propagate", True)

    with caplog.at_level(logging.WARNING, logger="photoorg.stories"):
        target = storyexport.contact_sheet(None, MANIFEST, ITEMS,
                                           path=tmp_path / "s.pdf")

    assert target.is_file()
    assert any("cyrillic" in record.getMessage() for record in caplog.records)
