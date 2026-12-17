# Отчёт об интеграции (`next-gen/integration-v4`)

Редакция 1.0 · 2026-11-30 · ответственный: chief-architect (единственный, кто меняет `integration-v4`). Ветка `integration-v4` стартует с baseline `142f540`; push, merge в `main`, force и reset не выполнялись. Приёмка выполнена автором интеграции — **не независимый аудит**.

## 1. Правила приёма

Изменение принимается малыми группами (`cherry-pick -x`, при необходимости выборочные пути) после проверки: подтверждённая проблема (воспроизводящий тест у автора), корректность, тесты, сопоставимость экспериментов, отсутствие регрессии, обратная совместимость, безопасность, лицензия, стоимость, откат (`git revert` группы). После каждой группы — полный pytest и пять скриптовых наборов (`test_final_integration`, `test_tracks_e2e`, `test_acceptance_independent`, `test_multigauge_api`, `test_instruments_db`). Спорное остаётся EXPERIMENTAL, победитель не выбирается по мнению.

## 2. Что принято

| Группа | Коммиты (исходные SHA) | Суть | Проверка после группы | Решение |
|---|---|---|---|---|
| A. architecture-v4 | `1e586a1…` (merge) | контракты, миграции БД, QA-каркас, документы | 130 passed (с industrial), скрипты 5/5 | ACCEPTED (мои изменения; автор = интегратор) |
| B. industrial: безопасность и надёжность потоков | `2a98b34`, `a43702f`, `89e756b`, `1940aab` | устаревший воркер не публикует статус/кадры (IND-REL-001); запрет портов ОТ/управления и IPv6-метаданных, исключительный список сетей (IND-SEC-001..003); проверка JPEG/PNG/WebP по заголовку до декодирования (IND-SEC-004); Dockerfile | 130 passed; скрипты 5/5 | ACCEPTED. Поведенческое изменение: источники на портах из запретного списка отвергаются (переопределение `GAUGEVISION_DENIED_STREAM_PORTS`) — риск для камер на нестандартных портах |
| C. industrial: S&F и Ignition | `13d6857`, `7a5f39c` | подтверждённый брокером префикс пачки помечается отправленным; теги Ignition трактуют замерзший heartbeat как STALE | 136 passed; `test_tracks_e2e` ok; `test_final_integration` 11/12 → повтор 12/12 ×2 | ACCEPTED с оговоркой: теги Ignition проверены только тестами карты тегов, реального Ignition нет (NOT_RUN); падение `prediction_events_lifecycle` — гонка теста (§ 5) |
| D. industrial: производительность, авторизация, диагностика | `fb7ba0d`, `87d4df1`, `3d44f30` | дешёвый motion wake-up (p50 4,6 → 0,57 мс, идентичные решения по данным автора); `GAUGEVISION_AUTH_REQUIRED` с опечаткой не отключает вход (IND-SEC-005); `scripts/diagnose_env.py` (только чтение) и chaos-runner | 168 passed; скрипты 5/5; приёмка 47 PASS/8 BLOCKED | ACCEPTED |
| E. analytics: выборочно (`4670443`) | файлы `app/predictive_analytics.py`, `app/forecast_calibration.py`, `app/investment_planner.py`, их тесты | ETA не экстраполируется дальше 4× охвата ряда (аудит E-PA-02; исторические метрики HEAD не изменились по данным автора); калибратор интервалов и многопериодный MILP как библиотеки | 188 passed; скрипты 5/5 | ACCEPTED (библиотеки не подключены на этом шаге) |
| F. wave 2 запросы (мой код) | `af222e4`, `8c4d023`, `6c01739` | разбор окружения fail-closed (IND-REQ-02); анализ кадра в пул потоков (IND-REQ-04); декодирование кадра смартфона через `decode_frame_bytes` (IND-REQ-01); калибровка интервалов за флагом, выключена (MATH-REQ-01, EXPERIMENTAL); `POST /api/optimizer/multiperiod` (MATH-REQ-04); `app_state`, качество для аналитики, агрегат (MATH-REQ-02/03) | 199 passed; скрипты 5/5 | ACCEPTED; MATH-REQ-01 — EXPERIMENTAL |
| G. industrial: сертификаты, профили | `dc74c04`, `c0a5d14`, `1708ffd` | закрытый ключ HTTPS создаётся с правами 0600 атомарно; профили Demo/Edge/Industrial и обёртка службы Windows (не устанавливалась) | 200 passed, 1 skipped | ACCEPTED; профили и служба — NOT_RUN (не запускались); тест прав 0600 на Windows пропущен (биты POSIX), проверка — NOT_RUN |

Итоговая приёмка интеграционной ветки (`INTEGRATION_ACCEPTANCE_RESULTS.json`, SHA `5e54e05`, дерево чистое): **52 PASS, 1 PARTIAL (IND-01: пропущен POSIX-тест), 8 BLOCKED, 0 FAIL**. Трассируемость — `INTEGRATION_REQUIREMENTS_TRACEABILITY.csv`.

## 3. Что НЕ принято

| Что | Почему |
|---|---|
| Ветка Sol `next-gen/vision-v4` (включая `f0e3820`, `f4c3b94`, CAL V3, геометрию) | запрет без отдельного подтверждения; подготовлен только контракт подключения (`ARCHITECTURE_CONTRACTS.md` § 7), `ng-contracts/1.1` содержит запрошенные Sol аддитивные поля |
| `app/anomaly_diagnosis.py` и исследовательские каталоги analytics-v4 (`research/`, `reports/…/mathematical`) | EXPERIMENTAL по оценке автора (точность разделения причин 88,9 % против цели 90 %, ложные срабатывания 12,7 % на штатных окнах), нет эталона нормы по данным объекта; остаются в своей ветке |
| Документы industrial-v4 (`reports/next_generation/industrial`) | остаются в ветке автора; интегрируется только код и его тесты |
| IND-REQ-03, IND-REQ-05 (`vision.py`) | собственность Sol, read-only |
| Подключение калибратора интервалов по умолчанию | интервалы шире (Winkler +22…105 %) при покрытии 95,5–96,6 % (holdout автора): PARTIAL; включение — флагом по решению владельца развёртывания |

## 4. Совместимость и откат

- Все изменения БД аддитивны; код 3.1 читает мигрированную БД (см. `DATABASE_MIGRATION_REPORT.md`).
- Откат группы — `git revert -m 1`/`git revert` соответствующих коммитов в `integration-v4`; откат данных — восстановление копии (`db_migrations.restore_backup`).
- Новые зависимости только тестовые (`requirements-dev.txt`: `pytest-timeout`, `hypothesis`, `psutil`); `scipy` для `investment_planner` — опционален (без него эндпоинт плана отвечает 503, остальное работает). Лицензии не проверялись юридически; новых лицензируемых артефактов (весов, данных) не вносилось.
- Стоимость: миграция БД 407 МБ — 65 с один раз (копия + проверка), прочее — без измеримого влияния на цикл обработки (микробенчмарки автора industrial: motion wake-up 8× дешевле).

## 5. Известные риски интеграционной ветки

| № | Риск | Статус |
|---|---|---|
| I-1 | `test_final_integration::prediction_events_lifecycle` (`sf_after >= sf_before`) зависит от гонки с доставкой S&F: 1 падение из ~12 прогонов при нагрузке хоста | OPEN (тест не менялся, повтор проходит) |
| I-2 | `monitoring_vs_optimizer`: один прогон из четырёх дал `lag_max` 568 мс против порога 500 мс при параллельной нагрузке | OPEN (FLAKY по хосту) |
| I-3 | Запрет портов ОТ/управления (`denied_stream_ports`) может отвергнуть реальную камеру на таком порту | принято; переопределение документировано автором |
| I-4 | `qa.analyze` перенесён в пул из 2 потоков, общий с CV: возможна конкуренция; эффект на частоту кадров не измерялся | OPEN, измерить на стенде (BLOCKED без камер) |
| I-5 | Нейросетевые профили CV и ветка Sol не проверялись (нет PyTorch в окружении, запрет на интеграцию) | BLOCKED |

## 6. Воспроизведение

```
cd integration
..\_venvs\architecture\Scripts\python.exe -m pytest -q --ignore=tests/test_cv_next_gen.py
..\_venvs\architecture\Scripts\python.exe tests/acceptance/run_acceptance.py --tiers extended,hardware,industrial,long,independent --out reports/next_generation/architecture/INTEGRATION_ACCEPTANCE_RESULTS.json
git log --oneline 142f540..HEAD
```
