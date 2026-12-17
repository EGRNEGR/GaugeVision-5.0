# Архитектурные контракты GaugeVision AI NG 4.0

Версия контрактов: `ng-contracts/1.2` · 2026-11-30 · автор: chief-architect · реализация: `app/ng_contracts/` · тесты: `tests/test_ng_contracts.py` (26 проверок на реальных продюсерах) и `tests/test_architecture_rules.py`.

Документ описывает **то, что код 3.1 делает фактически**, и добавляет только необязательные уточнения. Он не заменяет `reports/next_generation/SHARED_DATA_CONTRACT.md` v1.3 (идентификация приборов, `gv.reading/1`, события, таблицы, Modbus/MQTT): все его поля остаются в силе, контракты NG — типизированный слой поверх него. Рабочий конвейер, WS-сообщения, SQLite, Modbus и MQTT этим изменением не затронуты.

## 0. Сквозные правила (обязательны для всех веток)

| № | Правило | Следствие |
|---|---|---|
| R1 | Только аддитивные изменения. Поле нельзя удалить, переименовать, сменить тип или смысл. | Новое — необязательным полем; потребитель игнорирует неизвестные поля (модели сохраняют их: `extra="allow"`). |
| R2 | `None` = «не вычислено / неприменимо / неизвестно». Фиктивные значения (0, 0.0, `""`, `"normal"`, пустой список как «нет данных») вместо `None` запрещены. | Компонент не обязан вычислять то, что не умеет: оставляет `None`. Потребитель не подставляет умолчания и не читает `None` как «норма». |
| R3 | Время — UTC, ISO 8601 с миллисекундами и смещением; наивное время отвергается. Серверное время не подставляется вместо времени источника. | `ts` — время обработки на сервере, `last_frame_ts` — получение кадра сервером, `source_ts` — время на стороне источника (может быть `None`), `mono_ns` — монотонные часы сервера. |
| R4 | NaN и ±Inf запрещены; адаптеры превращают их в `None`, валидаторы отвергают. | Совпадает с правилом `db._clean_float`. |
| R5 | Качество данных (`QualityStatus`) и уровень тревоги (`AlarmLevel`: `normal/warning/alert`) — разные оси; тревога возникает только по достоверному отсчёту. | Значение `"stale"` в поле `level` (как у `dispatch_analyzer`/`predictive_analytics` 3.1) трактуется как качество: `legacy_level_to_axes("stale") → (None, no_fresh_data)`. |
| R6 | Диагностика и прогноз не равны тревоге: `DiagnosticEvent.is_alarm` всегда `False`; прогнозное событие `prediction` не квитируется и не заменяет `alarm`. | Тревогу создаёт только `GaugeService._on_reading` по достоверному отсчёту. |
| R7 | Ревизия калибровки входит в идентичность данных: отсчёт, ряд прогноза и ключ идемпотентности привязаны к `calibration_rev`; история при смене калибровки не переписывается. | Ряды разных ревизий не смешиваются (для ряда прогноза уже так: `PREDICTIVE`, § 4.2 SHARED_DATA_CONTRACT). |
| R8 | Каждый вывод алгоритма должен быть воспроизводим: идентификатор метода (`method_id`), ревизия калибровки, штамп среды (`RuntimeStamp`), для плана — `input_digest`. | Поля необязательны, но экспериментальный результат без них не может быть назван сопоставимым. |

## 1. Measurement

Модуль `ng_contracts.measurement`. Типизированный вид записи `gv.reading/1` (WS `reading`, `/api/instruments[].reading`), которую формирует `GaugeService._on_reading`.

**Сохранены без изменений:** `schema, instrument_id, source_id, ts, last_frame_ts, value, raw_value, unit, angle, valid, confidence, level, invalid_reason, out_of_scale, awaiting_post_cal, last_valid_value/level/ts, dial_found, dial_source, method, process_ms, calibration_rev, track, quality (строка), conn_state, meas_state, vision_engine, vision_profile`; лишние поля (`sparkline`, `geom`, `cam_id`, …) переживают разбор и обратную сериализацию (`to_reading_dict()` возвращает исходный набор без аддитивных полей).

**Добавлено (все `None` по умолчанию):**

| Поле | Семантика |
|---|---|
| `source_ts` | время кадра по часам источника; `None`, если источник его не передаёт |
| `mono_ns` | `time.monotonic_ns()` сервера для упорядочивания и возраста; сравнимо только внутри одного запуска |
| `quality_status` | `QualityStatus` (§ 2), строится из `quality/valid/invalid_reason/conn_state/...` |
| `runtime` | `RuntimeStamp` (§ 7): версия движка, профиль, устройство, модели и их SHA-256 |
| `calibration` | `CalibrationRecord` ревизии, по которой получен отсчёт (в WS не дублируется) |
| `value_uncertainty` | 1σ значения в единицах прибора; ни один компонент 3.1 её не вычисляет |
| `measurement_key` | ключ идемпотентности: `sha1(instrument_id \| кадр-время UTC мс \| calibration_rev)[:32]`; `None`, если время кадра неизвестно |

**Семантика значения:** `value` — сглаженное (EMA); `None`, пока нет достоверного отсчёта после калибровки (`awaiting_post_cal`). `valid` — результат по текущему кадру (может быть `True` при `value is None` сразу после смены калибровки). Пригодность для аналитики — только `Measurement.is_analytics_grade()` = `valid` и `quality_status.usable`.

**Идемпотентность:** повторная доставка того же кадра (повтор Store-and-Forward, перезапуск) даёт тот же `measurement_key`; пересчёт кадра по новой ревизии калибровки — другой ключ. Хранение ключа в БД — миграция DATA-01 (см. `DATA_MODEL.md`), в БД 3.1 столбца нет.

## 2. QualityStatus

Модуль `ng_contracts.quality`. Совместим с существующими статусами: `QualityState` — ровно значения поля `quality` из `demo.compute_live_states` (`ok, hold, no_fresh_data, awaiting_reading, needs_calibration, disconnected`); тест `test_quality_state_values_match_demo_compute_live_states` сверяет перечень с кодом.

| Поле | Обязательность | Семантика |
|---|---|---|
| `state` | да | `QualityState` |
| `usable` | да | `True` только при `state == ok` и достоверном значении; `hold` и `no_fresh_data` — устаревшее значение, для аналитики непригодно |
| `reason` | нет | код `invalid_reason` (список открытый) |
| `reason_class` | нет | `optical / geometry / tracking / calibration / confidence / link / unsupported / unknown`; неизвестный код → `unknown`, а не ошибка |
| `conn_state`, `meas_state`, `frame_age_s`, `reading_age_s` | нет | прежние раздельные состояния соединения и измерения |
| `confidence` | нет | уверенность стрелки 0..1, если CV её вычислил |
| `optical_score` | нет | оптический балл 0..100 от стримера; `None`, если анализ кадра не выполнялся |

Классификация кодов `invalid_reason` — таблица `INVALID_REASON_CLASS` (24 кода из SHARED_DATA_CONTRACT § 2.1 и фактически возникающих в `vision`/`vision_engine`: `empty_dial`, `unreadable_dial`, `severe_glare`, `partial_occlusion`, `no_needle_candidate`, `no_valid_needle`, `neural_not_visible`, `fusion_*`, `track_ambiguous`, `ocr_unavailable`). Эти коды в § 2.1 исходного контракта не перечислены — расхождение документации и кода закрыто здесь.

**Чего контракт не требует:** оптического балла, уверенности, возраста кадра. Нет данных — `None`.

## 3. Calibration

Модуль `ng_contracts.calibration`. `CalibrationScale` зеркалит `main.CalibrationModel` (проверяется тестом на совпадение полей) и добавляет те же проверки геометрии: конечные значения, `v_max ≠ v_min`, угловой размах шкалы 5°–355°.

| Элемент | Семантика |
|---|---|
| `CalibrationRecord` | `instrument_id`, `rev`, `scale`, `meta`, `effective_from/effective_to` |
| `rev` | `instruments.calibration_rev`, неотрицателен; запись ревизии неизменяема — смена калибровки создаёт новую ревизию |
| `effective_from/to` | `None` = не известно: БД 3.1 хранит только текущую калибровку и её номер, интервалы действия не фиксируются (миграция DATA-01 вводит `calibration_history`) |
| `meta` | `source (manual/auto/legacy)`, `status (confirmed/proposed/refused)`, `confidence`, `residual_deg`, `ocr_labels`, `confirmed_by`, `confirmed_at`; все необязательны |
| `is_publishable` | `False` для `proposed/refused`: значение по неподтверждённой автокалибровке не публикуется как достоверное (`invalid_reason = calibration_unconfirmed`); `legacy` без статуса и `confirmed` — публикуется |
| `points` / `scale_kind` | **Резерв.** Многоточечная шкала объявлена в SHARED_DATA_CONTRACT § 4.4, но `vision.angle_to_value` её игнорирует (закреплено тестом `test_calibration_points_reserved_and_not_computable_by_engine`). `is_computable_by_current_engine = False` для такой шкалы; использовать только после реализации владельцем CV |

## 4. ForecastResult

Модуль `ng_contracts.forecast`. Ключи — фактический вывод `PredictiveAnalyzer.analyze_series`; `ForecastResult.from_legacy(raw, calibration_rev=…)` не меняет значений при `status == "ok"` (кроме отбрасывания дублирующих `thresholds`, `calibration`).

| Поле | Семантика |
|---|---|
| `status` | `ok / insufficient_data / stale_channel`; прогноз вычислен только при `ok` |
| `eta_*_min` | при `ok`: `None` = пересечение уставки в пределах `MAX_ETA_MIN` (24 ч) не ожидается; при `status != ok`: не вычислено |
| `breach_prob_*`, `forecast_confidence`, `anomaly_score`, `uncertainty_pct` | при `status != ok` код 3.1 отдаёт `0.0`; в контракте это `None` («не вычислено»), а не «вероятность нулевая» (закреплено тестом) |
| `current_level` | `AlarmLevel` или `None`; `"stale"` из кода 3.1 переносится в качество (`valid = False`, `status = stale_channel`) |
| `calibration_rev` | ревизия ряда, на котором посчитан прогноз |
| `interval_calibration`, `*_cal` | калиброванные интервалы (EXPERIMENTAL, флаг `GAUGEVISION_PI_CALIBRATION`, по умолчанию выключено); исходные `lo*/hi*` не меняются |
| `method_id`, `baseline_id`, `experiment_id` | идентификаторы метода, базового метода сравнения и эксперимента; для новых алгоритмов mathematical-research (необязательно) |
| `forecast_at_horizon`, `thresholds_eta`, `anomalies`, `model` | как в 3.1; каждое подполе необязательно, новый метод может заполнять подмножество |
| `trend_class` | открытый список: значения 3.1 + произвольные классы нового метода |

Не требуется: интервалы 80/95 %, вероятности, ускорение — метод вправе их не вычислять.

## 5. DiagnosticEvent

Модуль `ng_contracts.diagnostics`. Единая форма для трёх источников: `DispatchAnalyzer` (`kind = root_cause`, коды `process_anomaly / instrument_degradation / optical_degradation / nominal`), аномалии `PredictiveAnalyzer.anomalies[]` (`kind = anomaly`), переходы `PredictionEventTracker` (`kind = prediction`, `imminent / cleared / realized / withdrawn`).

| Поле | Семантика |
|---|---|
| `is_alarm` | всегда `False`; попытка передать `True` — ошибка валидации |
| `tone` | `normal/warning/alert/stale` — как `ROOT_CAUSE_META.tone` (поле оформления, не уровень тревоги) |
| `confidence` | числовая 0..1 или `None`; `DispatchAnalyzer` отдаёт **русский текст** (`hypothesis_confidence`), он лежит в `confidence_text` и не парсится |
| `urgency`, `recommendation`, `evidence_text` | свободный текст 3.1 без изменений |
| `evidence` | список наблюдаемых величин (`metric/value/threshold/unit`), заполняется там, где они есть |
| `related_alarm_event_ids` | `id` событий `alarm`, на которых основан вывод (`recent_incident_ids` в 3.1) |

Прогнозные события в журнале (`events.kind = prediction`) остаются прежними; `DiagnosticEvent` — модель анализа, а не новый тип журнала.

## 6. EngineeringPlan

Модуль `ng_contracts.engineering_plan`. Ключи — вывод `optimize_modernization_budget` и `modernization_plans.result_json`. Обязательно: `status`, `objective`, `budget_rub`.

| Поле | Семантика |
|---|---|
| `status` | открытый список (`optimal`, `time_limit`, `cancelled`, `infeasible`, `empty`, …); `is_optimal` только для `optimal` — план с иным статусом нельзя выдавать как оптимальный |
| `budget_frontier[]` | точки `status = "not_computed"` — не вычислено по лимиту времени, а не «нулевой эффект» |
| `economics.basis` | `demo` (иллюстративные расценки, `demo_pricing`) или `user_supplied`; расчёт `demo` — не смета |
| `schedule`, `budgets`, `assumptions` | многопериодный план (`investment_planner`): календарь, бюджеты периодов и допущения с происхождением («предположение пользователя», «справочное допущение продукта», «источник»); значения по умолчанию в допущения не подставляются |
| `reproducibility` | `input_digest` (SHA-256 канонического JSON входов, `digest_inputs`), `solver_backend`, `time_limit_s`, `seed`, `source_forecast_ids`; 3.1 их не публикует — `None`, пока владелец не добавит |
| `selected/deferred[]` (`PlanItem`) | минимум `instrument_id`; деньги — целые рубли |

## 7. ModelRegistry / RuntimeProfile

Модуль `ng_contracts.runtime`. Зеркалит факты кода и **не импортирует** `app.vision*` (Sol, read-only): адаптеры принимают объекты и словари с нужными атрибутами.

| Элемент | Семантика |
|---|---|
| `VisionProfileName` | `legacy / eco / balanced / precision` — перечень сохранён; `normalize_profile_name` приводит регистр, неизвестное и пустое → `legacy` (как `get_profile_config`) |
| `RuntimeProfile` | статическая конфигурация профиля = `VisionProfileConfig`; тест сверяет с `VISION_PROFILES` |
| `ModelRecordContract` | запись реестра = `ModelRecord` + `available`, `size_bytes`, `verified` |
| `verified` | `None` = сверка SHA-256 не выполнялась (не «успешна»); `True/False` — результат `ModelRegistry.verify_and_resolve` |
| `ModelRegistryContract` | манифест `models/registry.json` (`schema = gv.model_registry/1`); тест сверяет идентификаторы с живым `ModelRegistry` |
| `RuntimeStamp` | штамп измерения: `vision_engine`, `profile` (из записи `vision_profile`), `requested_profile`, `device`, `fallback_reason`, `model_ids`, `model_sha256`, `needle_method`, `dial_source`, `process_ms`. Не вычисляемое — `None`; откат профиля не домысливается |

### Контракт подключения Vision Engine ветки Sol (`next-gen/vision-v4`)

Интеграция ветки Sol **не выполнена и не выполняется без отдельного подтверждения**. Когда оно будет получено, подключение возможно, если ветка:

1. публикует измерение в формате `gv.reading/1` (§ 1) и заполняет `vision_engine`, `vision_profile`; желательно — `RuntimeStamp` (`model_sha256`, `device`, `fallback_reason`);
2. использует коды `invalid_reason`, классифицируемые § 2 (новые коды допустимы, они получат `reason_class = unknown`);
3. хранит калибровку в формате § 3 с `calibration_rev`; многоточечную шкалу включает вместе с реализацией `angle_to_value` и тестом, после чего `CalibrationScale.is_computable_by_current_engine` обновляется отдельным коммитом;
4. регистрирует модели в `models/registry.json` с SHA-256, лицензией и `data_sources`; веса не копируются в ветку интеграции без проверки лицензии (`gauge_yolov8.pt` — AGPL-3.0, Ultralytics);
5. сохраняет профили `legacy / eco / balanced / precision` и поведение `legacy` по умолчанию;
6. проходит `pytest tests -m "fast or standard"` без регрессии и повторяет эксперименты Master Acceptance Suite на тех же манифестах данных.

## 8. Где контракты производятся и потребляются

| Контракт | Производитель в коде 3.1 | Потребитель | Адаптер |
|---|---|---|---|
| Measurement | `main.GaugeService._on_reading` | WS-пульт, Modbus, MQTT, `db.insert_readings`, analytics | `Measurement.from_reading` |
| QualityStatus | `demo.compute_live_states`, `vision` | пульт, `dispatch_analyzer`, `predictive_analytics` | `QualityStatus.from_reading` |
| Calibration | `db.instruments`, `autocal` | `vision`, пульт, `db` | `CalibrationRecord.from_instrument_row` |
| ForecastResult | `PredictiveAnalyzer` | `prediction_events`, Modbus-блок прогноза, оптимизатор, пульт | `ForecastResult.from_legacy` |
| DiagnosticEvent | `DispatchAnalyzer`, `PredictionEventTracker` | пульт, `spec_generator`, оптимизатор | `DiagnosticEvent.from_*` |
| EngineeringPlan | `optimize_modernization_budget` | `spec_generator`, `db.modernization_plans`, пульт | `EngineeringPlan.from_optimizer_result` |
| Registry/Runtime | `vision_engine.registry/profiles`, `models/registry.json` | `/api/vision/*`, измерение | `ModelRecordContract.from_record`, `RuntimeProfile.from_vision_profile` |

## 9. Как владельцам использовать контракты

- **mathematical-research:** новый метод прогноза/аномалий возвращает словарь с ключами 3.1 и, по возможности, `method_id`, `baseline_id`, `experiment_id`; проверка — `ForecastResult.from_legacy(result)`. Ряд для обучения берётся только из достоверных отсчётов (`valid`, `calibration_rev` не смешивать). Не вычисляете — оставляйте `None`, не `0.0`.
- **industrial-engineering:** состояние потока (`conn_state`, `optical_score`) передаётся полями `QualityStatus`; новые коды `invalid_reason` добавляйте записью в `INVALID_REASON_CLASS` запросом в `REQUESTS.md`. Формат MQTT/Modbus не меняется.
- **Sol:** см. «Контракт подключения Vision Engine».
- Любое расхождение контракта и вашего компонента — запись в `_control/reports/REQUESTS.md`; контракт меняет только chief-architect, только аддитивно, с записью в журнал ниже.

## 10. Журнал изменений контрактов

| Версия | Дата | Изменение |
|---|---|---|
| ng-contracts/1.2 | 2026-11-30 | по запросам MATH-REQ-01/04, аддитивно: `ForecastPoint.lo80_cal/hi80_cal/lo95_cal/hi95_cal` и `ForecastResult.interval_calibration` (калиброванные границы рядом с исходными; `None` — не применялась); `EngineeringPlan`: `budget_rub` стал необязательным (у многопериодного — `budgets`), добавлены `schedule`, `spend_by_period`, `npv_by_scenario`, `risk_years`, `optimality_gap`, `dual_bound`, `gap_tolerance`, `assumptions`; адаптер `plan_from_multiperiod`. Прежние потребители не затронуты |
| ng-contracts/1.1 | 2026-11-30 | по запросу Sol (CV-02), аддитивно: коды `geometry_ambiguous`, `geometry_identity_unverified`, `geometry_out_of_view` (класс `geometry`); в `RuntimeStamp` — `geometry_method`, `geometry_model_rev`, `needle_estimator_revs`, `geometry_state_id` (область: источник, прибор, ревизия калибровки, размеры кадра); уточнено: `source_ts` только из достоверного источника, `confidence` — оценка, `value_uncertainty` — только калиброванное 1σ; диагностика отдельно от тревоги (R6). Ветка Sol не интегрирована |
| ng-contracts/1.0 | 2026-11-30 | первая фиксация; построено по коду baseline `142f540`; выявленные расхождения: `points` в калибровке не реализованы движком; коды `invalid_reason` шире, чем в § 2.1 SHARED_DATA_CONTRACT; `level = "stale"` смешивает оси качества и тревоги; нулевые вероятности при `status != ok`; `hypothesis_confidence` — текст |
