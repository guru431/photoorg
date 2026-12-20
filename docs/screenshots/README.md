# photoorg · Screenshots / Скриншоты

[English overview](../../README.md) · [Русское описание](../../README.ru.md)

These are browser captures of the Russian interface. The demo archive contains 26 illustrated landscapes with fictional dates and filenames. All pages use the real catalog, thumbnails and analysis results from this archive.

На снимках — русскоязычный интерфейс в браузере. В демонстрационном архиве 26 нарисованных пейзажей с вымышленными датами и именами файлов. На страницах показаны результаты индексации и анализа этих изображений.

[![Gallery with date, person and place filters / Галерея с фильтрами по году, человеку и месту](gallery.png)](gallery.png)

## Desktop · На компьютере

| Screen / Экран | What to look for | Что показано |
| --- | --- | --- |
| [Gallery · Галерея](gallery.png) | Filter by year, person or place and select multiple frames. | Фильтры по году, человеку и месту, выбор нескольких снимков. |
| [Dashboard · Сводка](dashboard.png) | Check indexing progress and see what needs review. | Готовность миниатюр, результаты анализа и очереди ручной проверки. |
| [Comparison · Сравнение](compare.png) | Compare two versions of a scene and check the resolution before choosing one. | Два варианта кадра, различия в разрешении и предложение, какой файл оставить. |
| [Sharpness · Резкость](sharpness.png) | The least detailed frames appear first for review. | Очередь начинается с кадров, на которых меньше всего резких деталей. |
| [Story · История](story.png) | Replace a suggested frame and keep it pinned when rebuilding the selection. | Ручная замена кадра сохраняется при пересборке подборки. |

## Mobile · На телефоне

<p align="center">
  <a href="day-mobile.png"><img src="day-mobile.png" alt="One day / День съёмки" width="260"></a>
  &nbsp;
  <a href="photo-mobile.png"><img src="photo-mobile.png" alt="Photo details / Карточка снимка" width="260"></a>
</p>

[Day view](day-mobile.png) shows the timeline for a single date. [Photo details](photo-mobile.png) lets you correct the date and add tags.

[День съёмки](day-mobile.png) объединяет все кадры за выбранную дату. В [карточке снимка](photo-mobile.png) можно скорректировать дату и добавить теги.

## Reproduce

Use the [Windows setup](../../README.md#windows) with ExifTool, Microsoft Edge and the optional Python package `playwright` available to the project interpreter. The capture script creates its own temporary configuration, so you can skip copying `config.toml`. Run from the repository root to regenerate the seven PNGs in this directory.

```powershell
.venv\Scripts\python scripts\capture_screenshots.py
```

The [script](../../scripts/capture_screenshots.py) generates the JPEGs, runs the normal indexing stages and serves the demo on loopback. It restricts browser requests to the local server and checks for failed responses, page errors, missing visible images and horizontal overflow. Desktop views are 1440 CSS pixels wide. Mobile views use a 390 × 844 touch viewport scrolled to the page content. Captures use two device pixels per CSS pixel.

## Повторить съёмку

Для [установки под Windows](../../README.ru.md#windows) потребуются ExifTool, Microsoft Edge и дополнительный пакет Python `playwright`, доступный интерпретатору проекта. Копировать `config.toml` не нужно. Команда из корня проекта обновит семь PNG в этой папке.

```powershell
.venv\Scripts\python scripts\capture_screenshots.py
```

[Скрипт](../../scripts/capture_screenshots.py) создаёт временную конфигурацию и JPEG, запускает штатную индексацию и поднимает локальный сервер. Браузеру доступны только страницы и ресурсы этого сервера. Скрипт проверяет ответы сервера, ошибки страницы, загрузку видимых картинок и отсутствие горизонтальной прокрутки. Ширина настольного окна — 1440 CSS-пикселей. На телефоне эмулируется сенсорный экран 390 × 844 с прокруткой до содержимого страницы. На каждый CSS-пиксель приходится два пикселя снимка по каждой оси.
