"""Нормализация метаданных: приоритеты дат, часовой пояс, GPS."""

from __future__ import annotations

import pytest

from photoorg.metadata import normalize
from photoorg.metadata.normalize import (SOURCE_EXIF, SOURCE_FOLDER, SOURCE_MTIME,
                                         SOURCE_XMP, parse_coordinate,
                                         parse_exif_datetime, timezone_of,
                                         valid_coordinates, year_from_path)


# --- даты -------------------------------------------------------------------

def test_parse_exif_datetime():
    assert parse_exif_datetime("2019:07:04 12:30:45") == "2019-07-04T12:30:45"


def test_parse_exif_datetime_rejects_zero_date():
    assert parse_exif_datetime("0000:00:00 00:00:00") is None


def test_parse_exif_datetime_rejects_garbage():
    assert parse_exif_datetime("вчера") is None
    assert parse_exif_datetime(None) is None


def test_parse_exif_datetime_rejects_an_impossible_calendar_date():
    """Нули — не единственная невозможная дата: месяц 13 и 25 часов тоже.

    Такая строка проходила регулярное выражение и уходила в базу как дата
    съёмки (FINDINGS, 2026-09-26).
    """
    assert parse_exif_datetime("2004:13:01 25:61:00") is None
    assert parse_exif_datetime("2005:02:30 10:00:00") is None


def test_an_impossible_exif_date_gives_way_to_the_next_source():
    """Сломанный `DateTimeOriginal` не вытесняет исправный `CreateDate` того же
    кадра — ровно так нулевая дата уступает следующему источнику."""
    values = normalize({"EXIF:DateTimeOriginal": "2004:13:01 25:61:00",
                        "EXIF:CreateDate": "2004:12:01 10:00:00"})
    assert values.datetime_original == "2004-12-01T10:00:00"
    assert values.datetime_source == SOURCE_EXIF


def test_exif_wins_over_xmp():
    record = {"EXIF:DateTimeOriginal": "2019:07:04 12:30:45",
              "XMP:DateTimeOriginal": "2001:01:01 00:00:00"}
    values = normalize(record, rel_path="2005\\x.jpg")
    assert values.datetime_original == "2019-07-04T12:30:45"
    assert values.datetime_source == SOURCE_EXIF
    assert values.datetime_confidence == "high"


def test_xmp_used_when_exif_missing():
    values = normalize({"XMP:CreateDate": "2001:01:01 10:00:00"})
    assert values.datetime_source == SOURCE_XMP


def test_folder_year_is_used_before_mtime():
    """Год из имени папки — предположение, но более осмысленное, чем mtime."""
    values = normalize({}, rel_path="2007 - Крым\\IMG_1.jpg",
                       mtime_iso="2023-05-01T10:00:00+00:00")
    assert values.datetime_original.startswith("2007-01-01")
    assert values.datetime_source == SOURCE_FOLDER
    assert values.datetime_confidence == "low"


def test_mtime_is_last_resort():
    values = normalize({}, rel_path="без года\\IMG_1.jpg",
                       mtime_iso="2023-05-01T10:00:00+00:00")
    assert values.datetime_source == SOURCE_MTIME


def test_no_date_at_all():
    values = normalize({}, rel_path="без года\\IMG_1.jpg")
    assert values.datetime_original is None
    assert values.datetime_source is None


@pytest.mark.parametrize("folder,expected", [
    ("2007 - Крым", 2007),
    ("2013.08 отпуск", 2013),
    ("1998", 1998),
    ("Крым", None),
    ("20 лет", None),
    ("IMG_20190704", None),
])
def test_year_from_path(folder, expected):
    assert year_from_path(f"{folder}\\file.jpg") == expected


# --- часовой пояс -----------------------------------------------------------

def test_timezone_from_offset_tag():
    assert timezone_of({"EXIF:OffsetTimeOriginal": "+03:00"}) == "+03:00"


def test_timezone_from_compact_offset():
    assert timezone_of({"EXIF:OffsetTime": "+0300"}) == "+03:00"


def test_timezone_unknown_is_not_utc():
    """Локальное время EXIF не считается UTC молча."""
    values = normalize({"EXIF:DateTimeOriginal": "2019:07:04 12:30:45"})
    assert values.timezone_offset is None


def test_timezone_from_value_suffix():
    values = normalize({"XMP:DateTimeOriginal": "2004:01:02 00:00:00+00:00"})
    assert values.timezone_offset == "+00:00"
    assert values.datetime_original == "2004-01-02T00:00:00"


# --- GPS --------------------------------------------------------------------

def test_parse_decimal_coordinate():
    assert parse_coordinate(55.75) == pytest.approx(55.75)


@pytest.mark.parametrize("value, ref, expected", [
    ("-33.87", None, -33.87),
    ("+33,87", None, 33.87),
    (" 151,21 ", "W", -151.21),
])
def test_parse_decimal_coordinate_from_metadata_string(value, ref, expected):
    assert parse_coordinate(value, ref) == pytest.approx(expected)


def test_parse_dms_string():
    value = parse_coordinate("55 deg 45' 4.48\" N")
    assert value == pytest.approx(55 + 45 / 60 + 4.48 / 3600, abs=1e-9)


def test_south_and_west_are_negative():
    assert parse_coordinate(33.87, "S") == pytest.approx(-33.87)
    assert parse_coordinate(151.21, "W") == pytest.approx(-151.21)


def test_reference_inside_string_wins():
    assert parse_coordinate("33 deg 52' 0.00\" S") < 0


def test_impossible_coordinates_are_rejected():
    assert not valid_coordinates(95.0, 10.0)
    assert not valid_coordinates(10.0, 200.0)
    assert not valid_coordinates(None, 10.0)


def test_zero_island_is_rejected():
    """(0, 0) почти всегда означает обнулённый тег, а не Гвинейский залив."""
    assert not valid_coordinates(0.0, 0.0)


def test_gps_written_with_sign():
    values = normalize({"EXIF:GPSLatitude": 33.87, "EXIF:GPSLatitudeRef": "S",
                        "EXIF:GPSLongitude": 151.21, "EXIF:GPSLongitudeRef": "E"})
    assert values.gps_latitude == pytest.approx(-33.87)
    assert values.gps_longitude == pytest.approx(151.21)


def test_invalid_gps_is_reported_not_stored():
    values = normalize({"EXIF:GPSLatitude": 95.0, "EXIF:GPSLongitude": 10.0})
    assert values.gps_latitude is None
    assert values.errors


def test_altitude_below_sea_level():
    values = normalize({"EXIF:GPSLatitude": 55.0, "EXIF:GPSLongitude": 37.0,
                        "Composite:GPSAltitude": 120.0, "EXIF:GPSAltitudeRef": 1})
    assert values.gps_altitude == pytest.approx(-120.0)


# --- прочие поля ------------------------------------------------------------

def test_camera_and_technical_fields():
    values = normalize({"EXIF:Make": "Canon", "EXIF:Model": "EOS 350D",
                        "EXIF:ISO": "400", "EXIF:FNumber": "5.6",
                        "EXIF:Orientation": "6", "File:ImageWidth": "2400",
                        "File:ImageHeight": "1600", "File:MIMEType": "image/jpeg"})
    assert values.camera_model == "EOS 350D"
    assert values.iso == 400
    assert values.f_number == pytest.approx(5.6)
    assert values.orientation == 6
    assert (values.width, values.height) == (2400, 1600)
    assert values.mime_type == "image/jpeg"


def test_exiftool_error_is_carried_over():
    values = normalize({"ExifTool:Error": "File format error"})
    assert values.errors == ["File format error"]
