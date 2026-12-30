# Реестр компонентов и лицензий

Лицензии исходного кода и загружаемых данных проверяются отдельно.

## Правила

- веса моделей **никогда** не хранятся в репозитории — только URL, SHA-256 и
  команда загрузки; это снимает вопрос о распространении весов с
  non-commercial-условиями;
- ExifTool не включается ни в репозиторий, ни в дистрибутив: его устанавливает
  пользователь, `doctor` проверяет наличие и версию. Поставка вместе с
  приложением потребует отдельного решения по условиям Artistic/GPL;
- в корне репозитория есть `LICENSE` самого проекта, в `README.md` — раздел
  «Third-party licenses» со ссылкой на этот файл;
- **вендоренный код в репозитории** (единственный случай — Leaflet) лежит с
  собственным файлом лицензии рядом и с SHA-256 в таблице ниже. Правило «весов
  моделей в репозитории нет» на него не распространяется и не отменяется: это
  разные вещи — исходный текст библиотеки под разрешающей лицензией и веса с
  неустановленными условиями. CDN не используется намеренно: он превратил бы
  локальный интерфейс в источник исходящих запросов.

## Компоненты

| Компонент | Версия | Лицензия кода | Лицензия данных/весов | Поставка | Атрибуция |
|---|---|---|---|---|---|
| Python | 3.14.2 | PSF License | — | системная установка | не требуется |
| Pillow | 12.3.0 | MIT-CMU | — | pip, `requirements.lock` | не требуется |
| NumPy | 2.5.1 | BSD-3-Clause | — | pip | не требуется |
| opencv-python-headless | 5.0.0.93 | Apache-2.0 | — | pip | не требуется |
| onnxruntime (ONNX Runtime) | 1.28.0 | MIT | — | pip | не требуется |
| fastapi | 0.136.1 | MIT | — | pip | не требуется |
| starlette | 1.4.1 | BSD-3-Clause | — | pip | не требуется |
| uvicorn | 0.40.0 | BSD-3-Clause | — | pip | не требуется |
| jinja2 | 3.1.6 | BSD-3-Clause | — | pip | не требуется |
| httpx | 0.28.1 | BSD-3-Clause | — | pip | не требуется |
| python-multipart | 0.0.32 | Apache-2.0 | — | pip | не требуется |
| pydantic | 2.13.4 | MIT | — | pip | не требуется |
| pytest | 9.1.1 | MIT | — | pip (dev) | не требуется |
| pytest-timeout | 2.4.0 | MIT | — | pip (dev) | не требуется |
| ruff | 0.15.22 | MIT | — | pip (dev) | не требуется |
| ExifTool | 13.59 | Artistic License / GPL v1+ | — | загрузка пользователем в `data/tools/exiftool/` | текст лицензии рядом с исполняемым файлом |
| age | проверено с 1.4.0 | BSD-3-Clause | — | устанавливается отдельно для команд шифрования | [Лицензия age](https://github.com/FiloSottile/age/blob/v1.4.0/LICENSE) |
| Детектор лиц `det_10g.onnx` | InsightFace `buffalo_l` (release v0.7) | MIT (код InsightFace) | **не установлена, `unresolved`** | загрузка `scripts/fetch_models.py` в `data/models/` | указание InsightFace как источника весов |
| Эмбеддер лиц `w600k_r50.onnx` | InsightFace `buffalo_l` (release v0.7) | MIT (код InsightFace) | **не установлена, `unresolved`** | загрузка `scripts/fetch_models.py` в `data/models/` | указание InsightFace как источника весов |
| Оценка возраста и пола `genderage.onnx` | InsightFace `buffalo_l` (release v0.7) | MIT (код InsightFace) | **не установлена, `unresolved`** | загрузка `scripts/fetch_models.py` в `data/models/` | указание InsightFace как источника весов |
| GeoNames `cities1000` | дамп 2026-08-03 | — | CC BY 4.0 | загрузка `scripts/fetch_geodata.py` в `data/geodata/` | обязательна: источник и версия дампа в отчётах и `README.md` |
| GeoNames `admin1CodesASCII`, `countryInfo` | дамп 2026-08-03 | — | CC BY 4.0 | загрузка `scripts/fetch_geodata.py` в `data/geodata/` | та же |
| Leaflet | 1.9.4 | BSD-2-Clause | — | **в репозитории**: `web/static/vendor-leaflet.{js,css}` + `vendor-leaflet.LICENSE.txt` | текст лицензии и знак охраны авторского права рядом с файлами |
| Тайлы OpenStreetMap | — | — | ODbL 1.0 (данные), CC BY-SA 2.0 (оформление) | не поставляются: запрашиваются приложением при `[map].tiles = "osm"` и кэшируются локально | «Подложка © участники OpenStreetMap» на карте |

## Условия использования весов

Веса `det_10g.onnx`, `w600k_r50.onnx` и `genderage.onnx` относятся к
`buffalo_l` v0.7. InsightFace указывает некоммерческое исследовательское
использование для предобученных моделей и отдельный контакт по лицензированию
`buffalo_l`. Перед использованием весов проверьте, что ваши цели покрываются
[условиями InsightFace](https://github.com/deepinsight/insightface#license).
Сканирование архива, миниатюры и просмотр галереи работают без моделей.

## Контрольные суммы дополнительных загрузок

| Файл | SHA-256 |
|---|---|
| `buffalo_l.zip` (v0.7) | `80ffe37d8a5940d59a7384c201a2a38d4741f2f3c51eef46ebb28218a7b0ca2f` |
| `cities1000.zip` (2026-08-03) | `34606644a8d5627c3f29782e81ad6359f01680fe03c1b1ba44530ce9679757f9` |
| `admin1CodesASCII.txt` (2026-08-03) | `34784457b76b988a669dff7c3e4b104e4902c0875643cff019281ac79dfa2992` |
| `countryInfo.txt` (2026-08-03) | `93bafc525813f22e4711ff9ed6d626343094ce48c26388dc7c49189b3d7d5512` |

## Контрольные суммы вендоренных файлов

Совпадают с официальными `integrity` дистрибутива Leaflet 1.9.4 — по ним файл
проверяется на подлинность без доверия к каналу загрузки.

| Файл | SHA-256 (hex) | То же в форме SRI |
|---|---|---|
| `vendor-leaflet.js` | `db49d009c841f5ca34a888c96511ae936fd9f5533e90d8b2c4d57596f4e5641a` | `sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=` |
| `vendor-leaflet.css` | `a7837102824184820dfa198d1ebcd109ff6d0ff9a2672a074b9a1b4d147d04c6` | `sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=` |
