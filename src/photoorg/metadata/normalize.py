"""Приведение сырого вывода ExifTool к полям `media_metadata`.

Два правила, которые нельзя нарушать:

* у каждой даты хранится и значение, и источник, и уверенность. Дата из имени
  папки — это помеченное предположение, а не факт;
* локальное время EXIF не считается UTC молча. Часовой пояс хранится отдельно,
  если он известен из `OffsetTime*`; иначе он остаётся неизвестным, а не
  подставляется по месту.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

# Источники даты в порядке доверия (раздел 9.3 плана).
SOURCE_EXIF = "exif"
SOURCE_XMP = "xmp"
SOURCE_MEDIA_CREATED = "media-created"
SOURCE_FOLDER = "folder"
SOURCE_MTIME = "mtime"

CONFIDENCE = {
    SOURCE_EXIF: "high",
    SOURCE_XMP: "high",
    SOURCE_MEDIA_CREATED: "medium",
    SOURCE_FOLDER: "low",
    SOURCE_MTIME: "low",
}

#: Источники, дату которых сообщил сам файл, — показание, а не вывод приложения
#: из имени папки или времени изменения. Список один на проект: лента
#: происхождения называет такую дату фактом, замена датой файла её не трогает,
#: запись в оригиналы без отдельного согласия не переписывает. Три копии списка
#: разошлись на `media-created`: лента считала его фактом, а замена по mtime
#: подставляла вместо него время синхронизации (ревью 2026-10-26).
FILE_SOURCES = (SOURCE_EXIF, SOURCE_XMP, SOURCE_MEDIA_CREATED)

DATE_TAGS: tuple[tuple[str, str], ...] = (
    ("EXIF:DateTimeOriginal", SOURCE_EXIF),
    ("EXIF:CreateDate", SOURCE_EXIF),
    ("XMP:DateTimeOriginal", SOURCE_XMP),
    ("XMP:CreateDate", SOURCE_XMP),
    ("QuickTime:CreateDate", SOURCE_MEDIA_CREATED),
)
# File:FileModifyDate намеренно отсутствует в списке: mtime — последний fallback
# и применяется только после попытки взять год из имени папки (раздел 9.3).

OFFSET_TAGS = ("EXIF:OffsetTimeOriginal", "EXIF:OffsetTime", "EXIF:OffsetTimeDigitized")

# «2004:01:02 13:45:07», возможно с дробной частью и смещением.
_EXIF_DATE_RE = re.compile(
    r"^(?P<y>\d{4})[:\-](?P<m>\d{2})[:\-](?P<d>\d{2})[ T]"
    r"(?P<H>\d{2}):(?P<M>\d{2}):(?P<S>\d{2})(?:\.\d+)?"
    r"(?P<tz>Z|[+-]\d{2}:?\d{2})?$"
)
# «2007 - Крым», «2013.08 отпуск», «1998» — год в начале имени папки.
_FOLDER_YEAR_RE = re.compile(r"(?:^|[^\d])(19\d{2}|20\d{2})(?:[^\d]|$)")

_DMS_RE = re.compile(
    r"^\s*(?P<deg>\d+(?:\.\d+)?)\s*(?:deg|°)?\s*"
    r"(?:(?P<min>\d+(?:\.\d+)?)\s*'\s*)?"
    r"(?:(?P<sec>\d+(?:\.\d+)?)\s*\"\s*)?"
    r"(?P<ref>[NSEWnsew])?\s*$"
)


@dataclass
class Normalized:
    mime_type: str | None = None
    format: str | None = None
    width: int | None = None
    height: int | None = None
    orientation: int | None = None
    camera_make: str | None = None
    camera_model: str | None = None
    lens: str | None = None
    iso: int | None = None
    exposure_time: str | None = None
    f_number: float | None = None
    focal_length: float | None = None
    datetime_original: str | None = None
    datetime_source: str | None = None
    datetime_confidence: str | None = None
    timezone_offset: str | None = None
    gps_latitude: float | None = None
    gps_longitude: float | None = None
    gps_altitude: float | None = None
    errors: list[str] = field(default_factory=list)


def mtime_to_iso(mtime_ns: int) -> str | None:
    """Canonical UTC time of a file, including negative NTFS timestamps."""
    try:
        moment = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
            seconds=mtime_ns // 1_000_000_000)
    except OverflowError:
        return None
    return moment.isoformat(timespec="seconds")


def parse_exif_datetime(value) -> str | None:
    """`2004:01:02 13:45:07` → `2004-01-02T13:45:07`.

    Смещение, если оно есть в самом значении, отбрасывается из даты и
    возвращается отдельно функцией `timezone_of`: смешивать их в одном поле
    означает потерять различие «время местное» и «время в UTC».
    """
    if not isinstance(value, str):
        return None
    match = _EXIF_DATE_RE.match(value.strip())
    if not match:
        return None
    if match["y"] == "0000" or match["m"] == "00" or match["d"] == "00":
        return None
    value = (f"{match['y']}-{match['m']}-{match['d']}"
             f"T{match['H']}:{match['M']}:{match['S']}")
    # Регулярное выражение проверяет форму, а не календарь: «2004:13:01
    # 25:61:00» проходило его и становилось датой съёмки, вытесняя исправный
    # `CreateDate` того же кадра, а сдвиг папки с таким кадром падал в
    # `review.shift_iso` (FINDINGS, 2026-09-26). Несуществующая дата — то же,
    # что нулевая: её нет, и слово переходит к следующему источнику.
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return None
    return value


def timezone_of(record: dict, value: str | None = None) -> str | None:
    """Смещение часового пояса, если оно известно. Иначе None — не UTC."""
    for tag in OFFSET_TAGS:
        raw = record.get(tag)
        if isinstance(raw, str) and re.match(r"^[+-]\d{2}:?\d{2}$", raw.strip()):
            offset = raw.strip()
            return offset if ":" in offset else f"{offset[:3]}:{offset[3:]}"
    if isinstance(value, str):
        match = _EXIF_DATE_RE.match(value.strip())
        if match and match["tz"]:
            tz = match["tz"]
            if tz == "Z":
                return "+00:00"
            return tz if ":" in tz else f"{tz[:3]}:{tz[3:]}"
    return None


def year_from_path(rel_path: str) -> int | None:
    """Год из имени папки — предположение, а не факт."""
    for part in reversed(rel_path.replace("/", "\\").split("\\")[:-1]):
        match = _FOLDER_YEAR_RE.search(part)
        if match:
            return int(match.group(1))
    return None


def parse_coordinate(value, ref: str | None = None) -> float | None:
    """Координата из числа, десятичной записи или строки DMS."""
    text = value.replace(",", ".") if isinstance(value, str) else value
    result = _as_float(text)
    if result is None:
        if not isinstance(text, str):
            return None
        match = _DMS_RE.match(text)
        if not match:
            return None
        result = float(match["deg"])
        if match["min"]:
            result += float(match["min"]) / 60
        if match["sec"]:
            result += float(match["sec"]) / 3600
        if match["ref"]:
            ref = match["ref"]

    if ref and str(ref).strip().upper() in ("S", "W", "SOUTH", "WEST"):
        result = -abs(result)
    return result


def valid_coordinates(lat: float | None, lon: float | None) -> bool:
    if lat is None or lon is None:
        return False
    if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        return False
    # (0, 0) в Гвинейском заливе — почти всегда следствие обнулённого тега.
    return not (abs(lat) < 1e-9 and abs(lon) < 1e-9)


def _first(record: dict, *tags):
    for tag in tags:
        value = record.get(tag)
        if value not in (None, ""):
            return value
    return None


def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize(record: dict, *, rel_path: str = "", mtime_iso: str | None = None) -> Normalized:
    """Сырая запись ExifTool → нормализованные поля."""
    result = Normalized()

    for key in ("ExifTool:Error", "ExifTool:Warning", "Error", "Warning"):
        value = record.get(key)
        if value:
            result.errors.append(str(value))

    result.mime_type = _first(record, "File:MIMEType", "MIMEType")
    result.format = _first(record, "File:FileType", "FileType")
    result.width = _as_int(_first(record, "File:ImageWidth", "EXIF:ImageWidth",
                                  "EXIF:ExifImageWidth", "ImageWidth"))
    result.height = _as_int(_first(record, "File:ImageHeight", "EXIF:ImageHeight",
                                   "EXIF:ExifImageHeight", "ImageHeight"))
    result.orientation = _as_int(_first(record, "EXIF:Orientation", "Orientation"))
    result.camera_make = _first(record, "EXIF:Make", "Make")
    result.camera_model = _first(record, "EXIF:Model", "Model")
    result.lens = _first(record, "EXIF:LensModel", "Composite:LensID", "XMP:Lens")
    result.iso = _as_int(_first(record, "EXIF:ISO", "ISO"))
    exposure = _first(record, "EXIF:ExposureTime", "ExposureTime")
    result.exposure_time = str(exposure) if exposure is not None else None
    result.f_number = _as_float(_first(record, "EXIF:FNumber", "FNumber"))
    result.focal_length = _as_float(_first(record, "EXIF:FocalLength", "FocalLength"))

    # --- дата с provenance --------------------------------------------------
    for tag, source in DATE_TAGS:
        raw = record.get(tag)
        parsed = parse_exif_datetime(raw)
        if parsed:
            result.datetime_original = parsed
            result.datetime_source = source
            result.datetime_confidence = CONFIDENCE[source]
            result.timezone_offset = timezone_of(record, raw if isinstance(raw, str) else None)
            break

    if result.datetime_original is None:
        year = year_from_path(rel_path)
        if year:
            result.datetime_original = f"{year}-01-01T00:00:00"
            result.datetime_source = SOURCE_FOLDER
            result.datetime_confidence = CONFIDENCE[SOURCE_FOLDER]
        elif mtime_iso:
            result.datetime_original = mtime_iso
            result.datetime_source = SOURCE_MTIME
            result.datetime_confidence = CONFIDENCE[SOURCE_MTIME]

    # --- GPS ----------------------------------------------------------------
    lat = parse_coordinate(
        _first(record, "Composite:GPSLatitude", "EXIF:GPSLatitude", "XMP:GPSLatitude"),
        _first(record, "EXIF:GPSLatitudeRef", "Composite:GPSLatitudeRef"),
    )
    lon = parse_coordinate(
        _first(record, "Composite:GPSLongitude", "EXIF:GPSLongitude", "XMP:GPSLongitude"),
        _first(record, "EXIF:GPSLongitudeRef", "Composite:GPSLongitudeRef"),
    )
    if valid_coordinates(lat, lon):
        result.gps_latitude = lat
        result.gps_longitude = lon
        altitude = _as_float(_first(record, "Composite:GPSAltitude", "EXIF:GPSAltitude"))
        if altitude is not None:
            ref = _first(record, "EXIF:GPSAltitudeRef")
            if ref in (1, "1", "Below Sea Level"):
                altitude = -abs(altitude)
            result.gps_altitude = altitude
    elif lat is not None or lon is not None:
        result.errors.append(f"координаты вне диапазона или нулевые: {lat}, {lon}")

    return result
