# Карта владельцев компонентов GaugeVision AI NG 4.0

Редакция 1.0 · 2026-11-30 · автор: chief-architect · основание: фактический код ветки `next-gen/architecture-v4` (baseline `142f540`), граф импортов `app/` построен по AST, а не по историческим схемам.

Статусы владения: **W** — владелец вносит изменения в своей ветке; **RO** — только чтение для всех, кроме владельца; **I** — интеграция: меняет только `chief-architect` в `next-gen/integration-v4`.

## 1. Правила

1. Чужой компонент не правится. Дефект или нужное изменение — запись в `_control/reports/REQUESTS.md` (от кого, кому, что, воспроизводящий тест). Допустимо приложить патч в каталоге отчётов отправителя: владелец применяет его сам.
2. Общие точки склейки (`app/main.py`, `app/config.py`, `app/db.py`) принадлежат `chief-architect`. Владелец компонента просит добавить маршрут, переменную окружения или столбец запросом с готовым фрагментом кода и тестом.
3. Данные между подсистемами передаются только через контракты (`app/ng_contracts`, `ARCHITECTURE_CONTRACTS.md`) и `SHARED_DATA_CONTRACT.md` v1.3. Прямой импорт чужих внутренностей допустим только по зависимостям из п. 3 (граф ниже), новых зависимостей без записи в ADR не добавлять.
4. Тесты компонента пишет его владелец в файлах `tests/test_<область>_*.py`; инфраструктуру приёмки (`pytest.ini`, маркеры, регистрация экспериментов, `tests/acceptance/`) ведёт `chief-architect`.
5. Каталоги отчётов: `reports/next_generation/architecture/` (chief-architect), `.../analytics/` (mathematical-research), `.../industrial/` (industrial-engineering). Файлы чужих каталогов не править.
6. `release/3.1`, ветки 1.0–3.1, `Research/vision-v4` (Sol), сайт, презентация, Figma, Tilda — вне программы, не менять.

## 2. Владельцы по модулям (факт кода)

| Компонент | Строк | Владелец | Статус | Примечание по фактическим зависимостям |
|---|---:|---|---|---|
| `app/vision.py` | 1439 | Sol | RO | CV-конвейер, калибровка, `angle_to_value`; импортирует `vision_engine` (цикл `vision` ↔ `vision_engine`, см. аудит) |
| `app/vision_engine/*` (`detector`, `estimators`, `profiles`, `registry`) | — | Sol | RO | профили Legacy/Eco/Balanced/Precision, `ModelRegistry`; подключение — только через `ng_contracts.runtime` |
| `app/autocal.py` | 477 | Sol | RO | автокалибровка (зависит от `vision`) |
| `app/multigauge.py` | 605 | Sol | RO | трекер Multi-Gauge (зависит от `vision`) |
| `models/`, `training_package_3090/` | — | Sol | RO | веса и обучение; `models/registry.json` — манифест, правится только Sol через регистрацию модели |
| `cv_next_gen/` (в т. ч. `benchmark_*`, `eval_*`, `train_needle`, `synthetic_generator`, `export_*`, `run_controlled_gpu`) | Sol | RO | оценка и обучение CV; каталог `cv_next_gen/` содержит и запускалки приёмки (`run_hmi_v31`, `run_ignition_v31`, `run_soak_v31`, `run_stage3_acceptance`, `summarize_acceptance`) — вызываются матрицей приёмки без изменения |
| `app/predictive_analytics.py` | 1146 | mathematical-research | W | зависит только от `contracts`, `db.utcnow_iso` |
| `app/prediction_events.py` | 124 | mathematical-research | W | чистый модуль без зависимостей |
| `app/dispatch_analyzer.py` | 728 | mathematical-research | W | диагностика первопричин и health score; читает `config`, `db.utcnow_iso` |
| `app/modernization_optimizer.py`, `app/ilp_solver.py` | 513 / 1380 | mathematical-research | W | оптимизация; `modernization_optimizer` импортирует `spec_generator` (обратная зависимость на документы, см. долг TD-06) |
| `app/stream_manager.py`, `app/streamer.py` | 1081 / 554 | industrial-engineering | W | захват потоков, воркеры, `FrameBroker` |
| `app/scada_gateway.py` | 1107 | industrial-engineering | W | Modbus TCP, карта регистров, слоты `modbus_slot` (слоты выдаёт `db`, I) |
| `app/store_forward.py` | 712 | industrial-engineering | W | Store-and-Forward, MQTT, отдельная БД `store_forward.db` |
| `app/security.py`, `app/auth.py`, `app/net_policy.py`, `app/request_limits.py`, `app/cert_gen.py`, `app/discovery.py` | 307/298/171/77/164/398 | industrial-engineering | W | безопасность и сеть; схема таблиц `users/sessions/audit_log` — в `db.py` (I) |
| `Dockerfile`, `run.py`, `run_demo.cmd`, `requirements*.txt`, `scripts/*.ps1`, `docs/OFFLINE_DEPLOYMENT.md` | — | industrial-engineering | W | развёртывание; версии зависимостей меняет industrial запросом на согласование совместимости с `ng_contracts` (pydantic ≥ 2) |
| `integrations/ignition/`, `docs/MODBUS_REGISTER_MAP.md` | — | industrial-engineering | W | проект Ignition и карта регистров |
| `app/db.py` | 1800 | chief-architect | I | единственный слой SQLite, миграции, `get_instrument_series` (используется analytics) |
| `app/contracts.py`, `app/ng_contracts/`, `app/db_migrations.py`, `app/quality_log.py` | 135 / новые | chief-architect | I | идентификация приборов, контракты NG, версионируемые миграции БД, журнал интервалов недостоверности |
| `app/forecast_calibration.py`, `app/investment_planner.py` (принято из analytics-v4), `app/anomaly_diagnosis.py` (EXPERIMENTAL, только в analytics-v4) | — | mathematical-research | W | библиотеки аналитики; подключение к сервису (`main.py`) выполняет chief-architect по запросу |
| `app/events.py` | 216 | chief-architect | I | журнал событий (kind: alarm, link, ack, config, calibration, instrument, prediction) |
| `app/config.py` | 475 | chief-architect | I | все константы и переменные окружения; новые добавляются по запросу |
| `app/main.py` | 3774 | chief-architect | I | `GaugeService` (строки 507–1878) и 85 маршрутов; зоны ответственности ниже |
| `app/multigauge_service.py` | 365 | chief-architect | I | склейка Multi-Gauge с сервисом (импортирует `multigauge`, `vision`) |
| `app/demo.py`, `app/panel_sim.py` | 737 / 139 | chief-architect | I | демопрофиль, `compute_live_states` (источник состояний качества), синтетический щит для тестов |
| `app/spec_generator.py`, `app/docx_builder.py` | 1004 / 377 | chief-architect | I | генерация ТЗ/DOCX; содержательные правила риск-текстов — запросом к mathematical-research |
| `static/` (пульт), `tests/` (инфраструктура), `reports/next_generation/architecture/` | — | chief-architect | I | UI пульта меняется только по подтверждённой потребности |
| `site/`, `deck/`, `tilda/`, `DESIGN.md`, `PRODUCT.md`, `archive/` | — | вне программы | RO | сайт и презентация не затрагиваются |

### Зоны внутри `app/main.py` (маршруты → ответственный за содержание)

| Группа маршрутов | Содержание | Кто вправе запросить изменение |
|---|---|---|
| `/api/cameras`, `/api/sources`, `/api/instruments`, `/api/phone`, `/ws/phone`, `/ws/dashboard` | источники, приборы, калибровка | Sol (калибровка/CV), industrial (потоки) |
| `/api/vision/*` | статус, модели, профиль | Sol |
| `/api/predictive/*`, `/api/dispatch/*`, `/api/optimizer/*`, `/api/passports` | аналитика | mathematical-research |
| `/api/scada/*`, `/api/auth/*`, `/api/architecture/*`, `/api/health`, `/api/cert`, `/api/discover` | SCADA, безопасность, сеть | industrial-engineering |
| `/api/events`, `/api/alarms`, `/api/demo/*`, `/api/specs/*` | журнал, демо, документы | chief-architect |

## 3. Фактический граф зависимостей `app/` (AST, 2026-11-30)

Стрелка «A → B» — A импортирует B. Пакеты и модули без входящих/исходящих связей опущены.

- Листья: `config`, `contracts`, `docx_builder`, `ilp_solver`, `prediction_events`, `request_limits`.
- `db → config, security`; `security → config`.
- Аналитика: `predictive_analytics → contracts, db`; `dispatch_analyzer → config, db`; `modernization_optimizer → config, contracts, db, ilp_solver, spec_generator`.
- Промышленный контур: `stream_manager → config, db, security, streamer`; `streamer → config, db, security`; `scada_gateway → config, db, demo, net_policy`; `store_forward → config, db`; `auth → config, db`.
- CV: `vision ↔ vision_engine` (цикл), `autocal → config, vision`; `multigauge → config, vision`; `multigauge_service → config, db, demo, multigauge, stream_manager, vision`; `events → config, db, vision` (только `vision._num`).
- Документы: `spec_generator → config, docx_builder, net_policy, stream_manager`.
- Корень: `main` импортирует все перечисленные подсистемы.

Единственный цикл — `vision ↔ vision_engine` (владелец Sol; устранение — запросом, не блокирует). Запрещённые новые зависимости (проверяются тестом `tests/test_architecture_rules.py`): аналитика (`predictive_analytics`, `prediction_events`, `dispatch_analyzer`, `ilp_solver`) не импортирует `main`, `stream_manager`, `scada_gateway`, `vision*`; `ng_contracts` не импортирует ничего из `app` кроме себя.

## 4. Матрица интерфейсов между владельцами

| Производитель → потребитель | Контракт | Где в коде | Контрактная модель |
|---|---|---|---|
| Sol (CV) → сервис | запись измерения `gv.reading/1`, `GaugeReading` | `main.GaugeService._on_reading` | `ng_contracts.Measurement`, `QualityStatus`, `RuntimeStamp` |
| Sol → сервис | калибровка прибора, ревизия | `instruments.calibration*`, `vision.angle_to_value` | `CalibrationRecord`, `CalibrationScale` |
| Sol → сервис | реестр моделей, профили | `vision_engine.registry/profiles`, `models/registry.json` | `ModelRegistryContract`, `RuntimeProfile` |
| сервис → analytics | ряд достоверных значений | `db.get_instrument_series`, `/api/instruments/{id}/trend` | `Measurement.is_analytics_grade()` |
| analytics → сервис | прогноз | `PredictiveAnalyzer.analyze_series` | `ForecastResult.from_legacy` |
| analytics → сервис/UI | диагностика, переходы прогноза | `DispatchAnalyzer`, `PredictionEventTracker` | `DiagnosticEvent` |
| analytics → документы/UI | план модернизации | `optimize_modernization_budget`, `modernization_plans` | `EngineeringPlan` |
| сервис → industrial | телеметрия, события | `scada_gateway`, `store_forward` | `gv.reading/1`, `gv.telemetry/1`, события § 3 |
| industrial → сервис | состояние потока, оптический балл | `stream_manager.info()`, `telemetry['quality']` | `QualityStatus.optical_score`, `conn_state` |

## 5. Что изменено относительно предварительной карты оркестратора

- Добавлены не названные в предварительной карте модули: `dispatch_analyzer` (→ mathematical-research), `discovery` (→ industrial-engineering), `autocal`, `multigauge` (→ Sol, так как зависят от `vision` и реализуют калибровку/трекинг), `multigauge_service`, `demo`, `panel_sim`, `events`, `spec_generator`, `docx_builder` (→ chief-architect, интеграция).
- Каталог `scripts/` содержит только установку и подготовку офлайн-пакета (`install_offline.ps1`, `prepare_offline_bundle.ps1` → industrial-engineering) и `make_panel_video.py` (→ chief-architect, тестовые материалы); CV-скрипты лежат в `cv_next_gen/` (Sol). Первая редакция карты ошибочно относила их к `scripts/`.
- `modernization_optimizer → spec_generator` — зависимость, нарушающая направление «аналитика не зависит от документов»; фиксируется как технический долг TD-06, владельцы согласуют устранение через `ng_contracts.EngineeringPlan`.
