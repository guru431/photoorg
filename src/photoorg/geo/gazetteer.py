r"""Поиск места: координаты, свои места, географические названия (этап 3.3).

Строка человека разбирается тремя способами, и порядок между ними — решение, а
не последовательность попыток:

1. **координаты.** «55.75, 37.61» и «55°45'N 37°36'E» означают точку, а не
   название. Разбор идёт через `normalize.parse_coordinate` — ту же функцию, что
   читает GPS-теги: второй разборщик координат в проекте означал бы, что тег и
   строка поиска понимаются по-разному;
2. **свои места.** «Дача» — это конкретный двор, а не одноимённый посёлок в
   трёхстах километрах. Собственные места идут раньше географии всегда, иначе
   справочник мира заглушал бы то, что человек назвал сам;
3. **географические названия** — FTS5 по GeoNames.

Индекс географических названий лежит **отдельным файлом** рядом со справочником
(`data/geodata/geonames-index.sqlite3`), а не в базе архива. Причина не в
экономии: справочник общий на всё рабочее пространство и производен от файлов
дампа, а копия в каждой архивной базе означала бы несколько состояний одного
факта и обязанность их согласовывать. Индекс — производное, его можно удалить и
собрать заново командой `photoorg geo build-index`.

Читается то, что загрузчик обратного геокодирования игнорирует, —
`alternatenames`: без него «Москва» не находится вовсе, потому что в поле `name`
у GeoNames лежит `Moscow`. Из альтернативных названий берутся кириллические и
латинские: набор целиком добавил бы к индексу все письменности мира ради поиска,
который ведётся на двух.

**Поиска по улице и дому здесь нет и не будет.** GeoNames — это населённые
пункты; уличный геокодер офлайн означает выгрузку планеты OSM и отдельный
движок, что прямо отнесено планом к YAGNI.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

# Именно из модуля, а не из пакета: `photoorg.metadata.normalize` — это ещё и
# имя функции, реэкспортированной в `__init__`, и импорт пакета принёс бы её.
from .. import db
from ..metadata.normalize import parse_coordinate, valid_coordinates
from . import reverse

INDEX_FILE = "geonames-index.sqlite3"

KIND_POINT = "point"
KIND_PLACE = "place"
KIND_GEONAME = "geoname"

# Сколько названий читать из FTS до упорядочивания по населению. Rank сам по
# себе ставит деревню с точным совпадением выше столицы с тем же совпадением, а
# человек, набравший «Москва», имеет в виду не деревню.
FTS_POOL = 400

DEFAULT_LIMIT = 12

# Названия на кириллице и латинице. Перечислено явно, а не через `\w`: `\w` в
# Unicode-режиме пропускает все письменности мира, то есть не фильтрует ничего.
_ALLOWED = re.compile(r"^[A-Za-zÀ-ÿА-Яа-яЁёЄєІіЇїҐґ0-9 \-'’`.()·/]+$")
_LATIN_OR_CYRILLIC = re.compile(r"[A-Za-zА-Яа-яЁё]")

_TERM_RE = re.compile(r"[^\w\-]+", re.UNICODE)

# Подстановочные знаки LIKE в имени места, введённом человеком. Без экранирования
# ввод `%` находил бы все места сразу и выглядел бы как поиск, который сработал.
_LIKE_SPECIAL = str.maketrans({"\\": "\\\\", "%": "\\%", "_": "\\_"})

SCHEMA = """
CREATE TABLE geo_features (
    id            INTEGER PRIMARY KEY,
    name          TEXT    NOT NULL,
    latitude      REAL    NOT NULL,
    longitude     REAL    NOT NULL,
    country       TEXT,
    region        TEXT,
    feature_code  TEXT,
    population    INTEGER NOT NULL DEFAULT 0
);

-- Токенайзер тот же, что у `path_tokens`: два разных разбиения на слова в одном
-- приложении означали бы, что «Ростов-на-Дону» ищется по-разному в двух местах.
CREATE VIRTUAL TABLE geo_names USING fts5(
    names,
    feature_id UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 0'
);

CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class IndexMissing(FileNotFoundError):
    """Индекс не собран или непригоден: поиск по названиям невозможен, остальные
    два вида — да."""


def index_path(geodata_dir: Path) -> Path:
    return Path(geodata_dir) / INDEX_FILE


def _connect(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    if read_only:
        conn = sqlite3.connect(db.file_uri(path, "mode=ro"), uri=True)
    else:
        conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _searchable(name: str, ascii_name: str, alternates: str) -> list[str]:
    """Названия, по которым место должно находиться.

    Дубликаты убираются без учёта регистра: `Moscow` и `moscow` в
    `alternatenames` встречаются рядом, и обе строки в индексе означали бы
    двойной вес одного названия при ранжировании.
    """
    found: dict[str, str] = {}
    for candidate in [name, ascii_name, *alternates.split(",")]:
        value = candidate.strip()
        if not value or len(value) > 80:
            continue
        if not _LATIN_OR_CYRILLIC.search(value) or not _ALLOWED.fullmatch(value):
            continue
        found.setdefault(value.casefold(), value)
    return list(found.values())


def build(geodata_dir: Path, *, force: bool = False) -> dict:
    """Собирает индекс названий из `cities1000.txt`.

    Индекс перестраивается целиком, а не дополняется: дамп GeoNames приходит
    новым файлом, и «обновить изменившееся» потребовало бы сравнить два дампа
    построчно ради операции, которая выполняется раз в несколько месяцев.
    """
    directory = Path(geodata_dir)
    cities = directory / reverse.CITIES_FILE
    if not cities.is_file():
        raise IndexMissing(
            f"нет {cities}: загрузите справочник командой "
            "python scripts/fetch_geodata.py")

    dataset = reverse.dataset_id(reverse.build_manifest(directory))
    target = index_path(directory)
    current = status(directory)
    if not force and current.get("dataset") == dataset:
        # Индекс собран по этому же дампу. Пересборка ничего бы не изменила, а
        # молчаливая пересборка на четверти миллиона названий выглядела бы как
        # зависшая команда.
        return {"built": False, **current}

    # Собирается во временный файл и переставляется на место: прерванная сборка
    # не должна оставить наполовину заполненный индекс, который выглядит готовым.
    temporary = target.with_name(target.name + ".building")
    temporary.unlink(missing_ok=True)

    # Коды регионов и стран разворачиваются в названия при сборке, а не при
    # показе: «RU, 48» не является ответом на вопрос «где это».
    admin1 = reverse.load_admin1(directory)
    countries = reverse.load_countries(directory)

    conn = _connect(temporary)
    features = 0
    names = 0
    try:
        conn.executescript(SCHEMA)
        conn.execute("BEGIN")
        with open(cities, encoding="utf-8") as handle:
            for line in handle:
                fields = line.rstrip("\n").split("\t")
                if len(fields) < 15:
                    continue
                try:
                    feature_id = int(fields[0])
                    latitude = float(fields[4])
                    longitude = float(fields[5])
                    population = int(fields[14] or 0)
                except ValueError:
                    continue
                titles = _searchable(fields[1], fields[2], fields[3])
                if not titles:
                    continue
                country_code = fields[8]
                conn.execute(
                    "INSERT INTO geo_features (id, name, latitude, longitude, "
                    "country, region, feature_code, population) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (feature_id, titles[0], latitude, longitude,
                     countries.get(country_code, country_code),
                     admin1.get(f"{country_code}.{fields[10]}"),
                     fields[7], population))
                conn.execute("INSERT INTO geo_names (names, feature_id) VALUES (?, ?)",
                             (" ".join(titles), feature_id))
                features += 1
                names += len(titles)
        conn.execute("INSERT INTO index_meta (key, value) VALUES ('dataset', ?)",
                     (dataset,))
        conn.execute("INSERT INTO index_meta (key, value) VALUES ('features', ?)",
                     (str(features),))
        conn.execute("INSERT INTO index_meta (key, value) VALUES ('names', ?)",
                     (str(names),))
        conn.commit()
    except BaseException:
        conn.close()
        temporary.unlink(missing_ok=True)
        raise
    conn.close()

    target.unlink(missing_ok=True)
    temporary.replace(target)
    return {"built": True, "dataset": dataset, "features": features, "names": names}


def status(geodata_dir: Path) -> dict:
    """Что известно об индексе. Отсутствие файла — не ошибка, а состояние."""
    path = index_path(geodata_dir)
    if not path.is_file():
        return {"exists": False}
    try:
        conn = _connect(path, read_only=True)
    except sqlite3.Error:
        return {"exists": False}
    try:
        meta = {row["key"]: row["value"] for row in
                conn.execute("SELECT key, value FROM index_meta")}
        return {"exists": True, "path": str(path), "dataset": meta.get("dataset"),
                "features": int(meta.get("features", 0)),
                "names": int(meta.get("names", 0))}
    except (sqlite3.Error, TypeError, ValueError):
        return {"exists": False}
    finally:
        conn.close()


def _expression(query: str) -> str | None:
    """То же построение выражения FTS5, что и у поиска по путям."""
    terms = [term for term in _TERM_RE.split(query or "") if term]
    if not terms:
        return None
    return " ".join('"{}" *'.format(term.replace('"', '""')) for term in terms)


def geonames(geodata_dir: Path, query: str, *, limit: int = DEFAULT_LIMIT) -> list[dict]:
    """Населённые пункты по названию, крупные раньше мелких."""
    expression = _expression(query)
    if expression is None:
        return []
    path = index_path(Path(geodata_dir))
    if not path.is_file():
        raise IndexMissing(
            "индекс географических названий не собран: photoorg geo build-index")

    conn = _connect(path, read_only=True)
    try:
        rows = list(conn.execute(
            "SELECT f.name, f.latitude, f.longitude, f.country, f.region, "
            "f.population FROM geo_names n JOIN geo_features f ON f.id = n.feature_id "
            "WHERE geo_names MATCH ? ORDER BY rank LIMIT ?", (expression, FTS_POOL)))
    except sqlite3.Error as exc:
        # Синтаксической ошибки FTS5 ввод человека дать не может: `_expression`
        # берёт каждое слово в кавычки с экранированием (опыт 2026-10-25: NEAR,
        # AND/OR, `:`, `^`, `*`, кавычки — ни одной ошибки). Значит, ошибка здесь —
        # это сам индекс: нет таблицы, файл не база, диск. Прежде она выдавалась
        # за «такого места нет», и о пересборке было не догадаться.
        raise IndexMissing(
            f"индекс географических названий непригоден ({exc}): "
            "пересоберите его — photoorg geo build-index --force") from exc
    finally:
        conn.close()

    # Упорядочивает население, а не rank. Совпадение названия у столицы и у
    # деревни одинаково точное, и bm25 между ними не выбирает; человек,
    # набравший «Москва», имел в виду не деревню со ста двадцатью жителями.
    ordered = sorted(rows, key=lambda row: -row["population"])
    return [{
        "kind": KIND_GEONAME,
        "title": row["name"],
        "subtitle": _describe(row),
        "lat": row["latitude"],
        "lon": row["longitude"],
    } for row in ordered[:limit]]


def _describe(row) -> str:
    """Страна и регион названиями, а не кодами, плюс население.

    Население здесь не украшение: оно объясняет порядок выдачи. Без него
    «Moscow» над «Moscow» выглядит как случайность.
    """
    where = ", ".join(part for part in (row["country"], row["region"]) if part)
    if not row["population"]:
        return where
    return f"{where} · {row['population']} жителей" if where \
        else f"{row['population']} жителей"


def parse_point(query: str) -> tuple[float, float] | None:
    """Пара координат из строки. Не пара — `None`, а не догадка об одной.

    Разделителем считается запятая, точка с запятой или пробел; если запятая
    оказалась десятичной («55,75 37,61»), разбор по ней даёт не две части, и
    строка разбирается пробелом. Порядок — широта, потом долгота: обратный
    порядок молча поместил бы Москву в Индийский океан, поэтому диапазон широты
    проверяется, а не подгоняется перестановкой.
    """
    raw = (query or "").strip()
    # «55,75» — это скорее одна широта с десятичной запятой, чем точка 55°, 75°:
    # разбор по запятой молча делал из неё место в Казахстане (ревью 2026-10-03).
    # Неоднозначны только два голых целых числа, слитые запятой без пробелов.
    # «55, 37» (пробел у запятой), «55;37» и «55.75,37.61» (дробная часть через
    # точку) однозначны и разбираются как прежде; неоднозначное — отказ, а не
    # догадка в одну из сторон.
    if re.fullmatch(r"-?\d+,\d+", raw):
        return None
    if not raw:
        return None

    # Точка с запятой уже отделяет координаты: запятые внутри них десятичные.
    if ";" in raw:
        parts = raw.split(";")
    else:
        parts = [part for part in raw.split(",") if part.strip()]
        if len(parts) != 2:
            parts = raw.split()
    if len(parts) != 2:
        return None

    values = []
    for part in parts:
        value = part.strip()
        try:
            values.append(float(value.replace(",", ".")))
            continue
        except ValueError:
            pass
        parsed = parse_coordinate(value)
        if parsed is None:
            return None
        values.append(parsed)

    latitude, longitude = values
    if not valid_coordinates(latitude, longitude):
        return None
    if not -90 <= latitude <= 90:
        return None
    return latitude, longitude


def own_places(conn, query: str, *, limit: int = DEFAULT_LIMIT) -> list[dict]:
    """Свои места по подстроке имени, крупные раньше мелких."""
    needle = (query or "").strip()
    if not needle:
        return []
    rows = conn.execute(
        "SELECT id, name, center_lat, center_lon, radius_m, member_count "
        "FROM places WHERE active = 1 AND name LIKE ? ESCAPE '\\' "
        "ORDER BY member_count DESC, name LIMIT ?",
        (f"%{needle.translate(_LIKE_SPECIAL)}%", limit)).fetchall()
    return [{
        "kind": KIND_PLACE,
        "place_id": row["id"],
        "title": row["name"],
        "subtitle": f"своё место · {row['member_count']} фотографий",
        "lat": row["center_lat"],
        "lon": row["center_lon"],
        "radius_m": row["radius_m"],
    } for row in rows]


def search(conn, geodata_dir: Path, query: str, *,
           limit: int = DEFAULT_LIMIT) -> dict:
    """Три вида ввода в одном ответе, в порядке убывания определённости.

    Отсутствие индекса названий не делает поиск неработающим: координаты и свои
    места находятся всегда, а про названия ответ честно говорит, чего не хватает.

    Разобранные координаты отменяют поиск по названиям: «55.75, 37.61» — это
    точка, и подмешивать к ней населённые пункты, в названии которых нашлись
    те же цифры, значило бы отвечать на другой вопрос.
    """
    results: list[dict] = []
    point = parse_point(query)
    if point is not None:
        results.append({
            "kind": KIND_POINT, "title": f"{point[0]:.5f}, {point[1]:.5f}",
            "subtitle": "точка по введённым координатам",
            "lat": point[0], "lon": point[1],
        })

    results.extend(own_places(conn, query, limit=limit))

    problem = None
    if point is None:
        try:
            results.extend(geonames(geodata_dir, query, limit=limit))
        except IndexMissing as exc:
            problem = str(exc)
    return {"results": results[:limit], "problem": problem}
