# Фикстура БД GaugeVision AI 3.1

`gaugevision_31.sqlite3` — SQLite-файл, созданный кодом 3.1 (baseline `142f540`, `app/db.py`) скриптом
`tests/fixtures/build_db31_fixture.py`. Данные синтетические, не снятые на объекте: 3 источника, 4 прибора
(один дополнительный Multi-Gauge, один перекалиброван: `calibration_rev` 0 → 1), 3846 отсчётов за 120 суток,
кратковременное превышение уставки HH в одну минуту на 100-е сутки, одно событие `alarm`.

Свойства: `PRAGMA user_version = 0`, `journal_mode = wal`, таблицы `calibration_history`, `reading_rollups`,
`quality_intervals`, `schema_migrations` отсутствуют, столбцов `readings.measurement_key` и др. нет.

SHA-256: `5fa406254023efaa32d58fec97f04b58b08641ee0aa354e4ae5ba67235aae5f9`.

Использование: тесты копируют файл во временный каталог и работают только с копией; фикстуру не изменять.
Расширение `.sqlite3` выбрано, потому что `*.db` исключено `.gitignore` (защита от случайной фиксации рабочих баз).
