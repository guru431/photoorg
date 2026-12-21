<p align="center">
  <img src="src/photoorg/web/static/icon.svg" alt="photoorg" width="88" height="88">
</p>

<h1 align="center">photoorg</h1>

<p align="center">
  <strong>A private photo archive you can search by person, place and time.</strong><br>
  Browse the folders you already have, compare similar shots and turn a day or a trip into a photo story.
</p>

<p align="center">
  <a href="README.md"><strong>English</strong></a> · <a href="README.ru.md">Русский</a><br>
  <a href="#features">Features</a> · <a href="#screenshots">Screenshots</a> ·
  <a href="#getting-started">Getting started</a> · <a href="#protecting-originals">Protecting originals</a> ·
  <a href="#documentation">Documentation</a>
</p>

<p align="center">
  <code>Windows · Linux</code> &nbsp; <code>Python 3.14</code> &nbsp; <code>FastAPI</code> &nbsp; <code>SQLite</code> &nbsp; <code>ONNX · CPU</code>
</p>

[![Dark gallery with filters and a grid of illustrated landscapes](docs/screenshots/gallery.png)](docs/screenshots/gallery.png)

Remember a day at the lake, but not the year or the camera? Start with a person or a place, open the day in the timeline and see the photos together, even if they live in different folders. Pick the best frame from a burst and export a story that opens in a browser offline.

**photoorg** builds a local catalog alongside your existing archive. The photos can stay on a network share. Indexing, face analysis and browsing leave the originals in place. [Moving files to the trash and writing EXIF](#protecting-originals) require explicit approval and a verified backup.

> The web interface is in Russian. All screenshots show a separate demo archive of generated landscapes. No personal photos, faces or GPS data were used.

## Features

### Find a photo

- **Gallery and timeline.** Search by filename, folder, person, place, tag or year. Open a day from the timeline or use the calendar to spot gaps in a collection.
- **People.** Review groups of similar faces, confirm a name or defer a difficult match. Confirmed identities survive repeat detection. Multiple archives can share one people directory.
- **Places and trips.** Browse geotagged photos on a map. See whether a location came from the camera, a track or a manual correction. Review proposed matches before accepting them.
- **Events.** Group folders from a phone and a camera into one trip. Correct a time offset for a whole folder in the catalog without renaming files.

### Decide what to keep

- **Duplicates and bursts.** Separate byte-for-byte copies from similar frames. Compare two to four shots with synchronized zoom, inspect differences in metadata and choose which to keep.
- **Sharpness.** Review likely blurry photos first. Face detail can refine the ranking. A low score never deletes a file.
- **Stories.** Build a selection for a day, event or place. See why each frame was chosen, pin replacements and export a standalone HTML gallery or a PDF contact sheet.

### Work at your own pace

Scans are incremental. Thumbnail generation, duplicate detection and face analysis run as separate, resumable stages. The dashboard shows progress and decisions waiting for review. You can keep browsing while a stage runs.

## Screenshots

Select a screenshot to open the full PNG. The [bilingual gallery](docs/screenshots/README.md) explains each view and how to reproduce the captures.

| Archive dashboard · Сводка | Side-by-side comparison · Сравнение копий |
| --- | --- |
| [![Index coverage and pending reviews](docs/screenshots/dashboard.png)](docs/screenshots/dashboard.png) | [![Two versions of a scene and their file details](docs/screenshots/compare.png)](docs/screenshots/compare.png) |
| **Sharpness review · Резкость** | **Story editor · Истории** |
| [![Frames ranked by sharpness](docs/screenshots/sharpness.png)](docs/screenshots/sharpness.png) | [![A selection with a pinned frame and export controls](docs/screenshots/story.png)](docs/screenshots/story.png) |

<p align="center">
  <a href="docs/screenshots/day-mobile.png"><img src="docs/screenshots/day-mobile.png" alt="A day in the timeline on a phone" width="260"></a>
  &nbsp;
  <a href="docs/screenshots/photo-mobile.png"><img src="docs/screenshots/photo-mobile.png" alt="Photo preview, date correction and tags on a phone" width="260"></a>
</p>

## Getting started

Use **64-bit Python 3.14** and ExifTool. Keep SQLite databases on a local disk. A local folder or a mounted network share can hold the originals. Face models and the GeoNames dataset are optional for the first gallery.

### Windows

In a fresh checkout, run these commands in PowerShell from the repository root.

```powershell
git config core.hooksPath .githooks
py -3.14 -m venv .venv
.venv\Scripts\python -m pip install --require-hashes -r requirements.lock
.venv\Scripts\python -m pip install -e . --no-deps
.venv\Scripts\python scripts\fetch_exiftool.py --version 13.59 --expect-sha256 44b512b25af500724ba579d0a53c8fc5851628b692dd5e5d94ae4a15c2cba9ec
Copy-Item config.example.toml config.toml
```

1. In `config.toml`, set `[archive].path` to a folder of test photos. Keep the catalog, cache and backups outside that folder.
2. Set `[storage].previews` to an existing writable directory for large previews. Leave `[trash]` disabled while exploring.
3. Initialize the catalog and review the paths and permissions reported by `photoorg doctor`.

```powershell
.venv\Scripts\photoorg init
.venv\Scripts\photoorg doctor
```

Once the paths are correct, scan the folder, build the thumbnails and start the local web server.

```powershell
.venv\Scripts\photoorg scan
.venv\Scripts\photoorg thumbnails build
.venv\Scripts\photoorg serve
```

Open the session link printed in the terminal and select **Галерея** (Gallery). Keep the link private. Use `photoorg next` for suggested tasks and `photoorg --help` for the current command list.

For multiple collections, see [photoorg.example.toml](photoorg.example.toml). For Debian, use the [deployment guide](deploy/README.md) and [Linux lockfile](requirements.linux.lock). The server runs behind an HTTPS proxy over a Unix socket.

## Protecting originals

The web interface and CLI enforce the same checks. Moving a file to the trash or writing EXIF requires **a verified catalog backup no more than seven days old** and **a recorded acceptance test on copies**. A catalog backup protects your annotations. Keep a separate backup of the photos.

| Operation | What changes | How to recover |
| --- | --- | --- |
| Move to trash | The file moves to `[trash].path` on the same volume. A sync tool may propagate the removal to other devices. | `photoorg trash restore` checks the file hash. `photoorg trash purge` is permanent. |
| Write EXIF | `photoorg exif preview` shows proposed tags. `photoorg exif write` saves a copy, writes the original and verifies the result. | `photoorg exif rollback` restores the previous values. |
| Import annotations | `photoorg recovery apply` previews the import. Only `--write` saves changes. A conflict cancels the batch. | Review the plan and back up the catalog first. |

Create a backup with `photoorg backup create`. Only after completing the [acceptance procedure](docs/operations.md#предохранитель-корзины-и-записи-exif) on copies, record what you tested with `photoorg accept --note "…"`. Check the status with `photoorg accept` or `photoorg doctor`. Revoke approval with `photoorg accept --revoke`.

Before removing a person (`photoorg person forget`), clearing derived data (`photoorg purge derived`) or erasing the local archive data from a device (`photoorg privacy wipe`), review the [privacy guide](docs/privacy.md). It covers face data, exports, backups and replicas.

**Keep private data out of Git.** The catalog contains file paths, coordinates and biometric data. Leave `data/`, `config.toml`, `photoorg.toml` and personal images out of commits. The [pre-commit hook](.githooks/pre-commit) checks staged files for accidental disclosures.

## Architecture

```mermaid
flowchart LR
    CLI["CLI"] --> Core["Archive operations"]
    Browser["Browser"] --> Web["FastAPI + Jinja2"]
    Web --> Core
    Core --> Files["Photo folders"]
    Core --> Catalog[("Local SQLite catalog")]
    Core --> Cache["Thumbnails and previews"]
    Core --> People[("Shared people directory")]
```

Each archive has its own catalog, cache and writer lock. ExifTool reads metadata. ONNX Runtime runs face models on the CPU. Place names come from local data. For offline maps, set `[map].tiles` to `"pack"` with a local tile pack, or `"none"` for no basemap. The optional `"osm"` mode requests tiles online.

### Development

```powershell
.venv\Scripts\python -m pytest -q
.venv\Scripts\python -m ruff check src tests scripts
```

The fast suite excludes integration, live archive, model and manual tests. To recreate the screenshots, follow the [capture instructions](docs/screenshots/README.md#reproduce).

## Documentation

The operational guides are in Russian.

| Guide | Contents |
| --- | --- |
| [Русское описание](README.ru.md) | Full project overview in Russian |
| [Screenshots](docs/screenshots/README.md) | Desktop and mobile views with bilingual captions |
| [Operations](docs/operations.md) | Installation, analysis stages, diagnostics, backups and recovery |
| [Privacy](docs/privacy.md) | Storage, biometric data, replicas and deletion |
| [Debian deployment](deploy/README.md) | Installation, HTTPS and upgrades |

## Third-party licenses

The source is available for public viewing under the terms in [LICENSE](LICENSE). The [component register](docs/licenses.md) lists third-party licenses and the separate terms for optional InsightFace weights. Model weights are obtained separately.

Place names use [GeoNames](https://www.geonames.org/) data (`cities1000`, `admin1CodesASCII` and `countryInfo`, 2026-08-03 snapshot), licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

## Contributors

[Codex](https://github.com/codex) and [Claude](https://github.com/claude) assist with this project.
