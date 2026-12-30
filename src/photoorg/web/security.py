r"""Защита локального интерфейса (этап 3б, требования этапа 8).

Loopback механизмом защиты не считается (раздел 2.2 плана): на машине работают
браузер и произвольные локальные программы, а страница любого сайта умеет
обращаться к `127.0.0.1`. Поэтому четыре независимых рубежа:

* **сессионный токен.** Генерируется на запуск, печатается в URL один раз и
  обменивается на cookie `HttpOnly; SameSite=Strict`. Значением cookie служит не
  сам токен, а подписанная им метка времени выдачи: срок сессии проверяет
  сервер, а не только браузер. Запрос без валидной сессии получает 401 и ни
  байта данных;
* **проверка `Host`.** Допускаются только `127.0.0.1`, `localhost`, `[::1]` и
  адрес, на который сервер привязан, — с тем самым портом. Это единственная
  защита от DNS rebinding: имя, которое сначала указывает на сервер атакующего,
  а потом на `127.0.0.1`, обходит и политику одного источника, и cookie
  `SameSite`, но заголовок `Host` при этом остаётся чужим. Привязка к
  LAN-адресу рубеж не снимает: в список попадает **числовой адрес сокета**, а
  не имя, тогда как рибиндингу нужно именно имя — числовой `Host` подделать
  нечем, он обязан совпасть с тем, что слушает сокет;
* **CSRF-токен**, привязанный к сессии, плюс проверка `Origin`/`Sec-Fetch-Site`
  для всех небезопасных методов;
* **только POST меняет состояние.** Если бы менял GET, то `<img src>` на
  постороннем сайте молча правил бы даты в чужой базе.

Сравнение токенов — `hmac.compare_digest`: обычное `==` завершается на первом
несовпавшем байте и по времени ответа выдаёт токен побайтно.
"""

from __future__ import annotations

import hmac
import os
import re
import secrets
import sqlite3
import threading
import time
from hashlib import sha256
from http.cookies import SimpleCookie
from math import ceil
from pathlib import Path

from .. import passwords

SESSION_COOKIE = "photoorg_session"
CSRF_FIELD = "csrf"
#: Поле формы входа. Постоянный токен обменивается на сессию телом запроса:
#: `?token=…` проходит через обычный access log обратного прокси **до**
#: редиректа, который его убирает, и оседает там навсегда. Паролю это поле
#: служит тем же и по той же причине — имя оставлено одно, чтобы у формы не
#: появилось двух путей отправки секрета.
TOKEN_FIELD = "token"

#: Сколько живёт сессия. Продлевается на каждом запросе (`app.gate`), поэтому
#: срок отсчитывается от последнего захода, а не от входа: пока интерфейсом
#: пользуются, пароль не спрашивают вовсе. Прежние сутки означали ежедневный
#: поход за токеном в конфигурацию на сервере — решение владельца 2026-08-10.
SESSION_MAX_AGE = 7 * 24 * 3600
SESSION_ABSOLUTE_AGE = 30 * 24 * 3600
SESSION_ID = re.compile(r"[A-Za-z0-9_-]{43}")

ALLOWED_HOSTS = ("127.0.0.1", "localhost", "[::1]")
LOOPBACK_ADDRESSES = ("127.0.0.1", "::1", "localhost")

SAFE_METHODS = ("GET", "HEAD")

# Заголовки на каждый ответ. Интерфейс отдаёт личные фотографии и координаты:
# ни кэш, ни referer наружу, ни встраивание в чужую страницу тут не нужны.
#
# `Referrer-Policy: same-origin`, а не `no-referrer`, и это исправление, а не
# послабление. Firefox привязывает заголовок `Origin` к referrer-политике
# (Mozilla bug 1504085), поэтому при `no-referrer` он слал `Origin: null` на
# любой отправке формы — а `null` мы отвергаем и обязаны отвергать, его же
# присылает песочница в чужой странице. Выходило, что интерфейс своим
# собственным заголовком запрещал запись из своего же браузера. При
# `same-origin` наружу по-прежнему не уходит ничего: referer виден только этому
# серверу, который путь и так знает.
#
# `script-src 'self'` вместо прежнего `'none'` — осознанное послабление этапа 3:
# карте нужен Leaflet, и обойтись без единой строки JavaScript она не может.
# Ослаблено ровно на одно значение и ни на одно больше: `'unsafe-inline'` и
# `'unsafe-eval'` не появляются, сторонних хостов нет, а вместе с `nosniff`
# исполнимым остаётся только то, что отдал белый список `ALLOWED_STATIC`.
# `img-src` при этом не трогается: тайлы карты идут через своё приложение, и
# адреса OSM в политике нет — см. `geo/tiles.py`.
SECURITY_HEADERS = (
    ("Cache-Control", "no-store"),
    ("Referrer-Policy", "same-origin"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Content-Security-Policy",
     "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
     "script-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
)


class Session:
    """Сессия на запуск `serve`.

    Секрет бывает трёх родов, и это различие определяет, где его вообще можно
    произносить. Сгенерированный здесь токен (`ephemeral`) живёт до остановки
    команды и печатается в адресе: он одноразовый, и его попадание в историю
    браузера ничем не грозит после перезапуска.

    Постоянный токен (`[web].token`) — противоположность: он переживает
    перезапуски, и адрес с ним оседает навсегда. За обратным прокси полный
    query проходит через access log Apache **до** редиректа, который его
    убирает, поэтому постоянный токен принимается только телом POST-формы. Пока
    проверка была общей, форма существовала, а query-вход работал рядом с ней —
    то есть исправление не давало обещанного режима (воспроизведение
    2026-08-09).

    Пароль (`[web].password_hash`) — то же самое место входа для человека, но с
    одним обязательным отличием: **значение cookie не может быть самим
    секретом**. Пароль человек помнит и, скорее всего, знает откуда-то ещё, а
    cookie ходит по http в локальной сети и лежит в браузере. Поэтому в
    парольном режиме внутренний токен сессии — производное
    `HMAC(хэш, "session")`: оно устойчиво между перезапусками (выкат не
    выбрасывает из интерфейса), а пароль из него не восстановить, не сломав
    scrypt.

    Cookie содержит случайный идентификатор. В хранилище записывается его
    производное значение, привязанное к текущей конфигурации входа.
    """

    def __init__(self, token: str | None = None, *,
                 password_hash: str | None = None, store: Path | None = None) -> None:
        self.password_hash = password_hash
        self.ephemeral = not token and not password_hash
        if password_hash:
            self.token = hmac.new(password_hash.encode(), b"session",
                                  sha256).hexdigest()
        else:
            self.token = token or secrets.token_urlsafe(32)
        self.csrf = hmac.new(self.token.encode(), b"csrf", sha256).hexdigest()
        self.lock = threading.Lock()
        self.scope = hmac.new(self.token.encode(), b"web-session-scope", sha256).hexdigest()
        if self.ephemeral:
            store = None
        if store is not None:
            store.parent.mkdir(parents=True, exist_ok=True)
            try:
                descriptor = os.open(store, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(descriptor)
        self.store = sqlite3.connect(store or ":memory:", check_same_thread=False,
                                     isolation_level=None, timeout=1.0)
        self.store.execute(
            "CREATE TABLE IF NOT EXISTS web_sessions ("
            "id TEXT PRIMARY KEY, scope TEXT NOT NULL, created INTEGER NOT NULL, "
            "last_seen INTEGER NOT NULL) WITHOUT ROWID")

    def close(self) -> None:
        with self.lock:
            self.store.close()

    def _same_token(self, candidate: str | None) -> bool:
        return isinstance(candidate, str) and hmac.compare_digest(
            self.token.encode(), candidate.encode())

    def issue(self, now: float | None = None) -> str:
        """Создаёт независимую сессию браузера."""
        stamp = int(now if now is not None else time.time())
        identifier = secrets.token_urlsafe(32)
        with self.lock:
            self.store.execute("DELETE FROM web_sessions WHERE "
                               "last_seen < ? OR created < ?",
                               (stamp - SESSION_MAX_AGE, stamp - SESSION_ABSOLUTE_AGE))
            self.store.execute("INSERT INTO web_sessions VALUES (?,?,?,?)",
                               (self._key(identifier), self.scope, stamp, stamp))
        return identifier

    def _key(self, identifier: str) -> str:
        return hmac.new(self.token.encode(), identifier.encode(), sha256).hexdigest()

    def matches(self, candidate: str | None, now: float | None = None,
                *, touch: bool = False) -> bool:
        if not candidate or SESSION_ID.fullmatch(candidate) is None:
            return False
        stamp = int(now if now is not None else time.time())
        key = self._key(candidate)
        with self.lock:
            row = self.store.execute("SELECT created, last_seen FROM web_sessions "
                                     "WHERE id=? AND scope=?", (key, self.scope)).fetchone()
            if row is None:
                return False
            created, seen = row
            if not (-60 <= stamp - seen <= SESSION_MAX_AGE
                    and -60 <= stamp - created <= SESSION_ABSOLUTE_AGE):
                return False
            if touch and stamp - seen >= 60:
                updated = self.store.execute("UPDATE web_sessions SET last_seen=? "
                                             "WHERE id=? AND last_seen<?", (stamp, key, stamp))
                if updated.rowcount == 0:
                    return self.store.execute("SELECT 1 FROM web_sessions WHERE id=?",
                                              (key,)).fetchone() is not None
            return True

    def revoke(self, identifier: str, *, all_sessions: bool = False) -> None:
        with self.lock:
            if all_sessions:
                self.store.execute("DELETE FROM web_sessions WHERE scope=?", (self.scope,))
            else:
                self.store.execute("DELETE FROM web_sessions WHERE id=?", (self._key(identifier),))

    def accepts_secret(self, candidate: str | None) -> bool:
        """Годится ли введённое в форму входа.

        В парольном режиме это scrypt-проверка, иначе — сравнение с токеном.
        Вызов один на оба режима намеренно: развилка «а какой у нас режим»
        рядом с формой входа — то самое место, где однажды окажется ветка,
        пускающая без проверки.
        """
        if self.password_hash:
            return passwords.verify(self.password_hash, candidate)
        return self._same_token(candidate)

    def matches_in_url(self, candidate: str | None) -> bool:
        """Годится ли этот токен для входа из адресной строки.

        Отдельно от `matches`: у постоянного токена ответ «нет» независимо от
        того, верен ли он, — цена его утечки в журнал не сравнима с удобством.
        """
        return self.ephemeral and self._same_token(candidate)

    def csrf_ok(self, candidate: str | None) -> bool:
        return isinstance(candidate, str) and hmac.compare_digest(
            self.csrf.encode(), candidate.encode())

    def sign_preview(self, snapshot: bytes) -> str:
        return hmac.new(self.token.encode(), b"preview\0" + snapshot, sha256).hexdigest()

    def preview_ok(self, signature: str, snapshot: bytes) -> bool:
        return hmac.compare_digest(self.sign_preview(snapshot).encode(), signature.encode())

    def cookie_header(self, root_path: str = "", *, secure: bool = False,
                      identifier: str | None = None, clear: bool = False) -> str:
        """Заголовок установки сессии, ограниченный префиксом монтирования.

        `Path` — не украшение. Под префиксом интерфейс делит origin с соседями
        (так жил сервер до 2026-10-21: `/photos/` рядом с `/zabbix`, `/pac` и
        adblock-заглушкой), и при `Path=/` браузер отправлял сессионный токен
        архива их backend'ам тоже. `SameSite=Strict` тут не помогает вовсе: он
        разделяет сайты, а не пути одного сайта. На своём имени
        (`photos.example.org`) префикса нет, и `Path=/` верен.

        За Unix-сокетом браузер работает по HTTPS. Прямой запуск по HTTP
        сохраняет доступ на локальном компьютере.
        """
        prefix = "/" + (root_path or "").strip("/")
        if prefix != "/":
            prefix += "/"
        value = "" if clear else (identifier or self.issue())
        max_age = 0 if clear else SESSION_MAX_AGE
        return (f"{SESSION_COOKIE}={value}; Path={prefix}; HttpOnly; "
                f"SameSite=Strict; Max-Age={max_age}"
                + ("; Secure" if secure else ""))


class Throttle:
    """Пауза после неудачных попыток входа — плата за то, что секрет короткий.

    Токену на 43 случайных символа перебор не грозит вовсе, и счётчика при нём
    не было. Пароль человек помнит, то есть он короткий по определению, а
    интерфейс отвечает в локальной сети, куда squid на 43131 пускает без
    пароля: без паузы восьмизначный пароль подбирается за вечер. Со счётчиком —
    не быстрее одной попытки в тридцать секунд, и это тот же порядок защиты,
    что даёт сам scrypt, но против клиента, который не устал.

    Счётчик один на приложение, а не на клиента. Различать клиентов пришлось бы
    по `X-Forwarded-For`, то есть по заголовку, которому верить нельзя ровно в
    том случае, ради которого он и понадобился. Цена общего счётчика названа
    прямо: сосед по сети, перебирающий пароль, заставляет владельца ждать до
    тридцати секунд перед входом. Это неудобство; перебор — это архив.
    """

    #: Столько промахов прощается без паузы: человек ошибается раскладкой.
    FREE_ATTEMPTS = 5
    #: Потолок паузы. Дальше расти незачем — цель достигнута уже здесь, а часы
    #: ожидания превращают неудачный ввод в отказ обслуживания самому себе.
    MAX_DELAY = 30.0
    #: Потолок показателя степени. Ограничивается сам показатель, а не результат:
    #: `min(MAX_DELAY, 2.0 ** extra)` сперва вычисляет неограниченную степень, и
    #: на 1029-м промахе `2.0 ** 1024` роняет проверку `OverflowError`. Падала она
    #: уже после того, как прежний запрет истёк, — то есть подбор с этого места
    #: снова шёл без паузы, а каждая попытка получала 500 (FINDINGS, 2026-08-12).
    #: Шестнадцать выбраны с запасом от переполнения; реальная пауза ограничена
    #: MAX_DELAY и достигает 30 секунд на десятом промахе (extra = 5).
    MAX_EXPONENT = 16

    def __init__(self) -> None:
        self.failures = 0
        self.blocked_until = 0.0

    def retry_after(self, now: float) -> int:
        """Сколько секунд ждать. Ноль — можно пробовать."""
        return max(0, ceil(self.blocked_until - now))

    def attempt(self, now: float) -> None:
        """Засчитывает попытку — **до** того, как она проверена.

        Порядок именно такой, потому что проверка стоит дорого (scrypt), а тело
        запроса ещё нужно разобрать: пока попытка засчитывалась только после
        неудачи, сколько угодно запросов успевали пройти `retry_after` до
        первого увеличения счётчика, и пауза не мешала подбору пачками
        (FINDINGS, 2026-08-12). Успешный вход счёт обнуляет, поэтому владельцу
        это ничего не стоит.
        """
        self.failures += 1
        extra = self.failures - self.FREE_ATTEMPTS
        if extra > 0:
            self.blocked_until = now + min(self.MAX_DELAY,
                                           2.0 ** min(extra, self.MAX_EXPONENT))


    def passed(self) -> None:
        """Успешный вход обнуляет счёт: пауза наказывает подбор, а не память."""
        self.failures = 0
        self.blocked_until = 0.0


def cookie_token(header: str | None) -> str | None:
    if not header:
        return None
    jar = SimpleCookie()
    try:
        jar.load(header)
    except Exception:  # noqa: BLE001 — битую cookie считаем отсутствующей
        return None
    morsel = jar.get(SESSION_COOKIE)
    return morsel.value if morsel else None


def host_allowed(header: str | None, port: int | None,
                 extra: tuple[str, ...] = ()) -> bool:
    """Проверка `Host`: имя и порт, а не «содержит 127.0.0.1».

    `extra` — адрес, на который сервер привязан, когда это не loopback, либо —
    за обратным прокси — список имён из `[web].allowed_hosts`. Разрешать `Host`,
    по которому сокет не слушает, незачем.

    `port is None` означает работу за обратным прокси на unix-сокете: порта у
    сокета нет, и сравнивать номер не с чем. Рубеж при этом остаётся именем:
    DNS rebinding подделывает имя, а не адрес, и чужое имя сюда не пройдёт. То,
    что при этом принимается любой номер порта в заголовке, дырой не является —
    до сокета браузер не дотягивается вовсе, а имя уже проверено.
    """
    if not header:
        return False
    value = header.strip()
    if value.startswith("["):                      # [::1]:8765
        host, closed, tail = value.partition("]")
        if not closed or (tail and not tail.startswith(":")):
            return False
        host, separator, given_port = host + "]", tail[:1], tail[1:]
    else:
        host, separator, given_port = value.partition(":")
    if separator and (not given_port.isascii() or not given_port.isdecimal()
                      or len(given_port) > 5 or int(given_port) > 65535):
        return False
    if host.lower() not in ALLOWED_HOSTS + extra:
        return False
    if port is None:
        return True
    return given_port == str(port) or (not given_port and port in (80, 443))


def origin_allowed(origin: str | None, port: int | None,
                   extra: tuple[str, ...] = (), *, host: str | None = None) -> bool:
    """Тот ли это origin. Пустой и `null` — не тот."""
    if not origin or origin == "null":
        return False
    scheme = "https://" if port is None else "http://"
    if not origin.startswith(scheme):
        return False
    authority = origin[len(scheme):].lower()
    if not host_allowed(authority, port, extra) or not host:
        return False
    default_port = ":443" if port is None else ":80"
    return authority.removesuffix(default_port) == host.strip().lower().removesuffix(
        default_port)


def same_origin_request(origin: str | None, fetch_site: str | None,
                        port: int | None, extra: tuple[str, ...] = (), *,
                        host: str | None = None) -> bool:
    """Небезопасный запрос пришёл со страницы этого же сервера.

    Заголовок `Origin` шлют не все браузеры и не во всех случаях; там, где его
    нет, решает `Sec-Fetch-Site`. Если нет ни того ни другого, запрос
    отклоняется: fail-closed, потому что цена ошибки — чужая страница, молча
    правящая базу.
    """
    if origin:
        return origin_allowed(origin, port, extra, host=host)
    return (fetch_site or "").strip().lower() in ("same-origin", "none")


def is_loopback(host: str) -> bool:
    return host.strip().lower() in LOOPBACK_ADDRESSES
