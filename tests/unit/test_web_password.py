"""Пароль интерфейса: запись, проверка, сессия и пауза после промахов.

Проверяется здесь то, что нельзя увидеть на живом сервере, не зная секрета:
что запись не содержит пароля, что cookie не содержит ни того ни другого и что
счётчик неудач растёт так, как обещано. Сам вход через настоящий сокет —
`tests/integration/test_stage3b_ui.py`.
"""

from __future__ import annotations

import unicodedata

import pytest

from photoorg import config as config_mod
from photoorg import passwords
from photoorg.config import ConfigError
from photoorg.web import security


def test_the_record_verifies_the_password_it_was_made_from():
    record = passwords.hash_password("правильный пароль")
    assert passwords.verify(record, "правильный пароль")
    assert not passwords.verify(record, "правильный пароль ")
    assert not passwords.verify(record, "")
    assert not passwords.verify(record, None)


def test_the_record_holds_no_password():
    """Очевидное утверждение, которое обязано быть проверенным: в конфигурацию
    уезжает строка, из которой пароль не читается."""
    record = passwords.hash_password("пароль-который-ищем")
    assert "пароль-который-ищем" not in record
    assert record.startswith(passwords.SCHEME + "$")


def test_two_records_of_one_password_differ():
    """Соль случайна. Иначе одинаковые пароли были бы видны как одинаковые
    строки, и вопрос «а не тот же ли это пароль, что там» решался бы взглядом."""
    first = passwords.hash_password("одинаковый")
    second = passwords.hash_password("одинаковый")
    assert first != second
    assert passwords.verify(first, "одинаковый")
    assert passwords.verify(second, "одинаковый")


def test_the_same_password_in_another_normal_form_still_matches():
    """Один и тот же пароль с разных клавиатур приезжает разными байтами."""
    composed = unicodedata.normalize("NFC", "пёстрый-паröль")
    decomposed = unicodedata.normalize("NFD", composed)
    assert composed.encode() != decomposed.encode(), "тест потерял смысл"
    record = passwords.hash_password(composed)
    assert passwords.verify(record, decomposed)


@pytest.mark.parametrize("broken", [
    "", "просто строка", "scrypt$16384$8", "sha256$1$1$1$YQ==$YQ==",
    "scrypt$нет$8$1$YQ==$YQ==", "scrypt$16384$8$1$не-base64!$YQ==",
    "scrypt$16384$8$1$YQ==$YQ==$лишнее",
])
def test_a_broken_record_is_recognised_as_broken(broken):
    assert passwords.parse(broken) is None
    assert not passwords.verify(broken, "что угодно")


# --- сессия -----------------------------------------------------------------

def test_the_cookie_is_neither_the_password_nor_the_record():
    """Значение cookie у токена — сам токен, и это допустимо: он случаен и живёт
    только в этом запуске. Пароль человек помнит и знает откуда-то ещё."""
    record = passwords.hash_password("секрет-в-браузер-не-уедет")
    session = security.Session(password_hash=record)
    assert session.token != record
    assert "секрет-в-браузер-не-уедет" not in session.token
    assert not session.ephemeral


def test_the_cookie_survives_a_restart_but_not_a_password_change():
    """Значение выводится из записи: перезапуск службы сессию не рвёт, смена
    пароля — рвёт, и это единственный способ отозвать выданные cookie."""
    record = passwords.hash_password("прежний-пароль")
    assert security.Session(password_hash=record).token \
        == security.Session(password_hash=record).token
    other = passwords.hash_password("новый-пароль")
    assert security.Session(password_hash=other).token \
        != security.Session(password_hash=record).token


def test_the_form_accepts_the_password_and_the_url_never_does():
    record = passwords.hash_password("пароль-формы")
    session = security.Session(password_hash=record)
    assert session.accepts_secret("пароль-формы")
    assert not session.accepts_secret("пароль-формы-нет")
    # Вход из адресной строки — только у одноразового токена: постоянный секрет
    # оседает в access log обратного прокси до редиректа, который его убирает.
    assert not session.matches_in_url("пароль-формы")
    assert not session.matches_in_url(session.token)


def test_a_token_session_is_unchanged_by_the_password_mode():
    session = security.Session("x" * 43)
    assert session.token == "x" * 43
    assert session.accepts_secret("x" * 43)
    assert session.password_hash is None


def test_session_parser_rejects_fields_outside_the_cookie_format():
    session = security.Session("x" * 43)
    now = 1_800_000_000
    identifier = session.issue(now)
    assert not session.matches(f"000{identifier}", now)
    assert not session.matches("é" * len(identifier), now)


def test_persistent_session_revocation_is_shared_and_does_not_change_secret(tmp_path):
    store = tmp_path / "web-sessions.sqlite3"
    first = security.Session("x" * 43, store=store)
    a = first.issue()
    b = first.issue()
    first.close()
    second = security.Session("x" * 43, store=store)
    try:
        assert second.matches(a) and second.matches(b)
        second.revoke(a)
        assert not second.matches(a) and second.matches(b)
        second.revoke(b, all_sessions=True)
        assert not second.matches(b)
        assert second.accepts_secret("x" * 43)
    finally:
        second.close()


def test_the_session_lasts_a_week_and_stays_in_the_prefix():
    session = security.Session(password_hash=passwords.hash_password("неделя"))
    cookie = session.cookie_header("/photos")
    assert f"Max-Age={7 * 24 * 3600}" in cookie
    assert "Path=/photos/;" in cookie
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie


def test_the_week_is_checked_by_the_server_and_not_only_by_the_browser():
    """`Max-Age` исполняет браузер. Скопированное значение исполняет только сервер.

    Пока cookie равнялась производной от неизменной записи пароля, она
    принималась бессрочно: и после семи суток, и после перезапуска — вопреки
    обещанной скользящей неделе (FINDINGS, 2026-08-12).
    """
    session = security.Session(password_hash=passwords.hash_password("неделя"))
    now = 1_800_000_000.0
    value = session.issue(now)

    assert session.matches(value, now)
    assert session.matches(value, now + security.SESSION_MAX_AGE - 1)
    assert not session.matches(value, now + security.SESSION_MAX_AGE + 1)
    # Перевод часов назад не продлевает сессию: метка из будущего не годится.
    assert not session.matches(value, now - 3600)


def test_a_forged_or_stale_cookie_value_is_refused():
    session = security.Session(password_hash=passwords.hash_password("неделя"))
    now = 1_800_000_000.0
    assert not session.matches(f"{int(now)}.{'0' * 64}", now)
    assert not session.matches(session.token, now), "прежний формат не принимается"
    assert not session.matches(f"{int(now)}", now)
    assert not session.matches("не-метка.подпись", now)
    # Смена пароля отзывает все выданные значения — единственный способ отзыва.
    other = security.Session(password_hash=passwords.hash_password("другой"))
    assert not other.matches(session.issue(now), now)


# --- пауза после промахов ---------------------------------------------------

def test_the_first_attempts_are_free_and_the_next_ones_wait():
    """Человек ошибается раскладкой; подбирающий не устаёт."""
    throttle = security.Throttle()
    now = 1000.0
    for _ in range(security.Throttle.FREE_ATTEMPTS):
        throttle.attempt(now)
        assert throttle.retry_after(now) == 0

    throttle.attempt(now)
    first_delay = throttle.retry_after(now)
    assert first_delay > 0
    # Пауза растёт, но не до бесконечности: часы ожидания — это отказ
    # обслуживания самому себе.
    for _ in range(20):
        throttle.attempt(now)
    assert throttle.retry_after(now) == security.Throttle.MAX_DELAY
    assert throttle.retry_after(now + security.Throttle.MAX_DELAY) == 0


def test_a_thousand_attempts_do_not_overflow_into_no_delay_at_all():
    """`min(MAX_DELAY, 2.0 ** extra)` вычисляет степень до ограничения.

    На 1029-м промахе это `OverflowError`, причём уже после того, как прежний
    запрет истёк: подбор с этого места снова шёл без паузы, а каждая попытка
    получала 500 (FINDINGS, 2026-08-12).
    """
    throttle = security.Throttle()
    now = 1000.0
    for _ in range(1100):
        throttle.attempt(now)
    assert throttle.retry_after(now) == security.Throttle.MAX_DELAY


def test_an_attempt_counts_before_it_is_checked():
    """Иначе пачка одновременных запросов проходит проверку до первой неудачи."""
    throttle = security.Throttle()
    now = 1000.0
    for _ in range(security.Throttle.FREE_ATTEMPTS + 1):
        assert throttle.retry_after(now) == 0
        throttle.attempt(now)
    assert throttle.retry_after(now) > 0


def test_a_successful_login_clears_the_count():
    throttle = security.Throttle()
    for _ in range(10):
        throttle.attempt(1000.0)
    assert throttle.retry_after(1000.0) > 0
    throttle.passed()
    assert throttle.retry_after(1000.0) == 0


# --- конфигурация -----------------------------------------------------------

def test_a_token_and_a_password_together_are_refused(archive_dir, project,
                                                     make_config):
    """Два входа в один архив закрывают его по слабейшему из них."""
    make_config(project / "config.toml", archive_dir, project,
                web={"token": "x" * 43,
                     "password_hash": passwords.hash_password("пароль")})
    with pytest.raises(ConfigError, match="заданы вместе"):
        config_mod.load(project / "config.toml", project_root=project)


def test_a_broken_record_stops_the_start_not_the_person_at_the_form(
        archive_dir, project, make_config):
    """Испорченная запись обязана обнаружиться при старте: у формы она выглядит
    как «пароль не подходит», и человек ищет ошибку в своей памяти."""
    make_config(project / "config.toml", archive_dir, project,
                web={"password_hash": "не-запись-вовсе"})
    with pytest.raises(ConfigError, match="password_hash"):
        config_mod.load(project / "config.toml", project_root=project)


def test_a_valid_record_is_loaded_as_is(archive_dir, project, make_config):
    record = passwords.hash_password("пароль-из-конфигурации")
    make_config(project / "config.toml", archive_dir, project,
                web={"password_hash": record})
    config = config_mod.load(project / "config.toml", project_root=project)
    assert config.web.password_hash == record
    assert config.web.token is None
