"""Категории ошибок и их классификация на временные и постоянные.

Различие критично: сетевая ошибка, записанная как постоянная, превращает обрыв
SMB-сессии в массовый брак — тысячи файлов получают `corrupt`, а run завершается
«успешно» (раздел 10 плана).
"""

from __future__ import annotations

import errno as _errno
from dataclasses import dataclass

ACCESS = "access"
DISAPPEARED = "disappeared"
CORRUPT = "corrupt"
UNSUPPORTED = "unsupported"
METADATA_ERROR = "metadata-error"
METADATA_TIMEOUT = "metadata-timeout"
CHANGED_DURING_READ = "changed-during-read"
DECODE_MEMORY = "decode-memory"
DECODE_TIMEOUT = "decode-timeout"
GEO_INVALID = "geo-invalid"
CROP_MISSING = "crop-missing"
#: Два файла архива различаются только регистром имени. Ключ строки каталога
#: (`rel_path_key`) регистр не различает, и второй такой файл занял бы строку
#: первого: чужие метаданные, чужие эмбеддинги и подтверждения лиц на другой
#: фотографии. На файловой системе, где регистр не значим, такой пары не бывает
#: вовсе — категория появляется только на чувствительной к регистру.
CASE_COLLISION = "case-collision"

# Признак transient задаётся категорией, а не догадкой на месте.
TRANSIENT_BY_CATEGORY = {
    ACCESS: False,              # уточняется по коду Windows, см. classify()
    DISAPPEARED: False,
    CORRUPT: False,
    UNSUPPORTED: False,
    METADATA_ERROR: False,
    METADATA_TIMEOUT: True,
    CHANGED_DURING_READ: True,
    # Кадр не влезает в бюджет памяти воркера — это свойство файла, повтор его
    # не изменит. Бюджет времени, наоборот, съедается сетью: файл вернётся.
    DECODE_MEMORY: False,
    DECODE_TIMEOUT: True,
    # Координата вне диапазона или нулевая — свойство содержимого файла:
    # повтор чтения даст то же самое.
    GEO_INVALID: False,
    # Вырезка лица не получилась: вырожденная рамка или отказ кодировщика.
    # Временная: повтор на тех же файлах даёт нормальные вырезки, и держать
    # такое лицо в постоянных ошибках — значит навсегда исключить его из
    # повторных попыток из-за сбоя, причина которого не установлена.
    CROP_MISSING: True,
    # Свойство самого архива: пока один из двух файлов не переименуют, повтор
    # даст ровно то же самое.
    CASE_COLLISION: False,
}

# Коды Windows, означающие проблему сети или занятости ресурса, а не
# повреждение файла. Раздел 10 плана перечисляет их явно.
NETWORK_ERROR_CODES = frozenset({
    51,    # ERROR_REM_NOT_LIST — сеть недоступна
    53,    # ERROR_BAD_NETPATH
    59,    # ERROR_UNEXP_NET_ERR
    64,    # ERROR_NETNAME_DELETED — сессия оборвана
    65,    # ERROR_NETWORK_ACCESS_DENIED
    67,    # ERROR_BAD_NET_NAME
    121,   # ERROR_SEM_TIMEOUT
    1231,  # ERROR_NETWORK_UNREACHABLE
    1236,  # ERROR_CONNECTION_ABORTED
    1450,  # ERROR_NO_SYSTEM_RESOURCES
})

BUSY_ERROR_CODES = frozenset({
    32,    # ERROR_SHARING_VIOLATION — файл занят синхронизатором
    33,    # ERROR_LOCK_VIOLATION
})

NOT_FOUND_CODES = frozenset({2, 3})   # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
ACCESS_DENIED_CODES = frozenset({5, 1326})

# То же самое для POSIX, отдельной таблицей. Объединять её с windows-кодами
# нельзя: пространства номеров пересекаются и означают разное (5 — на Windows
# «отказано в доступе», на Linux EIO; 32 — «файл занят» и EPIPE), так что общий
# список превратил бы постоянный отказ в доступе во «временную сетевую ошибку».
# Рабочий контур с 2026-08-08 — debian с архивом по CIFS, где обрыв сессии
# приходит с errno и вовсе без winerror: раздел 10 плана на этой платформе не
# выполнялся, повтор `--transient` такие файлы не подбирал (FINDINGS, 2026-09-20).
POSIX_NETWORK_ERRNOS = frozenset({
    _errno.ETIMEDOUT,      # ответа от сервера нет
    _errno.ECONNRESET,     # сессия оборвана
    _errno.ECONNABORTED,
    _errno.EPIPE,
    _errno.ENOTCONN,
    _errno.EHOSTUNREACH,
    _errno.EHOSTDOWN,
    _errno.ENETUNREACH,
    _errno.ENETDOWN,
    _errno.ENETRESET,
    _errno.ESTALE,         # монтирование пересоздано под открытым дескриптором
    _errno.ENOMEM,         # ядру не хватило памяти под запрос к сети
    # EIO — обычный способ, которым ядро сообщает о развалившемся CIFS-чтении.
    # Оно же приходит и с настоящего сбойного носителя, но ошибка в эту сторону
    # стоит повтора, а в обратную — массового `corrupt` на живых файлах.
    _errno.EIO,
})

POSIX_BUSY_ERRNOS = frozenset({
    _errno.EAGAIN,         # = EWOULDBLOCK
    _errno.EWOULDBLOCK,
    _errno.EBUSY,
    _errno.ETXTBSY,
})


@dataclass(frozen=True)
class Classified:
    category: str
    transient: bool
    os_error_code: int | None
    message: str
    #: Ошибка означает именно потерю связи с архивом, а не свойство файла.
    #: Признак вычисляется здесь, где ещё видно, из какого пространства номеров
    #: пришёл код; по одному `os_error_code` платформу уже не восстановить.
    network: bool = False


def _codes(exc: BaseException) -> tuple[int | None, bool, bool, bool, bool]:
    """Код ошибки и разбор по таблице той платформы, где она возникла."""
    win = getattr(exc, "winerror", None)
    if win is not None:
        return (win, win in NETWORK_ERROR_CODES, win in BUSY_ERROR_CODES,
                win in NOT_FOUND_CODES, win in ACCESS_DENIED_CODES)
    code = getattr(exc, "errno", None)
    # «Нет файла» и «отказано в доступе» на POSIX приходят готовыми подклассами
    # OSError, и проверяются ниже через isinstance — своей таблицы им не нужно.
    return (code, code in POSIX_NETWORK_ERRNOS, code in POSIX_BUSY_ERRNOS,
            False, False)


def is_network_error(exc: BaseException) -> bool:
    return _codes(exc)[1]


def classify(exc: BaseException, *, stage: str = "scan") -> Classified:
    """Ошибка ввода-вывода → категория и признак transient."""
    code, network, busy, missing, denied = _codes(exc)
    message = f"{type(exc).__name__}: {exc}"

    if network:
        return Classified(ACCESS, True, code, message, network=True)
    if busy:
        return Classified(ACCESS, True, code, message)
    if missing or isinstance(exc, FileNotFoundError):
        return Classified(DISAPPEARED, False, code, message)
    if denied or isinstance(exc, PermissionError):
        return Classified(ACCESS, False, code, message)
    if isinstance(exc, TimeoutError):
        return Classified(METADATA_TIMEOUT, True, code, message)
    if isinstance(exc, OSError):
        return Classified(ACCESS, False, code, message)
    return Classified(METADATA_ERROR, False, code, message)


def is_transient(category: str, os_error_code: int | None = None) -> bool:
    if os_error_code in NETWORK_ERROR_CODES or os_error_code in BUSY_ERROR_CODES:
        return True
    return TRANSIENT_BY_CATEGORY.get(category, False)
