"""Разбор GPS-тегов и признак постфактум-геотеггинга (этап 7).

Проверяется ровно то, ради чего этап различает источники: родной GPS смартфона,
родной GPS зеркалки и координата, дописанная кампанией 2018 года, должны
получать разный `source`, а недостоверная высота — не сохраняться.

Записи ниже повторяют структуру вывода ExifTool на реальных файлах архива
(проверено 2026-08-04 на кадре Canon EOS 500D из съёмки 2013 года и на кадре
iPhone), но координаты в них огрублены до трёх знаков: точные места съёмки в
репозиторий не попадают.
"""

from __future__ import annotations

import pytest

from photoorg.geo import points

LEGACY = {
    "EXIF:GPSLatitude": 31.212,
    "XMP:GPSLatitude": 31.212,
    "EXIF:GPSLongitude": 121.486,
    "XMP:GPSLongitude": 121.486,
    "EXIF:GPSLatitudeRef": "N",
    "EXIF:GPSLongitudeRef": "E",
    "EXIF:GPSAltitude": 2629.9,
    "EXIF:GPSAltitudeRef": 0,
    "EXIF:GPSMapDatum": "WGS-84",
    "EXIF:GPSDateStamp": "2013:11:14",
    "EXIF:GPSTimeStamp": "04:57:31",
    "XMP:XMPToolkit": "Image::ExifTool 10.89",
    "File:FileModifyDate": "2018:04:05 21:00:59+03:00",
    "EXIF:DateTimeOriginal": "2013:11:14 05:57:31",
    "EXIF:Model": "Canon EOS 500D",
}

PHONE = {
    "EXIF:GPSLatitude": 55.751,
    "EXIF:GPSLongitude": 37.618,
    "EXIF:GPSLatitudeRef": "N",
    "EXIF:GPSLongitudeRef": "E",
    "EXIF:GPSAltitude": 156.4,
    "EXIF:GPSAltitudeRef": 0,
    "EXIF:GPSDateStamp": "2025:12:22",
    "EXIF:GPSTimeStamp": "08:33:36",
    "File:FileModifyDate": "2025:12:22 11:33:36+03:00",
    "EXIF:DateTimeOriginal": "2025:12:22 11:33:36",
    "EXIF:Model": "iPhone 15 Pro Max",
}

# Nikon D5300: собственный GPS-модуль, кампания его не трогала. Он пишет
# GPSMapDatum — единственный и слабый сигнал.
NATIVE_DSLR = {
    "EXIF:GPSLatitude": 59.939,
    "EXIF:GPSLongitude": 30.314,
    "EXIF:GPSMapDatum": "WGS-84",
    "EXIF:GPSDateStamp": "2015:07:04",
    "EXIF:GPSTimeStamp": "09:15:02",
    "File:FileModifyDate": "2015:07:04 12:15:04+03:00",
    "EXIF:DateTimeOriginal": "2015:07:04 12:15:03",
    "EXIF:Model": "NIKON D5300",
}


def test_legacy_recognised_and_altitude_dropped():
    point = points.parse(LEGACY)
    assert point.source == points.SOURCE_LEGACY
    assert point.legacy
    assert point.altitude is None
    assert point.altitude_suspect
    assert point.tagger == "Image::ExifTool 10.89"
    assert set(point.signals) >= {points.SIGNAL_TOOLKIT, points.SIGNAL_XMP_GPS,
                                  points.SIGNAL_CAMPAIGN}


def test_phone_gps_is_native():
    point = points.parse(PHONE)
    assert point.source == points.SOURCE_EXIF
    assert point.signals == ()
    assert point.altitude == pytest.approx(156.4)


def test_native_dslr_with_map_datum_is_not_legacy():
    """Один слабый сигнал доказательством не является."""
    point = points.parse(NATIVE_DSLR)
    assert point.signals == (points.SIGNAL_MAP_DATUM,)
    assert point.source == points.SOURCE_EXIF
    assert not point.altitude_suspect


def test_file_shot_during_campaign_days_is_not_legacy():
    """Съёмка тех же дней кампанией не обрабатывалась — она шла по 2011-2013."""
    record = dict(PHONE)
    record["File:FileModifyDate"] = "2018:04:06 12:00:00+03:00"
    record["EXIF:DateTimeOriginal"] = "2018:04:06 11:59:00"
    assert points.SIGNAL_CAMPAIGN not in points.legacy_signals(record)


def test_gps_datetime_is_utc():
    assert points.gps_datetime_of(LEGACY) == "2013-11-14T04:57:31Z"
    assert points.gps_datetime_of(
        {"Composite:GPSDateTime": "2013:11:14 04:57:31Z"}) == "2013-11-14T04:57:31Z"
    assert points.gps_datetime_of({"EXIF:GPSDateStamp": "2013:11:14"}) is None


def test_below_sea_level_altitude_is_negative():
    record = dict(PHONE)
    record["EXIF:GPSAltitude"] = 12.5
    record["EXIF:GPSAltitudeRef"] = 1
    assert points.parse(record).altitude == pytest.approx(-12.5)


@pytest.mark.parametrize("latitude, longitude", [
    (95.0, 20.0),        # широта вне диапазона
    (55.0, 200.0),       # долгота вне диапазона
    (0.0, 0.0),          # обнулённый тег, а не Гвинейский залив
])
def test_impossible_coordinates_rejected(latitude, longitude):
    record = {"EXIF:GPSLatitude": latitude, "EXIF:GPSLongitude": longitude}
    with pytest.raises(points.GeoValueError):
        points.parse(record)


def test_missing_coordinates_rejected():
    with pytest.raises(points.GeoValueError):
        points.parse({"EXIF:Model": "Canon EOS 600D"})


def test_south_west_refs_flip_sign():
    record = {"EXIF:GPSLatitude": 33.86, "EXIF:GPSLatitudeRef": "S",
              "EXIF:GPSLongitude": 151.21, "EXIF:GPSLongitudeRef": "W"}
    point = points.parse(record)
    assert point.latitude == pytest.approx(-33.86)
    assert point.longitude == pytest.approx(-151.21)


def test_positioning_error_becomes_accuracy():
    record = dict(PHONE)
    record["EXIF:GPSHPositioningError"] = 8.5
    assert points.parse(record).accuracy_m == pytest.approx(8.5)
