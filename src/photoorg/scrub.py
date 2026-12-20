r"""Проверка целостности того, что уже лежит: оригиналы и контейнеры кэша.

`scan` в основном доверяет размеру и времени изменения, полная сумма есть не у
каждого оригинала, а pack-store умеет прочитать объект, но никогда не обходит
диапазоны целиком. RAID1 и девять приёмников Syncthing дают копии — но копия
исправно повторяет и порчу: битый байт разъезжается по репликам ровно так же,
как правильный.

Отсюда правила этой команды.

**Она ничего не чинит.** Результат — план восстановления с источником каждого
предлагаемого байта, а не автоматическая замена. Реплики достижимы не все, а
«починил из копии, которая сама испорчена» — это ошибка, которую потом не
отличить от исходной.

**Выборка детерминированная.** Случайная выборка каждый раз проверяет другое
подмножество и никогда не даёт ответа «этот кусок архива проверен». Порядок
задаётся функцией от `id`, поэтому `--sample 500` дважды подряд — это те же
пятьсот кадров, а `--sample 1000` включает прежние пятьсот.

**Прогресс сохраняется.** Полный обход 47 814 файлов по CIFS — это часы, и
прерывание не должно означать «начать сначала». Checkpoint лежит в `app_state`,
содержит место остановки и счётчики и пишется после каждой пачки, а не в конце
работы: сохранение «когда всё закончится» не переживает того самого обрыва,
ради которого оно и заведено.

Checkpoint принадлежит **режиму и набору входов**. Пока он был общим, обычный
запуск продолжал чужой прогресс: повторный `--sample 2` читал другие кадры
вместо той же выборки, а `--full` после завершённого sample не читал ни одного
файла и отчитывался `checked=5` (воспроизведение 2026-08-09). Поэтому в нём
записаны режим (`full` / `sample:N`), отпечаток набора и признак завершения:
чужой, устаревший или уже завершённый checkpoint не продолжается, а начинается
заново.

Четыре исхода, и `unverified` — не разновидность `ok`. Кадр, у которого в
индексе нет полной суммы, сравнивать не с чем; называть его исправным значило
бы выдавать отсутствие проверки за её результат.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import archivegate, db, fileops, paths

OK = "ok"
CORRUPT = "corrupt"
MISSING = "missing"
UNVERIFIED = "unverified"

STATE_KEY = "scrub-checkpoint"
READ_CHUNK = 1024 * 1024

#: Множитель порядка выборки. Взаимно простой с типичными шагами `id`, поэтому
#: последовательность не вырождается в «каждый n-й» — иначе выборка совпала бы
#: с порядком импорта, то есть с одной папкой.
SPREAD = 2654435761
MODULUS = 1000003

ORDER = f"((f.id * {SPREAD}) % {MODULUS})"

# Курсор — пара (ключ порядка, id), а не один ключ. Ключ не инъективен: 47 814
# живых кадров на 1 000 003 остатка дают около тысячи пар с общим значением, и
# строгое `{ORDER} > ?` отсекало весь хвост группы, если граница пачки проходила
# внутри неё. Обход отчитывался «проверено», не прочитав файл, — то есть выдавал
# отсутствие проверки за её результат, против чего написан весь модуль
# (FINDINGS, 2026-09-20). Сравнение по паре повторяет ORDER BY и пропусков не
# оставляет.
CANDIDATES = f"""
SELECT f.id, f.rel_path, f.size, f.content_hash, f.content_hash_algo
FROM media_files f
WHERE f.state = 'indexed'
  AND ({ORDER} > ? OR ({ORDER} = ? AND f.id > ?))
ORDER BY {ORDER}, f.id
LIMIT ?
"""


@dataclass
class Finding:
    media_id: int
    rel_path: str
    verdict: str
    detail: str = ""


@dataclass
class Result:
    checked: int = 0
    ok: int = 0
    corrupt: int = 0
    missing: int = 0
    unverified: int = 0
    #: Место остановки в порядке выборки. Ноль — обход начат сначала.
    cursor: int = 0
    #: `id` последнего проверенного кадра. Вторая половина курсора: ключ порядка
    #: у разных кадров совпадает, и без id продолжение теряло их хвост.
    cursor_id: int = 0
    #: Режим прогона: `full` либо `sample:N`. Часть удостоверения checkpoint.
    mode: str = "full"
    #: Отпечаток набора входов на момент прогона.
    fingerprint: dict = field(default_factory=dict)
    #: Обход дошёл до конца заданного объёма.
    done: bool = False
    findings: list = field(default_factory=list)
    packs: dict = field(default_factory=dict)

    @property
    def clean(self) -> bool:
        """Порча и пропажа — не одно и то же, но обе означают «не чисто»."""
        return not self.corrupt and not self.missing

    @property
    def complete(self) -> bool:
        """Проверено ли всё, что обход обещал проверить.

        `unverified` сюда входит намеренно: кадр без полной суммы не сравнивали
        ни с чем, и объявлять прогон успешным на основании таких кадров значит
        выдавать отсутствие проверки за её результат.
        """
        return self.done and not self.unverified

    def as_dict(self) -> dict:
        # Находки сохраняются вместе со счётчиками. Прежний checkpoint помнил,
        # что порча найдена, но не помнил **какая**: продолженный прогон
        # заканчивался `corrupt=1` и пустым списком, то есть ни media_id, ни
        # пути, ни причины — и обещанный план восстановления построить было не
        # по чему (FINDINGS, 2026-08-12). Список ограничен теми же `shown`
        # записями, что и в отчёте, поэтому checkpoint не растёт бесконечно.
        return {"checked": self.checked, "ok": self.ok, "corrupt": self.corrupt,
                "missing": self.missing, "unverified": self.unverified,
                "cursor": self.cursor, "cursor_id": self.cursor_id, "mode": self.mode,
                "fingerprint": self.fingerprint, "done": self.done,
                "findings": [{"media_id": item.media_id, "rel_path": item.rel_path,
                              "verdict": item.verdict, "detail": item.detail}
                             for item in self.findings]}


def fingerprint(conn) -> dict:
    """Отпечаток набора входов: продолжать чужой обход нельзя.

    Числа строк и максимального `id` для этого мало, и это не теория: изменённый
    файл, у которого сменился `quick_key`, обеих величин не трогает — прерванный
    полный обход после такой правки продолжался и заканчивался `clean=True`,
    подтверждая исправность того, чего уже нет (воспроизведение 2026-08-09).
    Поэтому в отпечаток входит дайджест самих входов: `id`, `quick_key` и полная
    сумма каждой строки.

    Цена измерена: SELECT по 47 814 строкам с этими тремя колонками — доли
    секунды на локальной базе, тогда как один обход читает архив часами. Платить
    здесь дешевле, чем поверить ошибочному «проверено».
    """
    row = conn.execute(
        "SELECT COUNT(*) AS rows, COALESCE(MAX(id), 0) AS max_id "
        "FROM media_files WHERE state = 'indexed'").fetchone()
    sha = hashlib.sha256()
    for item in conn.execute(
            "SELECT id, quick_key, content_hash FROM media_files "
            "WHERE state = 'indexed' ORDER BY id"):
        sha.update(f"{item['id']}|{item['quick_key'] or ''}|"
                   f"{item['content_hash'] or ''}\n".encode())
    return {"rows": int(row["rows"]), "max_id": int(row["max_id"]),
            "inputs": sha.hexdigest()}


def checkpoint(conn) -> dict:
    """Где остановился прошлый обход. Пусто — обход не начинался."""
    raw = db.get_state(conn, STATE_KEY)
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        # Испорченный checkpoint — повод начать сначала, а не упасть: он
        # ускоряет обход, но ничего не доказывает.
        return {}


def save_checkpoint(conn, result: Result) -> None:
    """Пишет checkpoint своей короткой транзакцией.

    Транзакция здесь, а не у вызывающего: сохранять прогресс обязана та же
    функция, что его делает, иначе «после каждой пачки» снова превращается в
    «в самом конце».
    """
    conn.execute("BEGIN IMMEDIATE")
    db.set_state(conn, STATE_KEY, json.dumps(result.as_dict(),
                                             ensure_ascii=False))
    conn.commit()


def clear_checkpoint(conn) -> None:
    conn.execute("DELETE FROM app_state WHERE key = ?", (STATE_KEY,))


def _digest(handle) -> tuple[str, int]:
    sha = hashlib.sha256()
    size = 0
    while True:
        block = handle.read(READ_CHUNK)
        if not block:
            break
        size += len(block)
        sha.update(block)
    return sha.hexdigest(), size


def check_one(gate: archivegate.Gate, row: dict) -> Finding:
    """Один оригинал: читается ли он и тот ли он.

    Чтение идёт через шлюз, а не сложением строк: проверка целостности, которую
    увёл junction, проверяет чужой файл и говорит «всё в порядке».
    """
    try:
        handle, _, _ = gate.open(row["rel_path"])
    except FileNotFoundError:
        return Finding(row["id"], row["rel_path"], MISSING, "файла нет в архиве")
    except archivegate.UnsafePath as exc:
        return Finding(row["id"], row["rel_path"], CORRUPT, str(exc))
    except OSError as exc:
        return Finding(row["id"], row["rel_path"], MISSING, str(exc))
    try:
        digest, size = _digest(handle)
    except OSError as exc:
        return Finding(row["id"], row["rel_path"], CORRUPT,
                       f"файл не дочитался: {exc}")
    finally:
        handle.close()

    known = row["content_hash"]
    if not known or row["content_hash_algo"] != "sha256":
        # Размер — всё, что известно индексу. Расхождение здесь уже достаточно,
        # чтобы назвать файл испорченным; совпадение исправности не доказывает.
        if row["size"] is not None and int(row["size"]) != size:
            return Finding(row["id"], row["rel_path"], CORRUPT,
                           f"размер {size} вместо {row['size']}")
        return Finding(row["id"], row["rel_path"], UNVERIFIED,
                       "полной суммы в индексе нет — сравнивать не с чем")
    if digest != known:
        return Finding(row["id"], row["rel_path"], CORRUPT,
                       f"sha256 {digest[:12]}… вместо {known[:12]}…")
    return Finding(row["id"], row["rel_path"], OK)


def originals(config, conn, *, limit: int | None = None, resume: bool = True,
              shown: int = 50, progress=None) -> Result:
    """Обходит оригиналы в детерминированном порядке. Ничего не чинит.

    Продолжается только свой незавершённый обход: того же режима и того же
    набора входов. Иначе `--sample 2` читал бы каждый раз другие кадры, а
    `--full` после завершённой выборки не читал бы ни одного файла и всё равно
    отчитывался её счётчиками.
    """
    if limit is not None and limit < 1:
        raise ValueError(
            f"--sample = {limit}: объём выборки — целое число больше нуля. "
            "Отрицательный объём проходил насквозь и заканчивался успехом при "
            "нуле прочитанных файлов")
    mode = "full" if limit is None else f"sample:{limit}"
    stamp = fingerprint(conn)
    saved = checkpoint(conn) if resume else {}
    usable = (saved.get("mode") == mode
              and saved.get("fingerprint") == stamp
              and not saved.get("done"))

    result = Result(mode=mode, fingerprint=stamp)
    if usable:
        result.cursor = int(saved.get("cursor", 0))
        # Checkpoint прежнего формата второй половины курсора не знает. Ноль
        # означает «с начала группы»: несколько кадров перечитаются повторно —
        # это лишняя работа, а не пропуск, и по сравнению с молчаливым пропуском
        # ошибка в правильную сторону.
        result.cursor_id = int(saved.get("cursor_id", 0))
        for key in ("checked", "ok", "corrupt", "missing", "unverified"):
            setattr(result, key, int(saved.get(key, 0)))
        result.findings = [
            Finding(media_id=int(item.get("media_id") or 0),
                    rel_path=item.get("rel_path") or "",
                    verdict=item.get("verdict") or "", detail=item.get("detail") or "")
            for item in saved.get("findings", [])][:shown]

    gate = archivegate.Gate(config.archive.path)
    # Продолженный обход доверяет уже проверенному: остаток объёма считается от
    # того, что этот же checkpoint успел прочитать.
    remaining = -1 if limit is None else max(0, limit - result.checked)
    batch = 200
    while remaining != 0:
        size = batch if remaining < 0 else min(batch, remaining)
        rows = [dict(row) for row in conn.execute(
            CANDIDATES, (result.cursor, result.cursor, result.cursor_id, size))]
        if not rows:
            break
        for row in rows:
            finding = check_one(gate, row)
            result.checked += 1
            setattr(result, finding.verdict, getattr(result, finding.verdict) + 1)
            if finding.verdict != OK and len(result.findings) < shown:
                result.findings.append(finding)
            result.cursor = (row["id"] * SPREAD) % MODULUS
            result.cursor_id = int(row["id"])
            if progress:
                progress(result.checked, limit or 0)
        if remaining > 0:
            remaining -= len(rows)
        # После каждой пачки: обрыв на третьем часе обхода не должен стоить
        # всего прочитанного.
        save_checkpoint(conn, result)

    result.done = True
    save_checkpoint(conn, result)
    return result


# --- план восстановления по репликам -------------------------------------------
#
# Проверка находит повреждение, но не отвечает на следующий вопрос: откуда взять
# исправные байты. Архив живёт на девяти узлах Syncthing и Resilio, и «возьми из
# копии» — не ответ, пока не сказано, из какой именно и почему ей верят.
#
# Здесь первый слой этого ответа: read-only матрица явно названных реплик для
# **одного** файла. Ничего не копируется и не чинится — результат подписан
# суммой и предназначен человеку.

SAME = "same"
DIVERGED = "diverged"
ABSENT = "absent"

#: Первая строка файла плана. По ней же `--output` узнаёт свой прежний выпуск.
PLAN_MARKER = '{\n "kind": "recover-plan"'


def _replica_state(path, expected: str) -> dict:
    """Одна реплика: есть ли файл, те ли в нём байты.

    Через шлюз архива она не читается намеренно: реплика — чужое дерево, у него
    другой корень, и проверять её принадлежность архиву бессмысленно.
    """
    target = paths.extended(str(path))
    if not os.path.isfile(target):
        return {"path": str(path), "state": ABSENT, "sha256": None,
                "size": None, "mtime": None, "detail": "файла нет"}
    try:
        st = os.stat(target)
        with open(target, "rb") as handle:
            digest, size = _digest(handle)
    except OSError as exc:
        return {"path": str(path), "state": ABSENT, "sha256": None,
                "size": None, "mtime": None, "detail": str(exc)}
    return {"path": str(path), "state": SAME if digest == expected else DIVERGED,
            "sha256": digest, "size": size,
            "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(
                timespec="seconds"),
            "detail": ""}


def _archive_state(gate: archivegate.Gate, rel_path: str, path,
                   expected: str) -> dict:
    """Экземпляр в самом архиве — через шлюз, тем же путём, что `check_one`.

    Реплики читаются напрямую, у них свой корень; а оригинал по сложенной строке
    за подменённым junction'ом дал бы сумму чужого файла, и план назвал бы
    архивный экземпляр целым (`same`) при испорченном настоящем.
    """
    try:
        handle, _, st = gate.open(rel_path)
    except FileNotFoundError:
        return {"path": str(path), "state": ABSENT, "sha256": None,
                "size": None, "mtime": None, "detail": "файла нет в архиве"}
    except archivegate.UnsafePath as exc:
        # Байты по этому имени архиву не принадлежат — экземпляр требует
        # восстановления так же, как испорченный.
        return {"path": str(path), "state": DIVERGED, "sha256": None,
                "size": None, "mtime": None, "detail": str(exc)}
    except OSError as exc:
        return {"path": str(path), "state": ABSENT, "sha256": None,
                "size": None, "mtime": None, "detail": str(exc)}
    try:
        digest, size = _digest(handle)
    except OSError as exc:
        return {"path": str(path), "state": DIVERGED, "sha256": None,
                "size": None, "mtime": None, "detail": f"файл не дочитался: {exc}"}
    finally:
        handle.close()
    return {"path": str(path), "state": SAME if digest == expected else DIVERGED,
            "sha256": digest, "size": size,
            "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(
                timespec="seconds"),
            "detail": ""}


def recovery_plan(config, conn, media_id: int, roots) -> dict:
    """Матрица реплик одного кадра и план «какие байты взять откуда».

    Три решения, каждое против очевидной альтернативы.

    **Корни называет человек.** Автоматический поиск копий по машине нашёл бы
    и корзину, и старый бэкап, и чужую папку с тем же именем; доверие к
    источнику — решение, а не результат обхода.

    **Сравнение только по SHA-256.** Совпадение размера и времени изменения
    ничего не доказывает: битый байт разъезжается по репликам, сохраняя оба.

    **План не исполняется.** Ни один байт отсюда не копируется: команда
    печатает, откуда их взять, и на этом останавливается — восстановление
    архива под синхронизацией делает человек и глазами.
    """
    row = conn.execute(
        "SELECT id, rel_path, size, content_hash, content_hash_algo "
        "FROM media_files WHERE id = ?", (media_id,)).fetchone()
    if row is None:
        raise ValueError(f"кадра {media_id} нет в индексе")
    expected = row["content_hash"] if row["content_hash_algo"] == "sha256" else None

    relative = archivegate.to_fs(row["rel_path"])
    found = {
        "kind": "recover-plan",
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "archive_id": config.archive_id,
        "media_id": int(row["id"]),
        "rel_path": row["rel_path"],
        "expected_sha256": expected,
        "archive": _archive_state(archivegate.Gate(config.archive.path),
                                  row["rel_path"],
                                  Path(config.archive.path) / relative, expected)
        if expected else {"path": str(Path(config.archive.path) / relative),
                          "state": ABSENT, "detail": "полной суммы в индексе нет"},
        "replicas": [],
        "sources": [],
        "confidence": "none",
    }
    if expected is None:
        # Сравнивать не с чем: «эта копия правильная» здесь означало бы «она не
        # хуже той, о которой мы тоже ничего не знаем».
        return found

    for root in roots:
        found["replicas"].append(_replica_state(Path(root) / relative, expected))

    found["sources"] = [item["path"] for item in found["replicas"]
                        if item["state"] == SAME]
    # Уверенность считается независимыми экземплярами, а не их наличием: одна
    # совпавшая копия могла быть скопирована из повреждённой этой же ночью.
    found["confidence"] = ("none" if not found["sources"] else
                           "single" if len(found["sources"]) == 1 else "multiple")
    return found


def write_plan(path: Path, plan: dict) -> Path:
    """Пишет план файлом. Подпись плана — сумма кадра, а не подпись файла."""
    return fileops.publish_text(
        path, json.dumps(plan, ensure_ascii=False, indent=1))


def packs(config) -> dict:
    """Проверяет покрытие и границы контейнеров производного кэша.

    Читается каждый объект индекса: контейнер, у которого диапазон уехал за
    конец файла, отдаёт `None` — и до этой проверки узнать об этом можно было
    только открыв страницу, где на месте миниатюры серый прямоугольник.
    """
    from .media import packstore  # noqa: PLC0415 — тянет sqlite и пути

    index = packstore.index_path(config)
    if not index.is_file():
        return {"index": None, "objects": 0, "unreadable": 0, "missing_files": 0}

    store = packstore.PackStore(config.storage.cache, index, read_only=True)
    try:
        counters = {"index": str(index), "objects": 0, "unreadable": 0,
                    "missing_files": 0, "bad": []}
        files = {(row["kind"], int(row["number"]))
                 for row in store._conn.execute(  # noqa: SLF001 — свой модуль
                     "SELECT kind, number FROM pack_files")}
        for kind, number in sorted(files):
            target = paths.extended(str(store.pack_path(kind, number)))
            if not os.path.isfile(target):
                counters["missing_files"] += 1
                counters["bad"].append(f"{kind}-{number:04d}.pack: файла нет")
        for row in store._conn.execute(  # noqa: SLF001 — свой модуль
                "SELECT kind, key FROM pack_objects"):
            counters["objects"] += 1
            if store.read(row["kind"], row["key"]) is None:
                counters["unreadable"] += 1
                if len(counters["bad"]) < 50:
                    counters["bad"].append(f"{row['kind']}/{row['key']}")
        return counters
    finally:
        store.close()
