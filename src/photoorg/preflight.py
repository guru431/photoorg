"""Предохранитель перед необратимой операцией.

Две операции проекта меняют то, что лежит в архиве: перенос файлов в корзину и
запись EXIF в оригиналы. Обе прикрыты собственными предупреждениями в
документации, и до сих пор этого было достаточно — потому что ими никто не
пользовался. Как только они появились в интерфейсе, документ перестал быть
преградой: экран предлагает кнопку, а «ручная приёмка на живом архиве ни разу не
выполнялась» написано в другом файле.

Здесь эта разница закрыта техническим отказом. Два условия проверяются до
первой записи:

* **проверенная копия базы не старше семи суток.** Копия — не формальность:
  разметка людей, координаты и решения человека существуют только в базе, и
  восстановить их из архива нельзя ничем. Возраст ограничен потому, что копия
  полугодовой давности не вернёт того, что было размечено вчера;
* **отметка о выполненной приёмке.** Приёмка — это проверка операции на
  заранее выбранных копиях, а не на живом архиве, и её результат человек
  подтверждает командой. Отметка снимается любым `restart`-подобным событием не
  автоматически: она хранится в `app_state` и живёт, пока её не отзовут.

Проверка стоит в доменных функциях, а не в командах: у обеих операций два входа
(CLI и веб), и правило, записанное в одном из них, у второго отсутствовало бы.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import backup as backup_mod
from . import db
from .review import ReviewError

#: Ключ отметки в `app_state`. Значение — строка «дата · пояснение».
ACCEPTANCE_KEY = "destructive-acceptance"

#: Предельный возраст проверенной копии. Неделя — это то, что человек ещё
#: помнит: «размечал позавчера» и «копия от прошлого месяца» — разные потери.
MAX_BACKUP_AGE = timedelta(days=7)

COMMAND_HINT = (
    "photoorg backup create — создать и проверить копию; "
    "photoorg accept --note «что проверено» — отметить выполненную приёмку "
    "(раздел 11 PLAN-dashboard.md)")


class NotReady(ReviewError):
    """Необратимая операция запрещена: не выполнено условие безопасности.

    Наследуется от `ReviewError`, потому что это отказ по правилам работы, а не
    сбой: и CLI, и веб уже показывают такие отказы человеку текстом.
    """


def accepted(conn) -> str | None:
    return db.get_state(conn, ACCEPTANCE_KEY)


def accept(conn, note: str) -> str:
    """Фиксирует выполненную приёмку. Пишет вызывающий, держащий транзакцию."""
    text = (note or "").strip()
    if not text:
        raise ReviewError("приёмка отмечается с пояснением, что именно проверено")
    value = f"{db.utcnow()} · {text}"
    db.set_state(conn, ACCEPTANCE_KEY, value)
    return value


def revoke(conn) -> None:
    conn.execute("DELETE FROM app_state WHERE key = ?", (ACCEPTANCE_KEY,))


def backup_problem(backup_dir: Path, *, database: Path | None = None,
                   now: datetime | None = None,
                   full: bool = False) -> str | None:
    """Что не так с последней копией базы. `None` — копия годится.

    Возраст берётся из `verified_at` записанной проверки, а не из `mtime` файла.
    Разница не теоретическая: `mtime` изменяем, и обычный `touch` превращал
    прошлогоднюю копию в свежую, не проверив ни байта (воспроизведение
    2026-08-09). Расхождение отметки с файлом — тоже отказ, и он назван отдельно
    от «проверки не было»: это разные состояния и разные действия человека.

    `full` читает копию целиком и сверяет её с записанным SHA-256. Так вызывает
    только предохранитель необратимой операции: размер и время изменения
    совпадают и у файла, в котором сменились байты, — воспроизведение 2026-08-09
    показало, что такая копия признавалась годной. Обзорные команды (`doctor`,
    `health`) читают дешёвые `stat`: они спрашивают «что тут вообще есть», а не
    разрешают удаление.
    """
    latest = backup_mod.latest(backup_dir, database=database)
    if latest is None:
        return f"проверенной копии базы нет в {backup_dir}"

    payload = backup_mod.status_of(latest)
    if not payload or not payload.get("ok"):
        return (f"последняя копия {latest.name} не имеет успешного результата "
                "проверки")
    if payload.get("people_sha256") and not backup_mod.companion_of(latest).is_file():
        return f"у копии {latest.name} отсутствует файл справочника людей"
    if not backup_mod.is_known_good(latest):
        return (f"копия {latest.name} изменилась после проверки: размер или "
                "время не совпадают с записанными. Отметка описывает не этот "
                "файл — создайте копию заново")
    if not payload.get("sha256"):
        return (f"у копии {latest.name} не записан SHA-256: отметка старого "
                "формата не связана с содержимым файла — создайте копию заново")
    if full and (problem := backup_mod.verified_files_problem(latest, payload)):
        return f"{latest.name}: {problem} — создайте копию заново"

    verified_at = payload.get("verified_at")
    if not verified_at:
        return (f"у копии {latest.name} не записано, когда её проверяли — "
                "возраст проверки установить нечем")
    try:
        # Старые отметки без смещения записывались в местном времени.
        checked = datetime.fromisoformat(verified_at).astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return (f"у копии {latest.name} время проверки записано неразборчиво: "
                f"{verified_at!r}")

    current = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    age = current - checked
    if age < timedelta(0):
        return f"у копии {latest.name} время проверки в будущем"
    if age > MAX_BACKUP_AGE:
        return (f"последняя проверенная копия {latest.name} старше "
                f"{MAX_BACKUP_AGE.days} суток: проверялась {age.days} сут. назад")
    return None


def problems(config, conn, *, now: datetime | None = None,
             full: bool = False) -> list[str]:
    found = []
    trouble = backup_problem(config.backup.path, database=config.storage.database,
                             now=now, full=full)
    if trouble:
        found.append(trouble)
    if not accepted(conn):
        found.append("приёмка необратимых операций не отмечена")
    return found


def guard(config, conn, *, operation: str, now: datetime | None = None) -> None:
    """Отказ, если хотя бы одно условие не выполнено.

    Копия читается целиком (`full`): вызов приходится один на пакет удаления и
    один на прогон записи EXIF, а не на файл, поэтому полное чтение копии стоит
    здесь секунды и покупает то единственное, ради чего предохранитель и стоит, —
    уверенность, что откатываться будет куда.
    """
    found = problems(config, conn, now=now, full=True)
    if found:
        raise NotReady(f"{operation} запрещена до выполнения условий: "
                       + "; ".join(found) + ". " + COMMAND_HINT)
