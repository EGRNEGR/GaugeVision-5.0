# Отчёт о миграции БД 3.1 → схема 5 (DATA-01)

Редакция 1.0 · 2026-11-30 · автор: chief-architect (автор изменений, не независимый аудитор). Статусы: PASS — проверено выполненным тестом; PARTIAL — проверено частично; NOT_RUN/BLOCKED — не проверено.

## 1. Что проверялось и на чём

| Объект | Происхождение | Роль |
|---|---|---|
| `tests/fixtures/db31/gaugevision_31.sqlite3` (SHA-256 `5fa40625…aae5f9`) | создана **настоящим кодом 3.1** (`git archive 142f540 app`, скрипт `tests/fixtures/build_db31_fixture.py`); данные синтетические: 3 источника, 4 прибора, 3846 отсчётов за 120 суток, перекалибровка `rev 0 → 1`, одно событие | основная фикстура; тесты работают только с копией, SHA-256 исходника проверяется до и после |
| БД схемы 3.1 на 2 000 000 строк | схема создана кодом 3.1, строки вставлены напрямую (`tests/acceptance/bench_migration_large.py`) | стоимость миграции; временный каталог |
| Базы прежних версий (1.0 консоль `dd25bde`, 2.0, platform) | `tests/test_final_integration.py::migration_from_real_old_code` (создаются кодом тех версий внутри теста) | совместимость с историей |

Реальных рабочих БД 3.1 на машине не найдено (поиск `*.db`, `*.sqlite*` по `GaugeVision AI/`); рабочие базы не открывались и не изменялись. Миграция на БД с объекта — **NOT_RUN** (нет такой БД).

## 2. Результаты

| № | Проверка | Результат | Доказательство |
|---|---|---|---|
| 1 | Миграция копии БД 3.1: версия 0 → 5, журнал `schema_migrations` из 5 записей | PASS | `test_migrate_db31_copy_preserves_data_and_makes_verified_backup` |
| 2 | Данные прежних таблиц не изменены (хэш содержимого `readings`, `events`, `instruments`, `sqlite_sequence`; число строк всех таблиц) | PASS | там же |
| 3 | Новые столбцы `readings` у старых строк — `NULL` (не домыслены) | PASS | там же |
| 4 | Резервная копия: создана до миграции (`…-v0-….db`), `integrity_check = ok`, `foreign_key_check` пуст, `user_version = 0`, число строк = исходному | PASS | там же |
| 5 | Исходная фикстура не изменена (SHA-256 до/после) | PASS | там же + фикстура `work` |
| 6 | Повторный `init_db` не создаёт копий и не меняет данных (идемпотентность) | PASS | `test_migration_is_idempotent_and_does_not_backup_again` |
| 7 | Пустая БД доходит до последней версии без копии | PASS | `test_fresh_database_reaches_latest_without_backup` |
| 8 | Сбой посреди миграции: откат транзакции (столбец и таблица не остаются), версия прежняя, копия на диске | PASS | `test_failing_migration_rolls_back_and_keeps_backup` |
| 9 | Миграция, изменившая число строк прежних таблиц, отвергается | PASS | `test_migration_that_changes_row_counts_is_rejected` |
| 10 | Восстановление из копии: `user_version = 0`, строки = исходным, мигрированная БД сохранена с суффиксом, несуществующая копия — ошибка | PASS | `test_restore_backup_returns_to_31_state` |
| 11 | Код 3.1 (SQL без новых столбцов) выполняется на мигрированной БД — откат кода без отката данных возможен | PARTIAL | `test_db31_code_paths_still_work_on_migrated_db`: проверены запросы 3.1, а не запуск самого процесса 3.1 на мигрированной БД |
| 12 | Онлайн-копия `db.backup_now()` согласована и не перезаписывает файлы | PASS | `test_online_backup_now_is_consistent_and_never_overwrites` |
| 13 | Инварианты данных мигрированной БД чисты; внесённые нарушения обнаруживаются | PASS | `test_consistency_check_is_clean_on_migrated_db31_and_detects_injected_faults` |
| 14 | Базы 1.0/2.0/platform открываются без потерь; `sqlite_sequence` не затрагивается | PASS | `test_final_integration.py` (12/12; ранее миграция 3 падала на `sqlite_sequence` из-за `AUTOINCREMENT` в новых таблицах — исправлено удалением `AUTOINCREMENT`) |
| 15 | Стоимость на 2 млн строк (407 МБ): полная инициализация 65,2 с (копия + проверки + индекс; измерено на версии 4, миграция 5 добавляет пустую таблицу и столбец без перезаписи данных), копия 407 МБ, `integrity_check = ok`, строк после 2 000 000, нарушений инвариантов нет | PASS (разово, версия 4) | `evidence/migration_large_2M.json` |

## 3. Миграции

| № | Имя | Изменения | Обратимость |
|---|---|---|---|
| 1 | `baseline_31` | отметка схемы 3.1 | — |
| 2 | `measurement_provenance` | 6 столбцов `readings` (NULL), частичный UNIQUE-индекс `measurement_key` | откат — копия; код 3.1 столбцы не читает |
| 3 | `calibration_history` | таблица + заполнение текущих ревизий (`backfill`, `effective_from = NULL`) | то же |
| 4 | `quality_intervals_and_rollups` | две новые таблицы | то же |
| 5 | `app_state_and_equipment` | таблица `app_state`, столбец `instrument_passports.equipment_id` (NULL) | то же |

Переход назад «в схему 3.1» выполняется восстановлением копии (потеря записей, сделанных после миграции) либо запуском кода 3.1 на мигрированной БД (новые объекты игнорируются). Отдельных down-скриптов нет сознательно: аддитивные миграции не требуют DDL-отката, а удаление столбцов в SQLite требует пересоздания таблицы и риска потери данных.

## 4. Проверка эффектов изменений записи и хранения

| Свойство | Результат | Доказательство |
|---|---|---|
| Идемпотентность вставки по `measurement_key`: повтор пачки не создаёт дублей; без ключа дедупликации нет (старый путь) | PASS | `test_insert_readings_is_idempotent_by_measurement_key_and_keeps_nulls` |
| NaN/Inf → `NULL` в `value`/`raw_angle` (строка не теряется, значение не 0) | PASS | там же |
| Смена шкалы → новая запись `calibration_history`, прошлая ревизия не изменена; смена ROI ревизию не создаёт | PASS | `test_calibration_history_records_each_revision_and_never_rewrites` |
| Свёртка хранения: короткое превышение (6 отсчётов за минуту, 100 суток назад) сохранено как `vmax = 14,6`, `n_alert = 6`; суммы n/сумма значений = исходным; ревизии не смешаны; повтор — пустой | PASS | `test_rollup_preserves_short_exceedance_and_totals` |
| Доля недостоверного времени в агрегате (600 с из 3600) | PASS | `test_rollup_records_invalid_share_from_quality_intervals` |
| Трекер интервалов недостоверности: открытие, heartbeat, смена причины, закрытие; незакрытые при перезапуске закрываются по последней отметке | PASS | `test_quality_interval_tracker_…`, `test_open_intervals_are_closed_on_restart` |
| Повтор записи пачки при сбое SQLite (`_flush_db`): строки не теряются, повторная вставка не дублирует, буфер ограничен (потеря самых старых со счётчиком) | PASS | `tests/test_data_write_path.py` (2 теста) |
| Интервалы недостоверности из `GaugeService._on_reading` (причина `dial_not_found` → класс `geometry`, число кадров, закрытие, в `readings` недостоверные строки не пишутся) | PASS | `test_on_reading_records_invalid_intervals_with_reason`; на живом потоке камеры — NOT_RUN |

## 5. Конкурентный доступ

`tests/acceptance/bench_db_concurrency.py` (2 млн строк, 4 прибора, 426 МБ, Python 3.12.9, SQLite 3.45.3, Windows 11, CPU, хост разделён с соседними агентами):

| Режим | Записей за время запроса | Задержка записи p50 / p95 / p99 / max, мс | Тяжёлый запрос |
|---|---:|---|---:|
| одно соединение (до) | 18 | 1,67 / 3,07 / 3,07 / **47 900,65** | 47,93 с |
| читающее соединение (после) | 1528 | 1,53 / 2,15 / 3,08 / **41,69** | 47,21 с |
| простой (без запроса), для сравнения | 79–80 | 1,55–1,86 / 2,1–4,5 / 3,0–6,0 / 38,5–42,0 | — |

Вывод: блокировка записи устранена (худшая задержка как в простое); скорость самого запроса не изменилась. Оптимизация `get_period_reading_stats` не выполнялась.

## 6. Что не сделано

- Миграция настоящей рабочей БД 3.1 (нет доступных баз) — NOT_RUN.
- Прогон 3.1 как процесса на мигрированной БД (пункт 11) — PARTIAL.
- Автоматическое периодическое резервное копирование — не реализовано (решение развёртывания).
- Срок хранения `events`/`audit_log`/BLOB-кадров — не вводился (риск R-DATA-06).
- PostgreSQL/TimescaleDB не вводились: необходимость не доказана (ADR-002).

## 7. Воспроизведение

```
cd architecture
..\_venvs\architecture\Scripts\python.exe -m pytest tests/test_db_migrations.py -q
..\_venvs\architecture\Scripts\python.exe tests/acceptance/bench_db_concurrency.py --rows 2000000 --out out.json   # замок cpu-heavy
..\_venvs\architecture\Scripts\python.exe tests/acceptance/bench_migration_large.py --baseline <каталог с app/ из git archive 142f540> --rows 2000000
```
