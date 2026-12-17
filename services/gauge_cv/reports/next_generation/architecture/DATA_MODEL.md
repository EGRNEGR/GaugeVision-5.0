# Модель данных GaugeVision AI NG 4.0 (основная БД SQLite)

Редакция 1.0 · 2026-11-30 · автор: chief-architect · основание: код `app/db.py`, `app/db_migrations.py` ветки `next-gen/architecture-v4`, схема версии 5. Решения и обоснования — `ADR/ADR-002`. Результаты проверок — `DATABASE_MIGRATION_REPORT.md`.

## 1. Хранилища

| Файл | Владелец | Содержимое | Режим |
|---|---|---|---|
| `data/gaugevision.db` (`GAUGEVISION_DB`) | chief-architect | основная БД (этот документ) | WAL, `synchronous=NORMAL`, `foreign_keys=ON`, `busy_timeout=5000` |
| `data/store_forward.db` (`GAUGEVISION_SF_DB`) | industrial-engineering | очередь доставки MQTT/S&F (`sf_queue`, `sf_batches`, `sf_overflow_log`) | WAL, `synchronous=NORMAL` |
| `data/.gv_secret.key` | industrial-engineering | Fernet-ключ шифрования `cameras.source_url` | файл, права 0600 |

Соединения основной БД: одно пишущее (долгоживущее, под `asyncio.Lock`) и одно читающее (`mode=ro`, `query_only`, своя блокировка) для тяжёлых аналитических чтений (`get_history`, `get_trend`, `get_period_reading_stats`, `get_instrument_series`, `list_events_in_period`, `get_rollups`, `list_quality_intervals`, `get_calibration_history`, `check_consistency`, `get_schema_info`). Режимы журнала и синхронизации не ослаблены относительно 3.1.

## 2. Версия схемы

`PRAGMA user_version` и таблица `schema_migrations(version, name, applied_at, duration_ms, backup_path)`.

| Версия | Имя | Содержание |
|---|---|---|
| 1 | `baseline_31` | схема 3.1 (`db.SCHEMA` + прежние `ALTER` в `init_db`); БД 3.1 с `user_version = 0` получает отметку 1 |
| 2 | `measurement_provenance` | `readings`: `quality, confidence, source_ts, measurement_key, vision_engine, vision_profile`; частичный UNIQUE-индекс по `measurement_key` |
| 3 | `calibration_history` | неизменяемая история ревизий калибровки + заполнение текущих ревизий (`origin = backfill`) |
| 4 | `quality_intervals_and_rollups` | интервалы недостоверности и почасовые агрегаты |
| 5 | `app_state_and_equipment` | `app_state` (ключ-значение: состояние калибратора интервалов, эталоны нормы `ref:<прибор>:<ревизия>`), `instrument_passports.equipment_id` (агрегат/оборудование для группировки приборов в аналитике) |

## 3. Таблицы

### 3.1. Конфигурация

| Таблица | Ключ | Назначение, важные поля |
|---|---|---|
| `cameras` | `id` (UUID) | источник кадров: `type`, `gauge_type`, `unit`, `source_url` (зашифрован Fernet), `calibration`/`thresholds` (JSON), `status` (сбрасывается в `offline` при старте) |
| `instruments` | `id` (= `cameras.id` у основного прибора) | логический прибор: `source_id` → `cameras` (CASCADE), `is_primary`, `roi`, `calibration`, `calibration_rev`, `calibration_meta`, `thresholds`, `modbus_slot` (UNIQUE), `gauge_slot` (UNIQUE в пределах источника), `enabled` |
| `instrument_passports` | `instrument_id` | инженерный паспорт для оптимизатора (класс критичности, год, CAPEX); без FK (приборы `sim-NN` вне `instruments`) |
| `users`, `sessions`, `audit_log` | — | роли `operator/engineer/admin`, сессии (хэш токена), журнал действий |

**Двойной источник истины.** Калибровка и уставки основного прибора лежат и в `cameras.*`, и в `instruments.*`; синхронизирует их код (`update_camera`/`update_instrument`). Расхождение выявляет `db.check_consistency()` (`primary_instrument_diverged_from_camera`).

### 3.2. Измерения и качество

**`readings`** — достоверные отсчёты (пишутся не чаще `DB_WRITE_INTERVAL` = 1 с на прибор, только при `valid` и конечном `ema_value`).

| Поле | Тип | Семантика |
|---|---|---|
| `id` | INTEGER PK AUTOINCREMENT | |
| `camera_id` | TEXT NOT NULL FK `cameras` | источник (= `source_id`) |
| `instrument_id` | TEXT | ключ прибора; у строк старой схемы = `camera_id` (проставляется при `init_db`) |
| `timestamp` | TEXT NOT NULL | **время сервера** UTC, `…THH:MM:SS.mmm+00:00`; сравнение строк = сравнение времени только при единообразном формате |
| `source_ts` | TEXT | время по часам источника; `NULL` — источник его не передаёт (серверное время не подставляется) |
| `value` | REAL | значение (EMA); `NULL` для NaN/Inf (не 0) |
| `raw_angle` | REAL | угол стрелки |
| `status_level` | TEXT NOT NULL CHECK normal/warning/alert | уровень тревоги по уставкам (ось «процесс», не качество) |
| `unit`, `run_id` | TEXT | единица; идентификатор прогона демо |
| `calibration_rev` | INTEGER | ревизия калибровки отсчёта; `NULL` = ревизия 0 (старые строки) |
| `quality`, `confidence` | TEXT / REAL | состояние качества (`QualityState`) и уверенность стрелки на момент отсчёта; `NULL` у строк до миграции |
| `measurement_key` | TEXT | ключ идемпотентности `sha1(instrument|время кадра|ревизия)[:32]`; частичный UNIQUE; вставка `ON CONFLICT DO NOTHING` |
| `vision_engine`, `vision_profile` | TEXT | версия движка и профиль CV |

Индексы: `(timestamp)`, `(camera_id, timestamp)`, `(instrument_id, timestamp)`, `UNIQUE(measurement_key) WHERE NOT NULL`.

**`instrument_readings`** — телеметрия приборов вне реестра (симуляция стенда): `instrument_id, source_kind, timestamp, value, status_level, unit`; индексы `(timestamp)`, `(instrument_id, timestamp)`.

**`quality_intervals`** — периоды недостоверности: `instrument_id, start_ts, end_ts, quality_state, reason, reason_class, calibration_rev, n_samples, closed`; `UNIQUE(instrument_id, start_ts)`. Конец интервала — момент первого отсчёта другого состояния; пока интервал открыт, `end_ts` обновляется не чаще `QUALITY_INTERVAL_HEARTBEAT_S` (5 с); при старте сервера незакрытые интервалы закрываются по последней отметке (конец не выдумывается).

**`reading_rollups`** — почасовые агрегаты (после удаления сырых): PK `(instrument_id, bucket_s, bucket_start, calibration_rev)`, поля `n, vmin, vmax, vsum, n_warning, n_alert, first_ts, last_ts, invalid_s`. Среднее = `vsum / n`. `calibration_rev = -1` — у строк без ревизии. Корзина без достоверных отсчётов агрегата не имеет — ее недостоверность видна в `quality_intervals`.

### 3.3. Калибровка

**`calibration_history`** — неизменяемая запись ревизии: `instrument_id, rev, calibration, calibration_meta, thresholds, effective_from, recorded_at, origin (backfill|runtime)`; `UNIQUE(instrument_id, rev)`, запись делается `INSERT OR IGNORE`. `effective_from = NULL` у `backfill` — время начала неизвестно. Конец действия ревизии = `effective_from` следующей. Ревизия растёт только при смене параметров шкалы (ROI не считается).

### 3.3а. Состояние подсистем и качество для аналитики

**`app_state(key, value JSON, updated_at)`** — `db.set_state/get_state/delete_state`; повреждённое значение читается как `None` (не роняет сервис). **Для аналитики:** `db.get_instrument_series_ext` — достоверные точки текущей ревизии с `confidence/quality` (`NULL` у строк до миграции 2, не 0); `db.get_quality_summary` — доля отсчётов с низкой уверенностью, время недостоверности по причинам (из `quality_intervals`); доли — `None`, если знаменатель неизвестен.

### 3.4. События, прогнозы, планы, документы

| Таблица | Назначение |
|---|---|
| `events` | персистентный журнал (`kind` ∈ alarm/link/ack/config/calibration/instrument/prediction), `snapshot_blob` — стоп-кадр JPEG; индексы `(ts)`, `(cam_id, ts)`, `(instrument_id, ts)` |
| `predictive_snapshots` | история прогноза (`payload_json` = вывод анализатора), удерживается ≤ 120 на прибор и по сроку |
| `modernization_plans` | сохранённые планы оптимизации (`result_json`) |
| `auto_spec_triggers` | автогенерация ТЗ (уникальный `fingerprint`) |
| `demo_runs` | прогоны демо |

## 4. Временная семантика

- Все метки — UTC ISO 8601 с миллисекундами и смещением `+00:00`: `db.utcnow_iso()`. Смещение, отличное от `+00:00`, или наивная метка нарушает лексикографическое упорядочение и не допускается (контракт `ng_contracts`: наивное время отвергается).
- `readings.timestamp` — время **сервера** (после обработки); `source_ts` — время источника, заполняется только при доверенном источнике. Серверное время вместо времени источника не записывается.
- Возраст и порядок внутри запуска считать по монотонным часам (`Measurement.mono_ns`, `time.monotonic()`), а не по системным: скачок системных часов не должен ломать «устаревание» и интервалы недостоверности.
- Агрегаты выровнены по границам часа UTC; срез хранения выравнивается вниз до границы корзины.

## 5. Целостность и качество данных

| Правило | Как обеспечивается |
|---|---|
| Идемпотентность логического измерения | `measurement_key` + `ON CONFLICT DO NOTHING`; повтор пачки при сбое записи не создаёт дублей |
| Нет фиктивных значений | NaN/Inf → `NULL`; недостоверные периоды — в `quality_intervals`, а не строкой «normal» в `readings` |
| Связь с версиями | `readings.calibration_rev`, `quality_intervals.calibration_rev`, `reading_rollups.calibration_rev`, `calibration_history`; `get_instrument_series` берёт только текущую ревизию |
| История не переписывается при смене калибровки | отсчёты не пересчитываются; ревизия добавляется новой записью |
| Проверка инвариантов | `db.check_consistency()`: источник без основного прибора, прибор без источника, отсчёты без прибора, ревизия отсчёта «из будущего», дубли слотов Modbus, ревизия без записи истории, нефинитные значения, расхождение `cameras`/`instruments` |
| Удаление | `delete_instrument`/`delete_camera`/`clear_history` удаляют сырую историю и производные агрегаты/интервалы (по явному действию пользователя, как в 3.1); `calibration_history` удаляется только вместе с прибором |

## 6. Хранение и рост

Измерено на временной БД: 2 000 000 строк `readings` (4 прибора) = 425,9 МБ (≈ 213 Б на строку с тремя индексами). При записи 1 отсчёт/с на прибор (`DB_WRITE_INTERVAL = 1.0`):

| Горизонт | Строк на прибор | Размер на прибор (оценка по измерению) |
|---|---:|---:|
| сутки | 86 400 | ≈ 18 МБ |
| 90 суток (срок сырой истории по умолчанию) | 7,78 млн | ≈ 1,6 ГБ |

Для 36 приборов реального режима 90 суток — порядка 60 ГБ. Это оценка по линейной экстраполяции измерения, не измеренный рост на объекте. Меры, **реализованные** в 4.0: сворачивание в почасовые агрегаты с удалением сырых строк (`prune_history` → `rollup_and_prune_readings`, фрагментами по суткам). Меры, **не реализованные** (требуют решения владельца развёртывания и измерения): увеличение `DB_WRITE_INTERVAL`, запись по изменению (deadband) с сохранением экстремумов, удаление избыточного индекса `(camera_id, timestamp)` (нужен для каскада FK при удалении источника; кандидат на проверку EXPLAIN после замены `delete_camera` запросом по `instrument_id`).

Журнал событий, `audit_log` и `auto_spec_triggers` срока хранения не имеют; `events.snapshot_blob` (JPEG стоп-кадра) растёт без ограничения. Это зафиксировано как риск R-DATA-06 (см. `ARCHITECTURE_AUDIT.md`); по умолчанию данные не удаляются.

## 7. Резервное копирование и восстановление

- Автоматически: копия перед миграцией непустой БД в `<каталог БД>/backups/<имя>-v<версия>-<время>.db` (онлайн-API SQLite, проверка `integrity_check`).
- Вручную: `db.backup_now()` (без остановки записи). Существующие файлы не перезаписываются.
- Восстановление: `db_migrations.restore_backup(копия, файл_БД)` при закрытых соединениях; текущая БД сохраняется как `<имя>.before-restore-<время>`, ничего не удаляется.
- Вместе с БД нужно сохранять `.gv_secret.key` (иначе `cameras.source_url` не расшифровать) и `initial_credentials.txt` (если не удалён). Ключ нельзя класть рядом с копией на общий носитель без защиты — копия БД содержит зашифрованные URL с учётными данными камер.
- Периодическое автоматическое резервное копирование не включено (решение отложено: частота и место хранения определяются развёртыванием).

## 8. Конкурентный доступ

Измерение (`tests/acceptance/bench_db_concurrency.py`, 2 млн строк, CPU, временная БД): пока выполняется `get_period_reading_stats` за весь период, при одном соединении запись телеметрии простаивала до 47,9 с (макс. задержка записи 47 900 мс, 18 записей за время запроса); с отдельным читающим соединением макс. задержка записи 41,7 мс (p99 3,1 мс, 1528 записей). Сам запрос остаётся медленным (≈ 47 с на 2 млн строк) — оптимизация запроса не выполнена (см. отчёт).
