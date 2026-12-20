"""Обратное геокодирование по локальному справочнику GeoNames (этап 7).

Ни одной сетевой операции: справочник — это три текстовых файла в
`data/geodata`, загруженные заранее отдельной командой (`scripts/fetch_geodata.py`).
Обёртки, уходящие на `api.geonames.org` при промахе кэша, не используются
намеренно — раздел 6.4 плана требует проверяемого отсутствия сетевого fallback,
а «офлайн, пока не понадобится» им не является.

Ответ — ближайший населённый пункт, его страна и регион, **и расстояние до
него**. Расстояние обязательно: «Москва» в 40 километрах от точки и «Москва» в
300 метрах — разные утверждения, и без числа их не различить.

Атрибуция: данные GeoNames распространяются по CC BY 4.0, см. `README.md` и
`docs/licenses.md`.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .geometry import EARTH_RADIUS_M, grid_key, haversine

CITIES_FILE = "cities1000.txt"
ADMIN1_FILE = "admin1CodesASCII.txt"
COUNTRY_FILE = "countryInfo.txt"
REQUIRED_FILES = (CITIES_FILE, ADMIN1_FILE, COUNTRY_FILE)

#: Манифест установленного комплекта: имена, размеры и SHA-256 всех трёх файлов.
#: Пишется `scripts/fetch_geodata.py` одним действием после успешной загрузки.
MANIFEST_FILE = "manifest.json"

# Дальше этого расстояния ближайший населённый пункт названием места не
# является: посреди тайги или в открытом море ответ «ближайший город в 80 км»
# вводит в заблуждение сильнее, чем отсутствие ответа.
MAX_MATCH_M = 50_000.0


@dataclass(frozen=True)
class Location:
    city: str | None
    region: str | None
    country: str | None
    country_code: str | None
    distance_m: float | None
    dataset: str

    def title(self) -> str:
        parts = [part for part in (self.city, self.region, self.country) if part]
        return ", ".join(parts) if parts else "неизвестное место"


class GazetteerMissing(FileNotFoundError):
    """Справочник не загружен: геокодирование невозможно, координаты — есть."""


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_manifest(directory: Path) -> dict:
    """Манифест комплекта: имя, размер и SHA-256 каждого из трёх файлов."""
    files = {}
    for name in REQUIRED_FILES:
        path = Path(directory) / name
        files[name] = {"size": path.stat().st_size, "sha256": sha256_of(path)}
    return {"source": "geonames", "files": files}


def dataset_id(manifest: dict) -> str:
    """Идентификатор набора данных — отпечаток манифеста целиком.

    Прежний вариант брал дату mtime одного `cities1000.txt`, поэтому замена
    `admin1CodesASCII.txt` или `countryInfo.txt` не меняла идентификатор и не
    инвалидировала `geo_reverse_cache`: регионы и страны в отчёте оставались от
    прежнего дампа, а отчёт выглядел воспроизводимым.
    """
    payload = json.dumps(manifest.get("files", {}), sort_keys=True,
                         ensure_ascii=False).encode("utf-8")
    return "geonames:" + hashlib.sha256(payload).hexdigest()[:16]


class Gazetteer:
    """Населённые пункты GeoNames в памяти.

    Поиск — линейный проход по окну широт. Для 150 тысяч записей и сотен
    запросов (геокодируются центры мест, а не каждая фотография) этого
    достаточно, и пространственный индекс здесь был бы кодом без измеренной
    надобности.
    """

    def __init__(self, cities: list[tuple[float, float, str, str, str]],
                 admin1: dict[str, str], countries: dict[str, str],
                 dataset: str) -> None:
        self.dataset = dataset
        self._admin1 = admin1
        self._countries = countries
        # Отсортированы по широте: окно поиска отсекается двоичным поиском.
        self._cities = sorted(cities, key=lambda item: item[0])
        self._latitudes = [item[0] for item in self._cities]

    def __len__(self) -> int:
        return len(self._cities)

    def lookup(self, lat: float, lon: float) -> Location:
        import bisect  # noqa: PLC0415

        window = MAX_MATCH_M / (EARTH_RADIUS_M * math.pi / 180)
        low = bisect.bisect_left(self._latitudes, lat - window)
        high = bisect.bisect_right(self._latitudes, lat + window)

        best = None
        best_distance = MAX_MATCH_M
        for index in range(low, high):
            city_lat, city_lon, name, country_code, admin1 = self._cities[index]
            distance = haversine(lat, lon, city_lat, city_lon)
            if distance < best_distance:
                best, best_distance = self._cities[index], distance

        if best is None:
            return Location(None, None, None, None, None, self.dataset)

        _, _, name, country_code, admin1 = best
        return Location(
            city=name,
            region=self._admin1.get(f"{country_code}.{admin1}"),
            country=self._countries.get(country_code),
            country_code=country_code or None,
            distance_m=round(best_distance, 1),
            dataset=self.dataset,
        )


def load_admin1(directory: Path) -> dict[str, str]:
    """Коды регионов → названия. Ключ — `<страна>.<код>`, как в `cities1000`."""
    admin1: dict[str, str] = {}
    with open(Path(directory) / ADMIN1_FILE, encoding="utf-8") as handle:
        for line in handle:
            fields = line.rstrip("\n").split("\t")
            if len(fields) >= 2:
                admin1[fields[0]] = fields[1]
    if not admin1:
        raise GazetteerMissing(f"{Path(directory) / ADMIN1_FILE} пуст или нечитаем: "
                               "названия регионов взять неоткуда")
    return admin1


def load_countries(directory: Path) -> dict[str, str]:
    """Двухбуквенные коды стран → названия."""
    countries: dict[str, str] = {}
    with open(Path(directory) / COUNTRY_FILE, encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("#"):
                continue
            fields = line.rstrip("\n").split("\t")
            if len(fields) >= 5 and fields[0]:
                countries[fields[0]] = fields[4]
    if not countries:
        raise GazetteerMissing(f"{Path(directory) / COUNTRY_FILE} пуст или нечитаем: "
                               "названия стран взять неоткуда")
    return countries


def load(geodata_dir: Path) -> Gazetteer:
    """Читает три файла GeoNames. Отсутствие любого — отказ с именем файла.

    Раньше обязательным был только `cities1000.txt`: без двух других файлов
    геокодирование молча возвращало пустые регион и страну, то есть отвечало
    хуже, чем обещало, и об этом никто не узнавал.
    """
    directory = Path(geodata_dir)
    missing = [name for name in REQUIRED_FILES if not (directory / name).is_file()]
    if missing:
        raise GazetteerMissing(
            f"справочник неполон, нет файлов: {', '.join(missing)} в {directory}. "
            "Загрузите комплект целиком: python scripts/fetch_geodata.py "
            "--expect-sha256 … (суммы всех трёх файлов — в docs/licenses.md)")

    admin1 = load_admin1(directory)
    countries = load_countries(directory)

    cities_path = directory / CITIES_FILE

    cities: list[tuple[float, float, str, str, str]] = []
    with open(cities_path, encoding="utf-8") as handle:
        for line in handle:
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 11:
                continue
            try:
                latitude = float(fields[4])
                longitude = float(fields[5])
            except ValueError:
                continue
            cities.append((latitude, longitude, fields[1], fields[8], fields[10]))

    if not cities:
        raise GazetteerMissing(f"справочник {cities_path} пуст или нечитаем")

    # Идентификатор набора строится по фактическому содержимому всех трёх файлов.
    # Манифест от установщика используется, если он есть и совпадает с тем, что
    # лежит на диске; иначе он пересчитывается — расхождение означало бы, что
    # файлы подменили после установки.
    manifest = build_manifest(directory)
    stored = read_manifest(directory)
    if stored is not None and stored.get("files") != manifest["files"]:
        raise GazetteerMissing(
            f"комплект в {directory} не совпадает с манифестом {MANIFEST_FILE}: "
            "файлы заменены после установки. Загрузите комплект заново.")
    return Gazetteer(cities, admin1, countries, dataset_id(manifest))


def read_manifest(directory: Path) -> dict | None:
    path = Path(directory) / MANIFEST_FILE
    if not path.is_file():
        return None
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GazetteerMissing(
            f"манифест {path} повреждён или недоступен: {exc}. "
            "Загрузите комплект заново.") from exc
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if (not isinstance(files, dict) or set(files) != set(REQUIRED_FILES)
            or any(not isinstance(item, dict)
                   or type(item.get("size")) is not int or item["size"] < 0
                   or not isinstance(item.get("sha256"), str)
                   or len(item["sha256"]) != 64
                   or any(char not in "0123456789abcdef" for char in item["sha256"])
                   for item in files.values())):
        raise GazetteerMissing(
            f"манифест {path} повреждён: нужны размер и SHA-256 всех трёх файлов. "
            "Загрузите комплект заново.")
    return manifest


def cached_lookup(conn, gazetteer: Gazetteer, lat: float, lon: float) -> Location:
    """Геокодирование через таблицу `geo_reverse_cache`.

    Ключ — ячейка сетки, а не сама координата: соседние кадры одной съёмки
    отвечают одним и тем же населённым пунктом, и справочник для них читается
    один раз. Запись кэша с другим набором данных считается устаревшей —
    справочник обновляется, и старый ответ мог бы пережить обновление молча.

    Транзакцией владеет вызывающий: он коммитит кэш вместе с местом и его
    геокодированием. Коммит здесь опубликовал бы недописанное место при отказе
    следующего UPDATE в `runner._geocode`.
    """
    key = grid_key(lat, lon)
    row = conn.execute(
        "SELECT country_code, country, region, city, distance_m, dataset "
        "FROM geo_reverse_cache WHERE key = ?", (key,)).fetchone()
    if row is not None and row["dataset"] == gazetteer.dataset:
        return Location(city=row["city"], region=row["region"], country=row["country"],
                        country_code=row["country_code"],
                        distance_m=row["distance_m"], dataset=row["dataset"])

    location = gazetteer.lookup(lat, lon)
    conn.execute(
        "INSERT INTO geo_reverse_cache (key, latitude, longitude, country_code, "
        "country, region, city, distance_m, dataset, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
        "country_code=excluded.country_code, country=excluded.country, "
        "region=excluded.region, city=excluded.city, "
        "distance_m=excluded.distance_m, dataset=excluded.dataset, "
        "updated_at=excluded.updated_at",
        (key, lat, lon, location.country_code, location.country, location.region,
         location.city, location.distance_m, location.dataset,
         datetime.now(tz=timezone.utc).isoformat(timespec="seconds")))
    return location
