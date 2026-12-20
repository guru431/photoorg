r"""Копии между архивами (раздел 12.4 плана дашборда).

Вопрос, ради которого модуль существует, звучит одинаково в двух сценариях:
«этот файл у меня уже есть?». Для принесённой флешки это главный вопрос вообще,
для двух постоянных архивов — способ не импортировать одно событие дважды.

Основание сравнения одно — **содержимое**: полная сумма и размер. Не имя, не
дата, не перцептивный хеш. Перцептивная близость отвечает на другой вопрос
(«похожи ли кадры»), и путать её с «это тот же файл» здесь нельзя: соседний кадр
съёмки похож на предыдущий сильнее, чем пересохранённая копия на оригинал.

Индекс не хранится. Раздел 5.1 плана требует глобального индекса `content_hash`
и размера, и он здесь есть — но как выборка по базам архивов в момент вопроса, а
не как четвёртая копия тех же данных. Сорок семь тысяч строк читаются за
десятки миллисекунд, а сохранённый индекс пришлось бы поддерживать в
согласованности с каждым `scan`, `trash send` и `scratch close`.

Модуль только читает — и базы, и ничего больше. Он ничего не сливает и не
удаляет: экран показывает происхождение каждой версии, решение остаётся за
человеком.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import db


@dataclass
class Occurrence:
    archive_id: str
    archive_title: str
    media_id: int
    rel_path: str
    state: str
    size: int


@dataclass
class CopyGroup:
    content_hash: str
    size: int
    places: list = field(default_factory=list)

    @property
    def archives(self) -> list[str]:
        return sorted({place.archive_id for place in self.places})

    @property
    def wasted(self) -> int:
        """Сколько занимают лишние экземпляры — если оставить один."""
        living = sum(place.state == "indexed" for place in self.places)
        return self.size * max(0, living - 1)


HASH_QUERY = """
SELECT id, rel_path, content_hash, size, state
FROM media_files
WHERE content_hash IS NOT NULL AND content_hash_algo = 'sha256'
  AND state IN ('indexed', 'deleted')
"""


class ArchiveUnreadable(Exception):
    """Индекс архива прочитать не удалось — и ответ без него был бы неверным."""


def _read(entry, project_root, query: str = HASH_QUERY) -> list[dict]:
    """Строки одного архива. Любая причина, по которой их нет, — исключение.

    Что с ним делать, решает вызывающий: списку копий недоступный архив не
    помеха, а сравнению он меняет сам ответ.
    """
    config = entry.load(project_root)
    if not config.storage.database.is_file():
        raise FileNotFoundError(f"индекса нет: {config.storage.database}")
    conn = db.connect(config.storage.database, read_only=True)
    try:
        return [dict(row) for row in conn.execute(query)]
    finally:
        conn.close()


def _rows_of(entry, project_root) -> list[dict]:
    """Строки одного архива. Недоступный архив пропускается, а не роняет ответ."""
    # Под одним правилом и загрузка конфигурации, и подключение, и запрос.
    # Испорченный файл SQLite открывает лениво, и отказ приходит на запросе; а
    # файл, который есть, но не открывается (отказ доступа, монопольно занят
    # другим процессом), отвечает `unable to open database file` уже при
    # подключении (FINDINGS, 2026-10-10).
    try:
        return _read(entry, project_root)
    except Exception:  # noqa: BLE001 — чужая шара может быть отключена
        return []


def groups(workspace, *, limit: int = 200, include: tuple[str, ...] | None = None
           ) -> list[CopyGroup]:
    """Содержимое, встречающееся в нескольких архивах. Внутриархивные копии не
    считаются: для них есть `dups scan` и страница групп копий."""
    chosen = [entry for entry in workspace.archives
              if include is None or entry.id in include]
    by_hash: dict[tuple[str, int], CopyGroup] = {}
    seen_archives: dict[tuple[str, int], set[str]] = {}

    for entry in chosen:
        for row in _rows_of(entry, workspace.root):
            key = (row["content_hash"], int(row["size"] or 0))
            group = by_hash.setdefault(key, CopyGroup(content_hash=key[0],
                                                      size=key[1]))
            group.places.append(Occurrence(
                archive_id=entry.id, archive_title=entry.title,
                media_id=row["id"], rel_path=row["rel_path"],
                state=row["state"], size=int(row["size"] or 0)))
            seen_archives.setdefault(key, set()).add(entry.id)

    found = [group for key, group in by_hash.items()
             if len(seen_archives[key]) > 1]
    found.sort(key=lambda group: (-group.wasted, group.content_hash))
    return found[:limit]


def shared_with_others(conn, workspace, archive_id: str) -> list[int]:
    """`media_id` этого архива, содержимое которых есть и в другом архиве.

    Нужно там, где разделение множества обязано считаться по всему рабочему
    пространству, а не по одной базе (раздел 5.1 плана): справочник людей и
    прототипы общие, поэтому кадр, лежащий в двух архивах, соединяет их
    разбиения. Текущий архив читается по уже открытому соединению — вызывающий
    держит на него запись, и второе подключение к той же базе тут ни к чему.

    Соседний архив, который не прочитался, — отказ (`ArchiveUnreadable`), как в
    `compare`, а не пропуск, как в `groups`. Ответ здесь — предохранитель
    необратимой заморозки проверочной выборки: «не смогли прочитать» выдавалось
    за «общих кадров нет», и манифест фиксировался с утечкой (ревью 2026-10-26).
    """
    # При одном архиве пересечения нет по определению; при нескольких отсутствие
    # суммы означает «не проверено», а не доказанное отсутствие копии.
    if len(workspace.archives) < 2:
        return []
    coverage_query = ("SELECT id, content_hash, content_hash_algo, size FROM media_files "
                      "WHERE state IN ('indexed', 'deleted')")

    def checked(rows, name):
        missing = sum(not row["content_hash"] or row["content_hash_algo"] != "sha256"
                      for row in rows)
        if missing:
            raise ArchiveUnreadable(
                f"архив «{name}»: без полной SHA-256 осталось {missing} кадров. "
                "Пересечение не проверено; выполните dups scan --near для каждого "
                "архива и повторите проверку.")
        return rows

    local = checked([dict(row) for row in conn.execute(coverage_query)], archive_id)
    foreign: set[tuple[str, int]] = set()
    for entry in workspace.archives:
        if entry.id == archive_id:
            continue
        try:
            rows = checked(_read(entry, workspace.root, coverage_query), entry.id)
        except Exception as exc:  # noqa: BLE001 — причина любая, вывод один
            raise ArchiveUnreadable(
                f"архив «{entry.id}» прочитать не удалось ({exc}): без его индекса "
                "нельзя сказать, нет ли у этого архива общих с ним кадров. "
                f"Проверьте архив: photoorg --archive {entry.id} doctor"
            ) from exc
        for row in rows:
            foreign.add((row["content_hash"], int(row["size"] or 0)))
    if not foreign:
        return []
    return sorted(int(row["id"]) for row in local
                  if (row["content_hash"], int(row["size"] or 0)) in foreign)


@dataclass
class Comparison:
    source: str
    target: str
    files: int = 0
    known: int = 0
    unknown: int = 0
    bytes_known: int = 0
    bytes_unknown: int = 0
    without_hash: int = 0
    samples: list = field(default_factory=list)

    @property
    def share(self) -> float:
        return self.known / self.files if self.files else 0.0


def compare(workspace, source_id: str, target_id: str, *,
            samples: int = 20) -> Comparison:
    """Сколько файлов одного архива уже есть в другом.

    Файлы без полной суммы считаются отдельно и в «уже есть» не попадают:
    «нечем проверить» — это не «нового нет», и складывать их вместе значило бы
    сообщать человеку уверенность, которой нет.

    По той же причине целевой архив, который не прочитался, — отказ
    (`ArchiveUnreadable`), а не пустое множество: с ним каждый файл источника
    становился «новым», то есть «не смогли прочитать» выдавалось за «в архиве
    этого нет». Списку копий (`groups`) пропуск уместен, здесь по ответу решают,
    что забирать с чужого носителя. Источник читается под тем же правилом: его
    отсутствующий индекс выходил сырым `OperationalError`, а не отказом.
    """
    source = workspace.entry(source_id)
    target = workspace.entry(target_id)
    result = Comparison(source=source.id, target=target.id)

    def required(entry, query: str) -> list[dict]:
        try:
            return _read(entry, workspace.root, query)
        except Exception as exc:  # noqa: BLE001 — причина любая, вывод один
            raise ArchiveUnreadable(
                f"архив «{entry.id}» прочитать не удалось ({exc}), сравнение "
                "не выполнено: без его индекса ответ «новое / уже есть» был бы "
                f"неверным. Проверьте архив: photoorg --archive {entry.id} doctor"
            ) from exc

    known = {(row["content_hash"], int(row["size"] or 0))
             for row in required(target, HASH_QUERY)}

    for row in required(
            source,
            "SELECT id, rel_path, size, content_hash, content_hash_algo "
            "FROM media_files WHERE state = 'indexed'"):
        result.files += 1
        size = int(row["size"] or 0)
        if not row["content_hash"] or row["content_hash_algo"] != "sha256":
            result.without_hash += 1
            continue
        if (row["content_hash"], size) in known:
            result.known += 1
            result.bytes_known += size
        else:
            result.unknown += 1
            result.bytes_unknown += size
            if len(result.samples) < samples:
                result.samples.append(row)
    return result
