r"""Малая приёмка необратимых операций — на копиях, а не на живом архиве.

Корзина и запись EXIF реализованы, включены и закрыты предохранителем
(`preflight.py`) до отметки `photoorg accept`. Отметка означает «я это проверил»,
и поставить её, ничего не проверив, — единственный способ обойти
предохранитель. Раздел 11 `PLAN-dashboard.md` требует прогнать на заранее
выбранных копиях: удаление, возврат, запись EXIF, откат.

**Скрипт делает машинную часть приёмки и только её.** Он:

* копирует десяток кадров в отдельную папку **вне архива**, на том же томе;
* открывает эту папку временным архивом (`scratch`), со своей базой, своим
  `catalog.lock` и своей корзиной;
* снимает предохранитель **только для этого временного архива** — своей копией
  базы и своей отметкой приёмки. Отметка живого архива при этом не ставится, и
  корзина живого архива остаётся закрытой;
* прогоняет `trash send` → `trash restore` со сверкой SHA-256 каждого файла и
  `exif write` → `exif rollback` со сверкой тегов;
* печатает отчёт и не убирает за собой ничего, кроме временных копий: и
  временный архив, и папку человек закрывает сам, посмотрев на результат.

**Чего он не делает и делать не может.** Реплики Syncthing и Resilio наблюдает
человек. Работающий синхронизатор виден только на своей стороне: что произошло с
удалённым файлом на других устройствах, отсюда не спросить никаким API, и
подставлять вместо ответа «наверное, версия сохранилась» — ровно та ошибка, от
которой предохранитель и защищает. Поэтому отметку `photoorg accept` на живом
архиве скрипт не ставит **никогда**, даже успешно завершившись.

Порядок работы:

    .venv\Scripts\python scripts\acceptance_drill.py            # план, ничего не делает
    .venv\Scripts\python scripts\acceptance_drill.py --yes      # прогон на копиях

После прогона — ручная часть (её порядок печатает сам скрипт), затем
`photoorg accept --note "…"` руками.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from photoorg import (archivegate, db, exifwrite, locking, paths,  # noqa: E402
                      scratch, trash, workspace)
from photoorg import backup as backup_mod  # noqa: E402
from photoorg import preflight  # noqa: E402
from photoorg.config import load  # noqa: E402

#: Сколько кадров участвует. Десяток — это то, что человек успевает осмотреть
#: глазами; на сотне приёмка превращается в чтение отчёта.
FRAMES = 10

#: Тег, которым проверяется запись. `Artist` выбран потому, что он почти всегда
#: пуст и его прежнее значение легко проверить глазами.
PROBE_TAG = "Artist"
PROBE_VALUE = "photoorg acceptance drill"

PLAN = """План малой приёмки (ничего из этого ещё не выполнено)

  1. Выбрать {frames} кадров архива и скопировать их в отдельную папку вне
     архива, на том же томе. Оригиналы не трогаются вовсе.
  2. Открыть папку временным архивом (`scratch`) с собственной корзиной.
  3. Проиндексировать её и посчитать SHA-256 каждого файла.
  4. Снять предохранитель ТОЛЬКО во временном архиве: своя копия базы, своя
     отметка приёмки. Корзина живого архива остаётся закрытой.
  5. `trash send` десяти файлов, замер времени, проверка, что файлы исчезли из
     папки и появились в корзине вместе с manifest.jsonl.
  6. `trash restore`, сверка SHA-256 каждого файла с исходной.
  7. `exif write` тега {tag} в оригиналы копий, проверка, что тег записан.
  8. `exif rollback`, проверка, что прежнее значение вернулось.
  9. Отчёт.

Ручная часть, которую скрипт выполнить не может:

  * посмотреть на репликах Syncthing и Resilio, что произошло с файлом, пока он
    лежал в корзине: появилась ли версия в `.stversions` и `.sync\\Archive`,
    вернулся ли файл после `trash restore`, не размножился ли он;
  * записать результат в docs/current-state.md с датой и способом получения;
  * только после этого — `photoorg accept --note "…"` на живом архиве.

Запуск машинной части: добавьте --yes
"""


def digest_of(path: Path) -> str:
    value = hashlib.sha256()
    with open(paths.extended(str(path)), "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            value.update(chunk)
    return value.hexdigest()


def _digest_if_present(path: Path) -> str | None:
    """Сумма файла или `None`, если его нет: невозвращённый файл — расхождение.

    Без этого сверка после частично неудачного возврата падала
    `FileNotFoundError` до отчёта — ровно в том случае, ради которого в отчёте
    есть `restore_failed` (ревью 2026-10-26).
    """
    try:
        return digest_of(path)
    except OSError:
        return None


def cleanup_command(work: Path) -> str:
    """Команда уборки для той платформы, где приёмка шла: скрипт гоняют и на debian."""
    if os.name == "nt":
        return f'rmdir /s /q "{work}"'
    return f"rm -rf -- {shlex.quote(str(work))}"


def run(command: list[str], *, cwd: Path) -> None:
    """Шаг приёмки командой приложения. Отказ останавливает приёмку целиком."""
    shown = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
    print(f"  $ {shown}")
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True,
                            check=False, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        print(result.stdout)
        print(result.stderr, file=sys.stderr)
        raise SystemExit(f"Шаг приёмки не выполнен: код {result.returncode}")


def pick_frames(config, count: int) -> list[Path]:
    """Кадры для копий. Берутся из индекса, а не обходом архива по диску."""
    conn = db.connect(config.storage.database, read_only=True)
    try:
        rows = conn.execute(
            "SELECT f.rel_path FROM media_files f "
            "WHERE f.state = 'indexed' AND f.size BETWEEN 200000 AND 6000000 "
            "ORDER BY f.id LIMIT ?", (count,)).fetchall()
    finally:
        conn.close()
    # Разделитель базы — обратный слэш на обеих платформах (`archivegate.DB_SEP`):
    # на debian `Path / "2003\\01\\IMG.jpg"` — это один компонент с обратными
    # слэшами в имени, то есть несуществующий файл в корне архива.
    return [Path(config.archive.path) / archivegate.to_fs(row["rel_path"])
            for row in rows]


def prepare(config, work: Path, count: int) -> dict[str, str]:
    """Копии кадров в отдельной папке. Возвращает `имя → SHA-256`.

    Имя копии начинается с порядкового номера: папка плоская, а `IMG_0001.jpg`
    из двух дней съёмки — обычное дело. Копия под одним именем перезаписывала
    другую, словарь сумм терял запись, и приёмка шла на неполном наборе без
    единого предупреждения (FINDINGS, 2026-09-26).
    """
    frames = work / "frames"
    frames.mkdir(parents=True, exist_ok=True)
    digests: dict[str, str] = {}
    for number, source in enumerate(pick_frames(config, count), start=1):
        target = frames / f"{number:02d}-{source.name}"
        shutil.copy2(paths.extended(str(source)), paths.extended(str(target)))
        digests[target.name] = digest_of(target)
    if not digests:
        raise SystemExit("В индексе не нашлось подходящих кадров")
    print(f"  скопировано кадров: {len(digests)} в {frames}")
    return digests


TRASH_SECTION = """
[trash]
path      = "{path}"
keep_days = 90
batch_max = 100
"""


def open_scratch(project: Path, work: Path, archive_id: str) -> Path:
    """Временный архив на папке копий, с собственной корзиной на том же томе."""
    python = sys.executable
    run([python, "-m", "photoorg.cli", "scratch", "open",
         str(work / "frames"), "--id", archive_id], cwd=project)
    config_path = project / "scratch" / archive_id / "config.toml"
    trash_path = str(work / "trash")
    # Экранирование — то же, что у `scratch open` для пути архива: кавычка в
    # имени каталога законна, и одни удвоенные слэши давали разорванную строку
    # TOML с остатком пути в роли произвольных ключей (ревью 2026-10-26).
    with open(config_path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(TRASH_SECTION.format(path=scratch._toml_text(trash_path)))
    run([python, "-m", "photoorg.cli", "--archive", archive_id, "init"], cwd=project)
    run([python, "-m", "photoorg.cli", "--archive", archive_id, "scan"], cwd=project)
    return config_path


def unlock(config) -> None:
    """Снимает предохранитель во ВРЕМЕННОМ архиве: копия базы плюс отметка.

    Тот же путь, что проходит человек: сперва проверенная копия, потом отметка.
    Живого архива это не касается — у него своя база и своя строка `app_state`.
    """
    backup_mod.create(config.storage.database, config.backup.path,
                      keep=config.backup.keep)
    conn = db.connect(config.storage.database)
    try:
        conn.execute("BEGIN IMMEDIATE")
        preflight.accept(conn, "малая приёмка на копиях (acceptance_drill.py)")
        conn.commit()
    finally:
        conn.close()


def media_ids(config) -> list[int]:
    conn = db.connect(config.storage.database, read_only=True)
    try:
        return [int(row["id"]) for row in conn.execute(
            "SELECT id FROM media_files WHERE state = 'indexed' ORDER BY id")]
    finally:
        conn.close()


def drill_trash(config, ids: list[int], digests: dict[str, str]) -> dict:
    """Удаление и возврат со сверкой SHA-256 каждого файла."""
    lock = locking.WriterLock(config.storage.lock_file, purpose="acceptance:trash")
    lock.acquire()
    conn = db.connect(config.storage.database)
    try:
        started = time.perf_counter()
        result = trash.send(config, conn, ids, reason="manual")
        conn.commit()
        send_s = round(time.perf_counter() - started, 2)

        # Проверяются именно скопированные файлы, а не `*.jpg` в папке: выборка
        # берётся из индекса без фильтра по расширению, и `.jpeg`, `.JPG` или
        # `.png` приёмка не увидела бы — то есть прошла бы при реально не
        # удалённых файлах (FINDINGS, 2026-08-15).
        folder = Path(paths.extended(str(Path(config.archive.path))))
        left = sorted(name for name in digests if (folder / name).is_file())
        manifest = trash.batch_root(config, result.batch_id) / "manifest.jsonl"

        started = time.perf_counter()
        restored = trash.restore(config, conn, result.batch_id)
        conn.commit()
        restore_s = round(time.perf_counter() - started, 2)
    finally:
        conn.close()
        lock.release()

    mismatched = [name for name, value in digests.items()
                  if _digest_if_present(Path(config.archive.path) / name) != value]
    return {
        "batch": result.batch_id,
        "moved": len(result.moved),
        "send_s": send_s,
        "left_after_send": left,
        "manifest_exists": Path(paths.extended(str(manifest))).is_file(),
        # Именно длина: `RestoreResult.restored` — список строк пакета, и
        # сравнивать его с числом перенесённых значило бы сравнивать список с
        # числом, то есть всегда получать «не сошлось».
        "restored": len(restored.restored),
        "restore_failed": len(restored.failed),
        "restore_s": restore_s,
        "mismatched": mismatched,
    }


def drill_exif(config, ids: list[int]) -> dict:
    """Запись тега в оригиналы копий и откат со сверкой значений."""
    lock = locking.WriterLock(config.storage.lock_file, purpose="acceptance:exif")
    lock.acquire()
    conn = db.connect(config.storage.database)
    try:
        plan = exifwrite.plan(config, conn, ids, kind=exifwrite.KIND_TAGS,
                              values={PROBE_TAG: PROBE_VALUE})
        started = time.perf_counter()
        result = exifwrite.apply(config, conn, plan)
        conn.commit()
        write_s = round(time.perf_counter() - started, 2)

        started = time.perf_counter()
        rolled = exifwrite.rollback(config, conn, result.batch_id)
        conn.commit()
        rollback_s = round(time.perf_counter() - started, 2)
    finally:
        conn.close()
        lock.release()
    return {
        "batch": result.batch_id,
        "requested": result.requested,
        "written": result.written,
        "failed": result.failed,
        "write_s": write_s,
        "rolled_back": rolled.restored,
        "rollback_refused": len(rolled.refused),
        "rollback_mismatched": len(rolled.mismatched),
        "rollback_s": rollback_s,
        "refusals": [item.reason for item in plan.refused],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("--work", default=None,
                        help="папка приёмки (по умолчанию рядом с корзиной архива)")
    parser.add_argument("--count", type=int, default=FRAMES)
    parser.add_argument("--id", default=None, help="идентификатор временного архива")
    parser.add_argument("--yes", action="store_true",
                        help="выполнить машинную часть; без него печатается план")
    args = parser.parse_args(argv)

    if not args.yes:
        print(PLAN.format(frames=args.count, tag=PROBE_TAG))
        return 0

    project = Path(args.config).resolve().parent
    config = load(Path(args.config))
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    # Со временем, а не только с датой: второй прогон за день получал тот же
    # идентификатор и падал на `scratch open`, уже скопировав кадры (ревью
    # 2026-10-03). `accept261004-153012` — 19 символов при потолке в 32.
    archive_id = args.id or f"accept{stamp[2:]}"

    if args.work:
        work = Path(args.work)
    elif config.trash.path is not None:
        # Тот же том, что у архива, но вне его: корзина уже проверена на
        # совпадение томов, и её родитель — самое надёжное такое место.
        work = Path(config.trash.path).parent / f"photoorg-acceptance-{stamp}"
    else:
        raise SystemExit("Задайте --work: [trash].path не настроен, и класть "
                         "копии рядом с корзиной некуда")

    print(f"Приёмка {stamp}, временный архив «{archive_id}», папка {work}")
    digests = prepare(config, work, args.count)
    open_scratch(project, work, archive_id)

    # Именно `project_root`: первый параметр `load` — это путь к `photoorg.toml`,
    # а не корень проекта, и каталог в нём даёт «файл не найден».
    space = workspace.load(project_root=project)
    scratch_config = space.config(archive_id)
    unlock(scratch_config)

    ids = media_ids(scratch_config)
    print(f"  в индексе временного архива: {len(ids)} кадров")

    print("\nУдаление и возврат")
    trash_report = drill_trash(scratch_config, ids, digests)
    for key, value in trash_report.items():
        print(f"  {key}: {value}")

    print("\nЗапись EXIF и откат")
    exif_report = drill_exif(scratch_config, ids)
    for key, value in exif_report.items():
        print(f"  {key}: {value}")

    ok = (not trash_report["mismatched"]
          and not trash_report["left_after_send"]
          and trash_report["restored"] == trash_report["moved"]
          and not trash_report["restore_failed"]
          and trash_report["manifest_exists"]
          and exif_report["written"] > 0
          and not exif_report["failed"]
          and exif_report["rolled_back"] == exif_report["written"]
          and not exif_report["rollback_refused"]
          and not exif_report["rollback_mismatched"])
    print("\nМашинная часть: " + ("пройдена" if ok else "НЕ пройдена"))
    print(f"""
Осталось руками — и это не формальность:

  1. Посмотреть на репликах, что произошло с файлом, пока
     он лежал в корзине: появилась ли версия в `.stversions` и `.sync\\Archive`,
     вернулся ли файл после возврата, не размножился ли он.
     Прогон выше шёл ВНЕ архива, поэтому реплики его не видели: чтобы наблюдать
     их поведение, придётся отдельно удалить и вернуть один файл ВНУТРИ архива.
  2. Записать наблюдение в docs/current-state.md с датой и способом получения.
  3. Только после этого: photoorg accept --note "…"

Прибрать за собой:
  photoorg scratch close --id {archive_id}
  {cleanup_command(work)}
""")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
