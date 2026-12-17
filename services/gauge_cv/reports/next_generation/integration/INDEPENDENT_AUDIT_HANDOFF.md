# Передача на независимую приёмку (подготовка, не проведение)

Кандидат `ng-candidate-c2` · ветка `next-gen/integration-v4` · подготовил chief-architect (автор интеграции и автор большей части тестов приёмки — **не независимый аудитор своих изменений**). Независимая проверка этим документом **не проведена** и не заменяется им. Идентификаторы коммитов, контрольные суммы и версии — в `FINAL_CANDIDATE_MANIFEST.json`; метка Git — локальная, без push.

## 1. Что проверяется и чем не является

Кандидат — лабораторная сборка: 3.1 + принятые исправления промышленного контура + выборочные библиотеки аналитики + пять коммитов CV-PERF-01 + аддитивные контракты и миграции БД. Не является промышленным релизом; полевого пилота нет; реальные камеры, GPU, Ignition и брокер MQTT в этом цикле не использовались (см. `RELEASE_GATE_STATUS.md`). Исторические результаты 3.1 (15/15, Ignition 19/19, час 13 925 сообщений и др.) — эталон для сравнения, **не** результаты кандидата.

## 2. Утверждения для независимой проверки

| № | Утверждение | Как проверить | Доказательства автора |
|---|---|---|---|
| C-01 | Код CV из `f9be12d, 456fd97, 7a114ea, b8ba454, 8b7972b` даёт те же результаты Primary, что 3.1 (315/315, 0 отличий) | `perf_replay.py --case primary` на 3.1 и кандидате, `perf_compare.py` | `evidence/perf_c2/replay_*_metrics.json`, `PERFORMANCE_ACCEPTANCE.md` § 3 |
| C-02 | Веса YOLO не загружаются без закреплённого SHA-256; загружается проверенная копия | `tests/test_yolo_weight_integrity.py`, `tests/test_yolo_weight_bypass.py` | 42 passed (3 набора), 0 xfailed; F-1…F-3 исправлены, F-4 смягчён (`MODEL_SECURITY_REVIEW.md`) |
| C-03 | IND-PERF-003 **не** закрыт: +30 % не достигнуто, узкое место — HoughCircles на полном кадре | повторить `c2_bench_harness.py` (3 варианта, один хост) | `PERFORMANCE_ACCEPTANCE.md` |
| C-04 | Миграции БД 1–5 аддитивны, имеют копию, проверку, откат; БД 3.1 мигрирует без изменения данных | `tests/test_db_migrations.py`, бенчмарк `bench_migration_large.py` | `DATABASE_MIGRATION_REPORT.md` |
| C-05 | Ревизия калибровки входит в идентичность измерения; измерение по устаревшей ревизии отбрасывается | `tests/test_ng_contracts.py`, `test_final_integration.py::multigauge_calibration_isolation`, `_on_reading` | CV-PERF-01: проверено на фактических Precision-отсчётах |
| C-06 | Роли и RBAC: 84 маршрута, 0 неожиданных публичных | `scripts/industrial/authz_matrix.py` | `evidence/authz_matrix_c2.json` |
| C-07 | Chaos A–G: потерь подтверждённых записей нет; E и G — PARTIAL | `scripts/industrial/chaos_runner.py` | `evidence/chaos_c2.json` |
| C-08 | Зависимости: `pip-audit` по lock — 0 известных уязвимостей (torch не аудируется) | `pip_audit -r requirements.lock --no-deps` | `evidence/pip_audit_lock_c2*.json` |
| C-09 | Часовой CPU-прогон с внешними RTSP/MQTT: результаты кандидата | `tools/transport_soak.py` из каталога приёмки 3.1 | `PERFORMANCE_ACCEPTANCE.md`/`RELEASE_GATE_STATUS.md` (раздел soak) |
| C-10 | Экспериментальные функции выключены по умолчанию | `config.PREDICTIVE_INTERVAL_CALIBRATION=False`; в `app/` нет `anomaly_diagnosis`, геометрических кандидатов | `FINAL_CANDIDATE_MANIFEST.json` |

## 3. Пакет для математического аудитора

Состав: `app/predictive_analytics.py` (ETA-защита 4× охвата, `ETA_MAX_SPAN_RATIO`), `app/forecast_calibration.py` (конформное отслеживание квантиля; флаг), `app/investment_planner.py` (MILP, допущения обязательны), `app/ilp_solver.py`, `app/modernization_optimizer.py`; тесты `tests/test_predictive_*`, `test_forecast_calibration.py`, `test_investment_planner.py`, `test_modernization_optimizer.py`. Исследовательские материалы автора (не в кандидате): ветка `next-gen/analytics-v4` (`4670443`), `reports/next_generation/mathematical/` (`MATHEMATICAL_AUDIT.md`, `EXPERIMENTS.csv`, `RESULTS.json`, `VALIDATION.md`, `runs/`). Что проверять: воспроизведение метрик PA/AD (H30 recall 7,98 %, precision 77,22 %, FPR 2,51 %), протокол P4 (holdout 923 ряда, уставки только по прошлому), покрытие PI95 до/после калибровки (90,8→95,5 %, ширина интервалов +22…105 %), допущения многопериодного плана, независимый перебор ILP (2 000/2 000). Требуются: данные holdout автора (не независимы — использовались при разработке), независимый набор.

## 4. Пакет для инженерного аудитора

Состав: `reports/next_generation/integration/` (все документы цикла), `architecture/` (аудит, контракты, модель данных, миграции, план приёмки), `COMPONENT_OWNERSHIP.md`, `scripts/industrial/*`, `deploy/profiles/*` (не запускались), `docs/OFFLINE_DEPLOYMENT.md`. Что проверять: границы модулей (`tests/test_architecture_rules.py`), миграция БД на вашей копии рабочей БД 3.1 (**не выполнена**), резервное копирование и восстановление, производительность на вашем железе по протоколу `PERFORMANCE_ACCEPTANCE.md`, поведение при сбоях (chaos), RBAC, развёртывание из чистого окружения (`requirements.lock`, `diagnose_env.py`), реальные интеграции (Ignition, брокер MQTT, RTSP/USB), GPU после восстановления драйвера NVIDIA.

## 5. Протокол независимой CV-валидации

1. Данные: независимым считается **только** набор, собранный и запечатанный (SHA-256 манифеста) назначенным хранителем данных, не участвовавшим в разработке, и ни разу не использованный для обучения, настройки порогов или выбора кандидата. Наборы, которыми пользовались разработчики (Primary, Unusable, IGVD, MeterFL dev, Analog-Gauge-Meter-1, синтетика, holdout P4 и т. д.), независимыми **не объявляются** (`DATASET_REGISTRY.json`: все `historical`).
2. Заморозка: SHA кандидата (`ng-candidate-c2`), SHA-256 весов (`FINAL_CANDIDATE_MANIFEST.json`), профиль, пороги и политика отказа фиксируются до получения набора; разработчик получает только манифест и подтверждение запечатывания.
3. Одноразовая оценка: каждый набор оценивается один раз на зафиксированный SHA (`DatasetRegistry.record_use(..., purpose="eval", candidate_sha=…)`); повтор — запрещён; результаты (включая отказы) публикуются целиком.
4. Метрики: MAE и P95 в % шкалы, число грубых ошибок > 10 %, число небезопасных допусков (ложно принятых показаний), доля отказов; доверительные интервалы; разбивка по приборам/источникам; независимые приборы (не копии одного прибора). Критерии принятия задаёт аудитор до оценки.
5. Состояние: `DATASET_REGISTRY.json` — независимых наборов и хранителя данных **нет** (BLOCKED).

## 6. Реестр открытых рисков

| № | Риск | Уровень | Состояние |
|---|---|---|---|
| R-01 | Сбой драйвера NVIDIA: `nvidia-smi` не видит драйвер; GPU-профили, CUDA/ONNX, RTX 3090 не проверялись | высокий для GPU-развёртывания | BLOCKED; всё измерено на CPU |
| R-02 | IND-PERF-003 не закрыт: пропускная способность при 16–32 камерах не выросла; узкое место HoughCircles | высокий для масштаба | OPEN, оптимизации CV не продолжались |
| R-03 | Исторические веса YOLO без подписанного манифеста происхождения; обучающий состав не восстановим; SHA подтверждает лишь совпадение с эталоном | средний | OPEN |
| R-04 | F-1 (формат), F-2 (размер), F-3 (TOCTOU Needle) исправлены; F-4 (реестр не подписан) смягчён закреплением SHA трёх штатных моделей в коде, не закрыт; при праве записи в код закрепление снимается | средний | СМЯГЧЕНО, F-4 открыт |
| R-05 | Флаки тестов: `monitoring_vs_optimizer` (порог 500 мс), `prediction_events_lifecycle` (гонка S&F) | низкий | OPEN |
| R-06 | Нет проверки на реальной рабочей БД 3.1, реальных камерах, реальном Ignition/брокере; нет полевого пилота | высокий | NOT_RUN/BLOCKED |
| R-07 | Нет независимой приёмки и независимого набора; хранитель данных не назначен | высокий | BLOCKED |
| R-08 | Профили деплоя и служба Windows не запускались; права 0600 ключа HTTPS на Windows не проверены | средний | NOT_RUN |
| R-09 | Хост общий: измерения производительности шумят до ±25 % | средний | принято, повторы |
| R-10 | Транзитивные зависимости: `torch 2.15.0+cpu` не аудируется `pip-audit`; обновление filelock/opentelemetry проверено на одном окружении | низкий | OPEN |
| R-11 | Калибратор интервалов (флаг) не проверен на живом CV-ряду; широкие интервалы | средний | EXPERIMENTAL, выключен |
| R-12 | Многопериодный план требует `scipy` (в `$perfPython` его нет → 503), UI отсутствует | низкий | OPTIONAL |
| R-13 | Запрет портов ОТ/управления для камер может отвергнуть реальную камеру на таком порту | низкий | принято, переопределение документировано |
| R-14 | `qa.analyze` в пуле из 2 потоков CV: влияние на частоту кадров не измерялось отдельно | низкий | OPEN |
| R-15 | Модельная безопасность: SHA подтверждает совпадение с эталоном, а не происхождение и безопасность весов | средний | OPEN |
| R-16 | Нет подписанного манифеста исторического YOLO (состав обучения неизвестен) | средний | OPEN |
| R-17 | Проверка структуры ZIP не равна безопасной десериализации: Ultralytics грузит `.pt` через pickle; `ULTRALYTICS_SAFE_LOAD` выключен по умолчанию и зависит от версий пакетов | средний | OPEN, решение развёртывания |
| R-18 | Офлайн-скрипты `cv_next_gen/*` (`verify_and_resolve` и `YOLO(path)`: окно TOCTOU) и `training_package_3090` (загрузка без проверки) вне рантайма, но не защищены | низкий | OPEN |
| R-19 | UNC/сетевой путь к весам может надолго занять `_YOLO_LOCK` (доступность) | низкий | OPEN |
| R-20 | ONNX с внешними тензорами не поддерживается (`InferenceSession(bytes)`), такая модель не загрузится; записей ONNX в реестре нет | низкий | принято |
| R-21 | Нужны ACL на `models/` при развёртывании (права на Windows код не проверяет; запись в `models/` или в код приложения снимает закрепление) | средний | требует действий при развёртывании |
| R-22 | Часовой soak выполнен на `412dc2f`, не на итоговом SHA (на нём только 5-мин смоук); RTSP: приём кадров после восстановлений логами не подтверждён | низкий | OPEN |

## 6а. Модельная безопасность (IND-REQ-03, ревью `review/model-security`)

Влито 6 коммитов (`efc5a47 f43b13e fe45fbc b867a2b 08208cc 7fd226a`; одобрено оркестратором по поручению пользователя, согласие Sol не запрашивалось). Проверять: `tests/test_yolo_weight_integrity.py`, `tests/test_yolo_weight_bypass.py`, `MODEL_SECURITY_REVIEW.md`; в рантайме `YOLO(` вызывается только из `vision._load_yolo`, `torch.load` — только с `weights_only=True`. Остаточные риски R-15…R-21: SHA не равен происхождению; нет подписанного манифеста исторического YOLO; ZIP-проверка не равна безопасной десериализации; `ULTRALYTICS_SAFE_LOAD` выключен по умолчанию; офлайн-скрипты `cv_next_gen/*` с TOCTOU и `training_package_3090` без проверки; UNC-путь может держать блокировку; ONNX с внешними тензорами не поддерживается; нужны ACL на `models/`.

## 7. Команды воспроизведения (из корня `integration`)

```
$py = '..\_venvs\clean-c2\Scripts\python.exe'          # окружение из requirements.lock + requirements-dev.txt
& $py -m pytest -q -p no:cacheprovider
& $py tests/acceptance/run_acceptance.py --tiers extended,hardware,industrial,long,independent --out reports/next_generation/integration/ACCEPTANCE_RESULTS_FINAL.json
& $py scripts/industrial/authz_matrix.py --out authz.json
& $py scripts/industrial/chaos_runner.py --out chaos.json
& $py scripts/diagnose_env.py
git -c safe.directory=* log --oneline 142f540..ng-candidate-c2
```

## 8. Цикл 3: кандидат `ng-candidate-c3` и пакет повторного математического аудита

Кандидат `ng-candidate-c3` (локальный аннотированный тег, не опубликован) на ветке `next-gen/stabilization-v4`; код измерений `7673d06`; база цикла 2 `72b64e6` (`ng-candidate-c2`, не изменялся). Автор интеграции не является независимым аудитором. Утверждения C-03, C-09, R-02, R-22 цикла 2 уточнены результатами цикла 3: `PERFORMANCE_ACCEPTANCE.md` (раздел 9), `FINAL_SOAK_REPORT.md`, `MQTT_DELIVERY_FORENSICS.md`.

**Состав изменений относительно `72b64e6`:** (1) раннер приёмки (`tests/acceptance/junit_map.py`, статус NO_EVIDENCE, 11 тестов); (2) 7 коммитов Reliability (стенд, скрипты, тесты, отчёты; `app/` не менялся); (3) 6 коммитов MATH-FIX-01 (`app/`: `predictive_analytics`, `dispatch_analyzer`, `db.get_instrument_series`, `investment_planner`, `modernization_optimizer`, `forecast_calibration`, `main`, `multigauge_service`) и документы. Просмотр: `git diff 72b64e6..ng-candidate-c3 --stat -- app`.

**Дефекты для повторной проверки (`MATH_FIX_01_REPORT.md`, `MATHEMATICAL_REAUDIT_HANDOFF.md`):**

| Дефект | Статус по автору исправления | Коммит в c3 | Тесты |
|---|---|---|---|
| P-01 причинность прогноза | FIXED | `d9ac8dd` | `tests/test_math_fix_causality.py` |
| P-02 смешение ревизий шкалы | FIXED | `faf1aff` | `tests/test_math_fix_calibration_rev.py` |
| M-01 статусы и схема MILP | FIXED | `7323c4e` | `tests/test_math_fix_milp_status.py` |
| M-04 обязательная позиция | FIXED | `6e3530d` | `tests/test_math_fix_mandatory.py` |
| M-02 maxmin и бюджет по сценариям | FIXED (`budget_policy`) | `62f3d15` | `tests/test_math_fix_maxmin_budget.py` |
| I-01 калибратор интервалов (флаг выкл.) | PARTIAL | `707bea5` | `tests/test_math_fix_interval_calibrator.py` |

Открыты и не исправлялись: M-03, M-05, M-06, M-07, M-08, P-03, P-04, I-02, A-01, A-02, S-01, S-02. Калибратор PI и T²+Q — EXPERIMENTAL, выключены. 26 из 27 новых тестов падают на `72b64e6` (тест калибратора проходит и до исправления, заявлено автором). Научные метрики LOCKED TEST и P4 на исправленном коде идентичны `72b64e6` (протоколы не задевают исправленные пути).

**Метрики:** pytest 296 passed / 1 skipped / 22 subtests; раннер 56 PASS / 1 PARTIAL / 7 BLOCKED / 0 FAIL (`ACCEPTANCE_RESULTS_C3c.json`); CV 8/8; `evidence/math_fix_01/` (оракул MILP: 1 500 + 180 + 240 задач).

```
$py = '..\_venvs\clean-c2\Scripts\python.exe'
& $py -m pytest -q -p no:cacheprovider tests/test_math_fix_causality.py tests/test_math_fix_calibration_rev.py tests/test_math_fix_milp_status.py tests/test_math_fix_mandatory.py tests/test_math_fix_maxmin_budget.py tests/test_math_fix_interval_calibrator.py
git -c safe.directory=* diff 72b64e6..ng-candidate-c3 --stat -- app
git -c safe.directory=* log --oneline 72b64e6..ng-candidate-c3
# те же тесты на базе: git worktree add --detach <каталог> 72b64e6, скопировать tests/test_math_fix_*.py, ожидать падений (26 из 27)
```

Утверждения для аудитора: причинность (as-of t <= now) на всех входах прогноза; изоляция сегмента ревизии шкалы и единицы; единая схема результата MILP при любом исходе решателя; обязательность позиции и область группы; допустимость бюджета в каждом сценарии CAPEX при `budget_policy="robust"`; поведение калибратора при смене ревизии (флаг выключен). Все исправления выполнены и проверены автором, независимо не проверялись.
