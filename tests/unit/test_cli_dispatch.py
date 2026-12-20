"""Парсер и таблица `COMMANDS` обязаны описывать одно и то же множество команд.

Обратное направление уже проверено (`test_readme_commands.py` сверяет README со
списком парсера), прямое — нет. А промах здесь молчалив в обе стороны:

* ключ таблицы, которому не соответствует ни одна подкоманда парсера, не читает
  никто и никогда. Так жили `('recovery', 'export')` и `('recovery', 'plan')`:
  у `recovery` подкоманд нет вовсе, там позиционный `recovery_action`, поэтому
  `getattr(args, 'recovery_command')` всегда `None`;
* подкоманда парсера без своего ключа не падает, а уходит в откат на
  `(команда, None)` — то есть выполняет чужой обработчик. `faces probe` без
  строки в таблице напечатал бы отчёт самопроверки и вернул 0.

Откат на `(команда, None)` — намеренное поведение, а не дефект (комментарий в
`cli.py` над таблицей), поэтому вторая проверка требует не ключа на каждую пару,
а явного признания: пара либо имеет собственный ключ, либо перечислена в
`FALLBACK` ниже.
"""

from __future__ import annotations

import argparse

import pytest

from photoorg.cli import COMMANDS, build_parser


def parser_pairs() -> set[tuple[str, str | None]]:
    """Все пары (команда, подкоманда), которые способен породить парсер.

    Подкоманда учитывается только если её подпарсер пишет результат в
    `<команда>_command` — именно это имя читает `dispatch`. Позиционный аргумент
    с другим именем подкомандой для диспетчера не является.
    """
    root = next(action for action in build_parser()._actions
                if isinstance(action, argparse._SubParsersAction))
    pairs: set[tuple[str, str | None]] = set()
    for command, sub_parser in root.choices.items():
        nested = [action for action in sub_parser._actions
                  if isinstance(action, argparse._SubParsersAction)
                  and action.dest == f"{command}_command"]
        if not nested:
            pairs.add((command, None))
            continue
        for action in nested:
            pairs.update((command, name) for name in action.choices)
    return pairs


#: Пары, сознательно обслуживаемые откатом на `(команда, None)`. Каждая строка —
#: утверждение «эта подкоманда обрабатывается общим обработчиком команды», а не
#: список исключений для удобства: новая подкоманда попадает сюда только вместе
#: с решением человека.
FALLBACK: set[tuple[str, str | None]] = {
    ("backup", "verify"),
    ("cache", "status"),
    ("dates", "from-mtime"),
    ("dups", "list"),
    ("errors", "retry"),
    ("exif", "list"),
    ("export", "duplicates"),
    ("faces", "selftest"),
    ("geo", "status"),
    ("jobs", "status"),
    ("map", "status"),
    ("person", "forget"),
    ("places", "list"),
    ("privacy", "wipe"),
    ("purge", "derived"),
    ("quality", "series"),
    ("scratch", "list"),
    ("thumbnails", "build"),
    ("trash", "status"),
}


def test_every_table_key_is_reachable_from_the_parser():
    pairs = parser_pairs()
    commands = {command for command, _ in pairs}
    unreachable = sorted(
        key for key in COMMANDS
        if (key[1] is None and key[0] not in commands)
        or (key[1] is not None and key not in pairs))
    assert unreachable == [], (
        f"ключи таблицы, которых нет в парсере: {unreachable}. Такой ключ не "
        "читает никто — либо подкоманда не заведена, либо она называется иначе")


def test_every_parser_pair_is_either_explicit_or_declared_as_fallback():
    pairs = parser_pairs()
    silent = sorted(pair for pair in pairs
                    if pair not in COMMANDS and pair[1] is not None
                    and pair not in FALLBACK)
    assert silent == [], (
        f"подкоманды без собственного ключа: {silent}. Они уйдут в откат на "
        "(команда, None) и молча выполнят чужой обработчик — впишите ключ в "
        "COMMANDS либо признайте откат явно, добавив пару в FALLBACK")


def test_the_fallback_list_has_no_stale_entries():
    """Запись в FALLBACK, у которой появился свой ключ, — уже не откат."""
    pairs = parser_pairs()
    stale = sorted(pair for pair in FALLBACK if pair in COMMANDS or pair not in pairs)
    assert stale == [], f"FALLBACK описывает несуществующий откат: {stale}"


def test_a_typo_in_media_ids_is_a_refusal_not_a_silent_drop():
    """`--media 12,abc,34` давал [12, 34] молча.

    Опечатка в идентификаторе означала запись EXIF не в те кадры, о которых
    думал человек, и заметить это было нечем (FINDINGS, 2026-08-15).
    """
    from photoorg import review
    from photoorg.cli import _exif_targets

    args = argparse.Namespace(media="12, 34", folder=None, limit=10)
    assert _exif_targets(None, args) == [12, 34]

    args.media = "12,abc,34"
    with pytest.raises(review.ReviewError, match="abc"):
        _exif_targets(None, args)


def test_a_superscript_digit_in_media_ids_is_a_refusal_not_a_traceback():
    """`--media 12,²` проходил проверку «цифры» и падал в `int()`.

    `str.isdigit()` истинен и для «²», а `int()` его не берёт: вместо отказа с
    названным токеном команда завершалась сырым `ValueError`. В вебе тот же
    класс закрыт `_digits` (`web/routes/common.py`).
    """
    from photoorg import review
    from photoorg.cli import _exif_targets

    args = argparse.Namespace(media="12,²", folder=None, limit=10)
    with pytest.raises(review.ReviewError, match="²"):
        _exif_targets(None, args)


@pytest.mark.parametrize("zoom", ["²", "5-²"])
def test_a_superscript_digit_in_a_zoom_range_is_a_refusal_not_a_traceback(
        tmp_path, zoom):
    """`map pack build --zoom ²` — тот же класс: `isdigit()` пропускал, `int()` падал."""
    from types import SimpleNamespace

    from photoorg import cli

    config = SimpleNamespace(map=SimpleNamespace(cache=tmp_path / "tiles",
                                                 pack=tmp_path / "pack.bin"))
    args = argparse.Namespace(container=None, zoom=zoom)
    assert cli.cmd_map_pack(config, args) == cli.EXIT_CONFIG
