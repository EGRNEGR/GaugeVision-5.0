# Архитектурный аудит GaugeVision AI (baseline 3.1 → NG 4.0)

Редакция 1.0 · 2026-11-30 · автор: chief-architect · baseline `142f540` (ветка `release/3.1`), ветка `next-gen/architecture-v4`. Аудит выполнен автором последующих изменений: это **не независимая проверка** собственных правок. Методы: AST-граф импортов `app/`, чтение кода, запуск 79 pytest-тестов и 5 скриптовых наборов на CPU, нагрузочное измерение SQLite (временная БД). Факты помечены источником; выводы без измерения названы оценками.

## 1. Карта пакетов и потоков данных

### 1.1. Слои (фактические, граф по AST)

```
L0  contracts (идентификация), ng_contracts (NG), config, db_migrations, ilp_solver, prediction_events, request_limits
L1  db (SQLite), security, quality_log
L2  CV: vision <-> vision_engine, autocal, multigauge          аналитика: predictive_analytics, dispatch_analyzer, modernization_optimizer
L3  ввод-вывод: streamer, stream_manager, scada_gateway (Modbus), store_forward (MQTT/S&F), net_policy, discovery, auth, cert_gen
L4  композиция: main.GaugeService (+ multigauge_service, events, demo, spec_generator, docx_builder), 85 маршрутов FastAPI, WS-хаб
L5  пульт: static/ (ES-модули)
```

Единственный цикл импортов — `vision` ↔ `vision_engine` (владелец Sol). Запрещённые направления закреплены тестом `tests/test_architecture_rules.py`.

### 1.2. Основной поток данных

1. Кадр: `streamer`/WS телефона → `stream_manager.FrameBroker` → `GaugeService._process_loop` (адаптивный FPS) → пул потоков (`vision.GaugePipeline` или Multi-Gauge) → `GaugeReading`.
2. `GaugeService._on_reading` строит запись `gv.reading/1`, применяет EMA-значение и калибровку (ревизия `calibration_rev`), рассылает в WS-хаб, создаёт `alarm` при смене зоны уставок (только по достоверному отсчёту), кладёт отсчёт в буфер БД (≤ 1 запись/с/прибор) и интервал недостоверности (новое).
3. Фоновые циклы: `_db_writer` (раз в секунду: пачка в SQLite), аналитика (прогноз `PredictiveAnalyzer` по `db.get_instrument_series`, `DispatchAnalyzer`, `PredictionEventTracker` → событие `prediction`), `scada_gateway` (карта регистров из состояния сервиса), `store_forward` (очередь MQTT), `_housekeeping` (раз в сутки `prune_history`).
4. Документы: `spec_generator` берёт агрегаты из `db.get_period_reading_stats`, план из `modernization_plans`, при наличии LLM — обогащение (`GAUGEVISION_LLM_BASE_URL` пуст по умолчанию).

## 2. Расхождения документации и кода

| № | Документ | Утверждение | Факт в коде | Действие |
|---|---|---|---|---|
| D1 | `AGENTS.md` | «сервис без тестов; `site/tests/` — единственные автотесты» | в `tests/` 17 файлов, 35 тестов pytest + 5 скриптовых наборов | зафиксировано; правка AGENTS.md вне владения программы (запрос оркестратору) |
| D2 | `app/__init__.py` | `__version__ = "1.0.0"` (отдаётся `/api/meta` и FastAPI) | продукт — 3.1 (`config.VISION_ENGINE_VERSION = "3.1.0"`) | не меняю: значение читают клиенты/тесты; вынесено в запрос (R-ARCH-07) |
| D3 | `docs/architecture.md`, `CONTEXT.md`, `docs/adr/*` | описывают лендинг (`GV.content`, `GV.page`), не сервис | архитектуры сервиса в репозитории не было | добавлены `ARCHITECTURE_AUDIT.md`, `COMPONENT_OWNERSHIP.md`, ADR |
| D4 | `SHARED_DATA_CONTRACT` § 2.1 | список кодов `invalid_reason` | `vision`/`vision_engine` порождают ещё `empty_dial`, `unreadable_dial`, `severe_glare`, `partial_occlusion`, `low_confidence`, `no_needle_candidate`, `no_valid_needle`, `neural_not_visible`, `fusion_*`, `track_ambiguous`, `ocr_unavailable` | закрыто таблицей `INVALID_REASON_CLASS` (контракты) |
| D5 | `SHARED_DATA_CONTRACT` § 4.4 | многоточечная калибровка `points` | `vision.angle_to_value` игнорирует `points` (закреплено тестом) | `points` — резерв в `CalibrationScale`, `is_computable_by_current_engine = False` |
| D6 | `SHARED_DATA_CONTRACT` § 4.2 | «ревизии калибровки хранятся» | хранились только текущая шкала и номер ревизии | введена `calibration_history`; прошлые ревизии 3.1 невосстановимы |
| D7 | `requirements.txt` | «Python 3.12», `pip install -r` | окружение без PyTorch/ultralytics запускает только OpenCV-путь; нейросетевые профили не проверяются | границы приёмки: профили Balanced/Precision — NOT_RUN/BLOCKED в окружении architecture |
| D8 | `dispatch_analyzer`, `predictive_analytics` | `level = "stale"` как значение уровня | `stale` — состояние качества, не тревога | разведено в контрактах (`legacy_level_to_axes`) |

## 3. Технический долг и риски (по влиянию на безопасность, надёжность, проверяемость)

Приоритет: **P0** — потеря данных/ложные показания/невоспроизводимая приёмка; **P1** — отказоустойчивость и поддержка; **P2** — качество кода. Статус: DONE (исправлено в ветке и проверено тестом), OPEN (не исправлено), REQUESTED (запрос владельцу), DEFERRED (отложено сознательно).

### 3.1. Проверяемость

| ID | Приор. | Находка | Доказательство | Статус |
|---|---|---|---|---|
| V-01 | P0 | В репозитории нет конфигурации pytest. Async-тесты не выполняются («async def functions are not natively supported»): 2 из 35 падали без `asyncio_mode=auto`. | `_logs/arch_baseline_tests.log` | DONE: `pytest.ini` (режим, маркеры, `-p no:cacheprovider`) |
| V-02 | P0 | 6 файлов тестов — скрипты (`main()`), pytest собирает из них 0 тестов (`test_acceptance_independent`, `test_final_integration`, `test_instruments_db`, `test_multigauge_api`, `test_tracks_e2e`, `test_cv_next_gen` — unittest, требует torch). «Зелёный pytest» не означал приёмку. | `pytest --collect-only` | DONE: Master Acceptance Suite запускает их как скрипты и разбирает `[PASS]/[FAIL]` |
| V-03 | P1 | Нет CI для сервиса (только `pages.yml` для сайта). | `.github/workflows` | OPEN (CI вне зоны; команды запуска — в `MASTER_ACCEPTANCE_PLAN.md`) |
| V-04 | P1 | Тесты возвращают `dict` (26 предупреждений `PytestReturnNotNoneWarning`): значения игнорируются, часть тестов задумана как отчёт. | вывод pytest | OPEN (тесты других владельцев; не критично) |
| V-05 | P1 | `tests/test_final_integration.py::monitoring_vs_optimizer` порогово по времени (`lag_max < 500 мс`); один из 4 прогонов в моей сессии упал (568 мс) при параллельной нагрузке соседних агентов, остальные 3 — 99–163 мс. | `_logs/script_test_final_integration.log` | OPEN: помечен FLAKY в результатах; решение — собственный порог под нагрузкой хоста запросом владельцу теста |
| V-06 | P1 | Окружение без PyTorch/ultralytics: CV-профили на нейросетях и `test_cv_next_gen` не исполняются. | `import torch` → `ModuleNotFoundError` | OPEN: BLOCKED в матрице |

### 3.2. Надёжность и данные (подробности — `DATA_MODEL.md`, `DATABASE_MIGRATION_REPORT.md`)

| ID | Приор. | Находка | Доказательство | Статус |
|---|---|---|---|---|
| R-DATA-01 | P0 | Единственное соединение SQLite под глобальной блокировкой: тяжёлый аналитический запрос останавливает запись телеметрии и все остальные обращения к БД. На 2 млн строк `get_period_reading_stats` держал блокировку 47,9 с, макс. задержка записи 47 900 мс. | `evidence/db_concurrency_single_conn.json` | DONE: читающее соединение; макс. задержка записи 41,7 мс (`db_concurrency_read_conn.json`) |
| R-DATA-02 | P0 | Схема без версии, без копии перед изменением, без проверки целостности. | `db.init_db` (3.1) | DONE: `db_migrations` |
| R-DATA-03 | P0 | Периоды недостоверности не фиксировались — в истории «дыры» без причины. | `_on_reading` (3.1) пишет только `valid` | DONE: `quality_intervals` |
| R-DATA-04 | P0 | Сбой записи пачки отсчётов: строки терялись (лог и отбрасывание). | `_flush_db` (3.1) | DONE: возврат в буфер (≤ 20 000 строк) + идемпотентная вставка |
| R-DATA-05 | P1 | `prune_history`: один `DELETE` по всей таблице под блокировкой, без агрегатов — кратковременные превышения терялись вместе с сырыми строками. | `db.prune_history` (3.1) | DONE: свёртка в почасовые агрегаты фрагментами |
| R-DATA-06 | P1 | `events` (с BLOB-стоп-кадрами), `audit_log`, `auto_spec_triggers` без срока хранения. | отсутствие `DELETE` | OPEN: по умолчанию данные не удаляются; решение по сроку — за владельцем развёртывания |
| R-DATA-07 | P1 | Двойной источник истины калибровки/уставок основного прибора (`cameras` и `instruments`), синхронизируются вручную. | `update_camera`/`update_instrument` | DONE (диагностика): `check_consistency`; устранение дублирования — OPEN (изменение API 3.1) |
| R-DATA-08 | P1 | Рост без агрегации: ≈ 18 МБ/сутки/прибор при 1 записи/с (≈ 1,6 ГБ за 90 суток). | измерение 213 Б/строку | PARTIAL: агрегаты после 90 суток; частота записи — OPEN |
| R-DATA-09 | P2 | `get_period_reading_stats`: ≈ 47 с на 2 млн строк (две сортировки оконных функций по `UNION ALL`). | `evidence/…` | OPEN (не блокирует запись после R-DATA-01) |
| R-DATA-10 | P2 | Миграция старой схемы `cameras`: `INSERT INTO cameras_new SELECT *` зависит от порядка столбцов. | `db.init_db` | OPEN (путь для баз до `video_file`; покрыт `test_final_integration::migration_from_real_old_code`) |
| R-SAF-01 | P1 | Буфер отсчётов в памяти ≤ 1 с (+ повтор): при аварийном завершении процесса последние отсчёты теряются; `synchronous=NORMAL` — при потере питания возможна потеря последних зафиксированных транзакций без порчи БД. Ужесточение не выполнялось (не ослабляю и не усиливаю без измерения стоимости). | свойства WAL/NORMAL | OPEN (решение развёртывания) |
| R-ARCH-01 | P1 | Глобальные синглтоны (`main.service`, `db._conn`, `vision._YOLO`, реестр моделей): тесты влияют друг на друга; незакрытое соединение после упавшего теста подвешивает следующий. Наблюдалось при разработке тестов миграций. | `db._conn` | PARTIAL: фикстуры закрывают соединение; архитектурное устранение — DEFERRED |

### 3.3. Структура

| ID | Приор. | Находка | Доказательство | Статус |
|---|---|---|---|---|
| A-01 | P1 | `app/main.py` — 3774 строки, `GaugeService` 1370 строк, 85 маршрутов, смешаны оркестрация камер, аналитика, SCADA, документы. | `wc -l`, AST | DEFERRED (ADR-001): дробить только по подтверждённой проблеме; зоны ответственности описаны в карте владельцев |
| A-02 | P2 | Цикл `vision` ↔ `vision_engine`. | граф импортов | REQUESTED (Sol, ветка read-only) |
| A-03 | P1 | `events` импортирует приватную `vision._num` — журнал событий тянет за собой стек CV. | `app/events.py` | OPEN (правка у Sol/архитектора; код `_num` дублируется ещё 6 раз) |
| A-04 | P1 | `modernization_optimizer` импортирует `spec_generator` (из-за `DIGITAL_SENSOR_CATALOG`, `pick_digital_replacement`), а тот — `stream_manager` (OpenCV): чистая оптимизация зависит от видеозахвата. | граф импортов | REQUESTED (mathematical-research): вынести каталог в отдельный модуль данных |
| A-05 | P2 | Дубли вспомогательных функций «конечное число»: `db._clean_float`, `dispatch_analyzer._finite_float`, `modernization_optimizer._finite`, `prediction_events._num`, `predictive_analytics._finite`, `vision._num`, `main._round`. | grep | DONE частично: `ng_contracts.finite_or_none` как единая точка для новых модулей |
| A-06 | P2 | `config`: 49 чтений окружения при импорте и одновременно динамические геттеры (`get_db_path`, `DB_PATH` обновляется `configure_runtime`): два источника значения. | `config.py` | OPEN |
| A-07 | P2 | `except Exception` проглатывает ошибки: 12 в `main.py`, 8 в `scada_gateway`, 2 в `store_forward`, 1 в `stream_manager`. | grep | OPEN (оценить по месту; промышленные модули — industrial-engineering) |

### 3.4. Безопасность (справочно; владелец — industrial-engineering, SEC-01)

- Стендовые пароли (`GaugeAdmin!2026` и др.) заданы в `config.py` по умолчанию; вне деморежима `auth.bootstrap_default_users` их не принимает и создаёт случайные с записью в `initial_credentials.txt` (проверено чтением кода и тестом `test_acceptance_independent::production_*`).
- `.gv_secret.key` и `initial_credentials.txt` лежат рядом с БД; резервные копии (`<каталог БД>/backups`) содержат зашифрованные URL камер — ключ и копии хранить раздельно.
- Лицензия: `gauge_yolov8.pt` — AGPL-3.0 (Ultralytics) по манифесту реестра; для закрытого распространения требует отдельного решения (риск лицензии, не измерялся юридически).

## 4. Целевая архитектура

Модульный монолит (ADR-001): один процесс, слои L0–L5 (см. § 1.1), однонаправленные зависимости, обмен между ветками через `ng_contracts`. Не вводятся: микросервисы, брокер сообщений внутри узла, PostgreSQL/TimescaleDB (ADR-002). Структурные цели без переписывания:

1. Границы закреплены тестом; новые зависимости — только через запись в ADR.
2. `main.py`: выносить маршруты и подсервисы только по подтверждённой проблеме; сначала — устранить A-03/A-04 (малые изменения у владельцев).
3. Данные: версионируемые миграции — единственный способ менять схему; новые таблицы с `NULL` вместо фиктивных значений.
4. Приёмка: Master Acceptance Suite — единственная точка «принято/не принято».

## 5. Что реализовано в этой итерации (без переписывания проекта)

`app/ng_contracts` (контракты), `app/db_migrations.py`, `app/quality_log.py`, изменения `app/db.py` (читающее соединение, история калибровки, интервалы недостоверности, агрегаты хранения, идемпотентная запись, `check_consistency`, `backup_now`), `app/main.py` (запись расширенных полей отсчёта и интервалов, повтор записи при сбое), `pytest.ini`, `tests/` (контракты, архитектурные правила, миграции, каркас приёмки). Все изменения аддитивны, код 3.1 читает мигрированную базу (проверено).

## 6. Ограничения аудита

- Не проверены: реальные камеры, GPU, Ignition/SCADA, брокер MQTT, нейросетевые профили (нет PyTorch в окружении) — см. NOT_RUN/BLOCKED в `ACCEPTANCE_RESULTS.json`.
- Оценки роста БД экстраполированы по измерению на синтетике, объектные данные отсутствуют.
- Ветка Sol (`next-gen/vision-v4`) не интегрирована и не проверялась в этом аудите.
