"""Миграции схемы. Список только пополняется — существующие не редактируются."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


# --- 001. Ядро: источники архива, версии анализаторов, задания, аудит --------

CORE = """
CREATE TABLE archive_roots (
    id             INTEGER PRIMARY KEY,
    unc_path       TEXT    NOT NULL UNIQUE,
    host           TEXT,
    volume_serial  INTEGER,
    volume_label   TEXT,
    filesystem     TEXT,
    read_only      INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT    NOT NULL,
    last_seen_at   TEXT
);

-- Шесть атрибутов версии результата хранятся здесь, а не в каждой строке
-- результата (раздел 2.3). Результат без analysis_run_id невалиден.
CREATE TABLE analysis_runs (
    id             INTEGER PRIMARY KEY,
    stage          TEXT    NOT NULL,
    app_version    TEXT    NOT NULL,
    model_name     TEXT,
    model_sha256   TEXT,
    execution_provider TEXT,
    params_json    TEXT,
    seed           INTEGER,
    started_at     TEXT    NOT NULL,
    finished_at    TEXT,
    status         TEXT    NOT NULL DEFAULT 'running'
);
CREATE INDEX idx_analysis_runs_stage ON analysis_runs(stage, started_at);

CREATE TABLE job_results (
    id              INTEGER PRIMARY KEY,
    stage           TEXT    NOT NULL,
    media_id        INTEGER,
    analysis_run_id INTEGER REFERENCES analysis_runs(id),
    status          TEXT    NOT NULL,   -- pending|running|succeeded|failed|stale
    attempts        INTEGER NOT NULL DEFAULT 0,
    started_at      TEXT,
    heartbeat_at    TEXT,
    finished_at     TEXT,
    owner_pid       INTEGER,
    error_category  TEXT,
    error_text      TEXT,
    UNIQUE (stage, media_id)
);
CREATE INDEX idx_job_results_status ON job_results(stage, status);

CREATE TABLE audit_log (
    id           INTEGER PRIMARY KEY,
    action       TEXT    NOT NULL,
    object_type  TEXT    NOT NULL,
    object_id    INTEGER,
    old_value    TEXT,
    new_value    TEXT,
    author       TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    batch_id     TEXT
);
CREATE INDEX idx_audit_log_batch ON audit_log(batch_id);

-- Служебные значения приложения: версия схемы уже есть в schema_migrations,
-- сюда попадает всё остальное (последний run, состояние покоя и т.п.).
CREATE TABLE app_state (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT NOT NULL
);
"""


# --- 002. Индекс файлов и метаданных (этап 2) --------------------------------

MEDIA = """
CREATE TABLE scan_runs (
    id              INTEGER PRIMARY KEY,
    archive_root_id INTEGER NOT NULL REFERENCES archive_roots(id),
    mode            TEXT    NOT NULL,
    app_version     TEXT    NOT NULL,
    host            TEXT,
    pid             INTEGER,
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    status          TEXT    NOT NULL,   -- running|completed|interrupted|failed|paused-network
    counters_json   TEXT
);
CREATE INDEX idx_scan_runs_status ON scan_runs(status, started_at);

CREATE TABLE media_files (
    id                INTEGER PRIMARY KEY,
    archive_root_id   INTEGER NOT NULL REFERENCES archive_roots(id),
    rel_path          TEXT    NOT NULL,
    rel_path_key      TEXT    NOT NULL,   -- регистронезависимый ключ пути
    size              INTEGER,
    mtime_ns          INTEGER,
    state             TEXT    NOT NULL,
    format            TEXT,
    quick_key         TEXT,               -- размер + хеш первых и последних 64 КБ
    content_hash      TEXT,
    content_hash_algo TEXT,
    content_hash_at   TEXT,
    -- Идентичность файла: "<серийный номер тома>:<индекс файла>" в hex.
    -- Текст, а не число: индекс файла на SMB — 128-битный, в INTEGER не влезает,
    -- а INTEGER-affinity молча превратила бы его в REAL с потерей точности.
    file_identity     TEXT,
    first_seen_at     TEXT    NOT NULL,
    last_seen_at      TEXT,
    last_scan_run_id  INTEGER REFERENCES scan_runs(id),
    missing_streak    INTEGER NOT NULL DEFAULT 0,
    UNIQUE (archive_root_id, rel_path_key)
);
CREATE INDEX idx_media_files_state ON media_files(state);
CREATE INDEX idx_media_files_quick_key ON media_files(quick_key);
CREATE INDEX idx_media_files_content_hash ON media_files(content_hash);
CREATE INDEX idx_media_files_identity ON media_files(file_identity);

CREATE TABLE media_metadata (
    media_id            INTEGER PRIMARY KEY REFERENCES media_files(id) ON DELETE CASCADE,
    scan_run_id         INTEGER REFERENCES scan_runs(id),
    mime_type           TEXT,
    width               INTEGER,
    height              INTEGER,
    orientation         INTEGER,
    camera_make         TEXT,
    camera_model        TEXT,
    lens                TEXT,
    iso                 INTEGER,
    exposure_time       TEXT,
    f_number            REAL,
    focal_length        REAL,
    datetime_original   TEXT,
    datetime_source     TEXT,   -- exif|xmp|media-created|folder|mtime
    datetime_confidence TEXT,   -- high|medium|low
    timezone_offset     TEXT,
    gps_latitude        REAL,
    gps_longitude       REAL,
    gps_altitude        REAL,
    raw_json            TEXT,
    updated_at          TEXT    NOT NULL
);
CREATE INDEX idx_media_metadata_datetime ON media_metadata(datetime_original);

CREATE TABLE file_errors (
    id            INTEGER PRIMARY KEY,
    media_id      INTEGER REFERENCES media_files(id) ON DELETE CASCADE,
    scan_run_id   INTEGER REFERENCES scan_runs(id),
    rel_path      TEXT,
    stage         TEXT    NOT NULL,
    category      TEXT    NOT NULL,   -- access|disappeared|corrupt|unsupported|
                                      -- metadata-error|metadata-timeout|changed-during-read
    transient     INTEGER NOT NULL,
    os_error_code INTEGER,
    message       TEXT,
    attempts      INTEGER NOT NULL DEFAULT 1,
    first_seen_at TEXT    NOT NULL,
    last_seen_at  TEXT    NOT NULL,
    resolved_at   TEXT
);
CREATE INDEX idx_file_errors_open ON file_errors(resolved_at, transient, category);
CREATE INDEX idx_file_errors_media ON file_errors(media_id);
"""


# --- 003. Дубликаты: перцептивный хеш и группы копий (этап 2б) ---------------

DUPLICATES = """
-- Перцептивный хеш считается при первом полном чтении файла и живёт в
-- media_files, а не в таблице результатов: это свойство содержимого, а не
-- версионный вывод анализатора. Группы же версионные и ссылаются на
-- analysis_runs.
ALTER TABLE media_files ADD COLUMN phash TEXT;
ALTER TABLE media_files ADD COLUMN phash_algo TEXT;
CREATE INDEX idx_media_files_phash ON media_files(phash);

CREATE TABLE duplicate_groups (
    id                 INTEGER PRIMARY KEY,
    analysis_run_id    INTEGER NOT NULL REFERENCES analysis_runs(id),
    kind               TEXT    NOT NULL,   -- exact|near
    signature          TEXT,               -- content_hash для exact, phash для near
    member_count       INTEGER NOT NULL,
    preferred_media_id INTEGER REFERENCES media_files(id),
    preferred_reason   TEXT,
    -- Пути, оказавшиеся жёсткими ссылками на один файл, из группы убраны:
    -- это одно физическое содержимое, а не дубликат к удалению (раздел 9.2).
    hardlinks_collapsed INTEGER NOT NULL DEFAULT 0,
    created_at         TEXT    NOT NULL
);
CREATE INDEX idx_duplicate_groups_kind ON duplicate_groups(kind, member_count);

CREATE TABLE duplicate_members (
    group_id  INTEGER NOT NULL REFERENCES duplicate_groups(id) ON DELETE CASCADE,
    media_id  INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
    distance  INTEGER NOT NULL DEFAULT 0,  -- Хэмминг до предпочтительной копии
    PRIMARY KEY (group_id, media_id)
);
CREATE INDEX idx_duplicate_members_media ON duplicate_members(media_id);
"""


# --- 004. Класс близкой группы: копия, серия или разные кадры ----------------

GROUP_CLASS = """
-- Перцептивное расстояние не отличает пересохранённую копию от соседнего кадра
-- съёмки, а время съёмки отличает. Класс хранится у группы, а не подменяет
-- собой kind: kind говорит, КАК группа найдена, класс — насколько ей верить.
-- Значение suggested по смыслу раздела 2.4 плана: это предположение, а не факт.
ALTER TABLE duplicate_groups ADD COLUMN group_class TEXT NOT NULL DEFAULT 'copy';
CREATE INDEX idx_duplicate_groups_class ON duplicate_groups(group_class);
"""


# --- 005. Производные изображения: миниатюра и превью (этап 3) ---------------

DERIVATIVES = """
-- Кэш восстановим из БД и оригиналов, поэтому здесь хранится не изображение, а
-- то, чем оно описано: имя файла в кэше, версия конвейера и результат
-- декодирования. Версия конвейера в отдельной колонке, а не только внутри имени:
-- по ней выбираются файлы к пересчёту без разбора строк.
CREATE TABLE media_derivatives (
    media_id         INTEGER PRIMARY KEY REFERENCES media_files(id) ON DELETE CASCADE,
    analysis_run_id  INTEGER NOT NULL REFERENCES analysis_runs(id),
    pipeline_version TEXT    NOT NULL,
    cache_key        TEXT    NOT NULL,   -- относительный путь внутри кэша
    thumbnail_bytes  INTEGER,
    preview_bytes    INTEGER,
    -- Сетевой каталог превью может быть недоступен: этап не останавливается,
    -- превью помечается отложенным и достраивается повторным запуском.
    preview_state    TEXT    NOT NULL,   -- done|deferred
    source_width     INTEGER,
    source_height    INTEGER,
    color_mode       TEXT,
    oversized        INTEGER NOT NULL DEFAULT 0,
    decode_seconds   REAL,
    updated_at       TEXT    NOT NULL
);
CREATE INDEX idx_media_derivatives_preview ON media_derivatives(preview_state);
CREATE INDEX idx_media_derivatives_pipeline ON media_derivatives(pipeline_version);
"""


# --- 006. Ручная разметка и поиск по путям (этап 3б) -------------------------

REVIEW = """
-- История ручных коррекций даты. Строки не удаляются: отмена — это `revoked_at`,
-- иначе «обратимо» превращается в «удалено и забыто» (раздел 2.3 плана).
CREATE TABLE date_overrides (
    id           INTEGER PRIMARY KEY,
    scope_type   TEXT    NOT NULL,   -- media|folder
    scope_value  TEXT    NOT NULL,   -- id файла либо префикс относительного пути
    kind         TEXT    NOT NULL,   -- shift|replace
    seconds      INTEGER,            -- для shift
    value        TEXT,               -- для replace, ISO-8601
    reason       TEXT,
    author       TEXT    NOT NULL,
    batch_id     TEXT,
    created_at   TEXT    NOT NULL,
    revoked_at   TEXT
);
CREATE INDEX idx_date_overrides_active ON date_overrides(revoked_at, scope_type);

-- Действующая дата после применения коррекций. Отдельная таблица, а не выражение
-- в каждом запросе: коррекция папки затрагивает сотни файлов, но пересчитывается
-- один раз при её постановке, а лента и поиск обязаны работать одним индексом.
CREATE TABLE media_dates (
    media_id     INTEGER PRIMARY KEY REFERENCES media_files(id) ON DELETE CASCADE,
    effective_at TEXT,
    source       TEXT    NOT NULL,   -- metadata|shift|replace
    override_id  INTEGER REFERENCES date_overrides(id),
    updated_at   TEXT    NOT NULL
);
CREATE INDEX idx_media_dates_effective ON media_dates(effective_at);

CREATE TABLE media_tags (
    media_id   INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
    tag        TEXT    NOT NULL,
    author     TEXT    NOT NULL,
    created_at TEXT    NOT NULL,
    PRIMARY KEY (media_id, tag)
);
CREATE INDEX idx_media_tags_tag ON media_tags(tag);

-- Событие — это папка-источник. Имя по умолчанию равно имени папки и хранится
-- только тогда, когда человек его изменил.
CREATE TABLE events (
    rel_dir_key TEXT PRIMARY KEY,    -- регистронезависимый ключ папки
    rel_dir     TEXT NOT NULL,
    name        TEXT NOT NULL,
    author      TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- Поиск по тексту пути: имя файла и все родительские папки. Внешнего содержимого
-- нет намеренно — индекс перестраивается целиком за доли секунды на 47 тысячах
-- строк, а external content потребовал бы триггеров на media_files, то есть
-- расхода на каждой строке массового скана ради редкой операции поиска.
CREATE VIRTUAL TABLE path_tokens USING fts5(
    path,
    event,
    media_id UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 0'
);
"""


# --- 007. Резкость и серии кадров (этап 4a) ----------------------------------

QUALITY = """
-- Признаки, ковариаты и сводный score. Классов blurred/review/clear здесь нет
-- намеренно: пороги требуют размеченной выборки, а этап 4б исключён из первой
-- версии (решение 2026-08-02). Этап даёт порядок, а не приговор.
CREATE TABLE quality_results (
    media_id        INTEGER PRIMARY KEY REFERENCES media_files(id) ON DELETE CASCADE,
    analysis_run_id INTEGER NOT NULL REFERENCES analysis_runs(id),
    -- признаки
    laplacian_var   REAL,   -- дисперсия лапласиана, полный масштаб
    laplacian_half  REAL,   -- она же на половинном масштабе
    tenengrad       REAL,   -- энергия градиента Собеля
    reblur_ratio    REAL,   -- падение энергии после повторного размытия
    hf_mf_ratio     REAL,   -- отношение высоких частот к средним
    sharp_blocks    REAL,   -- доля резких блоков среди информативных
    informative     REAL,   -- доля информативных блоков в кадре
    score           REAL,   -- сводная оценка, больше — резче
    -- ковариаты, объясняющие смещение признаков
    iso             INTEGER,
    camera_model    TEXT,
    source_pixels   INTEGER,
    analysis_side   INTEGER,
    jpeg_quality    INTEGER,
    is_scan         INTEGER NOT NULL DEFAULT 0,
    -- Во сколько раз мелкий масштаб беднее крупного. Косвенный признак
    -- апскейла и «мыла»: у кадра, увеличенного после съёмки, на самом мелком
    -- масштабе информации нет. Прямого признака апскейла не существует —
    -- увеличенный кадр и размытый неразличимы по частотам, и заявлять
    -- «увеличен» отдельным флагом значило бы выдавать догадку за факт.
    detail_ratio    REAL,
    source          TEXT,   -- preview|original: откуда взяты пиксели
    updated_at      TEXT    NOT NULL
);
CREATE INDEX idx_quality_results_score ON quality_results(score);

-- Серия — кадры одной съёмки: одна камера, малый интервал, визуальная близость.
-- Лучший кадр выбирается по score, но человек может сменить выбор, и тогда
-- источник выбора становится manual (раздел 2.4 плана).
CREATE TABLE series (
    id              INTEGER PRIMARY KEY,
    analysis_run_id INTEGER NOT NULL REFERENCES analysis_runs(id),
    camera_model    TEXT,
    started_at      TEXT,
    finished_at     TEXT,
    member_count    INTEGER NOT NULL,
    best_media_id   INTEGER REFERENCES media_files(id),
    best_source     TEXT NOT NULL DEFAULT 'score',   -- score|manual
    created_at      TEXT NOT NULL
);
CREATE INDEX idx_series_started ON series(started_at);

CREATE TABLE series_members (
    series_id INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    media_id  INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
    rank      INTEGER NOT NULL,       -- 1 — лучший кадр серии
    PRIMARY KEY (series_id, media_id)
);
CREATE INDEX idx_series_members_media ON series_members(media_id);
"""


# --- 008. Лица, люди, прототипы и предложения (этап 6) -----------------------

FACES = """
-- Человек справочника. Псевдоним обязателен и уникален: отчёты уходят в
-- reports/ и не должны содержать настоящих имён (раздел 7 плана).
-- birth_year нужен ровно для одного: длины возрастного интервала прототипов
-- (до 12 лет — год, дальше — три года). Возраст нигде не распознаётся и не
-- показывается: это ввод человека, а не вывод модели (раздел 4 плана).
CREATE TABLE people (
    id              INTEGER PRIMARY KEY,
    name            TEXT    NOT NULL UNIQUE,
    alias           TEXT    NOT NULL UNIQUE,
    birth_year      INTEGER,
    notes           TEXT,
    -- Персональная поправка к порогам. Применяется только к тем, у кого набрано
    -- достаточно проверенных присвоений (раздел «Этап 6» плана).
    threshold_delta REAL    NOT NULL DEFAULT 0.0,
    active          INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);

-- Найденное лицо. Строка версионная: смена детектора пересоздаёт её целиком,
-- поэтому ручная разметка на неё НЕ ссылается (см. face_assignments).
-- Рамка и точки нормализованы к кадру: они не зависят от того, какой стороной
-- декодировался кадр при анализе.
CREATE TABLE face_detections (
    id              INTEGER PRIMARY KEY,
    media_id        INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
    analysis_run_id INTEGER NOT NULL REFERENCES analysis_runs(id),
    ordinal         INTEGER NOT NULL,
    bbox_x          REAL    NOT NULL,
    bbox_y          REAL    NOT NULL,
    bbox_w          REAL    NOT NULL,
    bbox_h          REAL    NOT NULL,
    landmarks       TEXT    NOT NULL,   -- пять нормализованных точек, JSON
    det_score       REAL    NOT NULL,
    face_px         REAL,               -- длинная сторона рамки в пикселях анализа
    sharpness       REAL,               -- дисперсия лапласиана выровненного лица
    frontality      REAL,               -- 1 — анфас, 0 — профиль
    quality         REAL,
    quality_bin     TEXT    NOT NULL,   -- low|mid|high
    truncated       INTEGER NOT NULL DEFAULT 0,
    crop_key        TEXT,
    created_at      TEXT    NOT NULL,
    UNIQUE (media_id, ordinal)
);
CREATE INDEX idx_face_detections_media ON face_detections(media_id);
CREATE INDEX idx_face_detections_bin ON face_detections(quality_bin, det_score);

-- Эмбеддинг хранится L2-нормализованным (раздел 6.3). preprocessing_id тут не
-- для красоты: пороги привязаны к нему, и вектор, посчитанный другим
-- препроцессингом, несравним с прежними.
CREATE TABLE face_embeddings (
    face_id          INTEGER PRIMARY KEY REFERENCES face_detections(id) ON DELETE CASCADE,
    vector           BLOB    NOT NULL,
    dim              INTEGER NOT NULL,
    model_name       TEXT    NOT NULL,
    model_sha256     TEXT    NOT NULL,
    preprocessing_id TEXT    NOT NULL
);

-- Ручное решение о лице. Якорь — геометрия рамки в кадре, а не строка
-- детекции: строки версионные и пересоздаются при смене модели, а
-- подтверждение и отрицание обязаны пережить пересчёт (раздел 2.3 плана).
-- face_id — производный кэш связи, он восстанавливается сопоставлением рамок.
--
-- Три статуса: `confirmed` — лицо принадлежит человеку; `rejected` — не этот
-- человек, подавляет предложения только по нему; `not-in-directory` —
-- лицо не принадлежит никому из справочника, подавляет все предложения.
CREATE TABLE face_assignments (
    id              INTEGER PRIMARY KEY,
    media_id        INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
    geom_key        TEXT    NOT NULL,
    person_id       INTEGER REFERENCES people(id) ON DELETE CASCADE,
    -- Тот же человек числом: у `not-in-directory` его нет, а NULL в SQLite не
    -- равен сам себе, и уникальность по person_id просто не сработала бы.
    person_key      INTEGER NOT NULL DEFAULT 0,
    status          TEXT    NOT NULL,
    source          TEXT    NOT NULL,   -- manual|batch
    similarity      REAL,
    margin          REAL,
    -- Присвоение, отложенное для проверки: в прототипы не идёт, метрики
    -- считаются на нём. Без этого признака измерение шло бы по тем же лицам,
    -- из которых построены прототипы, и всегда показывало бы отличный результат.
    validation_hold INTEGER NOT NULL DEFAULT 0,
    author          TEXT    NOT NULL,
    batch_id        TEXT,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL,
    face_id         INTEGER REFERENCES face_detections(id) ON DELETE SET NULL
);
CREATE UNIQUE INDEX idx_face_assignments_one
    ON face_assignments(media_id, geom_key, person_key);
CREATE INDEX idx_face_assignments_person ON face_assignments(person_id, status);
CREATE INDEX idx_face_assignments_face ON face_assignments(face_id);

-- Эталоны человека по возрастным интервалам. Медоиды подтверждённых лиц
-- интервала, а не первые подтверждённые и не усреднённый вектор: усреднение
-- размывает различия, а «первые» привязывают человека к одной съёмке.
CREATE TABLE person_prototypes (
    id              INTEGER PRIMARY KEY,
    person_id       INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    face_id         INTEGER NOT NULL REFERENCES face_detections(id) ON DELETE CASCADE,
    interval_start  INTEGER NOT NULL,
    interval_end    INTEGER NOT NULL,
    origin          TEXT    NOT NULL,   -- manual|batch
    analysis_run_id INTEGER NOT NULL REFERENCES analysis_runs(id),
    created_at      TEXT    NOT NULL,
    UNIQUE (person_id, face_id)
);
CREATE INDEX idx_person_prototypes_person ON person_prototypes(person_id, interval_start);

-- Предложение — производный результат: пересчитывается целиком и никогда не
-- смешивается с ручными решениями (раздел 2.4 плана).
CREATE TABLE face_suggestions (
    face_id              INTEGER PRIMARY KEY REFERENCES face_detections(id) ON DELETE CASCADE,
    analysis_run_id      INTEGER NOT NULL REFERENCES analysis_runs(id),
    person_id            INTEGER REFERENCES people(id) ON DELETE CASCADE,
    similarity           REAL,
    -- Отрыв от top-2 ДРУГОГО человека. Отрыв между прототипами одного человека
    -- признаком неуверенности не является: иначе чем лучше покрыт человек, тем
    -- хуже его margin.
    margin               REAL,
    votes                INTEGER,       -- прототипов человека выше нижнего порога
    zone                 TEXT    NOT NULL,   -- unknown|suggested|batch
    runner_up_id         INTEGER REFERENCES people(id) ON DELETE SET NULL,
    runner_up_similarity REAL,
    created_at           TEXT    NOT NULL
);
CREATE INDEX idx_face_suggestions_zone ON face_suggestions(zone, person_id, similarity);
"""


# --- 009. Face-aware резкость (этап 4в) --------------------------------------

FACE_QUALITY = """
-- Уточнение резкости по областям лиц. Отдельная таблица, а не колонки в
-- quality_results, по требованию плана: это «отдельная версия результата» со
-- своим analysis_run_id и своей версией признаков. Прогон 4a остаётся нетронутым
-- и пересчитывается независимо — иначе смена одного из двух анализаторов делала
-- бы недействительным и второй.
--
-- Строк здесь меньше, чем в quality_results: кадр без лиц уточнять нечем, и его
-- итоговой оценкой остаётся оценка 4a.
CREATE TABLE quality_face_results (
    media_id          INTEGER PRIMARY KEY REFERENCES media_files(id) ON DELETE CASCADE,
    analysis_run_id   INTEGER NOT NULL REFERENCES analysis_runs(id),
    -- Прогон детектора, по рамкам которого посчитаны области. Новая детекция
    -- сдвигает рамки, и прежние числа перестают относиться к делу.
    faces_run_id      INTEGER REFERENCES analysis_runs(id),
    faces             INTEGER NOT NULL,   -- рамок в кадре
    measured_faces    INTEGER NOT NULL,   -- из них достаточно крупных для замера
    sharp_faces       REAL,               -- доля измеренных лиц выше порога резкости
    -- «Главным» считается самое крупное лицо кадра, а не самое резкое: иначе
    -- признак «главное лицо резко» выполнялся бы на любом кадре, где хоть одно
    -- лицо из десяти попало в фокус.
    main_face_energy  REAL,               -- энергия градиента области главного лица
    main_face_reblur  REAL,               -- падение энергии главного лица после размытия
    main_face_px      REAL,               -- сторона его рамки в пикселях анализа
    faces_energy      REAL,               -- средняя энергия по измеренным лицам
    background_energy REAL,               -- энергия информативного фона вне рамок
    -- Отношение «лицо / фон». Здесь измеренное число, а не вывод «боке»: кадр с
    -- намеренно размытым фоном и кадр, где просто промахнулись мимо фона,
    -- по этому отношению неразличимы (ср. detail_ratio в quality_results).
    face_bg_ratio     REAL,
    score             REAL,               -- уточнённая сводная оценка кадра
    analysis_side     INTEGER,
    source            TEXT,               -- preview|original: откуда взяты пиксели
    updated_at        TEXT    NOT NULL
);
CREATE INDEX idx_quality_face_results_score ON quality_face_results(score);
"""


# --- 010. Координаты, места и офлайн-геокодирование (этап 7) -----------------

GEO = """
-- Одна строка на файл: действующая координата и её происхождение.
--
-- `source` различает не «откуда прочитали», а «чем эта координата является»:
-- `exif` — показания приёмника, `legacy-manual` — координата, дописанная
-- кампанией 2018 года по треку (раздел 3.1б плана), `manual` — ручная привязка
-- человеком, `inferred-track` — подбор этапа 7б. Смешивать их нельзя: у них
-- разная точность и разная цена ошибки.
--
-- Высота у `legacy-manual` не хранится вовсе. Измерено: значения лежат в
-- диапазоне −9879…+10711 м и местности не соответствуют. Записать их с пометкой
-- «недостоверно» значит рано или поздно показать их как высоту.
CREATE TABLE geo_points (
    media_id        INTEGER PRIMARY KEY REFERENCES media_files(id) ON DELETE CASCADE,
    analysis_run_id INTEGER NOT NULL REFERENCES analysis_runs(id),
    latitude        REAL    NOT NULL,
    longitude       REAL    NOT NULL,
    altitude        REAL,
    accuracy_m      REAL,
    source          TEXT    NOT NULL,   -- exif|xmp|legacy-manual|manual|inferred-track
    status          TEXT    NOT NULL,   -- confirmed|suggested (раздел 2.4)
    -- Признаки постфактум-геотеггинга, по которым принято решение. Хранятся
    -- строкой, потому что решение обязано быть объяснимым: «почему этот файл
    -- legacy» отвечается без повторного чтения оригинала.
    legacy_signals  TEXT,
    tagger          TEXT,               -- XMPToolkit, если он есть
    gps_datetime    TEXT,               -- GPSDateStamp+GPSTimeStamp, UTC: нужен этапу 7б
    altitude_suspect INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT    NOT NULL
);
CREATE INDEX idx_geo_points_source ON geo_points(source);
CREATE INDEX idx_geo_points_lat_lon ON geo_points(latitude, longitude);

-- Место. Ручное и вычисленное различаются полем kind, а не таблицей: у них одна
-- геометрия и одни операции. `name_source = manual` защищает название от
-- перезаписи при пересчёте кластеров (раздел «Этап 7» плана).
CREATE TABLE places (
    id              INTEGER PRIMARY KEY,
    name            TEXT    NOT NULL,
    name_source     TEXT    NOT NULL DEFAULT 'auto',   -- auto|manual
    kind            TEXT    NOT NULL,                  -- manual|cluster
    center_lat      REAL    NOT NULL,
    center_lon      REAL    NOT NULL,
    radius_m        REAL    NOT NULL,
    -- Ручные «Дом», «Дача», «Работа» исключаются из кластеризации: жилое место
    -- она систематически раздувает, а погрешность GPS рассыпает дом по этажам.
    exclude_from_clustering INTEGER NOT NULL DEFAULT 0,
    country_code    TEXT,
    country         TEXT,
    region          TEXT,
    city            TEXT,
    geocode_distance_m REAL,
    geocode_dataset TEXT,
    member_count    INTEGER NOT NULL DEFAULT 0,
    analysis_run_id INTEGER REFERENCES analysis_runs(id),
    merged_into     INTEGER REFERENCES places(id),
    active          INTEGER NOT NULL DEFAULT 1,
    author          TEXT,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);
CREATE INDEX idx_places_kind ON places(kind, active);

CREATE TABLE place_memberships (
    media_id        INTEGER PRIMARY KEY REFERENCES media_files(id) ON DELETE CASCADE,
    place_id        INTEGER NOT NULL REFERENCES places(id) ON DELETE CASCADE,
    distance_m      REAL,
    source          TEXT    NOT NULL,   -- manual-place|existing-place|cluster
    status          TEXT    NOT NULL,   -- confirmed|suggested
    analysis_run_id INTEGER REFERENCES analysis_runs(id),
    updated_at      TEXT    NOT NULL
);
CREATE INDEX idx_place_memberships_place ON place_memberships(place_id);

-- Кэш обратного геокодирования по пространственному ключу: соседние координаты
-- одного места дают один и тот же ответ, и справочник для них читается один раз.
-- Ключ — координата, огрублённая до сетки; он устойчив к перезапуску и не
-- зависит от порядка обработки.
CREATE TABLE geo_reverse_cache (
    key             TEXT PRIMARY KEY,
    latitude        REAL NOT NULL,
    longitude       REAL NOT NULL,
    country_code    TEXT,
    country         TEXT,
    region          TEXT,
    city            TEXT,
    distance_m      REAL,
    dataset         TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
"""


# --- 011. Внешние треки, поправки часов и кандидаты координат (этап 7б) ------

TRACKS = """
-- Реестр источников координат. Строка на «источник + устройство»: у OpenGTS
-- четыре устройства с разными периодами и разными владельцами, и смешивать их
-- нельзя — точки чужого телефона годятся только там, где владельцы были вместе.
--
-- `offset_seconds` и `offset_until` фиксируют компенсацию конкретного дефекта
-- импорта (run.php:68 интерпретировал локальное время повторно, +4 часа), а не
-- предположение: величина и граница обязаны попадать в отчёт, иначе через год
-- никто не объяснит, почему точки сдвинуты.
CREATE TABLE track_sources (
    id             INTEGER PRIMARY KEY,
    code           TEXT    NOT NULL UNIQUE,   -- "opengts:google-inc"
    kind           TEXT    NOT NULL,          -- gpx|opengts|phonetrack|photo-exif
    device         TEXT,
    owner          TEXT,                      -- чей это аппарат
    priority       INTEGER NOT NULL DEFAULT 100,   -- меньше — важнее при конфликте
    first_ts       INTEGER,
    last_ts        INTEGER,
    points         INTEGER NOT NULL DEFAULT 0,
    duplicates     INTEGER NOT NULL DEFAULT 0,
    rejected_json  TEXT,                      -- отброшено по категориям
    offset_seconds INTEGER NOT NULL DEFAULT 0,
    offset_until   INTEGER,                   -- граница действия поправки, эпоха
    origin         TEXT,                      -- файл или DSN без учётных данных
    digest         TEXT,                      -- контрольная сумма исходных данных
    imported_at    TEXT    NOT NULL
);

-- Точка трека. `ts_utc` — эпоха в секундах: сравнение времени в конвейере
-- должно быть арифметикой, а не разбором строк на каждом из двух миллионов
-- сравнений.
--
-- Уникальность по (источник, время, координата) делает импорт идемпотентным:
-- повторный запуск того же источника не создаёт вторых строк, а `duplicate`
-- помечает точку, перекрытую более приоритетным источником — она остаётся
-- видимой, но в подборе не участвует.
CREATE TABLE track_points (
    id              INTEGER PRIMARY KEY,
    track_source_id INTEGER NOT NULL REFERENCES track_sources(id) ON DELETE CASCADE,
    ts_utc          INTEGER NOT NULL,
    latitude        REAL    NOT NULL,
    longitude       REAL    NOT NULL,
    altitude        REAL,
    accuracy_m      REAL,
    speed_kph       REAL,
    duplicate       INTEGER NOT NULL DEFAULT 0,
    UNIQUE (track_source_id, ts_utc, latitude, longitude)
);
CREATE INDEX idx_track_points_time ON track_points(duplicate, ts_utc);

-- Поправка часов камеры: разность между тем, что записала камера, и настоящим
-- временем UTC. В ней слиты часовой пояс и ход часов — разделить их нельзя и не
-- нужно: сопоставлению с треком важна их сумма.
--
-- Строка НЕ изменяет `datetime_original`: для исправления самих дат существует
-- `date_overrides`, и смешивать два механизма нельзя (раздел 7б.2 плана).
CREATE TABLE geo_time_offsets (
    id              INTEGER PRIMARY KEY,
    scope_type      TEXT    NOT NULL,   -- folder-day|folder|camera-day|media
    scope_value     TEXT    NOT NULL,
    camera_model    TEXT,
    shoot_day       TEXT,
    seconds         INTEGER NOT NULL,
    method          TEXT    NOT NULL,   -- recovered-from-exif|solved|manual
    -- Во сколько раз медиана расстояния в оптимуме меньше медианы наихудшего
    -- сдвига. Меньше трёх — минимум плоский, и подобранное значение
    -- бессмысленно: человек весь день стоял на месте.
    fit_quality     REAL,
    samples         INTEGER,
    -- Разброс восстановленных значений внутри группы. У камеры без родного GPS
    -- он равен нулю: пакетная операция 2018 года применила один сдвиг ко всем
    -- кадрам дня. Ненулевой разброс выдаёт родной GPS-модуль.
    spread_seconds  INTEGER,
    analysis_run_id INTEGER REFERENCES analysis_runs(id),
    author          TEXT    NOT NULL,
    created_at      TEXT    NOT NULL,
    revoked_at      TEXT,
    UNIQUE (scope_type, scope_value, method)
);
CREATE INDEX idx_geo_time_offsets_scope ON geo_time_offsets(revoked_at, scope_type);

-- Предложенная координата до записи. Хранит не только результат, но и то, из
-- чего он получен: опорные точки, интервал до них и оценка неопределённости.
-- Без этого решение невозможно ни объяснить, ни воспроизвести.
CREATE TABLE geo_candidates (
    media_id        INTEGER PRIMARY KEY REFERENCES media_files(id) ON DELETE CASCADE,
    analysis_run_id INTEGER NOT NULL REFERENCES analysis_runs(id),
    latitude        REAL    NOT NULL,
    longitude       REAL    NOT NULL,
    track_source_id INTEGER REFERENCES track_sources(id),
    before_point_id INTEGER REFERENCES track_points(id),
    after_point_id  INTEGER REFERENCES track_points(id),
    gap_seconds     INTEGER,            -- до ближайшей опорной точки
    span_m          REAL,               -- расстояние между опорными точками
    uncertainty_m   REAL    NOT NULL,
    method          TEXT    NOT NULL,   -- interpolated|nearest|group-static
    -- Ключ съёмки: подтверждение идёт группами, а не по одному кадру. 27 тысяч
    -- индивидуальных решений в бюджет «час в неделю» не помещаются.
    group_key       TEXT,
    offset_seconds  INTEGER NOT NULL DEFAULT 0,
    offset_method   TEXT,               -- откуда взят сдвиг часов
    status          TEXT    NOT NULL,   -- suggested|confirmed|rejected
    author          TEXT,
    decided_at      TEXT,
    created_at      TEXT    NOT NULL
);
CREATE INDEX idx_geo_candidates_group ON geo_candidates(status, group_key);
"""


# --- 012. Журнал отмены ручных решений о лицах -------------------------------

FACE_UNDO = """
-- Снимок строки `face_assignments` до того, как её изменил пакет.
--
-- Без него «отмена пакета целиком» была неверным обещанием: пакет, перекрывший
-- прежнее ручное решение, снимал его насовсем, а отмена лишь удаляла строки
-- своего batch_id. Лицо, подтверждённое как человек B и переназначенное пакетом
-- человеку A, после отмены оставалось вообще без решения — терялась именно
-- ручная разметка, самая дорогая в проекте.
--
-- Внешние ключи каскадные намеренно: строка связывает кадр с человеком, то есть
-- является персональными данными. `person forget` и удаление кадра обязаны
-- уносить и её, иначе полное удаление человека оставляло бы след здесь.
CREATE TABLE face_assignment_undo (
    id              INTEGER PRIMARY KEY,
    batch_id        TEXT    NOT NULL,
    -- created  — строки не было, отмена её удаляет;
    -- replaced — строка была и переписана, отмена возвращает прежние поля;
    -- deleted  — строка была снята как несовместимая, отмена её восстанавливает.
    kind            TEXT    NOT NULL,
    media_id        INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
    geom_key        TEXT    NOT NULL,
    person_key      INTEGER NOT NULL,
    person_id       INTEGER REFERENCES people(id) ON DELETE CASCADE,
    status          TEXT,
    source          TEXT,
    similarity      REAL,
    margin          REAL,
    validation_hold INTEGER,
    author          TEXT,
    prev_batch_id   TEXT,
    created_at      TEXT,
    updated_at      TEXT,
    face_id         INTEGER,
    recorded_at     TEXT    NOT NULL
);
CREATE INDEX idx_face_assignment_undo_batch ON face_assignment_undo(batch_id);
"""


# --- 013. Каноническая действующая дата и устаревание по дате ----------------

EFFECTIVE_DATES = """
-- Одна действующая дата на весь проект.
--
-- До этого каждый этап собирал её сам: часть читала `media_dates.effective_at`,
-- часть — сырой `media_metadata.datetime_original`, а часть отбирала кадры по
-- уверенности исходной даты и поэтому теряла именно исправленные вручную кадры
-- (у них исходной даты может не быть вовсе). Разные этапы расходились в том,
-- когда снят один и тот же кадр.
--
-- Ручная коррекция получает собственный уровень уверенности `override`: это не
-- «высокая уверенность метаданных», а решение человека, и оно достовернее любой
-- записи камеры.
CREATE VIEW media_effective_dates AS
SELECT f.id                                     AS media_id,
       COALESCE(d.effective_at, mm.datetime_original) AS effective_at,
       CASE WHEN d.override_id IS NOT NULL THEN 'override'
            ELSE COALESCE(mm.datetime_confidence, 'unknown') END AS confidence,
       d.override_id                            AS override_id
FROM media_files f
LEFT JOIN media_metadata mm ON mm.media_id = f.id
LEFT JOIN media_dates    d  ON d.media_id  = f.id;

-- Кандидат координаты вычислен из даты кадра: и сама координата (по треку в
-- момент съёмки), и `offset_seconds` для `GPSDateStamp`. После коррекции даты
-- он описывает уже другой момент времени. Пометка не удаляет решение человека,
-- но запрещает записывать такую пару в оригинал: запись соединила бы новую дату
-- со старой координатой и дала бы несогласованные GPS-время и GPS-координату.
ALTER TABLE geo_candidates ADD COLUMN date_stale INTEGER NOT NULL DEFAULT 0;
"""


# --- 014. Состояние источника треков -----------------------------------------

TRACK_SOURCE_STATE = """
-- Выключенный в конфигурации источник переставал читаться, но его точки
-- оставались в `track_points`, участвовали в общей дедупликации и попадали в
-- `TrackIndex`. «Источник выключен» и «его данные больше не используются» —
-- разные утверждения, и первое не влекло второго.
ALTER TABLE track_sources ADD COLUMN active INTEGER NOT NULL DEFAULT 1;

-- Когда источник в последний раз прочитался целиком и чем закончилась последняя
-- попытка. Без этого прогон с отказавшим источником выглядел завершённым, а его
-- прежние точки — свежими.
ALTER TABLE track_sources ADD COLUMN last_success_at TEXT;
ALTER TABLE track_sources ADD COLUMN last_error TEXT;
"""


# --- 015. Замороженная проверочная выборка -----------------------------------

VALIDATION_MANIFEST = """
-- Список кадров, зафиксированный до первого запуска предложений: какие идут в
-- калибровку, какие отложены для проверки (раздел 12.4 плана).
--
-- Раньше отложенным считалось каждое пятое подтверждение по хешу геометрии
-- рамки. Это разбиение по кадру — ровно то, что раздел 12.4 запрещает: кадры
-- одной серии почти идентичны, а `geom_key` у них разные, поэтому копия
-- обучающего кадра оказывалась в проверочной выборке и завышала измеренную
-- precision на неизвестную величину.
--
-- Единица разделения — событие (папка архива), расширенное сериями: серия,
-- пересекающая границу папок, сливает эти папки в одну группу. Меньшая единица
-- пропускала бы near-duplicate кадры по обе стороны.
CREATE TABLE validation_manifest (
    media_id      INTEGER PRIMARY KEY REFERENCES media_files(id) ON DELETE CASCADE,
    group_key     TEXT    NOT NULL,
    held          INTEGER NOT NULL,   -- 1 — проверочная выборка, 0 — калибровка
    frozen_at     TEXT    NOT NULL,
    manifest_hash TEXT    NOT NULL
);
CREATE INDEX idx_validation_manifest_group ON validation_manifest(group_key);
"""


# --- 016. Мультибаза: проекция справочника и кэш чужих прототипов ------------

DIRECTORY_LINK = """
-- Владелец записи о человеке — общий справочник (`photoorg.directory`), а эта
-- таблица становится его проекцией: идентификатор строки равен
-- идентификатору справочника. Так `face_assignments.person_id` остаётся
-- ссылкой на справочник, а три существующих внешних ключа продолжают
-- указывать на локальную `people(id)` при PRAGMA foreign_keys = ON.
--
-- Версия справочника, из которой сделана проекция. NULL означает человека,
-- заведённого до появления справочника; `doctor` показывает таких отдельно.
ALTER TABLE people ADD COLUMN directory_version INTEGER;

-- Кэш прототипов ЧУЖИХ архивов. Свои лежат в person_prototypes и берут вектор
-- из face_embeddings — вторая копия того же вектора была бы лишней биометрией.
--
-- Это производная: DELETE и пересборка из справочника. Но содержимое —
-- биометрия, поэтому таблица входит и в `purge derived`, и в список мест,
-- которые обязан закрыть `person forget`.
CREATE TABLE directory_prototype_cache (
    id                INTEGER PRIMARY KEY,
    prototype_id      INTEGER NOT NULL,
    person_id         INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    vector            BLOB    NOT NULL,
    dim               INTEGER NOT NULL,
    model_name        TEXT    NOT NULL,
    model_sha256      TEXT    NOT NULL,
    preprocessing_id  TEXT    NOT NULL,
    interval_start    INTEGER NOT NULL,
    interval_end      INTEGER NOT NULL,
    origin_archive    TEXT    NOT NULL,
    directory_version INTEGER NOT NULL,
    created_at        TEXT    NOT NULL,
    UNIQUE (prototype_id)
);
CREATE INDEX idx_directory_cache_person ON directory_prototype_cache(person_id);
CREATE INDEX idx_directory_cache_model
    ON directory_prototype_cache(preprocessing_id, model_sha256);
"""


# --- 017. Кластеры лиц -------------------------------------------------------

FACE_CLUSTERS = """
-- Кластеры — производная целиком: `DELETE` и пересоздание, как `face_suggestions`.
-- Собственного человеческого состояния у них нет, поэтому здесь нет ни
-- сопоставления кластеров между пересчётами, ни миграции решений: всё
-- человеческое живёт в `face_assignments` и держится за `geom_key`.
--
-- Отсюда же следует, что пересчёт с другим eps ничего не разрушает: он стоит
-- три минуты и не может отменить ни одного подтверждения.
CREATE TABLE face_clusters (
    id               INTEGER PRIMARY KEY,
    analysis_run_id  INTEGER NOT NULL REFERENCES analysis_runs(id) ON DELETE CASCADE,
    label            INTEGER NOT NULL,   -- номер кластера внутри прогона
    size             INTEGER NOT NULL,
    core_size        INTEGER NOT NULL,   -- сколько членов были ядрами DBSCAN
    medoid_face_id   INTEGER REFERENCES face_detections(id) ON DELETE SET NULL,
    eps              REAL    NOT NULL,
    min_samples      INTEGER NOT NULL,
    -- Вероятный человек — подсказка, а не решение: считается голосованием уже
    -- имеющихся подтверждений и предложений среди членов. NULL — обычное
    -- состояние до первой разметки, а не отсутствие данных.
    likely_person_id INTEGER REFERENCES people(id) ON DELETE SET NULL,
    likely_votes     INTEGER NOT NULL DEFAULT 0,
    -- Сколько РАЗНЫХ подтверждённых людей оказалось внутри. Больше одного —
    -- кластер смешанный, и это факт, а не предположение: люди названы человеком.
    -- Запрет связи снимает прямое ребро между такими лицами, но соединиться они
    -- могут через третьи — DBSCAN связывает транзитивно. Поэтому смешение не
    -- предотвращается молча, а называется на экране и разбирается разделением.
    people_inside    INTEGER NOT NULL DEFAULT 0,
    -- Кластер, отделённый человеком от смешанного, помечается родителем: без
    -- этого «разделить» и «пересчитать» выглядят на экране одинаково.
    split_from       INTEGER REFERENCES face_clusters(id) ON DELETE SET NULL,
    created_at       TEXT    NOT NULL,
    UNIQUE (analysis_run_id, label)
);

CREATE TABLE face_cluster_members (
    cluster_id  INTEGER NOT NULL REFERENCES face_clusters(id) ON DELETE CASCADE,
    face_id     INTEGER NOT NULL REFERENCES face_detections(id) ON DELETE CASCADE,
    similarity  REAL,               -- сходство с медоидом кластера
    is_core     INTEGER NOT NULL,
    PRIMARY KEY (cluster_id, face_id)
);
CREATE INDEX idx_cluster_members_face ON face_cluster_members(face_id);
CREATE INDEX idx_face_clusters_size ON face_clusters(size DESC);
"""


# --- 018. Корзина: перенос файлов из архива и возврат обратно ---------------

TRASH = """
-- Пакет удаления. Файлы переносятся `os.replace` на том же томе, поэтому
-- операция стоит миллисекунды и обратима до `trash purge`.
--
-- Каталог пакета и `manifest.jsonl` в нём существуют независимо от этих таблиц:
-- восстановление обязано работать и тогда, когда база потеряна или повреждена.
-- Отсюда дублирование пути, размера и суммы в двух местах — это не избыточность,
-- а условие восстановимости.
CREATE TABLE trash_batches (
    batch_id   TEXT    PRIMARY KEY,       -- hex uuid, он же имя каталога пакета
    archive_id TEXT    NOT NULL,
    reason     TEXT    NOT NULL,          -- откуда пришло решение: duplicates|series|blur|manual
    root       TEXT    NOT NULL,          -- каталог пакета в корзине
    requested  INTEGER NOT NULL,
    moved      INTEGER NOT NULL DEFAULT 0,
    skipped    INTEGER NOT NULL DEFAULT 0,
    author     TEXT    NOT NULL,
    created_at TEXT    NOT NULL,
    -- Возврат и окончательное уничтожение — разные исходы, и оба обязаны быть
    -- различимы через год: `restored_at` означает «файлы снова в архиве»,
    -- `purged_at` — «файлов нет нигде».
    restored_at TEXT,
    purged_at   TEXT
);
CREATE INDEX idx_trash_batches_open ON trash_batches(purged_at, created_at);

-- Один перенесённый файл. `media_id` обнуляется, а не каскадит: запись о том,
-- что лежит в корзине, обязана пережить исчезновение строки кадра — иначе файл
-- остался бы на диске без единого следа о своём происхождении.
CREATE TABLE trash_items (
    id          INTEGER PRIMARY KEY,
    batch_id    TEXT    NOT NULL REFERENCES trash_batches(batch_id) ON DELETE CASCADE,
    media_id    INTEGER REFERENCES media_files(id) ON DELETE SET NULL,
    rel_path    TEXT    NOT NULL,
    trash_path  TEXT    NOT NULL,
    size        INTEGER NOT NULL,
    sha256      TEXT    NOT NULL,
    mtime_ns    INTEGER NOT NULL,
    -- moved — файл в корзине; restored — вернулся в архив; purged — уничтожен;
    -- changed-before-delete — содержимое изменилось между решением человека и
    -- переносом, файл не тронут; missing — исчез сам; failed — перенос не удался.
    status      TEXT    NOT NULL,
    detail      TEXT,
    created_at  TEXT    NOT NULL,
    resolved_at TEXT
);
CREATE INDEX idx_trash_items_batch ON trash_items(batch_id, status);
CREATE INDEX idx_trash_items_media ON trash_items(media_id, status);
"""


# --- 019. Запись в оригиналы: пакет, откат и снимок тегов -------------------

EXIF_WRITE = """
-- Пакет записи в оригиналы. До этапа 4 приложение файлы только переносило;
-- теперь оно меняет их содержимое, и это единственная необратимая операция,
-- у которой обратимость создаётся руками: копией оригинала и снимком тегов.
--
-- Копия лежит рядом с корзиной, на томе архива, и описана `manifest.jsonl` —
-- по тем же причинам, что и у корзины: база теряется и уничтожается
-- `privacy wipe`, а откатывать приходится файлы.
CREATE TABLE exif_write_batches (
    batch_id    TEXT    PRIMARY KEY,      -- hex uuid, он же имя каталога копий
    archive_id  TEXT    NOT NULL,
    -- tags — произвольные разрешённые теги; dates — действующая дата съёмки в
    -- EXIF; file-date — время изменения файла по дате съёмки. Три разных
    -- действия, а не флаг одного: у них разные последствия и разные защиты.
    kind        TEXT    NOT NULL,
    root        TEXT    NOT NULL,         -- каталог копий оригиналов
    args_path   TEXT,                     -- задание ExifTool, которым писали
    requested   INTEGER NOT NULL,
    written     INTEGER NOT NULL DEFAULT 0,
    skipped     INTEGER NOT NULL DEFAULT 0,
    failed      INTEGER NOT NULL DEFAULT 0,
    status      TEXT    NOT NULL,         -- planned|written|verified|failed|rolled-back
    author      TEXT    NOT NULL,
    created_at  TEXT    NOT NULL,
    finished_at TEXT,
    rolled_back_at TEXT
);
CREATE INDEX idx_exif_write_batches_open ON exif_write_batches(status, created_at);

-- Один файл пакета. Теги «до» хранятся снимком: откат обязан вернуть ровно то,
-- что было, включая отсутствие тега — иначе «отменить» означало бы «поставить
-- пусто», а это другое состояние.
--
-- `sha256_after` — то, чем файл стал. Откат сверяет его с текущим состоянием и
-- отказывается, если файл с тех пор менялся: тогда откат вернул бы теги поверх
-- чужой работы.
CREATE TABLE exif_write_items (
    id           INTEGER PRIMARY KEY,
    batch_id     TEXT    NOT NULL REFERENCES exif_write_batches(batch_id) ON DELETE CASCADE,
    media_id     INTEGER REFERENCES media_files(id) ON DELETE SET NULL,
    rel_path     TEXT    NOT NULL,
    backup_path  TEXT,                    -- копия оригинала до записи
    tags_before  TEXT    NOT NULL,        -- JSON: тег → прежнее значение или null
    tags_after   TEXT    NOT NULL,        -- JSON: тег → записанное значение
    sha256_before TEXT,
    size_before   INTEGER,
    mtime_ns_before INTEGER,
    sha256_after  TEXT,
    size_after    INTEGER,
    -- planned — в задании; written — записан и сверен; changed-before-write —
    -- файл изменился между планом и записью, не тронут; failed — ExifTool
    -- отказал; mismatched — записалось не то, что обещано; rolled-back — теги
    -- возвращены.
    status       TEXT    NOT NULL,
    detail       TEXT,
    created_at   TEXT    NOT NULL,
    resolved_at  TEXT
);
CREATE INDEX idx_exif_write_items_batch ON exif_write_items(batch_id, status);
CREATE INDEX idx_exif_write_items_media ON exif_write_items(media_id);
"""


# --- 020. Близкий круг и значимость кадра (этап 5) --------------------------

SIGNIFICANCE = """
-- Признак «человек из близкого круга». Владелец записи — общий справочник, эта
-- колонка проекции; смысл её один: кадр, на котором подтверждён такой человек,
-- удалять не предлагается никогда.
ALTER TABLE people ADD COLUMN inner_circle INTEGER NOT NULL DEFAULT 0;

-- Значимость кадра — ПРЕДСТАВЛЕНИЕ, а не таблица, и это решение, а не экономия.
-- Вердикт есть функция ручных решений о лицах и состава близкого круга; обе
-- величины меняются человеком в интерфейсе, в том числе на соседней вкладке.
-- Хранимая копия устаревала бы молча, а единственное, что делают с этим
-- вердиктом, — предлагают удалить файл. Свежесть по построению здесь дороже
-- скорости: показать вчерашний вердикт значит предложить удалить кадр, на
-- котором человек уже узнал своего.
--
-- Вердикт трёхзначный плюс отдельное состояние «лиц нет» (раздел 5.5 плана):
--
--   has-circle  — хотя бы одно лицо подтверждено за человека из круга;
--   no-circle   — по КАЖДОМУ лицу человек высказался, и ни одно не из круга;
--   undecided   — хотя бы одно лицо без человеческого решения;
--   no-faces    — лиц на кадре нет, правило к нему не применяется вовсе.
--
-- Наивная формула «нет подтверждённого лица из круга → малозначимо» превратила
-- бы функцию в измельчитель: при нулевой разметке малозначимыми оказались бы
-- все кадры с лицами. Поэтому в кандидаты попадает только `no-circle`.
--
-- `circle_suggested` — лица без решения, которым распознавание предполагает
-- человека из круга. В вердикт этот счётчик не входит (такой кадр и так
-- `undecided`), он существует ради объяснения: предположение остаётся
-- предположением и основанием для удаления не становится никогда.
--
-- COUNT(DISTINCT ...) вместо SUM(CASE ...): у одного лица бывает несколько
-- строк решений (отрицания по разным людям), и суммирование считало бы одно
-- лицо дважды.
CREATE VIEW media_significance AS
SELECT f.id AS media_id,
       COUNT(DISTINCT d.id) AS faces,
       COUNT(DISTINCT CASE WHEN a.status = 'confirmed' AND p.inner_circle = 1
                           THEN d.id END) AS circle_faces,
       COUNT(DISTINCT CASE WHEN a.status IN ('confirmed', 'not-in-directory')
                           THEN d.id END) AS decided_faces,
       COUNT(DISTINCT CASE WHEN a.id IS NULL AND sp.inner_circle = 1
                           THEN d.id END) AS circle_suggested,
       CASE
           WHEN COUNT(DISTINCT d.id) = 0 THEN 'no-faces'
           WHEN COUNT(DISTINCT CASE WHEN a.status = 'confirmed'
                                    AND p.inner_circle = 1 THEN d.id END) > 0
               THEN 'has-circle'
           WHEN COUNT(DISTINCT CASE WHEN a.status IN ('confirmed', 'not-in-directory')
                                    THEN d.id END) = COUNT(DISTINCT d.id)
               THEN 'no-circle'
           ELSE 'undecided'
       END AS verdict
FROM media_files f
LEFT JOIN face_detections d ON d.media_id = f.id
LEFT JOIN face_assignments a ON a.face_id = d.id
     AND a.status IN ('confirmed', 'not-in-directory')
LEFT JOIN people p ON p.id = a.person_id
LEFT JOIN face_suggestions s ON s.face_id = d.id AND s.zone IN ('suggested', 'batch')
LEFT JOIN people sp ON sp.id = s.person_id
WHERE f.state = 'indexed'
GROUP BY f.id;
"""


# --- 021. Решения о порогах распознавания (раздел 12.5) ---------------------

THRESHOLD_DECISIONS = """
-- Порог сходства и минимальный отрыв — не настройка, а решение, принятое по
-- измерению. Поэтому хранится не «текущее значение», а журнал: что было, что
-- стало, на каком множестве это измерено и какие числа человек видел, когда
-- решал. Настройка без этих полей через полгода неотличима от случайной правки
-- конфигурации.
--
-- `manifest_hash` обязателен: метрики, полученные на другом разделении,
-- сравнивать с этими нельзя, а решение без сравнения ничем не обосновано.
--
-- Действует последняя строка с `active = 1`. Отсутствие строк означает
-- умолчания `identity.py` — это законное состояние, а не пробел.
CREATE TABLE threshold_decisions (
    id               INTEGER PRIMARY KEY,
    similarity_high  REAL    NOT NULL,
    margin_min       REAL    NOT NULL,
    -- Метрики до и после — снимок JSON, а не ссылка на отчёт: отчёты лежат
    -- файлами в reports/, и решение обязано пережить их удаление.
    metrics_before   TEXT    NOT NULL,
    metrics_after    TEXT    NOT NULL,
    manifest_hash    TEXT    NOT NULL,
    holdout          INTEGER NOT NULL,
    distractors      INTEGER NOT NULL,
    note             TEXT,
    author           TEXT    NOT NULL,
    active           INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT    NOT NULL
);
CREATE INDEX idx_threshold_decisions_active ON threshold_decisions(active, id DESC);
"""


# --- 022. Реестр зависимостей: отпечаток входов производного (раздел 12.2) ---

ARTIFACT_STATE = """
-- При каком состоянии входов посчитан производный результат. Одна строка на
-- артефакт: история пересчётов уже есть в `analysis_runs`, а здесь нужен ответ
-- на единственный вопрос — «то ли, что лежит, соответствует тому, что есть
-- сейчас».
--
-- Хранится хеш входов, а не время. Время меняется от повторного прогона,
-- ничего не изменившего, и тогда каждый пересчёт объявлял бы устаревшими
-- соседей. Отсутствие строки означает «не отмечено» — честное состояние для
-- результатов, посчитанных до появления реестра, и оно отличается на экране от
-- «свежо».
CREATE TABLE artifact_state (
    artifact        TEXT PRIMARY KEY,
    dependency_hash TEXT NOT NULL,
    run_id          INTEGER REFERENCES analysis_runs(id) ON DELETE SET NULL,
    updated_at      TEXT NOT NULL
);
"""


# --- 023. Семейные истории: манифест подборки (этап 8) -----------------------

STORIES = """
-- Подборка кадров события. Хранится, потому что в ней есть человеческое
-- состояние: заменённый вручную кадр обязан пережить пересборку, иначе
-- «заменить» означало бы «заменить до следующего пересчёта».
--
-- Область уникальна: две подборки одной папки — это два ответа на один вопрос,
-- и выбирать между ними человеку не из чего. Пересборка обновляет ту же строку.
--
-- Оригиналы подборкой не затрагиваются никак: невыбранный кадр остаётся ровно
-- тем, чем был. Связи с корзиной и значимостью здесь нет и быть не должно.
CREATE TABLE story_manifests (
    id           INTEGER PRIMARY KEY,
    scope_type   TEXT    NOT NULL,          -- event|day|place
    scope_value  TEXT    NOT NULL,
    title        TEXT    NOT NULL,
    limit_frames INTEGER NOT NULL,
    -- Версия правила отбора: подборка, собранная другим правилом, — это другая
    -- подборка, и считать её той же молча нельзя.
    algorithm    TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL,
    UNIQUE (scope_type, scope_value)
);

CREATE TABLE story_items (
    manifest_id INTEGER NOT NULL REFERENCES story_manifests(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL,
    media_id    INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
    source      TEXT    NOT NULL,           -- auto|manual
    -- Почему кадр здесь. Без этого подборка — «система решила», и заменить в
    -- ней что-то осмысленно нельзя: непонятно, что именно отменяешь.
    reason      TEXT    NOT NULL,
    PRIMARY KEY (manifest_id, position)
);
CREATE INDEX idx_story_items_media ON story_items(media_id);
"""


# --- 024. Доля резких лиц: величина, ничего не различавшая --------------------

DROP_SHARP_FACES = """
-- `sharp_faces` считалась долей блоков лица с энергией выше SHARP_BLOCK_ENERGY —
-- порога, откалиброванного для блоков **кадра** (этап 4a). Средняя энергия
-- главного лица по архиву на порядок выше него, и на 38 096 кадрах величина
-- оказалась ниже единицы у 363: она занимала колонку, строку отчёта и строку на
-- странице кадра, не различая ничего.
--
-- Колонка удаляется, а не остаётся пустой: колонка с одними NULL — такое же
-- утверждение о наличии измерения, только молчаливое. Порог для областей лица
-- считается от их собственного распределения, и это работа калибровки (этап
-- 4б), а не строка в отчёте. На оценку удаление не влияет: `score` собран из
-- `main_face_energy` и `main_face_reblur`.
ALTER TABLE quality_face_results DROP COLUMN sharp_faces;
"""


# --- 025. Оценка возраста и пола лица (этап 6в) ------------------------------

FACE_ATTRIBUTES = """
-- Оценка, а не факт. Отдельная таблица со своим analysis_run_id — по тому же
-- правилу, что и остальные результаты анализаторов: смена модели обесценивает
-- прежние числа, и отличить «посчитано этой моделью» от «посчитано прошлой»
-- нужно уметь без догадок.
--
-- Строка есть у каждого рассмотренного лица, в том числе у слишком мелкого:
-- `gender IS NULL` означает «посмотрели, а мерить было нечего», и это не то же
-- самое, что отсутствие строки — «не смотрели». Иначе каждый следующий прогон
-- заново читал бы те же кадры ради тех же отказов.
--
-- Это персональные данные, производные от биометрии: они уходят вместе с
-- человеком по `person forget --purge` и перечислены в docs/privacy.md.
CREATE TABLE face_attributes (
    face_id         INTEGER PRIMARY KEY REFERENCES face_detections(id) ON DELETE CASCADE,
    analysis_run_id INTEGER NOT NULL REFERENCES analysis_runs(id),
    gender          TEXT,      -- male|female, оценка; NULL — рамка мельче порога
    gender_score    REAL,      -- уверенность выбранного класса, softmax
    age             REAL,      -- лет, оценка модели
    face_px         REAL,      -- сторона рамки в кадре анализа: почему отказ
    analysis_side   INTEGER,
    updated_at      TEXT NOT NULL
);
CREATE INDEX idx_face_attributes_run ON face_attributes(analysis_run_id);
"""


# --- 026. Известные периоды без съёмки ---------------------------------------

CALENDAR_NOTES = """
-- Календарь полноты объявляет пропуском месяц, в котором кадров нет, а в
-- соседних годах тот же месяц снимался. Правило детерминированное и без
-- статистики, но оно не знает того, что знает человек: в этот год не снимали
-- вовсе, камера лежала в ремонте, семья не выезжала.
--
-- Без места, куда это записать, календарь каждый месяц предлагает искать то,
-- чего никогда не было, и его перестают читать. Отметка не удаляет пропуск из
-- расчёта и не меняет чисел — она объясняет его рядом; поэтому здесь текст
-- человека, а не флаг «игнорировать».
CREATE TABLE calendar_notes (
    id          INTEGER PRIMARY KEY,
    -- Границы включительно, месяц в форме YYYY-MM: календарь считает по месяцам,
    -- и хранить сутки значило бы обещать точность, которой на экране нет.
    start_month TEXT    NOT NULL,
    end_month   TEXT    NOT NULL,
    note        TEXT    NOT NULL,
    author      TEXT    NOT NULL,
    created_at  TEXT    NOT NULL,
    CHECK (start_month <= end_month)
);
CREATE INDEX idx_calendar_notes_range ON calendar_notes(start_month, end_month);
"""


# --- 027. Чувствительные геозоны ---------------------------------------------

GEO_ZONES = """
-- Экспорт умеет огрублять координаты, но одинаково для любого места. Для дома,
-- школы, дачи или медицинского учреждения даже округлённая до километра точка
-- вместе с подписью места («Дача», «Поликлиника №3») говорит больше, чем точная
-- координата туристической достопримечательности: у последней тысячи посетителей,
-- а у первой один жилец.
--
-- Зона — круг с локальным названием и политикой. `hide` убирает координату
-- вовсе, `coarsen` огрубляет её сильнее общего правила, `allow` — явное
-- разрешение отдавать как есть (нужно, чтобы «зона заведена» не означало
-- автоматически «скрыто»: человек вправе сказать, что этот адрес не тайна).
--
-- Оригинальный EXIF зона не трогает никогда: это правило показа и выгрузки, а
-- запись в файлы архива идёт отдельной командой с копией и откатом.
CREATE TABLE geo_zones (
    id         INTEGER PRIMARY KEY,
    -- Название локальное и в выгрузки не попадает: «Дача Ивановых» в CSV
    -- сообщает ровно то, что зона и скрывает.
    name       TEXT    NOT NULL,
    center_lat REAL    NOT NULL,
    center_lon REAL    NOT NULL,
    radius_m   REAL    NOT NULL,
    -- hide|coarsen|allow
    policy     TEXT    NOT NULL,
    -- Знаков после запятой при `coarsen`. NULL — общее правило выгрузки.
    precision  INTEGER,
    note       TEXT,
    author     TEXT    NOT NULL,
    created_at TEXT    NOT NULL,
    CHECK (radius_m > 0),
    CHECK (policy IN ('hide', 'coarsen', 'allow'))
);
CREATE INDEX idx_geo_zones_policy ON geo_zones(policy);
"""


# --- 028. Курируемые события -------------------------------------------------

CURATED_EVENTS = """
-- Граница события до сих пор наследовалась от папки или дня. Реальная поездка
-- разрезана между камерой и телефоном и лежит в двух папках; длинная папка
-- «2019» содержит с десяток независимых эпизодов. Переименовывать каталоги ради
-- этого нельзя: они синхронизируются на девять устройств, и переименование
-- выглядит для синхронизаторов удалением с последующим созданием.
--
-- Поэтому курируемое событие — отдельный слой поверх папок, а не вместо них.
-- Оригиналы не двигаются, вычисленные группы остаются происхождением, и
-- автоматического предложения границ здесь нет: границу проводит человек, и
-- объяснение он пишет сам.
CREATE TABLE curated_events (
    id         INTEGER PRIMARY KEY,
    title      TEXT    NOT NULL,
    -- Почему граница проведена именно так. Через год «поездка» без объяснения
    -- не отличается от папки, и слой перестаёт что-либо добавлять.
    reason     TEXT,
    author     TEXT    NOT NULL,
    created_at TEXT    NOT NULL,
    updated_at TEXT    NOT NULL
);

-- Состав хранится ключами папок, а не списком кадров. Кадр, добавленный в папку
-- завтрашним сканом, обязан попасть в событие сам: иначе курируемое событие
-- начинает отставать от архива с первого же импорта.
CREATE TABLE curated_event_members (
    event_id    INTEGER NOT NULL REFERENCES curated_events(id) ON DELETE CASCADE,
    rel_dir_key TEXT    NOT NULL,
    rel_dir     TEXT    NOT NULL,
    position    INTEGER NOT NULL,
    PRIMARY KEY (event_id, rel_dir_key)
);
CREATE INDEX idx_curated_members_key ON curated_event_members(rel_dir_key);
"""


# --- 029. Сеансы сверки внешних источников -----------------------------------

RECONCILE_SESSIONS = """
-- Сверка внешней папки уже отвечала на вопрос «что там есть, чего нет у нас»,
-- но ответ нигде не оставался. Один и тот же телефонный backup приходилось
-- исследовать заново, а календарь не отличал непроверенный пропуск от
-- проверенного и объяснённого.
--
-- Сеанс связывает три вещи, которые до сих пор жили порознь: месяц пропуска,
-- конкретный носитель и решение человека о нём. Отпечаток снимка источника
-- хранится рядом: повторная сверка обязана показывать изменения источника, а
-- не пересказывать прежний результат.
CREATE TABLE reconcile_sessions (
    id           INTEGER PRIMARY KEY,
    -- Месяц календаря, ради которого сеанс открыт: ГГГГ-ММ.
    month        TEXT    NOT NULL,
    -- Идентификатор временного архива и путь носителя на момент сверки. Путь
    -- меняется от подключения к подключению, поэтому он справочный, а
    -- опознаётся источник отпечатком.
    scratch_id   TEXT    NOT NULL,
    source_path  TEXT    NOT NULL,
    -- SHA-256 отсортированного списка (путь, размер, сумма) внешней папки.
    fingerprint  TEXT    NOT NULL,
    files        INTEGER NOT NULL DEFAULT 0,
    exact_count  INTEGER NOT NULL DEFAULT 0,
    new_count    INTEGER NOT NULL DEFAULT 0,
    unverifiable INTEGER NOT NULL DEFAULT 0,
    undated      INTEGER NOT NULL DEFAULT 0,
    -- Решение человека: checked (источник проверен, нового нет),
    -- needs-import (нужен перенос вне photoorg) либо NULL — сеанс открыт.
    verdict      TEXT,
    note         TEXT,
    manifest     TEXT,
    author       TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL
);
-- Один источник на один месяц описывается одним сеансом: второй ряд про тот же
-- носитель означал бы два разных ответа на один вопрос.
CREATE UNIQUE INDEX idx_reconcile_sessions_one
    ON reconcile_sessions(month, scratch_id);
CREATE INDEX idx_reconcile_sessions_month ON reconcile_sessions(month);
"""


# --- 030. Индексы очереди лиц и счётчиков справочника -------------------------
#
# Оба порядка задавались запросами, для которых индекса не было, и оба
# выродились в полный проход (FINDINGS, 2026-08-09; замер на синтетической базе
# реального масштаба — 47 814 media_files, 113 117 face_detections):
#
#   * `unresolved_faces` сортирует по `quality DESC, id`, а индексов по
#     `face_detections` было два — по `media_id` и по `(quality_bin, det_score)`.
#     План брал первый и досортировывал временным B-деревом, поэтому `LIMIT 120`
#     не помогал: сортировать было нечем. 150 мс при нуле предложений и 252 мс
#     при 113 117; с индексом — 3 мс и 8 мс. Отбор `UNRESOLVED` пропускает 87 %
#     лиц, то есть первые сто двадцать подходящих лежат в начале индекса и
#     вырождения к полному проходу не будет. Цена — около 2 МБ;
#
#   * `list_people` считает предложения подзапросом `WHERE person_id = ? AND
#     zone <> 'unknown'`, а единственный индекс начинался с `zone`, причём
#     условие по нему — неравенство. Seek невозможен, выходил полный проход на
#     каждого человека: при 7 людях и 113 117 предложениях — 80 мс поверх ~90 мс
#     самой галереи, с индексом — 13 мс.
#
# `ANALYZE` в проекте не выполняется, `sqlite_stat1` пуст, поэтому
# альтернативному плану взяться неоткуда — индекс здесь и есть план.
FACE_QUEUE_INDEXES = """
CREATE INDEX idx_face_detections_quality ON face_detections(quality DESC, id);
CREATE INDEX idx_face_suggestions_person ON face_suggestions(person_id, zone);
"""


# --- 031. Очередь удалений производного кэша ---------------------------------
#
# Удаление вырезки лица — это исполнение обещания раздела 2.5: после
# подтверждения человеком лишняя копия биометрии не хранится. До появления этой
# таблицы удаление было эфемерным: `confirm` коммитил `crop_key = NULL`, а файл
# убирал уже после коммита обычным вызовом. Отказ доступа, ошибка ввода-вывода
# или падение процесса между этими двумя шагами оставляли файл (или живую строку
# индекса контейнеров) с биометрией, на которую больше ничто не ссылается:
# повторить удаление некому — прежний ключ не знает уже никто, а структурный
# `cache fsck` такую строку ошибкой не считает (FINDINGS, 2026-08-12).
#
# Строка заводится в той же транзакции, что обнуляет ссылку, и закрывается
# только после подтверждённого удаления и россыпью, и из контейнера. Пока она
# жива, удаление обязано быть повторено — этим и отличается очередь от списка в
# памяти вызывающего.
#
# `attempts`/`last_error` нужны не для отчёта: удаление, которое не удаётся
# третьи сутки, — это состояние, о котором обязан сказать `doctor`, а не тихо
# накапливающаяся биометрия.
CACHE_DELETIONS = """
CREATE TABLE cache_deletions (
    id           INTEGER PRIMARY KEY,
    kind         TEXT    NOT NULL,   -- thumbnails|face-crops
    cache_key    TEXT    NOT NULL,
    reason       TEXT    NOT NULL,   -- confirm|rescan|replace
    requested_at TEXT    NOT NULL,
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT,
    UNIQUE (kind, cache_key)
);
"""


# Прямое решение человека: подтверждения этого человека годятся в эталоны,
# независимо от того, приняты они по одному или названием кластера целиком.
# Отдельный флаг, а не переписывание `face_assignments.source`: источник решения
# — факт истории и в журнале обязан остаться тем, чем был. Решение переживает
# пересчёт прототипов, как и любое другое решение человека.
VOUCHED_PROTOTYPES = """
ALTER TABLE people ADD COLUMN prototypes_from_confirmed INTEGER NOT NULL DEFAULT 0;
"""


# --- 033. Индексы ссылок кандидата на опорные точки трека ---------------------
#
# `geo_candidates.before_point_id` / `after_point_id` — дочерние столбцы внешнего
# ключа на `track_points(id)`, и индекса по ним не было. Удаляя точку, SQLite
# обязан убедиться, что на неё никто не ссылается, и без индекса проходит для
# этого всю таблицу кандидатов — дважды на каждую удаляемую точку. Повторный
# импорт трека заменяет точки источника целиком, то есть удаляет их все.
#
# Замер 2026-10-12 (полная схема, SQLite 3.50.4, `tracks._drop_points`):
# 20 000 точек при 5 000 кандидатов — 7.76 с без индексов и 0.05 с с ними,
# 40 000 при 5 000 — 17.91 с и 0.11 с; 200 000 при 20 000 с индексами — 1.09 с.
# Зависимость без индексов линейна по обоим числам, и для рабочего трека в
# 1.39 млн точек при 5 366 кандидатах это около десяти минут под `catalog.lock`
# (оценка, не замер).
#
# До 2026-10-12 цена была не видна: тот же проход кончался `FOREIGN KEY
# constraint failed`, потому что ссылки никто не снимал, и повторный импорт
# после первого `geo candidates` был невозможен вовсе (см. `tracks._drop_points`).
CANDIDATE_POINT_INDEXES = """
CREATE INDEX idx_geo_candidates_before_point ON geo_candidates(before_point_id);
CREATE INDEX idx_geo_candidates_after_point ON geo_candidates(after_point_id);
"""


# Сумма первоначальной записи остаётся фактом истории. Неполный откат меняет
# байты сам, поэтому его подтверждённое состояние хранится отдельно: иначе
# следующий запуск принимает собственную работу за постороннюю подмену.
EXIF_ROLLBACK_STATE = """
ALTER TABLE exif_write_items ADD COLUMN rollback_sha256 TEXT;
ALTER TABLE exif_write_items ADD COLUMN rollback_attempted_at TEXT;
"""


# Отсрочка не является ответом о личности. Якорь переживает смену детекции,
# а исчезнувшая привязка остаётся видимой задачей вместо тихой потери решения.
FACE_DEFERRALS = """
CREATE TABLE face_deferrals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_id INTEGER NOT NULL REFERENCES media_files(id),
    geom_key TEXT NOT NULL,
    face_id INTEGER REFERENCES face_detections(id) ON DELETE SET NULL,
    reason TEXT NOT NULL DEFAULT '',
    until_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(media_id, geom_key)
);
CREATE INDEX idx_face_deferrals_face ON face_deferrals(face_id);
"""


# --- 036. Ревизии входов для кэша содержательных отпечатков ------------------
#
# Ревизия служит только ключом кэша, а не доказательством свежести результата:
# идемпотентный реимпорт меняет её, но хеш прежнего содержимого остаётся тем же.
# Триггеры видят любой SQL-писатель и откатываются вместе с его транзакцией.
DEPENDENCY_REVISIONS = """
CREATE TABLE dependency_input_revisions (
    input TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 0
);
INSERT INTO dependency_input_revisions (input) VALUES
    ('dates'), ('tracks'), ('geo-offsets'), ('faces-model'), ('prototypes'),
    ('directory-prototypes'), ('assignments'), ('thresholds'), ('circle'),
    ('people'), ('phash'), ('quality');
"""

# Список является частью неизменяемой миграции. Новое ребро реестра добавляет
# собственную миграцию триггеров, а не редактирует уже применённую схему.
for _table, _inputs in {
    "media_files": ("dates", "phash", "quality"),
    "media_metadata": ("dates", "phash"),
    "media_dates": ("dates",),
    "date_overrides": ("dates",),
    "track_sources": ("tracks",),
    "track_points": ("tracks",),
    "geo_time_offsets": ("geo-offsets",),
    "face_detections": ("faces-model",),
    "face_embeddings": ("faces-model",),
    "person_prototypes": ("prototypes",),
    "directory_prototype_cache": ("directory-prototypes",),
    "face_assignments": ("assignments",),
    "threshold_decisions": ("thresholds",),
    "people": ("circle", "people"),
    "quality_results": ("quality",),
    "quality_face_results": ("quality",),
}.items():
    _names = ",".join(f"'{name}'" for name in _inputs)
    for _operation in ("INSERT", "UPDATE", "DELETE"):
        DEPENDENCY_REVISIONS += (
            f"CREATE TRIGGER dependency_{_table}_{_operation.lower()} "
            f"AFTER {_operation} ON {_table} BEGIN "
            "UPDATE dependency_input_revisions SET revision=revision+1 "
            f"WHERE input IN ({_names}); END;\n")
del _table, _inputs, _names, _operation


# --- 037. Отмена ручной геопривязки -----------------------------------------
GEO_PLACE_UNDO = """
CREATE TABLE geo_place_batches (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    chosen INTEGER NOT NULL,
    placed INTEGER NOT NULL,
    replaced INTEGER NOT NULL,
    undone_at TEXT
);
CREATE TABLE geo_place_undo (
    batch_id TEXT NOT NULL REFERENCES geo_place_batches(id) ON DELETE CASCADE,
    media_id INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
    media_version TEXT NOT NULL,
    before_point TEXT,
    after_point TEXT NOT NULL,
    PRIMARY KEY (batch_id, media_id)
);
CREATE INDEX idx_geo_place_undo_media ON geo_place_undo(media_id);

-- Ранее рассчитанные опоры ещё могут ссылаться на разные источники, а
-- интерполяция через 180-й меридиан — на координату с другой стороны Земли.
-- Сохраняем решения человека, но требуем пересчёта перед их использованием.
UPDATE geo_candidates SET date_stale=1
WHERE media_id IN (
    SELECT c.media_id FROM geo_candidates c
    JOIN track_points b ON b.id=c.before_point_id
    JOIN track_points a ON a.id=c.after_point_id
    WHERE b.track_source_id<>a.track_source_id
       OR (c.method IN ('interpolated','group-static') AND abs(a.longitude-b.longitude)>180)
) OR (method='group-static' AND (analysis_run_id, group_key) IN (
    SELECT analysis_run_id, group_key FROM geo_candidates
    WHERE method='group-static'
    GROUP BY analysis_run_id, group_key
    HAVING COUNT(DISTINCT track_source_id)>1
));
"""


STORY_PEOPLE_AND_SEARCH_REVISIONS = """
CREATE TABLE story_item_people (
    manifest_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    PRIMARY KEY (manifest_id, position, person_id),
    FOREIGN KEY (manifest_id, position)
        REFERENCES story_items(manifest_id, position) ON DELETE CASCADE
);
CREATE INDEX idx_story_item_people_person ON story_item_people(person_id);
UPDATE story_items SET reason = 'первое появление'
WHERE reason GLOB 'первое появление:*';

INSERT INTO dependency_input_revisions(input, revision) VALUES ('search', 0);
CREATE TRIGGER search_media_insert AFTER INSERT ON media_files
WHEN NEW.state = 'indexed'
BEGIN
    UPDATE dependency_input_revisions SET revision=revision+1 WHERE input='search';
END;
CREATE TRIGGER search_media_delete AFTER DELETE ON media_files
WHEN OLD.state = 'indexed'
BEGIN
    UPDATE dependency_input_revisions SET revision=revision+1 WHERE input='search';
END;
CREATE TRIGGER search_media_update AFTER UPDATE OF state, rel_path ON media_files
WHEN (OLD.state = 'indexed' OR NEW.state = 'indexed')
     AND (OLD.state IS NOT NEW.state OR OLD.rel_path IS NOT NEW.rel_path)
BEGIN
    UPDATE dependency_input_revisions SET revision=revision+1 WHERE input='search';
END;
"""
for _operation in ("INSERT", "UPDATE", "DELETE"):
    STORY_PEOPLE_AND_SEARCH_REVISIONS += (
        f"CREATE TRIGGER search_events_{_operation.lower()} AFTER {_operation} ON events "
        "BEGIN UPDATE dependency_input_revisions SET revision=revision+1 "
        "WHERE input='search'; END;\n")


_EFFECTIVE_DATE = """
COALESCE((SELECT effective_at FROM media_dates WHERE media_id=media_files.id),
         (SELECT datetime_original FROM media_metadata WHERE media_id=media_files.id))
"""
_EFFECTIVE_SCORE = """
COALESCE((SELECT score FROM quality_face_results WHERE media_id=media_files.id),
         (SELECT score FROM quality_results WHERE media_id=media_files.id))
"""
WEB_LIVE_MEDIA = f"""
ALTER TABLE media_files ADD COLUMN effective_at TEXT;
ALTER TABLE media_files ADD COLUMN effective_score REAL;
ALTER TABLE media_files ADD COLUMN rel_dir_key TEXT GENERATED ALWAYS AS
  (rtrim(rel_path_key, replace(rel_path_key, char(92), ''))) VIRTUAL;
UPDATE media_files SET effective_at={_EFFECTIVE_DATE}, effective_score={_EFFECTIVE_SCORE};
CREATE INDEX idx_media_indexed_date ON media_files(effective_at, id) WHERE state='indexed';
CREATE INDEX idx_media_indexed_dir ON media_files(rel_dir_key, effective_at, id)
  WHERE state='indexed';
CREATE INDEX idx_media_indexed_score ON media_files
  ((effective_score IS NULL), effective_score, id) WHERE state='indexed';
CREATE INDEX idx_media_indexed_blur ON media_files(effective_score, id)
  WHERE state='indexed' AND effective_score IS NOT NULL;
DROP INDEX idx_series_members_media;
CREATE INDEX idx_series_members_media ON series_members(media_id, series_id);
CREATE INDEX idx_geo_candidates_group_key ON geo_candidates(group_key, status);
INSERT INTO dependency_input_revisions(input) VALUES ('ui-summary'), ('ui-geo');
"""
for _table, _field, _value_field, _expression in (
    ("media_metadata", "effective_at", "datetime_original", _EFFECTIVE_DATE),
    ("media_dates", "effective_at", "effective_at", _EFFECTIVE_DATE),
    ("quality_results", "effective_score", "score", _EFFECTIVE_SCORE),
    ("quality_face_results", "effective_score", "score", _EFFECTIVE_SCORE),
):
    for _suffix, _operation, _record in (
        ("insert", "INSERT", "NEW"), ("delete", "DELETE", "OLD"),
        ("update", f"UPDATE OF {_value_field}, media_id", "NEW"),
    ):
        _ids = ("OLD.media_id, NEW.media_id" if _suffix == "update"
                else f"{_record}.media_id")
        WEB_LIVE_MEDIA += (
            f"CREATE TRIGGER web_live_{_table}_{_suffix} AFTER {_operation} ON {_table} "
            f"BEGIN UPDATE media_files SET {_field}={_expression} WHERE id IN ({_ids}); END;\n")
for _table in ("media_derivatives", "series", "duplicate_groups", "face_suggestions",
               "file_errors", "audit_log", "geo_points", "places", "place_memberships",
               "geo_candidates"):
    _revision_keys = ("'ui-summary','ui-geo'" if _table.startswith("geo_")
                      or _table in ("places", "place_memberships") else "'ui-summary'")
    for _operation in ("INSERT", "UPDATE", "DELETE"):
        WEB_LIVE_MEDIA += (
            f"CREATE TRIGGER web_revision_{_table}_{_operation.lower()} "
            f"AFTER {_operation} ON {_table} BEGIN "
            "UPDATE dependency_input_revisions SET revision=revision+1 "
            f"WHERE input IN ({_revision_keys}); END;\n")


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "core", CORE),
    Migration(2, "media-index", MEDIA),
    Migration(3, "duplicates", DUPLICATES),
    Migration(4, "group-class", GROUP_CLASS),
    Migration(5, "derivatives", DERIVATIVES),
    Migration(6, "review", REVIEW),
    Migration(7, "quality", QUALITY),
    Migration(8, "faces", FACES),
    Migration(9, "face-quality", FACE_QUALITY),
    Migration(10, "geo", GEO),
    Migration(11, "tracks", TRACKS),
    Migration(12, "face-undo", FACE_UNDO),
    Migration(13, "effective-dates", EFFECTIVE_DATES),
    Migration(14, "track-source-state", TRACK_SOURCE_STATE),
    Migration(15, "validation-manifest", VALIDATION_MANIFEST),
    Migration(16, "directory-link", DIRECTORY_LINK),
    Migration(17, "face-clusters", FACE_CLUSTERS),
    Migration(18, "trash", TRASH),
    Migration(19, "exif-write", EXIF_WRITE),
    Migration(20, "significance", SIGNIFICANCE),
    Migration(21, "threshold-decisions", THRESHOLD_DECISIONS),
    Migration(22, "artifact-state", ARTIFACT_STATE),
    Migration(23, "stories", STORIES),
    Migration(24, "drop-sharp-faces", DROP_SHARP_FACES),
    Migration(25, "face-attributes", FACE_ATTRIBUTES),
    Migration(26, "calendar-notes", CALENDAR_NOTES),
    Migration(27, "geo-zones", GEO_ZONES),
    Migration(28, "curated-events", CURATED_EVENTS),
    Migration(29, "reconcile-sessions", RECONCILE_SESSIONS),
    Migration(30, "face-queue-indexes", FACE_QUEUE_INDEXES),
    Migration(31, "cache-deletions", CACHE_DELETIONS),
    Migration(32, "vouched-prototypes", VOUCHED_PROTOTYPES),
    Migration(33, "candidate-point-indexes", CANDIDATE_POINT_INDEXES),
    Migration(34, "face-deferrals", FACE_DEFERRALS),
    Migration(35, "exif-rollback-state", EXIF_ROLLBACK_STATE),
    Migration(36, "dependency-input-revisions", DEPENDENCY_REVISIONS),
    Migration(37, "geo-place-undo", GEO_PLACE_UNDO),
    # Старые наблюдавшиеся суммы не доказывают, что откат менял файл.
    Migration(38, "exif-rollback-retry-proof",
              "ALTER TABLE exif_write_items ADD COLUMN rollback_retry_sha256 TEXT;"),
    # Свод перепроверяет каждое намерение после захвата транзакции. Индексы
    # нужны, чтобы отсечь старую задачу без просмотра всех кадров и вырезок.
    Migration(39, "cache-live-key-indexes", """
        CREATE INDEX idx_media_derivatives_cache_key ON media_derivatives(cache_key);
        CREATE INDEX idx_face_detections_crop_key ON face_detections(crop_key)
            WHERE crop_key IS NOT NULL;
    """),
    # Старые группы разрешали разные хеши при одинаковом времени съёмки.
    # Пока следующий проход не разделит кадры заново, группа остаётся серией.
    Migration(40, "same-second-duplicate-safety", """
        UPDATE duplicate_groups
        SET group_class = 'series'
        WHERE kind = 'near' AND group_class = 'copy'
          AND EXISTS (
              SELECT 1 FROM duplicate_members m
              WHERE m.group_id = duplicate_groups.id AND m.distance > 0
          );
    """),
    # Отсрочка переживает пересоздание детекции, но без самого кадра
    # её не показать и не пересвязать. Сохраняем id и счётчик старых id:
    # идентификаторы отсрочек уже записаны в журнале действий.
    Migration(41, "face-deferrals-media-cascade", """
        CREATE TABLE face_deferrals_cascade (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            media_id INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
            geom_key TEXT NOT NULL,
            face_id INTEGER REFERENCES face_detections(id) ON DELETE SET NULL,
            reason TEXT NOT NULL DEFAULT '',
            until_at TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(media_id, geom_key)
        );
        INSERT INTO face_deferrals_cascade
            (id, media_id, geom_key, face_id, reason, until_at, created_at)
        SELECT id, media_id, geom_key, face_id, reason, until_at, created_at
        FROM face_deferrals;
        DELETE FROM sqlite_sequence WHERE name = 'face_deferrals_cascade';
        UPDATE sqlite_sequence SET name = 'face_deferrals_cascade' WHERE name = 'face_deferrals';
        DROP TABLE face_deferrals;
        ALTER TABLE face_deferrals_cascade RENAME TO face_deferrals;
        CREATE INDEX idx_face_deferrals_face ON face_deferrals(face_id);
    """),
    # Старый откат закрывал пакет, оставляя частично записанные кадры.
    Migration(42, "exif-reopen-mismatched-rollbacks", """
        UPDATE exif_write_batches
        SET status = 'failed', rolled_back_at = NULL
        WHERE rolled_back_at IS NOT NULL AND kind <> 'file-date'
          AND EXISTS (
              SELECT 1 FROM exif_write_items i
              WHERE i.batch_id = exif_write_batches.batch_id AND i.status = 'mismatched'
          );
    """),
    Migration(43, "significance-orphan-confirmations", """
        DROP VIEW media_significance;
        CREATE INDEX idx_face_assignments_orphan_media ON face_assignments(media_id)
            WHERE face_id IS NULL AND status = 'confirmed';
        CREATE VIEW media_significance AS
        SELECT media_id, faces, circle_faces + orphan_circle AS circle_faces,
               decided_faces, circle_suggested,
               CASE WHEN circle_faces + orphan_circle > 0 THEN 'has-circle'
                    WHEN faces = 0 THEN 'no-faces'
                    WHEN decided_faces = faces THEN 'no-circle'
                    ELSE 'undecided'
               END AS verdict
        FROM (
            SELECT f.id AS media_id, COUNT(DISTINCT d.id) AS faces,
                   COUNT(DISTINCT CASE WHEN a.status = 'confirmed' AND p.inner_circle = 1
                                       THEN d.id END) AS circle_faces,
                   COUNT(DISTINCT CASE WHEN a.id IS NOT NULL THEN d.id END) AS decided_faces,
                   COUNT(DISTINCT CASE WHEN a.id IS NULL AND sp.inner_circle = 1
                                       THEN d.id END) AS circle_suggested,
                   (SELECT COUNT(*) FROM face_assignments orphan
                    JOIN people op ON op.id = orphan.person_id
                    WHERE orphan.media_id = f.id AND orphan.face_id IS NULL
                      AND orphan.status = 'confirmed' AND op.inner_circle = 1) AS orphan_circle
            FROM media_files f
            LEFT JOIN face_detections d ON d.media_id = f.id
            LEFT JOIN face_assignments a ON a.face_id = d.id
                  AND a.status IN ('confirmed', 'not-in-directory')
            LEFT JOIN people p ON p.id = a.person_id
            LEFT JOIN face_suggestions s ON s.face_id = d.id AND s.zone IN ('suggested', 'batch')
            LEFT JOIN people sp ON sp.id = s.person_id
            WHERE f.state = 'indexed'
            GROUP BY f.id
        );
    """),
    Migration(44, "story-people-and-search-revisions", STORY_PEOPLE_AND_SEARCH_REVISIONS),
    Migration(45, "catalog-content-revisions", """
        DROP TRIGGER dependency_media_files_update;
        CREATE TRIGGER dependency_media_files_dates_update
        AFTER UPDATE OF id, rel_path, state ON media_files
        WHEN OLD.id IS NOT NEW.id OR OLD.rel_path IS NOT NEW.rel_path
            OR OLD.state IS NOT NEW.state
        BEGIN
            UPDATE dependency_input_revisions SET revision=revision+1 WHERE input='dates';
        END;
        CREATE TRIGGER dependency_media_files_phash_update
        AFTER UPDATE OF id, phash, phash_algo, content_hash, size ON media_files
        WHEN OLD.id IS NOT NEW.id OR OLD.phash IS NOT NEW.phash
            OR OLD.phash_algo IS NOT NEW.phash_algo OR OLD.content_hash IS NOT NEW.content_hash
            OR OLD.size IS NOT NEW.size
        BEGIN
            UPDATE dependency_input_revisions SET revision=revision+1 WHERE input='phash';
        END;
        CREATE TRIGGER dependency_media_files_quality_update
        AFTER UPDATE OF id ON media_files WHEN OLD.id IS NOT NEW.id
        BEGIN
            UPDATE dependency_input_revisions SET revision=revision+1 WHERE input='quality';
        END;
    """),
    Migration(46, "indexed-effective-media", WEB_LIVE_MEDIA),
    Migration(47, "geo-points-rtree", """
        CREATE VIRTUAL TABLE geo_points_rtree USING rtree(
            media_id, min_lat, max_lat, min_lon, max_lon
        );
        INSERT INTO geo_points_rtree
            SELECT media_id, latitude, latitude, longitude, longitude FROM geo_points;
        CREATE TRIGGER geo_points_rtree_insert AFTER INSERT ON geo_points BEGIN
            INSERT INTO geo_points_rtree VALUES
                (new.media_id, new.latitude, new.latitude, new.longitude, new.longitude);
        END;
        CREATE TRIGGER geo_points_rtree_delete AFTER DELETE ON geo_points BEGIN
            DELETE FROM geo_points_rtree WHERE media_id=old.media_id;
        END;
        CREATE TRIGGER geo_points_rtree_update
        AFTER UPDATE OF media_id, latitude, longitude ON geo_points BEGIN
            DELETE FROM geo_points_rtree WHERE media_id=old.media_id;
            INSERT INTO geo_points_rtree VALUES
                (new.media_id, new.latitude, new.latitude, new.longitude, new.longitude);
        END;
    """),
    Migration(48, "active-face-candidate-indexes", """
        CREATE INDEX idx_face_suggestions_contested ON face_suggestions(margin, face_id)
            WHERE person_id IS NOT NULL AND runner_up_id IS NOT NULL;
        CREATE INDEX idx_face_clusters_mixed ON face_clusters(size DESC, id)
            WHERE people_inside > 1;
    """),
    Migration(49, "track-outliers", """
        ALTER TABLE track_points ADD COLUMN outlier INTEGER NOT NULL DEFAULT 0;
        CREATE INDEX idx_track_points_kinematics ON track_points(track_source_id, ts_utc, id);
    """),
    Migration(50, "quality-peer-diagnostics", """
        ALTER TABLE quality_results ADD COLUMN peer_score REAL;
        ALTER TABLE quality_results ADD COLUMN clipped_fraction REAL;
        ALTER TABLE quality_results ADD COLUMN gradient_anisotropy REAL;
    """),
    Migration(51, "face-age-context", """
        ALTER TABLE face_suggestions ADD COLUMN interval_match INTEGER NOT NULL DEFAULT 0;
        INSERT INTO dependency_input_revisions (input) VALUES ('face-ages'), ('series-membership');
        CREATE TRIGGER dependency_face_ages_insert AFTER INSERT ON face_attributes BEGIN
            UPDATE dependency_input_revisions SET revision=revision+1 WHERE input='face-ages';
        END;
        CREATE TRIGGER dependency_face_ages_update AFTER UPDATE OF face_id, age ON face_attributes
        WHEN OLD.face_id IS NOT NEW.face_id OR OLD.age IS NOT NEW.age BEGIN
            UPDATE dependency_input_revisions SET revision=revision+1 WHERE input='face-ages';
        END;
        CREATE TRIGGER dependency_face_ages_delete AFTER DELETE ON face_attributes BEGIN
            UPDATE dependency_input_revisions SET revision=revision+1 WHERE input='face-ages';
        END;
        CREATE TRIGGER dependency_series_members_insert AFTER INSERT ON series_members BEGIN
            UPDATE dependency_input_revisions SET revision=revision+1 WHERE input='series-membership';
        END;
        CREATE TRIGGER dependency_series_members_update AFTER UPDATE OF series_id, media_id ON series_members
        WHEN OLD.series_id IS NOT NEW.series_id OR OLD.media_id IS NOT NEW.media_id BEGIN
            UPDATE dependency_input_revisions SET revision=revision+1 WHERE input='series-membership';
        END;
        CREATE TRIGGER dependency_series_members_delete AFTER DELETE ON series_members BEGIN
            UPDATE dependency_input_revisions SET revision=revision+1 WHERE input='series-membership';
        END;
    """),
)
