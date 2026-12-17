# Пакет для повторного математического аудита — MATH-FIX-01

Независимая приёмка этих исправлений не проводилась. Пакет подготовлен исполнителем исправлений для повторного аудитора.

## Версии

- Базовый кандидат: `72b64e6f7f5fb8b177b9c5b3079f5d6cfdb50444` (`ng-candidate-c2`, тег не перемещался).
- Новый код: `69551ed92475ec276f9ed109765be52021d00471`, ветка `next-gen/math-fixes-v4`. Документы — следующим коммитом той же ветки.
- Diff кода: `git diff 72b64e6 69551ed -- app tests` — 14 файлов, +1 141/−74. Изменены `app/{predictive_analytics,main,db,dispatch_analyzer,multigauge_service,investment_planner,modernization_optimizer,forecast_calibration}.py`, добавлены 6 файлов `tests/test_math_fix_*.py`.

## Исправленные дефекты

| Аудит | Коммит | Статус исполнителя | Что проверять |
|---|---|---|---|
| P-01 | `1d86ca4` | FIXED | as-of t ≤ now в `analyze_series` и `collect_predictive_series` до корзин; архив до now |
| P-02 | `d6d9764` | FIXED | сегмент (calibration_rev, unit) в RAM и SQL; инвалидация при смене шкалы; `insufficient_data` на коротком новом сегменте |
| M-01 | `e8ccc34` | FIXED | единая схема `solve_plan`, статусы, `verify_plan`, API без KeyError, сохранение только с планом |
| M-04 | `06f820a` | FIXED | `mandatory_scope_check` → `invalid_input`/`infeasible`, причины недопустимости |
| M-02 | `e36ecdd` | FIXED | `budget_policy` (robust по умолчанию для maxmin), `spend_by_scenario` |
| I-01 (частично) | `69551ed` | PARTIAL | цель по `ts`, ревизия в ожидании; флаг выключен |

Не входили в задачу и остаются открытыми: M-03, M-05, M-06, M-07, M-08, P-03, P-04, I-02, A-01, A-02, S-01, S-02.

## Результаты

- pytest полностью: `72b64e6` — 251 passed / 1 skipped, `69551ed` — 278 / 1, `fa32817` (stabilization) — 269 / 1, `fa32817` + 6 коммитов — 296 / 1.
- Оракул MILP (копия `checks/milp_oracle.py` с параметром режима): номинальная постановка — 1 500/1 500 и 180/180. Робастная (по умолчанию для maxmin) — 1 500/1 500 и 180/180. Кандидат `72b64e6` под робастным оракулом — 177/180 (3 maxmin-задачи нарушали бюджет сценария). Новые задачи M-02 — перебор 240/240.
- Прогноз LOCKED TEST, 82 ряда: идентично `72b64e6` (H30 122/37/1 406/1 397, Recall 7,98 %, PI95 90,46/87,97/84,82/82,55 %). P4 holdout, 192 origin: 0 расхождений. Исторические протоколы не задействуют исправленные пути (now = последний отсчёт, нет будущих точек и смены ревизии), поэтому совпадение ожидаемо и не доказывает исправлений. Исправления подтверждаются регрессионными тестами.
- Воспроизведения аудита до/после: `evidence/math_fix_01/repro_before_72b64e6.json`, `repro_after.json` (H5 10,9167 → 10,0000; склейка 7 → 1 точка; KeyError → статусы; maxmin выбирал A → пустой план при robust).

## Команды воспроизведения

```bash
R='C:/Hakatons/GaugeVision AI/Research/ng-v4'
C2="$R/_venvs/clean-c2/Scripts/python.exe"; AN="$R/_venvs/analytics/Scripts/python.exe"
export PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
export GV_ANALYTICS_CACHE="$R/_cache/analytics"
cd "$R/math-fixes"; git -c safe.directory=* checkout 69551ed   # или отдельное дерево/экспорт
E=reports/next_generation/integration/evidence/math_fix_01
"$C2" -m pytest -q -p no:cacheprovider -o asyncio_mode=auto tests/test_math_fix_causality.py tests/test_math_fix_calibration_rev.py tests/test_math_fix_milp_status.py tests/test_math_fix_mandatory.py tests/test_math_fix_maxmin_budget.py tests/test_math_fix_interval_calibrator.py
"$C2" -m pytest -q -p no:cacheprovider -o asyncio_mode=auto           # полный, ~2,5 мин CPU
"$C2" $E/repro.py .                                                     # пример аудита по пяти дефектам
"$C2" $E/milp_oracle_mathfix.py . nominal /tmp/oracle_nominal.json
"$C2" $E/milp_oracle_mathfix.py . robust  /tmp/oracle_robust.json
"$AN" $E/replay_forecast_mathfix.py legacy . /tmp/legacy.json          # ~2 мин
"$AN" $E/replay_forecast_mathfix.py p4spot . /tmp/p4spot.json
```

Скрипты `milp_oracle_mathfix.py` и `replay_forecast_mathfix.py` читают генераторы и модули исследования из каталога аудита (`C:/Users/Egoru/Documents/GaugeVision-Mathematical-Audit/research`, только чтение). `replay_forecast_mathfix.py` импортирует лежащую рядом копию `recount_p4.py` (из `checks/` аудита). Для проверки «до» на `72b64e6` достаточно запустить те же тесты на экспорте `git archive 72b64e6`: падают 26 из 27 новых тестов (P-01 6, P-02 4, M-01 6, M-04 5 — проверено на `e8ccc34`, M-02 3, калибратор 2 из 3).

## Принятые решения, требующие оценки аудитора

1. P-01: метка отсчёта — серверное время обработки, правило доступности — «записано к моменту расчёта и t ≤ now». Времени записи в БД нет, поэтому точное воспроизведение прошлых прогнозов с запоздалыми записями невозможно.
2. P-02: новая ревизия = новый сегмент, без пересчёта старых отсчётов. Откат к прежней шкале тоже начинает новый сегмент. Смена только единицы — новый сегмент.
3. M-01: «Model error» → `numerical_error`. План, не прошедший `verify_plan` (допуск 1e-9·max(1, |B|), строже HiGHS), → `numerical_error` без поиска альтернативы.
4. M-04: обязательность по паспорту действует внутри выбранной группы. Явные `mandatory_ids` вне группы → `infeasible`.
5. M-02: robust = номинал ∪ все сценарии CAPEX. По умолчанию для maxmin, nominal — явно. Цель maxmin не менялась.

## Остаточные риски

- M-03 (масштаб коэффициентов до 1000·6³⁹, правило копеек) не исправлен: ошибка модели теперь распознаётся, но не предотвращается.
- ETA отсчитывается от `data_as_of`, а не от `computed_at`.
- `instrument_readings` без ревизии; строковое сравнение меток ISO в SQL.
- Калибратор интервалов и T²+Q — EXPERIMENTAL / выключены. Исторические научные утверждения (Recall 7,98 %, PI P4, T²+Q 8,16 → 0,24/сут, 2 из 4 отказов за 4 и 5 мин, MILP 1 500/1 500 и 180/180) относятся к коду и условиям, указанным в `MATHEMATICAL_REGRESSION_RESULTS.json`. Независимость исторических разбиений опровергнута аудитом (S-01).
