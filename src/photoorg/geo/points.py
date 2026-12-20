r"""Разбор GPS-тегов и происхождение координаты (этап 7).

Одна координата в архиве может означать три разные вещи, и путать их нельзя:

* **`exif`** — показания приёмника камеры или телефона. Координата снята вместе
  с кадром;
* **`legacy-manual`** — координата, дописанная кампанией 2018 года по треку
  Google Location History (раздел 3.1б плана). Это результат сопоставления с
  треком, а не показания приёмника: её точность определяется плотностью трека и
  правильностью подобранного сдвига часов;
* **`manual` / `inferred-track`** — привязка человеком и подбор этапа 7б; в этом
  модуле не появляются, но живут в том же поле `source`.

Признак постфактум-геотеггинга собирается из нескольких сигналов, потому что ни
один по отдельности не решает: `GPSMapDatum = WGS-84` пишут и некоторые
телефоны, а `XMPToolkit` появляется от любой правки в ExifTool, не обязательно
геотеггинга. Решение принимается по совокупности и **сохраняется вместе с
перечнем сработавших сигналов** — иначе вопрос «почему этот файл признан
legacy» требует повторного чтения оригинала.

Высота файлов кампании 2018 недостоверна: измерено −9879…+10711 м, в Шанхае
2629 м при реальных ~5 м. Она не импортируется вовсе.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Именно из подмодуля: в `photoorg.metadata` имя `normalize` занято функцией.
from ..metadata.normalize import (parse_coordinate, parse_exif_datetime,
                                  valid_coordinates)

# Теги, которых достаточно для этапа. Полный вывод ExifTool здесь не нужен:
# ограничение списка экономит и время разбора, и объём ответа.
TAGS: tuple[str, ...] = (
    "GPSLatitude", "GPSLongitude", "GPSLatitudeRef", "GPSLongitudeRef",
    "GPSAltitude", "GPSAltitudeRef", "GPSMapDatum", "GPSDateStamp",
    "GPSTimeStamp", "GPSDateTime", "GPSHPositioningError", "GPSVersionID",
    "XMPToolkit", "FileModifyDate", "DateTimeOriginal", "Model",
)

SOURCE_EXIF = "exif"
SOURCE_LEGACY = "legacy-manual"
SOURCE_MANUAL = "manual"
SOURCE_TRACK = "inferred-track"

STATUS_CONFIRMED = "confirmed"
STATUS_SUGGESTED = "suggested"

# Пять дней кампании 2018 года (раздел 3.1б плана). Границы включительно.
CAMPAIGN_START = "2018-04-05"
CAMPAIGN_END = "2018-04-09"

# Сигналы постфактум-геотеггинга.
SIGNAL_TOOLKIT = "exiftool-xmp"      # XMPToolkit = Image::ExifTool …
SIGNAL_XMP_GPS = "gps-in-xmp"        # GPS-теги продублированы в XMP-exif
SIGNAL_MAP_DATUM = "map-datum"       # GPSMapDatum заполнен
SIGNAL_CAMPAIGN = "mtime-2018"       # mtime внутри дней кампании, съёмка раньше

# Сильные сигналы: без хотя бы одного из них совокупность не считается
# доказательством. `map-datum` и `gps-in-xmp` порознь встречаются и у обычных
# файлов, а вот подпись ExifTool и mtime кампании — нет.
STRONG_SIGNALS = frozenset({SIGNAL_TOOLKIT, SIGNAL_CAMPAIGN})

_TOOLKIT_RE = re.compile(r"^\s*Image::ExifTool\b", re.IGNORECASE)
_GPS_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2}):(\d{2})")


class GeoValueError(ValueError):
    """Координата непригодна: диапазон, нули или отсутствие пары."""


@dataclass
class Point:
    latitude: float
    longitude: float
    altitude: float | None = None
    accuracy_m: float | None = None
    source: str = SOURCE_EXIF
    status: str = STATUS_CONFIRMED
    signals: tuple[str, ...] = ()
    tagger: str | None = None
    gps_datetime: str | None = None
    altitude_suspect: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def legacy(self) -> bool:
        return self.source == SOURCE_LEGACY


def _first(record: dict, *tags):
    for tag in tags:
        value = record.get(tag)
        if value not in (None, ""):
            return value
    return None


def _as_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def gps_datetime_of(record: dict) -> str | None:
    """`GPSDateStamp` + `GPSTimeStamp` → ISO-8601 в UTC.

    Время GPS всегда UTC — в отличие от `DateTimeOriginal`, где часовой пояс
    неизвестен. Именно на разности этих двух величин этап 7б восстанавливает
    сдвиги часов камеры, поэтому значение сохраняется, даже если сейчас не
    используется.
    """
    combined = _first(record, "Composite:GPSDateTime", "XMP:GPSDateTime", "GPSDateTime")
    if isinstance(combined, str):
        parsed = parse_exif_datetime(combined.strip().rstrip("Z"))
        if parsed:
            return parsed + "Z"

    stamp = _first(record, "EXIF:GPSDateStamp", "GPSDateStamp")
    clock = _first(record, "EXIF:GPSTimeStamp", "GPSTimeStamp")
    if not isinstance(stamp, str) or clock is None:
        return None
    match = _GPS_TIME_RE.match(str(clock).strip())
    if not match:
        return None
    parsed = parse_exif_datetime(
        f"{stamp.strip()} {int(match[1]):02d}:{match[2]}:{match[3]}")
    return parsed + "Z" if parsed else None


def legacy_signals(record: dict) -> tuple[str, ...]:
    """Сигналы постфактум-геотеггинга, найденные в записи ExifTool."""
    found: list[str] = []

    toolkit = _first(record, "XMP:XMPToolkit", "XMPToolkit")
    if isinstance(toolkit, str) and _TOOLKIT_RE.match(toolkit):
        found.append(SIGNAL_TOOLKIT)

    if _first(record, "XMP:GPSLatitude", "XMP:GPSLongitude") is not None:
        found.append(SIGNAL_XMP_GPS)

    if _first(record, "EXIF:GPSMapDatum", "XMP:GPSMapDatum", "GPSMapDatum") is not None:
        found.append(SIGNAL_MAP_DATUM)

    modified = parse_exif_datetime(
        _first(record, "File:FileModifyDate", "FileModifyDate"))
    shot = parse_exif_datetime(
        _first(record, "EXIF:DateTimeOriginal", "XMP:DateTimeOriginal", "DateTimeOriginal"))
    if modified and CAMPAIGN_START <= modified[:10] <= CAMPAIGN_END:
        # Файл, снятый в те же дни, кампанией не обрабатывался: она шла по
        # съёмкам 2011-2013 годов. Условие «съёмка раньше» отделяет одно от другого.
        if shot is None or shot[:10] < CAMPAIGN_START:
            found.append(SIGNAL_CAMPAIGN)

    return tuple(found)


def is_legacy(signals: tuple[str, ...]) -> bool:
    """Два сигнала, из которых хотя бы один сильный.

    Родной GPS смартфона не даёт ни одного сильного сигнала: координаты живут
    только в `GPS` IFD, `XMPToolkit` отсутствует, `mtime` совпадает с датой
    съёмки. Родной GPS зеркалки (Nikon D5300) — тоже: он пишет `GPSMapDatum`,
    но это единственный сигнал и он слабый.
    """
    return len(signals) >= 2 and bool(STRONG_SIGNALS & set(signals))


def parse(record: dict) -> Point:
    """Запись ExifTool → точка. Непригодная координата — исключение с причиной."""
    latitude = parse_coordinate(
        _first(record, "Composite:GPSLatitude", "EXIF:GPSLatitude", "XMP:GPSLatitude"),
        _first(record, "EXIF:GPSLatitudeRef", "Composite:GPSLatitudeRef"))
    longitude = parse_coordinate(
        _first(record, "Composite:GPSLongitude", "EXIF:GPSLongitude", "XMP:GPSLongitude"),
        _first(record, "EXIF:GPSLongitudeRef", "Composite:GPSLongitudeRef"))

    if latitude is None or longitude is None:
        raise GeoValueError("координат нет")
    if not valid_coordinates(latitude, longitude):
        raise GeoValueError(
            f"координаты вне диапазона или нулевые: {latitude}, {longitude}")

    signals = legacy_signals(record)
    legacy = is_legacy(signals)
    point = Point(
        latitude=float(latitude),
        longitude=float(longitude),
        source=SOURCE_LEGACY if legacy else SOURCE_EXIF,
        status=STATUS_CONFIRMED,
        signals=signals,
        tagger=_first(record, "XMP:XMPToolkit", "XMPToolkit"),
        gps_datetime=gps_datetime_of(record),
    )

    altitude = _as_float(_first(record, "Composite:GPSAltitude", "EXIF:GPSAltitude",
                                "XMP:GPSAltitude"))
    if altitude is not None:
        ref = _first(record, "EXIF:GPSAltitudeRef", "XMP:GPSAltitudeRef")
        if ref in (1, "1", "Below Sea Level"):
            altitude = -abs(altitude)
        if legacy:
            # Высота дописана внешним сервисом и местности не соответствует.
            # Она не сохраняется: помеченное «недостоверно» число рано или
            # поздно будет показано как высота.
            point.altitude_suspect = True
            point.notes.append(f"высота {altitude:.0f} м отброшена: файл геотегирован "
                               "постфактум")
        else:
            point.altitude = altitude

    error = _as_float(_first(record, "EXIF:GPSHPositioningError",
                             "Composite:GPSHPositioningError"))
    if error is not None and 0 < error < 100_000:
        point.accuracy_m = error

    return point
