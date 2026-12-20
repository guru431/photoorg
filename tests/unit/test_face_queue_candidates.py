"""Список кандидатов в очереди лиц: что отсеивается, а что только сортируется.

Разделение здесь принципиальное, и тесты проверяют именно его. **Отсев** идёт по
факту: человек, родившийся позже года съёмки, на кадре быть не мог. **Порядок**
задаёт оценка возраста, которая ошибается в среднем на 7.5 года, — и поэтому она
не имеет права никого удалять: исчезнувший из списка человек стоит потерянного
лица, а заметить это нечем.
"""

from __future__ import annotations

from photoorg.web import queries

PEOPLE = [
    {"id": 1, "name": "Взрослый", "birth_year": 1960},
    {"id": 2, "name": "Ребёнок", "birth_year": 2015},
    {"id": 3, "name": "Без года", "birth_year": None},
]


def names(rows: list[dict]) -> list[str]:
    return [row["name"] for row in rows]


def test_a_person_born_after_the_shot_is_removed():
    ranked = queries.rank_candidates(PEOPLE, year=2010, age=None)
    assert "Ребёнок" not in names(ranked)
    assert set(names(ranked)) == {"Взрослый", "Без года"}


def test_an_unknown_year_removes_nobody():
    """«Нечем проверить» и «не подходит» — разные вещи."""
    assert len(queries.rank_candidates(PEOPLE, year=None, age=30.0)) == len(PEOPLE)


def test_the_estimate_only_changes_the_order():
    """Оценка семи лет ставит ребёнка первым, но взрослого из списка не убирает."""
    ranked = queries.rank_candidates(PEOPLE, year=2022, age=7.0)
    assert names(ranked)[0] == "Ребёнок"
    assert set(names(ranked)) == {"Взрослый", "Ребёнок", "Без года"}

    older = queries.rank_candidates(PEOPLE, year=2022, age=60.0)
    assert names(older)[0] == "Взрослый"
    assert set(names(older)) == set(names(ranked))


def test_a_person_without_a_birth_year_goes_last_but_stays():
    ranked = queries.rank_candidates(PEOPLE, year=2022, age=7.0)
    assert names(ranked)[-1] == "Без года"


def test_without_an_estimate_the_order_is_the_directory_order():
    ranked = queries.rank_candidates(PEOPLE, year=2022, age=None)
    assert names(ranked) == ["Взрослый", "Ребёнок", "Без года"]


def test_year_of_takes_only_a_four_digit_head():
    assert queries.year_of("2022-05-01T10:00:00") == 2022
    assert queries.year_of(None) is None
    assert queries.year_of("дата неизвестна") is None
