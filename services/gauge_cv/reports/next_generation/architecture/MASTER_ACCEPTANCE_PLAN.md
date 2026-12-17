# Master Acceptance Suite (QA-01)

Редакция 1.0 · 2026-11-30 · автор: chief-architect. Набор разработан и запускается автором изменений: результаты — **не независимый аудит**; независимая приёмка требует отдельного исполнителя и запечатанных данных (BLOCKED, см. § 6).

## 1. Принципы

1. **Непроверяемое не получает PASS.** Нет оборудования/стенда/данных — `BLOCKED`; уровень не запускали — `NOT_RUN`; смесь проверенного и непроверенного в области — `PARTIAL`.
2. **Окружение принудительно CPU** (`CUDA_VISIBLE_DEVICES=""`, `GAUGEVISION_DEVICE=cpu`); CPU-тяжёлое — по замку `cpu-heavy`.
3. **Один раннер — один результат**: `tests/acceptance/run_acceptance.py` пишет `ACCEPTANCE_RESULTS.json` (git sha, чистота дерева, версии библиотек, железо, команда, статус каждого случая, лог).
4. **Скриптовые наборы включены**: 5 файлов-скриптов, которые pytest не собирает (`test_final_integration`, `test_acceptance_independent`, `test_multigauge_api`, `test_instruments_db`, `test_tracks_e2e`), запускаются раннером как программы; случаи могут отвечать только за свои подслучаи (`[PASS]/[FAIL]`).
5. **Независимость наборов данных**: набор, использованный для настройки, независимым не объявляется (§ 5).

## 2. Уровни (маркеры pytest и раннера)

| Маркер | Что входит | Требования | Команда |
|---|---|---|---|
| `fast` | контракты, архитектурные правила, каркас приёмки (секунды) | CPU | `pytest -m fast` |
| `standard` | fast + регрессия функций 3.1 и миграции БД (минуты) | CPU | `pytest -m standard`; полный: `run_acceptance.py --tiers standard` |
| `extended` | standard + фаззинг и длинные проверки | CPU | `--tiers extended` |
| `hardware` | USB/RTSP-камеры, GPU | физическое оборудование | выставить `GV_ACCEPT_CAMERA_USB=1` и т. п. |
| `industrial` | Ignition/SCADA, реальный брокер MQTT | стенд | `GV_ACCEPT_IGNITION=1`, `GV_ACCEPT_MQTT_BROKER=1` |
| `long` | soak (часы) | замок `cpu-heavy` | `GV_ACCEPT_CPU_HEAVY_LOCK=1` |
| `independent` | оценка на запечатанном наборе | назначенный хранитель данных | `GV_ACCEPT_SEALED_INDEPENDENT_DATASET=1` |

Маркеры присваиваются автоматически (`tests/conftest.py`) по матрице `tests/acceptance/matrix.py`; непривязанные тесты считаются `standard`. Включение: `fast` ⊂ `standard` ⊂ `extended`.

## 3. Регрессионная матрица

Области обязательной регрессии и их случаи (полная таблица — `matrix.py`; идентификаторы совпадают с `ACCEPTANCE_RESULTS.json`):

| Область | Автоматически (CPU) | Оборудование/стенд (ручной протокол) |
|---|---|---|
| Запуск | START-01, START-02, MIG-01 (пустая БД) | — |
| CPU-режим | CPU-01 + весь набор под принудительным CPU | — |
| Камеры | CAM-01 (HTTP MJPEG), CAM-02 (потоки) | CAM-HW-01 (USB), CAM-HW-02 (RTSP) — BLOCKED |
| Калибровка | CAL-01..03 | — |
| Multi-Gauge / Camera | MG-01..04 | — |
| Профили CV | CV-01 (контракт профилей) | CV-02 (нейросетевые профили; нужен PyTorch) — BLOCKED; GPU-HW-01 — BLOCKED |
| История | HIS-01..04 | — |
| Диагностика | DIA-01, DIA-02 | — |
| Прогноз | FOR-01..05 | — |
| Оптимизация | OPT-01..04 | — |
| Документы | DOC-01, DOC-02 | — |
| Modbus | MOD-01..03 | IND-SCADA-01 (Ignition) — BLOCKED |
| MQTT | MQT-01, E2E-01 | IND-MQTT-01 (брокер) — BLOCKED |
| Роли | ROL-01..05 | — |
| Перезапуск | RST-01 (подслучаи: перезапуск, потеря потока, слоты) | LONG-01 (soak) — BLOCKED |
| Без LLM | LLM-01 | — |
| Контракты / архитектура / миграции | CON-01, ARC-01, ACC-01, MIG-01, MIG-02 | — |

Тест `test_matrix_is_consistent_and_targets_exist` проверяет, что каждая цель матрицы существует, а каждая обязательная область имеет автоматический случай.

## 4. Регистрация экспериментов (воспроизводимость)

Модуль `tests/acceptance/experiments.py`. Запись неизменяема (повторная запись того же `experiment_id` отвергается; уточнение — новая запись с `supersedes`).

| Поле | Содержание |
|---|---|
| `experiment_id` | уникальный (`EXP-<направление>-<номер>`) |
| `git_sha`, `git_dirty` | коммит и чистота дерева; результат на грязном дереве не принимается как PASS |
| `hypothesis`, `baseline` | гипотеза и базовый метод/коммит сравнения (без baseline `ACCEPTED` невозможен) |
| `dataset` | `name`, `version`, `manifest_sha256`, `split` (`train/dev/val/historical/independent`), `used_for_tuning` |
| `model_checksums` | путь → SHA-256 весов |
| `seed`, `command` | зерно и точная команда |
| `libraries`, `hardware` | версии библиотек и железо (`collect_environment`) |
| `raw_results_path`, `raw_results_sha256` | сырые результаты и контрольная сумма |
| `metrics`, `status` | метрики; статус из `PLANNED/RUNNING/PASS/FAIL/PARTIAL/BLOCKED/NOT_RUN/EXPERIMENTAL/ACCEPTED/REJECTED` |

`validate(record)` возвращает список нарушений (нет seed, нет SHA манифеста, независимый набор использован для настройки, завершённый результат без сырых данных, грязное дерево, …). `comparability(a, b)` — два эксперимента сопоставимы только при одном SHA манифеста набора, одной роли, одном базовом методе и указанном seed; причины несопоставимости возвращаются списком. Обязательная практика: сравнивать метод с базовым **на том же наборе**, спорные результаты оставлять `EXPERIMENTAL`, победителя не выбирать по мнению.

## 5. Разделение наборов данных

Реестр `DATASET_REGISTRY.json` (`DatasetRegistry`): роль набора, SHA-256 манифеста, журнал использований.

- `train` — обучение; `dev` — подбор гиперпараметров и разработка; `val` — промежуточный отбор; `historical` — наборы, использованные когда-либо для настройки или оценки (включая бывшие «независимые»); `independent` — только запечатанный набор с назначенным хранителем данных, ни разу не использованный для обучения/настройки.
- Регистрация `independent` без запечатывания и хранителя отвергается. Использование для `train/tune` автоматически переводит набор в `historical`. Оценка независимого набора — одноразовая на каждый зафиксированный SHA кандидата (повтор — `PermissionError`).
- На сейчас в реестре: синтетическая фикстура БД (`dev`) и перечень известных исторических источников с незафиксированными манифестами (MeterFL dev, GaugeVision Synthetic, Analog-Gauge-Meter-1, IGVD, SKAB, MetroPT) — все `historical`, независимыми не считаются. Запечатанного независимого набора и хранителя данных **нет** (запрос Sol CV-02 перенаправлен оркестратору).

## 6. Результаты и трассируемость

- Результаты: `ACCEPTANCE_RESULTS.json`; сводка по областям (`area_status`) — `PASS` только если все случаи области PASS, `PARTIAL` при смеси, `BLOCKED/NOT_RUN` без проверенных случаев, `FAIL` при любом отказе.
- Трассируемость: `REQUIREMENTS_TRACEABILITY.csv` строится `tests/acceptance/build_traceability.py` из `requirements.py` и результатов (требование → компонент → изменение → тест → доказательство → результат); результат вычисляется, а не вводится вручную.

## 6а. Приёмка интеграционной ветки

`integration-v4` проверяется тем же раннером; добавлены необязательные случаи (`optional`) для тестов, которых нет в architecture-v4: `IND-01` (`tests/industrial`), `INT-01` (`tests/test_integration_wave2.py`), `PA-REG-01..03` (ветка analytics-v4). Если целевой файл отсутствует в ветке, случай получает `NOT_RUN` («цель отсутствует в этой ветке»), а не `FAIL`. После каждого объединения запускались полный pytest и пять скриптовых наборов; итог — `INTEGRATION_REPORT.md`, `INTEGRATION_ACCEPTANCE_RESULTS.json`.

## 7. Известные ограничения набора

- `monitoring_vs_optimizer` (в `test_final_integration`) чувствителен к загрузке хоста: порог `lag_max < 500 мс`; из 4 прогонов один дал 568 мс при параллельной работе соседних агентов, 3 — 99–163 мс. Помечен как FLAKY при разборе, порог не менялся (тест чужого владельца).
- `test_final_integration::prediction_events_lifecycle` содержит гонку (`pending_count` до/после при работающей доставке S&F): 1 падение из ~12 прогонов при нагрузке хоста; повтор проходит. Не менялся (чужой тест).
- Нейросетевые профили (`balanced`, `precision`) и `test_cv_next_gen` не исполняются без PyTorch/ultralytics; в окружении `architecture` их нет.
- Тесты возвращают `dict` (предупреждения pytest): это отчёты, проверка идёт утверждениями внутри.

## 8. Команды

```
cd architecture
..\_venvs\architecture\Scripts\python.exe -m pytest -m fast -q
..\_venvs\architecture\Scripts\python.exe -m pytest -q --ignore=tests/test_cv_next_gen.py
..\_venvs\architecture\Scripts\python.exe tests/acceptance/run_acceptance.py --tiers standard,hardware,industrial,long,independent
..\_venvs\architecture\Scripts\python.exe tests/acceptance/build_traceability.py
```
