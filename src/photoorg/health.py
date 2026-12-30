r"""Центр здоровья архива: один экран вместо пяти разных мест.

До сих пор «в порядке ли система» собиралось из `doctor`, `backup verify`,
`jobs status`, `deps` и `errors`, причём три из пяти существовали только в
терминале. Перед необратимой операцией человек обязан был помнить весь этот
список — а помнят его ровно до первого раза, когда всё в порядке.

Модуль отвечает на тот же вопрос четырьмя группами карточек: **данные**
(целостность, копия, проверка восстановлением, предохранитель), **приватность**
(права, шифрование, офлайн, выставленность в сеть, версии реплик),
**хранилища** (свободное место и доступность) и **расчёты** (устаревшее,
ошибки, недоведённые прогоны). У каждой карточки три вещи и ни одной лишней:
серьёзность, когда это проверялось и **ровно одно** следующее действие.

Разделение проверок на «живые» и «снимок» — не оптимизация, а условие
существования страницы. Половина проверок `doctor` запускает PowerShell
(BitLocker, ACL), считает SHA-256 по 190 МБ моделей и стучится к ExifTool:
на HTTP-запросе это десятки секунд, то есть страница, которую никто не
откроет. Такие проверки берутся из снимка, оставленного последним
`photoorg doctor`, и рядом честно написано, когда он снят. Дешёвые —
свободное место, состояние предохранителя, устаревшие результаты — считаются
на месте, потому что устаревший ответ на них хуже отсутствующего.

Кнопок «починить» здесь нет по той же причине, что и на странице
зависимостей: пересчёт — это минуты и часы, очереди задач в проекте нет по
решению, а `doctor` требует прав, которых у веб-процесса нет. Карточка
печатает команду.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import backup as backup_mod
from . import db, dependencies, doctor, paths, preflight

OK = doctor.OK
WARN = doctor.WARN
FAIL = doctor.FAIL
#: Проверка не выполнялась. Отличается от `ok` намеренно: «не смотрели» и
#: «смотрели, всё хорошо» — разные состояния, и склеивать их в зелёную галочку
#: значит врать ровно в том месте, ради которого страница и сделана.
UNKNOWN = "unknown"

_RANK = {OK: 0, UNKNOWN: 1, WARN: 2, FAIL: 3}

GROUPS: tuple[tuple[str, str], ...] = (
    ("data", "Данные"),
    ("privacy", "Приватность"),
    ("storage", "Хранилища"),
    ("compute", "Расчёты"),
)

GROUP_TITLES = dict(GROUPS)

STATUS_TITLES = {OK: "в порядке", WARN: "внимание", FAIL: "отказ",
                 UNKNOWN: "не проверялось"}

#: Ключ снимка `doctor` в `app_state`. Значение — JSON с временем и проверками.
SNAPSHOT_KEY = "health-doctor-snapshot"

#: Ключ результата проверки восстановлением.
DRILL_KEY = "restore-drill"

#: Возраст, после которого проверка восстановлением перестаёт что-либо
#: подтверждать. Месяц — это срок, за который успевает смениться и схема базы,
#: и объём разметки; более старый результат говорит о другой базе.
DRILL_MAX_AGE = timedelta(days=30)

#: Возраст снимка `doctor`, после которого он показывается как несвежий.
SNAPSHOT_MAX_AGE = timedelta(days=7)


@dataclass(frozen=True)
class Card:
    """Одна карточка здоровья.

    `action` — ровно одна команда или пусто. Два действия в карточке означают,
    что вопросов на самом деле два, и её надо делить.
    """
    key: str
    group: str
    title: str
    status: str
    summary: str
    action: str = ""
    #: Когда получен ответ. `None` — проверка не выполнялась ни разу.
    checked_at: str | None = None
    #: `live` — посчитано этим запросом, `snapshot` — взято из снимка `doctor`.
    source: str = "live"
    details: dict = field(default_factory=dict)


# --- снимок doctor ----------------------------------------------------------

def save_snapshot(conn, checks: list[doctor.Check]) -> str:
    """Кладёт результат `doctor` рядом с базой. Пишет вызывающий, держащий транзакцию."""
    moment = datetime.now().isoformat(timespec="seconds")
    payload = {
        "checked_at": moment,
        "platform": os.name,
        "checks": {c.name: {"status": c.status, "message": c.message}
                   for c in checks},
    }
    db.set_state(conn, SNAPSHOT_KEY, json.dumps(payload, ensure_ascii=False))
    return moment


def load_snapshot(conn) -> dict:
    """Читает сохранённый снимок проверок."""
    raw = db.get_state(conn, SNAPSHOT_KEY)
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except ValueError:
        return {}
    if (not isinstance(payload, dict) or not isinstance(payload.get("checked_at", ""), str)
            or not isinstance(payload.get("checks"), dict)):
        return {}
    return payload


def _from_snapshot(snapshot: dict, name: str, *, key: str, group: str,
                   title: str, action: str) -> Card:
    checks = snapshot.get("checks")
    entry = checks.get(name) if isinstance(checks, dict) else None
    checked_at = snapshot.get("checked_at")
    if not isinstance(entry, dict) or not isinstance(entry.get("message", ""), str):
        return Card(key=key, group=group, title=title, status=UNKNOWN,
                    summary=f"проверка «{name}» не выполнялась — снимка нет",
                    action="photoorg doctor", source="snapshot")
    # Статус снимка сверяется со списком: `worst()` ставит незнакомое значение
    # вровень с «в порядке», и старый формат снимка или ручная правка
    # `app_state` красили страницу зелёным (FINDINGS, 2026-10-17).
    status = entry.get("status")
    if status not in (OK, WARN, FAIL):
        status = UNKNOWN
    return Card(key=key, group=group, title=title, status=status,
                summary=entry.get("message", ""),
                action=action, checked_at=checked_at, source="snapshot")


def snapshot_age_card(snapshot: dict) -> Card:
    """Отдельная карточка про сам снимок: без неё возраст ответа теряется."""
    moment = snapshot.get("checked_at")
    if not moment:
        return Card(key="snapshot", group="data", title="Снимок проверок",
                    status=UNKNOWN,
                    summary="`photoorg doctor` ни разу не сохранял результат — "
                            "половина карточек ниже пуста именно поэтому",
                    action="photoorg doctor")
    try:
        checked = datetime.fromisoformat(moment)
        age = datetime.now(tz=checked.tzinfo) - checked
    except (TypeError, ValueError):
        return Card(key="snapshot", group="data", title="Снимок проверок",
                    status=UNKNOWN, summary=f"время снимка не разбирается: {moment}",
                    action="photoorg doctor")
    days = age.days
    if age > SNAPSHOT_MAX_AGE:
        return Card(key="snapshot", group="data", title="Снимок проверок",
                    status=WARN, checked_at=moment,
                    summary=f"снят {days} сут. назад — права, шифрование и "
                            "доступность архива с тех пор могли измениться",
                    action="photoorg doctor")
    return Card(key="snapshot", group="data", title="Снимок проверок", status=OK,
                checked_at=moment,
                summary=f"снят {days} сут. назад, карточки со снимка актуальны",
                action="photoorg doctor")


# --- проверка восстановлением ------------------------------------------------

def save_drill(conn, result: dict) -> None:
    db.set_state(conn, DRILL_KEY, json.dumps(result, ensure_ascii=False))


def load_drill(conn) -> dict:
    raw = db.get_state(conn, DRILL_KEY)
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
        return {}
    if any(not isinstance(payload.get(key, ""), str) for key in ("checked_at", "backup")):
        return {}
    for key in ("problems", "notes"):
        entries = payload.get(key, [])
        if not isinstance(entries, list) or any(not isinstance(entry, str) for entry in entries):
            return {}
    return payload


def drill_card(drill: dict) -> Card:
    action = "photoorg backup drill"
    if not drill:
        return Card(key="restore-drill", group="data",
                    title="Проверка восстановлением", status=UNKNOWN,
                    summary="копию ни разу не разворачивали. `integrity_check` "
                            "на месте отвечает «файл читается», а не «из него "
                            "можно поднять рабочую базу»",
                    action=action)
    moment = drill.get("checked_at") or ""
    if not drill.get("ok"):
        problems = "; ".join(drill.get("problems") or []) or "причина не записана"
        return Card(key="restore-drill", group="data",
                    title="Проверка восстановлением", status=FAIL,
                    summary=f"последняя попытка не удалась: {problems}",
                    action=action, checked_at=moment, details=drill)
    try:
        checked = datetime.fromisoformat(moment)
        age = datetime.now(tz=checked.tzinfo) - checked
    except (TypeError, ValueError):
        # Неразбираемое время — это «неизвестно когда», а не «только что»:
        # `timedelta(0)` показывал карточку зелёной с непроверяемым временем и
        # расходился с `snapshot_age_card`, которая в том же положении честно
        # отвечает UNKNOWN (FINDINGS, 2026-08-15).
        return Card(key="restore-drill", group="data",
                    title="Проверка восстановлением", status=UNKNOWN,
                    summary=f"время проверки не разбирается: {moment}",
                    action=action, details=drill)
    rows = drill.get("rows") or 0
    name = drill.get("backup") or "копия"
    summary = (f"{Path(name).name} развёрнута и открыта, строк в media_files "
               f"{rows}, схема {drill.get('schema_version', '?')}")
    for note in drill.get("notes") or []:
        summary += f"; {note}"
    if age > DRILL_MAX_AGE:
        return Card(key="restore-drill", group="data",
                    title="Проверка восстановлением", status=WARN,
                    summary=summary + f"; проверка старше {DRILL_MAX_AGE.days} суток",
                    action=action, checked_at=moment, details=drill)
    return Card(key="restore-drill", group="data",
                title="Проверка восстановлением", status=OK, summary=summary,
                action=action, checked_at=moment, details=drill)


# --- живые проверки ----------------------------------------------------------

def backup_card(config) -> Card:
    """Возраст и проверенность последней копии — без повторного открытия файла.

    `doctor` на этом месте открывает копию и гоняет `integrity_check` по
    780 мегабайтам. Для страницы этого делать нельзя, да и незачем: результат
    проверки лежит рядом с копией файлом-спутником, и именно на него смотрит
    предохранитель.
    """
    latest = backup_mod.latest(config.backup.path, database=config.storage.database)
    action = "photoorg backup create"
    if latest is None:
        unknown = [path for path in backup_mod.existing(config.backup.path)
                   if not (backup_mod.status_of(path) or {}).get("owner")]
        if unknown:
            return Card(key="backup", group="data", title="Резервная копия",
                        status=WARN, action=action,
                        summary="Есть копии без установленной принадлежности к архиву")
        return Card(key="backup", group="data", title="Резервная копия",
                    status=FAIL,
                    summary=f"копий нет в {config.backup.path}. Разметка людей, "
                            "координаты и решения человека существуют только в "
                            "базе — из архива их не восстановить ничем",
                    action=action)
    try:
        stat = latest.stat()
    except OSError as exc:
        # Между перечислением каталога и `stat` копия могла исчезнуть или стать
        # недоступной (сетевой каталог, чужое удаление). Это отказ карточки, а не
        # пятисотая ошибка всей страницы здоровья (FINDINGS, 2026-08-15).
        return Card(key="backup", group="data", title="Резервная копия",
                    status=FAIL,
                    summary=f"копия {latest.name} числится, но недоступна: {exc}",
                    action=action)
    moment = datetime.fromtimestamp(stat.st_mtime)
    age = datetime.now() - moment
    size = f"{stat.st_size / 1024 / 1024:.1f} МБ"
    checked_at = moment.isoformat(timespec="seconds")
    if not backup_mod.is_known_good(latest):
        return Card(key="backup", group="data", title="Резервная копия",
                    status=WARN, checked_at=checked_at,
                    summary=f"{latest.name} ({size}) не имеет сохранённого "
                            "успешного результата проверки",
                    action=action)
    if age > preflight.MAX_BACKUP_AGE:
        return Card(key="backup", group="data", title="Резервная копия",
                    status=WARN, checked_at=checked_at,
                    summary=f"{latest.name} ({size}) проверена, но ей "
                            f"{age.days} сут. — корзина и запись EXIF закрыты "
                            f"копией старше {preflight.MAX_BACKUP_AGE.days} суток",
                    action=action)
    return Card(key="backup", group="data", title="Резервная копия", status=OK,
                checked_at=checked_at,
                summary=f"{latest.name} ({size}), проверена, возраст {age.days} сут.",
                action=action)


def destructive_card(config, conn) -> Card:
    found = preflight.problems(config, conn)
    if found:
        return Card(key="destructive", group="data",
                    title="Корзина и запись EXIF", status=WARN,
                    summary="закрыты: " + "; ".join(found),
                    action='photoorg accept --note "что проверено"',
                    checked_at=datetime.now().isoformat(timespec="seconds"))
    note = preflight.accepted(conn) or ""
    return Card(key="destructive", group="data", title="Корзина и запись EXIF",
                status=OK,
                summary="открыты: копия базы свежая и проверенная, приёмка "
                        f"отмечена — {note}",
                action="photoorg accept --revoke  # закрыть обратно",
                checked_at=datetime.now().isoformat(timespec="seconds"))


def offline_card(config) -> Card:
    tiles = config.map.tiles
    if not config.processing.offline:
        return Card(key="offline", group="privacy", title="Офлайн-режим",
                    status=WARN,
                    summary="выключен в конфигурации — внешние обращения не "
                            "блокируются",
                    action='[processing] offline = true в config.toml')
    if tiles == "pack":
        return Card(key="offline", group="privacy", title="Офлайн-режим", status=OK,
                    summary="включён, подложка карты берётся из локального пакета",
                    action="")
    if tiles and tiles != "none":
        return Card(key="offline", group="privacy", title="Офлайн-режим",
                    status=WARN,
                    summary=f"включён, но подложка карты `{tiles}` оставляет "
                            "единственный исходящий вызов: сервер тайлов узнаёт, "
                            "какие области просматривались",
                    action='[map] tiles = "none" в config.toml')
    return Card(key="offline", group="privacy", title="Офлайн-режим", status=OK,
                summary="включён, подложка карты выключена — исходящих вызовов нет",
                action="")


def web_card(config) -> Card:
    check = doctor.check_web_exposure(config)
    return Card(key="web", group="privacy", title="Интерфейс в сети",
                status=check.status, summary=check.message,
                action=("[web] host = \"127.0.0.1\" в config.toml"
                        if check.status != OK else ""),
                checked_at=datetime.now().isoformat(timespec="seconds"),
                details=check.details)


def space_cards(config) -> list[Card]:
    moment = datetime.now().isoformat(timespec="seconds")
    return [Card(key=f"space:{check.details.get('volume', check.name)}",
                 group="storage", title=check.name, status=check.status,
                 summary=check.message, checked_at=moment,
                 action="photoorg purge derived --deleted" if check.status != OK else "",
                 details=check.details)
            for check in doctor.check_disk_space(config)]


def cache_card(config) -> Card:
    """Доступность кэша: сетевая шара отваливается молча, а этапы — нет."""
    root = str(config.storage.cache)
    moment = datetime.now().isoformat(timespec="seconds")
    if os.path.isdir(paths.extended(root)):
        return Card(key="cache", group="storage", title="Каталог кэша", status=OK,
                    summary=f"{root} доступен", checked_at=moment)
    return Card(key="cache", group="storage", title="Каталог кэша", status=FAIL,
                summary=f"{root} недоступен: миниатюры, вырезки лиц и матрица "
                        "эмбеддингов не читаются и не пишутся",
                action="photoorg doctor", checked_at=moment)


def stale_card(conn) -> Card:
    items = dependencies.stale(conn)
    moment = datetime.now().isoformat(timespec="seconds")
    if not items:
        return Card(key="stale", group="compute", title="Устаревшие результаты",
                    status=OK, summary="все отмеченные результаты соответствуют "
                                       "своим входам", checked_at=moment)
    names = ", ".join(item.node.title for item in items)
    return Card(key="stale", group="compute", title="Устаревшие результаты",
                status=WARN, summary=f"устарело {len(items)}: {names}",
                action=items[0].node.command, checked_at=moment,
                details={"nodes": [item.node.key for item in items]})


def _count(conn, query: str) -> list | None:
    """Строки запроса либо `None` — «посмотреть не смогли».

    Пустой список здесь означал «всё в порядке», и любой отказ базы — не только
    отсутствие таблицы в старой схеме, но и блокировка, повреждение, сорванная
    миграция — превращал страницу здоровья в зелёную «отказавших заданий нет».
    То есть мониторинг молча выключался ровно тогда, когда он нужен (FINDINGS,
    2026-09-20). `None` доводится до карточки состоянием `UNKNOWN`, которое в
    этом модуле и заведено, чтобы «не смотрели» не выглядело как «хорошо».
    """
    try:
        return list(conn.execute(query))
    except sqlite3.Error:
        return None


def _unreadable(key: str, title: str) -> Card:
    return Card(key=key, group="compute", title=title, status=UNKNOWN,
                summary="запрос к базе не выполнился — состояние неизвестно. "
                        "Проверьте схему и целостность базы",
                action="photoorg doctor",
                checked_at=datetime.now().isoformat(timespec="seconds"))


def failed_card(conn) -> Card:
    rows = _count(conn, "SELECT stage, COUNT(*) AS n FROM job_results "
                        "WHERE status = 'failed' GROUP BY stage ORDER BY n DESC")
    if rows is None:
        return _unreadable("failed", "Отказавшие задания")
    moment = datetime.now().isoformat(timespec="seconds")
    if not rows:
        return Card(key="failed", group="compute", title="Отказавшие задания",
                    status=OK, summary="ни одного файла в состоянии failed",
                    checked_at=moment)
    total = sum(int(row["n"]) for row in rows)
    detail = ", ".join(f"{row['stage']} — {row['n']}" for row in rows[:4])
    return Card(key="failed", group="compute", title="Отказавшие задания",
                status=WARN, summary=f"{total} файлов не обработаны: {detail}",
                action="photoorg errors retry --transient", checked_at=moment)


def errors_card(conn) -> Card:
    rows = _count(conn, "SELECT category, transient, COUNT(*) AS n FROM file_errors "
                        "WHERE resolved_at IS NULL GROUP BY category, transient")
    if rows is None:
        return _unreadable("errors", "Открытые ошибки")
    moment = datetime.now().isoformat(timespec="seconds")
    if not rows:
        return Card(key="errors", group="compute", title="Открытые ошибки",
                    status=OK, summary="открытых ошибок файлов нет",
                    checked_at=moment)
    total = sum(int(row["n"]) for row in rows)
    permanent = sum(int(row["n"]) for row in rows if not row["transient"])
    return Card(key="errors", group="compute", title="Открытые ошибки",
                status=WARN,
                summary=f"{total} ошибок, из них постоянных {permanent} — "
                        "временные повторяются командой, постоянные требуют разбора",
                action="photoorg errors list --verbose", checked_at=moment)


def runs_card(config, conn) -> Card:
    """Прогоны, которые не досчитались. Прерванный этап — это дыра в данных.

    `running` без удерживаемого `catalog.lock` — не идущая работа, а след
    убитого процесса: возобновиться она сама не может. Поэтому карточка сперва
    спрашивает блокировку, иначе она горела бы предупреждением всё время, пока
    честно работает детекция лиц, и её перестали бы читать.
    """
    from . import locking  # noqa: PLC0415 — модуль тянет msvcrt

    rows = _count(conn, "SELECT stage, status, started_at FROM analysis_runs "
                        "WHERE status NOT IN ('completed', 'failed') "
                        "ORDER BY id DESC LIMIT 5")
    if rows is None:
        return _unreadable("runs", "Незавершённые прогоны")
    moment = datetime.now().isoformat(timespec="seconds")
    if not rows:
        return Card(key="runs", group="compute", title="Незавершённые прогоны",
                    status=OK, summary="все прогоны этапов доведены до конца",
                    checked_at=moment)
    detail = ", ".join(f"{row['stage']} ({row['status']}, {row['started_at'][:10]})"
                       for row in rows)
    if locking.is_locked(config.storage.lock_file):
        owner = locking.read_owner(config.storage.lock_file) or {}
        return Card(key="runs", group="compute", title="Незавершённые прогоны",
                    status=OK, checked_at=moment,
                    summary=f"идёт работа: {detail}. Писатель базы — "
                            f"{owner.get('purpose', 'неизвестно')} "
                            f"(pid {owner.get('pid', '?')})")
    return Card(key="runs", group="compute", title="Незавершённые прогоны",
                status=WARN,
                summary=f"{len(rows)} прогонов оборваны и никто их не держит: "
                        f"{detail}. Продолжаются той же командой, `--restart` "
                        "начинает новый",
                action="photoorg jobs status", checked_at=moment)


# --- сборка -----------------------------------------------------------------

def cards(config, conn) -> list[Card]:
    """Все карточки в порядке групп. Соединение может быть read-only."""
    snapshot = load_snapshot(conn)
    found: list[Card] = [
        snapshot_age_card(snapshot),
        backup_card(config),
        drill_card(load_drill(conn)),
        _from_snapshot(snapshot, "База данных", key="database", group="data",
                       title="Схема базы и журнал SQLite", action="photoorg doctor"),
        destructive_card(config, conn),

        _from_snapshot(snapshot, "Права на data/", key="acl", group="privacy",
                       title="Права на data/", action="photoorg doctor"),
        offline_card(config),
        web_card(config),
        _from_snapshot(snapshot, "Версионирование синхронизации", key="sync",
                       group="privacy", title="Версии на репликах",
                       action="photoorg doctor"),

        _from_snapshot(snapshot, "Архив: доступность", key="archive",
                       group="storage", title="Доступность архива",
                       action="photoorg doctor"),
    ]
    platform = snapshot.get("platform")
    if platform is None:
        old_platform = (snapshot.get("checks") or {}).get("Платформа", {})
        message = old_platform.get("message", "")
        platform = {"Windows": "nt", "Linux": "posix"}.get(message.split(",")[0], os.name)
    if platform == "nt":
        found.append(_from_snapshot(snapshot, "Шифрование тома", key="bitlocker",
                                    group="privacy", title="Шифрование тома",
                                    action="manage-bde -status"))
    found.extend(space_cards(config))
    found.append(cache_card(config))
    found.append(_from_snapshot(snapshot, "Каталог превью", key="previews",
                                group="storage", title="Каталог превью",
                                action="photoorg doctor"))
    found.extend([stale_card(conn), failed_card(conn), errors_card(conn),
                  runs_card(config, conn)])
    order = {key: index for index, (key, _) in enumerate(GROUPS)}
    return sorted(found, key=lambda card: order.get(card.group, len(order)))


def grouped(items: list[Card]) -> list[tuple[str, str, list[Card]]]:
    """Карточки по группам в порядке `GROUPS`: (ключ, название, карточки)."""
    return [(key, title, [card for card in items if card.group == key])
            for key, title in GROUPS]


def worst(items: list[Card]) -> str:
    return max((card.status for card in items), key=lambda s: _RANK.get(s, 0),
               default=OK)


def summary(items: list[Card]) -> dict[str, int]:
    counts = {OK: 0, UNKNOWN: 0, WARN: 0, FAIL: 0}
    for card in items:
        counts[card.status] = counts.get(card.status, 0) + 1
    return counts
