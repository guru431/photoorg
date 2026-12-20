r"""Происхождение всего, что известно о кадре, одной лентой.

Карточка кадра показывает *текущее* состояние: дату, координату, людей, оценку.
На вопрос «почему здесь именно это» она не отвечает, и до сих пор ответ
собирался из четырёх мест — журнала решений, таблицы прогонов, реестра
зависимостей и схемы базы. Собрать его мог только тот, кто знает, как называются
таблицы; а спорное решение проверяет обычно не он.

Лента отвечает по звеньям конвейера: исходный EXIF → коррекция даты →
действующая дата → кандидат координаты → подтверждение → место → детекция лиц →
кластер → предложение имени → решение человека → резкость → значимость. У
каждого звена четыре вещи, и все четыре существенны:

* **что это** — факт, предположение или решение человека. Различие проведено во
  всём проекте (раздел 2.4 `PLAN.md`), и именно здесь оно должно быть видно
  подряд: «дописано по треку в 2018 году» соседствует с «родной GPS камеры», и
  без пометки они выглядят одинаково достоверно;
* **версия расчёта** — прогон, версия приложения, контрольная сумма модели и
  execution provider. Без неё «предложение с похожестью 0.61» не сравнимо ни с
  чем: похожесть считалась какой-то моделью, и какой именно — часть ответа;
* **автор и время** — камера, расчёт или человек;
* **что станет устаревшим**, если это звено изменить. Ответ берётся из того же
  реестра зависимостей, что и страница `/deps`, а не пишется здесь заново.

Новых данных модуль не создаёт и выводов не делает: он только соединяет уже
записанное. Всё, чего в базе нет, показывается словами «не считалось», а не
пропускается — пропуск читался бы как «здесь всё в порядке».
"""

from __future__ import annotations

from dataclasses import dataclass

from . import dependencies
from .metadata.normalize import FILE_SOURCES
# Словари «код в базе → как это называется по-русски» живут в `web/titles.py`
# с этапа 7 и там же используются шаблонами. Второй такой словарь здесь означал
# бы, что «дописано по треку» со временем начнёт называться на карточке и в
# ленте по-разному; поэтому берётся тот же самый.
from .web import titles

#: Что представляет собой звено. Три состояния, а не два: решение человека
#: отличается и от измерения, и от догадки — его нельзя пересчитать.
FACT = "fact"
ASSUMPTION = "assumption"
DECISION = "decision"
ABSENT = "absent"

KIND_TITLES = {
    FACT: "факт",
    ASSUMPTION: "предположение",
    DECISION: "решение человека",
    ABSENT: "не считалось",
}


@dataclass(frozen=True)
class Link:
    """Одно звено ленты происхождения."""
    key: str
    title: str
    kind: str
    summary: str
    at: str | None = None
    author: str = ""
    #: Версия расчёта: прогон, версия кода, модель, execution provider.
    version: str = ""
    #: Что станет устаревшим, если это звено изменить.
    stale_if: str = ""
    #: Куда идти за подробностями — адрес без префикса архива.
    href: str = ""


def _stale_names(*keys: str) -> str:
    """Названия производных из реестра зависимостей — не переписанные заново."""
    return ", ".join(dependencies.NODE_INDEX[key].title for key in keys
                     if key in dependencies.NODE_INDEX)


def _run(conn, run_id: int | None) -> str:
    """Версия расчёта одной строкой. Прогона нет — пусто, а не выдуманный текст."""
    if not run_id:
        return ""
    row = conn.execute(
        "SELECT id, app_version, model_name, model_sha256, execution_provider, "
        "started_at FROM analysis_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        return ""
    parts = [f"прогон #{row['id']}", f"код {row['app_version']}"]
    if row["model_name"]:
        digest = (row["model_sha256"] or "")[:12]
        parts.append(f"модель {row['model_name']} sha256:{digest}…"
                     if digest else f"модель {row['model_name']}")
    if row["execution_provider"]:
        parts.append(row["execution_provider"])
    return ", ".join(parts)


def _stage_run(conn, media_id: int, stage: str) -> str:
    row = conn.execute(
        "SELECT analysis_run_id FROM job_results WHERE media_id = ? AND stage = ?",
        (media_id, stage)).fetchone()
    return _run(conn, row["analysis_run_id"]) if row else ""


# --- звенья ------------------------------------------------------------------

#: Источники даты, которые сообщил сам файл. Остальные — вывод приложения из
#: имени папки или времени изменения, и это предположение, а не показание.
AUTHORITATIVE_DATE = FILE_SOURCES

DATE_SOURCES = {
    "exif": "показания камеры из EXIF",
    "xmp": "XMP-сайдкар",
    "media-created": "поле MediaCreateDate контейнера",
    "folder": "разобрано из имени папки",
    "mtime": "время изменения файла",
}


def _exif_date(conn, media_id: int) -> Link:
    row = conn.execute(
        "SELECT datetime_original, datetime_source, datetime_confidence, "
        "timezone_offset FROM media_metadata WHERE media_id = ?",
        (media_id,)).fetchone()
    version = _stage_run(conn, media_id, "metadata")
    if row is None or not row["datetime_original"]:
        return Link("exif-date", "Исходная дата", ABSENT,
                    "в файле даты съёмки нет — ни EXIF, ни XMP, ни имя папки "
                    "её не дали", version=version, author="ExifTool")
    source = row["datetime_source"] or "неизвестно"
    kind = FACT if source in AUTHORITATIVE_DATE else ASSUMPTION
    where = DATE_SOURCES.get(source, source)
    zone = f", сдвиг {row['timezone_offset']}" if row["timezone_offset"] else ""
    return Link("exif-date", "Исходная дата", kind,
                f"{row['datetime_original']} — {where}"
                f" (уверенность {row['datetime_confidence'] or 'неизвестна'}){zone}",
                at=row["datetime_original"], author="ExifTool", version=version)


def _corrections(conn, media_id: int, rel_path_key: str) -> list[Link]:
    """Активные коррекции даты: собственные и папочные.

    Папочные приходится отбирать префиксом на стороне Python — так же, как это
    делает карточка кадра: `scope_value` хранит начало относительного пути, и
    сравнение в SQL было бы `LIKE` по неиндексируемому выражению.
    """
    found: list[Link] = []
    for row in conn.execute(
            "SELECT id, scope_type, scope_value, kind, seconds, value, reason, "
            "author, created_at FROM date_overrides WHERE revoked_at IS NULL "
            "ORDER BY id"):
        own = row["scope_type"] == "media" and row["scope_value"] == str(media_id)
        folder = (row["scope_type"] == "folder"
                  and rel_path_key.startswith(row["scope_value"]))
        if not (own or folder):
            continue
        if row["kind"] == "shift":
            what = f"сдвиг на {row['seconds']} с"
        else:
            what = f"замена на {row['value']}"
        scope = "этот кадр" if own else f"папку {row['scope_value']}"
        found.append(Link(
            f"override-{row['id']}", "Коррекция даты", DECISION,
            f"{what} на {scope}. Причина: {row['reason'] or 'не указана'}",
            at=row["created_at"], author=row["author"],
            stale_if=_stale_names("series", "duplicates", "geo-candidates"),
            href="/history"))
    return found


def _effective_date(conn, media_id: int) -> Link:
    row = conn.execute(
        "SELECT effective_at, confidence FROM media_effective_dates "
        "WHERE media_id = ?", (media_id,)).fetchone()
    if row is None or not row["effective_at"]:
        return Link("effective-date", "Действующая дата", ABSENT,
                    "действующей даты нет: кадр не попадает во временны́е выборки")
    manual = row["confidence"] == "override"
    return Link("effective-date", "Действующая дата",
                DECISION if manual else FACT,
                f"{row['effective_at']} (уверенность {row['confidence']}). Через "
                "неё идут все временны́е выборки проекта",
                at=row["effective_at"],
                author="человек" if manual else "файл",
                version="представление media_effective_dates — считается заново "
                        "при каждом обращении и устареть не может")


def _candidate(conn, media_id: int) -> Link | None:
    row = conn.execute(
        "SELECT analysis_run_id, latitude, longitude, uncertainty_m, method, "
        "gap_seconds, offset_seconds, offset_method, status, author, decided_at, "
        "created_at, date_stale FROM geo_candidates WHERE media_id = ?",
        (media_id,)).fetchone()
    if row is None:
        return None
    method = titles.CANDIDATE_METHODS.get(row["method"], row["method"])
    offset = titles.OFFSET_METHODS.get(row["offset_method"] or "none",
                                       row["offset_method"])
    stale = (" Помечен устаревшим: дата кадра изменилась после расчёта, и "
             "координата описывает уже другой момент." if row["date_stale"] else "")
    return Link("geo-candidate", "Кандидат координаты", ASSUMPTION,
                f"{row['latitude']:.5f}, {row['longitude']:.5f} — {method}, "
                f"неопределённость {row['uncertainty_m']:.0f} м, разрыв до опорной "
                f"точки {row['gap_seconds'] or 0} с, сдвиг часов "
                f"{row['offset_seconds']} с ({offset}). Состояние: {row['status']}."
                + stale,
                at=row["created_at"], author="расчёт по треку",
                version=_run(conn, row["analysis_run_id"]),
                stale_if=_stale_names("geo-candidates"),
                href="/geo/candidates")


def _coordinate(conn, media_id: int) -> Link:
    row = conn.execute(
        "SELECT latitude, longitude, accuracy_m, source, status, legacy_signals, "
        "altitude_suspect FROM geo_points WHERE media_id = ?", (media_id,)).fetchone()
    if row is None:
        return Link("geo-point", "Координата кадра", ABSENT,
                    "координаты нет: ни в EXIF, ни подтверждённой человеком",
                    href="/geo/candidates")
    source = row["source"]
    kind = FACT if source in ("exif", "manual") else ASSUMPTION
    signals = (f" Признаки происхождения: {row['legacy_signals']}."
               if row["legacy_signals"] else "")
    return Link("geo-point", "Координата кадра", kind,
                f"{row['latitude']:.5f}, {row['longitude']:.5f} — "
                f"{titles.GEO_SOURCES.get(source, source)}, состояние "
                f"{row['status']}.{signals}",
                author=COORDINATE_AUTHORS.get(source, source),
                href="/map")


#: Кто поставил координату — по источнику. «Человек» стоял у всего, что не
#: `exif`, и координата, подобранная по треку, в ленте, которая для того и
#: сделана, чтобы различать факт, догадку и решение, выглядела решением
#: (ревью 2026-10-26). Подобранную по треку человек принял, но посчитал её
#: этап 7б; дописанную в 2018 году читают из самого файла.
COORDINATE_AUTHORS = {
    "exif": "камера",
    "manual": "человек",
    "inferred-track": "расчёт по треку, принят человеком",
    "legacy-manual": "файл: дописано по треку в 2018 году",
}


def _place(conn, media_id: int) -> Link | None:
    row = conn.execute(
        "SELECT m.place_id, m.distance_m, m.source, m.status, p.name "
        "FROM place_memberships m LEFT JOIN places p ON p.id = m.place_id "
        "WHERE m.media_id = ?", (media_id,)).fetchone()
    if row is None:
        return None
    manual = (row["source"] or "").startswith("manual")
    # Расстояния может не быть вовсе: ручная привязка `places.assign` пишет
    # distance_m = NULL, когда у кадра нет координаты — привязать к месту можно и
    # кадр без точки. Форматирование None роняло страницу целиком (FINDINGS,
    # 2026-09-20), а карточка обязана открываться на любых данных.
    distance = (f"{row['distance_m']:.0f} м до центра"
                if row["distance_m"] is not None
                else "расстояние до центра неизвестно: у кадра нет координаты")
    return Link("place", "Место", DECISION if manual else ASSUMPTION,
                f"{row['name'] or 'без имени'} — "
                f"{titles.PLACE_SOURCES.get(row['source'], row['source'])}, "
                f"{distance}, состояние {row['status']}",
                author="человек" if manual else "кластеризация",
                href=f"/place/{row['place_id']}")


def _faces(conn, media_id: int) -> list[Link]:
    """Детекция, кластер, предложение и решение — по каждому лицу кадра."""
    rows = list(conn.execute(
        "SELECT d.id, d.ordinal, d.quality_bin, d.det_score, "
        "s.person_id AS suggested_id, s.similarity, s.margin, s.zone, "
        "a.person_id AS confirmed_id, a.status, a.source, a.updated_at, "
        "pc.name AS confirmed_name, ps.name AS suggested_name, "
        "m.cluster_id, c.eps, c.label AS cluster_label "
        "FROM face_detections d "
        "LEFT JOIN face_suggestions s ON s.face_id = d.id "
        "LEFT JOIN face_assignments a ON a.face_id = d.id "
        "LEFT JOIN people pc ON pc.id = a.person_id "
        "LEFT JOIN people ps ON ps.id = s.person_id "
        "LEFT JOIN face_cluster_members m ON m.face_id = d.id "
        "LEFT JOIN face_clusters c ON c.id = m.cluster_id "
        "WHERE d.media_id = ? ORDER BY d.ordinal", (media_id,)))
    detect_version = _stage_run(conn, media_id, "faces")
    if not rows:
        return [Link("faces", "Лица", ABSENT,
                     "детекция лиц на кадре не нашла ни одного лица либо не "
                     "запускалась", version=detect_version)]

    found = [Link("faces", "Детекция лиц", FACT,
                  f"найдено лиц: {len(rows)}", author="расчёт",
                  version=detect_version,
                  stale_if=_stale_names("face-clusters", "prototypes",
                                        "face-suggestions", "quality-faces"))]
    for row in rows:
        number = row["ordinal"] + 1
        if row["cluster_id"]:
            found.append(Link(
                f"cluster-{row['id']}", f"Лицо {number}: кластер", ASSUMPTION,
                f"кластер #{row['cluster_id']}"
                + (f" «{row['cluster_label']}»" if row["cluster_label"] else "")
                + f", eps {row['eps']}. Кластеры производны целиком: пересчёт "
                  "не отменяет подтверждений",
                author="расчёт", href=f"/faces/cluster/{row['cluster_id']}",
                stale_if=_stale_names("face-clusters")))
        if row["suggested_id"]:
            found.append(Link(
                f"suggest-{row['id']}", f"Лицо {number}: предложение", ASSUMPTION,
                f"{row['suggested_name']} — похожесть {row['similarity']:.3f}, "
                f"отрыв от второго {row['margin']:.3f}, зона {row['zone']}",
                author="расчёт", stale_if=_stale_names("face-suggestions")))
        if row["confirmed_id"] or row["status"]:
            name = row["confirmed_name"] or "не из справочника"
            found.append(Link(
                f"assign-{row['id']}", f"Лицо {number}: решение человека", DECISION,
                f"{name} — состояние {row['status']}, источник {row['source']}. "
                "Решение держится за геометрию рамки и переживает пересчёт "
                "детекции",
                at=row["updated_at"], author="человек",
                href="/faces/queue"))
        elif not row["suggested_id"]:
            found.append(Link(
                f"open-{row['id']}", f"Лицо {number}", ABSENT,
                f"качество {row['quality_bin']}, уверенность детектора "
                f"{row['det_score']:.2f}; ни предложения, ни решения нет",
                href="/faces/queue"))
    return found


def _score(value: float | None) -> str:
    """Сводная оценка резкости, которой может не быть.

    Оба этапа резкости пишут признаки с `score = NULL` и заполняют оценку одним
    `rescore` в конце прогона: она считается по распределению всего архива, а не
    по одному кадру. Прогон, прерванный до пересчёта, оставляет NULL до следующего
    запуска этапа (тот зовёт `rescore` и при пустой очереди) — и форматирование
    роняло ленту происхождения (FINDINGS, 2026-09-20).
    """
    return f"{value:.1f}" if value is not None else "не пересчитана"


def _quality(conn, media_id: int) -> list[Link]:
    frame = conn.execute(
        "SELECT score, analysis_run_id FROM quality_results WHERE media_id = ?",
        (media_id,)).fetchone()
    refined = conn.execute(
        "SELECT score, faces, measured_faces, main_face_px, face_bg_ratio, "
        "analysis_run_id FROM quality_face_results WHERE media_id = ?",
        (media_id,)).fetchone()
    found: list[Link] = []
    if frame is None:
        found.append(Link("quality", "Резкость кадра", ABSENT,
                          "оценка резкости не считалась"))
    else:
        found.append(Link(
            "quality", "Резкость кадра", FACT,
            f"оценка {_score(frame['score'])} по всему кадру",
            author="расчёт", version=_run(conn, frame["analysis_run_id"])))
    if refined is not None:
        ratio = refined["face_bg_ratio"]
        detail = (f", лицо резче фона в {ratio:.1f} раза" if ratio else "")
        found.append(Link(
            "quality-faces", "Резкость с уточнением по лицам", FACT,
            f"оценка {_score(refined['score'])} по {refined['measured_faces']} "
            f"лицам из {refined['faces']}, крупнейшее {refined['main_face_px']} px"
            + detail + ". Действующая резкость — именно она",
            author="расчёт", version=_run(conn, refined["analysis_run_id"]),
            stale_if=_stale_names("quality-faces")))
    return found


SIGNIFICANCE = {
    "has-circle": "есть лицо из близкого круга",
    "no-circle": "по каждому лицу высказались, из близкого круга никого",
    "undecided": "решено не про каждое лицо — кандидатом на удаление не станет",
    "no-faces": "лиц на кадре нет",
}


def _significance(conn, media_id: int) -> Link:
    row = conn.execute(
        "SELECT verdict, faces, decided_faces, circle_faces FROM media_significance "
        "WHERE media_id = ?", (media_id,)).fetchone()
    if row is None:
        return Link("significance", "Значимость", ABSENT,
                    "кадр не в состоянии indexed — значимость для него не считается")
    return Link("significance", "Значимость", ASSUMPTION,
                f"{SIGNIFICANCE.get(row['verdict'], row['verdict'])}; лиц "
                f"{row['faces']}, решено {row['decided_faces']}, из круга "
                f"{row['circle_faces']}",
                author="расчёт",
                version="представление media_significance — считается заново при "
                        "каждом обращении и устареть не может",
                href="/significance")


# --- лента -------------------------------------------------------------------

def timeline(conn, media_id: int, rel_path_key: str) -> list[Link]:
    """Все звенья по порядку конвейера. Отсутствующие звенья не пропускаются."""
    found: list[Link] = [_exif_date(conn, media_id)]
    found.extend(_corrections(conn, media_id, rel_path_key))
    found.append(_effective_date(conn, media_id))

    candidate = _candidate(conn, media_id)
    if candidate is not None:
        found.append(candidate)
    found.append(_coordinate(conn, media_id))
    place = _place(conn, media_id)
    if place is not None:
        found.append(place)

    found.extend(_faces(conn, media_id))
    found.extend(_quality(conn, media_id))
    found.append(_significance(conn, media_id))
    return found


def counts(items: list[Link]) -> dict[str, int]:
    """Сколько в ленте фактов, предположений, решений и незаполненного."""
    found = {FACT: 0, ASSUMPTION: 0, DECISION: 0, ABSENT: 0}
    for link in items:
        found[link.kind] = found.get(link.kind, 0) + 1
    return found
