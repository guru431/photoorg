r"""Кусочная шкала поправок часов: отрезки, опора и список изменяемых кадров.

Единый сдвиг на камеру хорошо выглядит в среднем и ошибается именно там, где
важнее всего: камера сбрасывала часы после смены батареи и переезжала между
поясами. Здесь проверяется, что отрезки находятся по уже посчитанным подневным
поправкам, что их немного, и что отчёт называет и то, что изменится, и то, что
останется как было.

Работа с числами, а не с базой: отбор наблюдений проверяется отдельно
(`tests/integration/test_stage7_geo.py` держит настоящую базу), а здесь важна
сама шкала.
"""

from __future__ import annotations

from photoorg.geo import calibration

HOUR = 3600


def observation(day: str, seconds: int, samples: int = 10):
    return calibration.Observation(day=day, seconds=seconds, samples=samples,
                                   method="solved", scope_value=f"{day}|cam")


def test_a_stable_camera_gives_one_segment():
    items = [observation(f"2020-07-0{n}", 3 * HOUR) for n in range(1, 6)]
    found = calibration.segments(items)
    assert len(found) == 1
    assert found[0].seconds == 3 * HOUR
    assert found[0].observations == 5
    assert found[0].samples == 50
    assert found[0].spread == 0


def test_a_clock_reset_starts_a_new_segment():
    items = ([observation(f"2020-07-0{n}", 3 * HOUR) for n in range(1, 4)]
             + [observation(f"2020-08-0{n}", -2 * HOUR) for n in range(1, 4)])
    found = calibration.segments(items)
    assert [(row.first_day, row.last_day, row.seconds) for row in found] == [
        ("2020-07-01", "2020-07-03", 3 * HOUR),
        ("2020-08-01", "2020-08-03", -2 * HOUR),
    ]


def test_grid_noise_does_not_break_a_segment():
    """Шаг перебора — пять минут: расхождение меньше него выражает сетку."""
    items = [observation("2020-07-01", 3 * HOUR),
             observation("2020-07-02", 3 * HOUR + 300),
             observation("2020-07-03", 3 * HOUR)]
    assert len(calibration.segments(items)) == 1


def test_a_single_day_is_not_a_segment():
    """Один день с подобранной поправкой — это один день, а не режим камеры."""
    items = [observation("2020-07-01", 3 * HOUR),
             observation("2020-07-02", 3 * HOUR),
             observation("2021-01-01", -9 * HOUR)]
    found = calibration.segments(items)
    assert [row.seconds for row in found] == [3 * HOUR]


def test_extra_segments_are_merged_into_neighbours_not_dropped():
    """Слабый отрезок сливается с соседом: выброшенный оставлял дыру в шкале.

    Отброшенные дни выпадали из `seconds_for` вовсе, и отчёт объявлял их «не
    изменится» — то есть молча выдавал отсутствие ответа за ответ
    (воспроизведение 2026-08-09).
    """
    items = (
        [observation(f"2020-01-0{n}", 1 * HOUR, samples=100) for n in range(1, 4)]
        + [observation(f"2020-02-0{n}", 5 * HOUR, samples=1) for n in range(1, 4)]
        + [observation(f"2020-03-0{n}", 9 * HOUR, samples=80) for n in range(1, 4)]
        + [observation(f"2020-04-0{n}", 2 * HOUR, samples=60) for n in range(1, 4)]
    )
    found = calibration.segments(items, limit=2)
    assert [row.seconds for row in found] == [1 * HOUR, 9 * HOUR]
    assert [row.first_day for row in found] == ["2020-01-01", "2020-03-01"]
    # Каждый день наблюдений остался покрыт: слияние не теряет интервалы.
    assert all(calibration.seconds_for(found, item.day) is not None
               for item in items)
    assert sum(row.observations for row in found) == len(items)


def test_the_weighted_median_is_not_swayed_by_a_thin_day():
    """День из пяти кадров не должен перевешивать день из сорока."""
    items = [observation("2020-07-01", 3 * HOUR, samples=40),
             observation("2020-07-02", 3 * HOUR, samples=40),
             observation("2020-07-03", 3 * HOUR + 60, samples=1)]
    assert calibration.segments(items)[0].seconds == 3 * HOUR


def test_a_day_outside_every_segment_has_no_shift():
    found = calibration.segments(
        [observation("2020-07-01", HOUR), observation("2020-07-02", HOUR)])
    assert calibration.seconds_for(found, "2020-07-01") == HOUR
    assert calibration.seconds_for(found, "2019-01-01") is None


def test_the_shift_is_printed_as_hours_not_seconds():
    from photoorg.cli import _hms                                # noqa: PLC0415

    assert _hms(3 * HOUR) == "+3:00:00"
    assert _hms(-2 * HOUR - 90) == "-2:01:30"
    assert _hms(0) == "+0:00:00"


def test_one_segment_is_not_worth_a_piecewise_scale():
    report = calibration.Report(camera="Canon", single=HOUR)
    report.segments = calibration.segments(
        [observation("2020-07-01", HOUR), observation("2020-07-02", HOUR)])
    assert report.worth_it is False
    report.segments = calibration.segments(
        [observation("2020-07-01", HOUR), observation("2020-07-02", HOUR),
         observation("2020-09-01", -8 * HOUR), observation("2020-09-02", -8 * HOUR)])
    assert report.worth_it is True
