"""Пароль интерфейса: хэш, проверка, разбор записи.

Модуль стоит отдельно от `web/security.py` намеренно. Его знание нужно трём
слоям сразу — конфигурации (проверить, что в `[web].password_hash` вообще
запись, а не мусор), интерфейсу (сверить введённое) и CLI (создать запись), — а
`photoorg.web` тянет за собой FastAPI и uvicorn. Импорт `web` из `config`
означал бы, что любая команда, читающая конфигурацию, поднимает веб-стек.

**Хранится не пароль, а scrypt-хэш.** Разница существенна не для этого
приложения — от того, кто уже читает `config.toml` на сервере, хэш не
защищает вовсе, — а для всего остального: человек ставит сюда пароль, который
у него, скорее всего, есть где-то ещё. Открытый текст в конфигурации делает
утечку файла утечкой чужих учётных записей; хэш — нет.

scrypt, а не sha256: sha256 от короткого пароля перебирается видеокартой
миллиардами в секунду. `n = 16384, r = 8` — это 16 МБ памяти и десятки
миллисекунд на попытку (замер 2026-08-10 на debian `192.0.2.10`, пять
подряд: 55, 48, 42, 42, 42 мс), то есть перебор упирается в память и время, а
вход человека этого не замечает.
Параметры записаны в самой строке хэша: смена умолчаний не должна делать
прежние записи нечитаемыми.
"""

from __future__ import annotations

import base64
import hmac
import secrets
import unicodedata
from hashlib import scrypt

#: Метка формата. Первое поле записи, по нему же она и опознаётся.
SCHEME = "scrypt"

#: Параметры для новых записей. Прежние читаются теми, что записаны в них.
DEFAULT_N = 2 ** 14
DEFAULT_R = 8
DEFAULT_P = 1
DKLEN = 32
SALT_BYTES = 16

#: Короче этого пароль не принимается командой, которая его заводит. Предел
#: невелик намеренно: интерфейс отвечает через обратный прокси в локальной сети
#: и считает неудачные попытки (`web/security.py::Throttle`), поэтому цена
#: перебора здесь не в длине строки, а в паузе после промаха.
MIN_LENGTH = 8


def normalize(password: str) -> str:
    """NFKC — чтобы один и тот же пароль совпадал сам с собой.

    Кириллица и любые составные символы приезжают из разных клавиатур и
    браузеров в разных формах нормализации: визуально одна строка, байты
    разные, `compare_digest` отвечает «не совпало». Приводится и при создании
    записи, и при проверке — одной функцией, чтобы эти два места не разошлись.
    """
    return unicodedata.normalize("NFKC", password)


def hash_password(password: str, *, salt: bytes | None = None,
                  n: int = DEFAULT_N, r: int = DEFAULT_R,
                  p: int = DEFAULT_P) -> str:
    """Запись вида `scrypt$n$r$p$<соль>$<ключ>` для `[web].password_hash`.

    `salt` передаётся только тестами: два одинаковых пароля обязаны давать
    разные записи, и случайная соль здесь — не украшение, а единственное, что
    это обеспечивает.
    """
    salt = salt or secrets.token_bytes(SALT_BYTES)
    key = scrypt(normalize(password).encode("utf-8"), salt=salt, n=n, r=r, p=p,
                 dklen=DKLEN, maxmem=n * r * 256)
    return "$".join((SCHEME, str(n), str(r), str(p),
                     base64.b64encode(salt).decode("ascii"),
                     base64.b64encode(key).decode("ascii")))


def parse(stored: str | None) -> tuple[int, int, int, bytes, bytes] | None:
    """Разобранная запись либо `None`, если это не она.

    Отдельно от `verify`, потому что вопрос «пригодна ли запись» задаёт
    конфигурация — при старте, а не при первой попытке входа. Иначе кривой
    `password_hash` обнаруживался бы человеком у формы, которая не пускает его
    без объяснений.
    """
    if not stored:
        return None
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != SCHEME:
        return None
    try:
        n, r, p = (int(value) for value in parts[1:4])
        salt = base64.b64decode(parts[4], validate=True)
        key = base64.b64decode(parts[5], validate=True)
    except (ValueError, TypeError):
        return None
    if n < 2 or r < 1 or p < 1 or not salt or not key:
        return None
    return n, r, p, salt, key


def verify(stored: str | None, candidate: str | None) -> bool:
    """Совпадает ли введённое с записью. Сравнение — `compare_digest`."""
    parsed = parse(stored)
    if parsed is None or not candidate:
        return False
    n, r, p, salt, key = parsed
    try:
        derived = scrypt(normalize(candidate).encode("utf-8"), salt=salt, n=n, r=r,
                         p=p, dklen=len(key), maxmem=n * r * 256)
    except ValueError:
        # Параметры из записи оказались невыполнимыми на этой машине (памяти
        # под них нет). Это отказ проверки, а не «пароль не подошёл», но
        # различать их у формы входа нечем и незачем.
        return False
    return hmac.compare_digest(derived, key)
