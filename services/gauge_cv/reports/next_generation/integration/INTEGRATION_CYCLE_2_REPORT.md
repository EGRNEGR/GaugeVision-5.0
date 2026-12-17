# Отчёт цикла интеграции 2 (только интеграция и стабилизация)

2026-11-30 · ответственный: chief-architect · ветка `next-gen/integration-v4`, старт `afa50ae` · **автор интеграции не является независимым аудитором своих изменений**; все результаты — лабораторные, на CPU, на общем хосте. Ветка Sol (`next-gen/vision-v4`) не интегрировалась. Push, merge в `main`, force, reset, изменение `release/3.1`, глобальных настроек и прав доступа, снятие чужих блокировок — не выполнялись. GPU не использовался: `nvidia-smi` сообщает, что драйвер NVIDIA не отвечает (риск R-01).

## 1. Контрольные точки

| Точка | SHA | Проверено |
|---|---|---|
| 3.1 | `142f540` | worktree `_bench/v31` (detached), `release/3.1` не затронут |
| math / industrial | `4670443` / `38b81c1` | деревья чистые; принято содержимое ранее (волна 1) + 3 новых коммита industrial |
| CV-02 / CV QA prep | `943fb37` / `d3343d5` | подтверждены в журнале ветки vision-perf-v4 |
| CV-PERF-01 | `a051e21` (ветка `next-gen/vision-perf-v4`, репозиторий Sol — только чтение, `git fetch` в FETCH_HEAD) | дерево чистое |
| Приёмка 3.1 | `befd25e` (`acceptance/3.1-cpu-dependencies`) | дерево чистое; прочитаны `ENGINEERING_FOLLOWUP.md`, `CPU_TRANSPORT_SOAK_REPORT.md`, дифф |

## 2. Перенесённые коммиты (cherry-pick -x)

| Источник | Коммиты | Результат |
|---|---|---|
| CV-PERF-01 | `f9be12d` (SHA-256 всех весов YOLO), `456fd97` + `7a114ea` (пропуск Hough, Multi-Gauge), `b8ba454` (маски/градиент Precision), `8b7972b` (проверка ZIP) → `f29e0ee, 8b54ee2, 936b0c4, f557ae1, 7ee7d7e` | изменены только `app/vision.py`, `app/multigauge.py`, `app/vision_engine/estimators.py`, 2 теста; новых зависимостей, секретов, сетевых адресов нет (проверено по diff); конфликтов нет |
| Приёмка 3.1 | `920f165` (lock/requirements) → `7813b4a` | FastAPI 0.163.2, Pillow 13.0.0, setuptools 84.2.1, PyTorch 2.15.0+cpu, torchvision 0.29.2 |
| Мои, поверх | усиление проверки конфигурации портов (`bad150e`), обновление `filelock 4.2.1`, `opentelemetry-api 1.45.2` в lock (`412dc2f`), тесты обходов проверки весов, документы | — |
| **Не перенесены** | экспериментальные CV (`f0e3820, f4c3b94, 54bedf3, 5824d29, b00474f`, радиальная проверка, temporal/adaptive, sparse scale, Assisted Calibration V3 `5029ba5`); `78d74c0` (расширение `cv_next_gen/run_soak_v31.py` — каталог CV read-only, использован как внешний стендовый инструмент без переноса); `befd25e` (отчёты приёмки) | профили и Precision остались штатными |

Решения по приёмке 3.1 (`920f165`: ПЕРЕНЕСЁН — уязвимости FastAPI GHSA-f56c-v883-vx8r и PyTorch GHSA-v32g-mr63-3j83; совместимость: `test_cv_next_gen` 8/8 и Multi-Gauge API на PyTorch 2.15.0+cpu дали те же ошибки, что на 2.14.1; `pip check` чист; чистое окружение из lock собрано и прошло полный pytest). `78d74c0`: НЕ ПЕРЕНЕСЁН (инструмент стенда в каталоге Sol; для часового прогона использована копия как наложение в одноразовом worktree, не в кандидате). Исторические результаты приёмки 3.1 (15/15 наборов, Ignition 19/19, soak 60 мин, Modbus 343/343, MQTT 13 925, RTSP 6/6, брокер 6/6) **не присваиваются** кандидату: они относятся к `78d74c0`/`142f540` и служат эталоном для сравнения.

## 3. IND-REQ-03, IND-REQ-05, IND-PERF-003

| Запрос | Статус | Основание |
|---|---|---|
| IND-REQ-03 (целостность весов YOLO) | **PASS по заявленным критериям с остаточными рисками** | константное сравнение, нормализация, fail-closed, проверенная копия (без TOCTOU), единственный вызов `YOLO(` в `app/`, все `torch.load` с `weights_only=True`; 28 отрицательных тестов; F-1/F-2/F-3 исправлены, F-4 смягчён (ревью `review/model-security`); тяжёлая проба повреждённых весов (37,6 ГБ RSS) **не запускалась** — риск исчерпания памяти (NOT_RUN); правки F-1…F-4 влиты cherry-pick из ветки ревью (одобрено оркестратором по поручению пользователя, согласие Sol не запрашивалось) |
| IND-REQ-05 (Hough) | **перенос выполнен; эффект на сервисе не подтверждён** | эквивалентность Primary воспроизведена (315/315, Hough 315 → 169, 120 → 85 с); см. `PERFORMANCE_ACCEPTANCE.md` |
| IND-PERF-003 (масштаб 1 → 32 камеры, +30 %) | **FAIL — не закрыт** | кандидат/3.1: 0,85 (16 камер, legacy) … 1,32 (4 камеры, legacy), в шуме; узкое место HoughCircles (≈ 94 % выборок потоков `vision`); критерий не пересматривался |

## 4. Регрессия кандидата

| Проверка | Результат |
|---|---|
| Полный pytest, чистое окружение из `requirements.lock` (+ `requirements-dev.txt`), PyTorch 2.15.0+cpu, реальные веса | **251 passed, 1 skipped, 0 xfailed** (66,9 с; окружение `_venvs/clean-c2`, код `7fd226a`; пропуск — POSIX-права ключа). База `0f3ac06` до влива ревью безопасности: 234 passed / 1 skipped / 2 xfailed; прирост — тесты ревью (F-1/F-2 больше не xfail) |
| Полный pytest, окружение architecture (без PyTorch) | `--ignore=tests/test_cv_next_gen.py`: **243 passed, 1 skipped, 0 xfailed**. Без `--ignore` в этом окружении 250 passed / 1 failed: `test_cv_next_gen::test_opencv_v2_and_neural_on_synthetic` (в окружении нет PyTorch, нейросегментация недоступна); тот же сбой воспроизведён на базе `0f3ac06` — не регрессия, особенность окружения (CV-набор запускается в окружении с PyTorch) |
| Скриптовые наборы (final_integration, tracks_e2e, acceptance_independent, multigauge_api, instruments_db) | 5/5 с кодом возврата 0 (окружение clean-c2): `test_final_integration` 12 `[PASS]`/0 `[FAIL]`, `test_acceptance_independent` 21/0, `test_tracks_e2e`, `test_multigauge_api`, `test_instruments_db` — код 0 (построчных `[PASS]` не печатают). CV `tests/test_cv_next_gen.py` (C:/C1/GaugeVS) — **8/8 OK** на `7fd226a` |
| CV: `tests/test_cv_next_gen.py` | 8/8 на PyTorch 2.14.1 и 2.15.0+cpu |
| Multi-Gauge API, Precision (8 приборов) | PASS, ошибка ≤ 0,49 % шкалы (идентична на 2.14.1 и 2.15.0) |
| Раннер приёмки (матрица) | `run_acceptance.py --tiers extended,hardware,industrial,long,independent`, код `7fd226a`: **PASS 53, PARTIAL 1, BLOCKED 7, FAIL 3, NOT_RUN 0** (`ACCEPTANCE_RESULTS_FINAL.json`). BLOCKED: CAM-HW-01/02, IND-SCADA-01, IND-MQTT-01, GPU-HW-01, LONG-01 (нет `GV_ACCEPT_cpu_heavy_lock`; часовой прогон выполнен отдельно, § 5), IND-DATA-01. PARTIAL: IND-01 (1 пропуск POSIX-прав в `tests/industrial`, 77 passed). **FAIL x3 — SEC-YOLO-01, SEC-YOLO-02, CV-HOUGH-01: «pytest не собрал ни одного теста для цели»** — дефект сопоставления junit-идентификаторов раннера для тестов в классах (`classname` не сводится к пути цели); сами тесты проходят: `pytest tests/test_yolo_weight_integrity.py tests/test_yolo_weight_bypass.py tests/test_vision_hough_dispatch.py` — 42 passed, 22 subtests. Раннер и матрица не менялись (запрет рефакторинга); FAIL оставлен как выдал раннер. Повторов из-за флаков не потребовалось |
| Контракты `ng-contracts/1.2`; отбрасывание измерения по устаревшему `calibration_rev` | PASS (`test_ng_contracts`, `test_final_integration::multigauge_calibration_isolation`, `test_multigauge_api`; проверка CV-PERF-01 на фактических Precision-отсчётах) |
| Целостность весов | PASS по тестам автора (42 passed в 3 наборах, 0 xfailed); F-1, F-2, F-3 исправлены, F-4 смягчён (закрепление SHA в коде), не закрыт; `MODEL_SECURITY_REVIEW.md` |
| RBAC/авторизация (`authz_matrix.py`) | PASS: 84 маршрута, 0 неожиданных публичных; `/api/optimizer/multiperiod` — только engineer+ |
| Миграции, копия/восстановление | PASS (`test_db_migrations`, 16 тестов; 2 млн строк — 65 с) |
| Chaos A–G (`chaos_runner.py`) | A, B, C, D, F — PASS; E — PARTIAL (32 простаивающих клиента Modbus блокируют опрос до 300 с — известное ограничение); G — PARTIAL (проба повреждённых весов не запускалась) |
| Многопериодный оптимизатор, прогнозная аналитика, инженерные документы | PASS (`test_investment_planner`, `test_integration_wave2`, `test_predictive_*`, `test_modernization_optimizer`, `test_remediation_full::spec`) |
| Установка из чистого окружения | PASS: `pip install -r requirements.lock` (индекс PyTorch CPU) в новый venv, `pip check` чист; `diagnose_env.py` (профиль edge) — 12 OK / 5 WARN / 1 ERROR: все пакеты закреплены, SHA-256 трёх моделей совпал; ERROR — не задан `GAUGEVISION_SECRET_KEY` (ключ шифрования URL камер хранится файлом рядом с БД), WARN — слушаются все интерфейсы, камеры разрешены во всех частных сетях, нет `OPENCV_IO_MAX_IMAGE_PIXELS`, сертификат не создан, `YOLO_OFFLINE`: настройки окружения развёртывания не заданы (окружение разработки) |
| Зависимости | `pip-audit` по lock: до — 13 известных уязвимостей в `filelock 3.32.3` и `opentelemetry-api 1.45.1`; после обновления — 0 (torch не аудируется: нет на PyPI) |
| MQTT / Modbus / RTSP | локальный стенд приёмки 3.1 (внешний брокер amqtt, RTSP H.264 через FFmpeg, loopback) — часовой прогон: RTSP 6 отключений фикстуры и 6 повторных запусков воспроизведения клиентом (по логу фикстуры, § 5); MQTT 15101 сообщений без пропусков, 6 отключений брокера; Modbus 350/350. Контрольный 5-мин смоук на `7fd226a`: ошибок сервера 0, Modbus 30/30; реальный брокер объекта, реальные камеры — NOT_RUN/BLOCKED |
| Ignition | NOT_RUN (экземпляр Ignition 8.3.10 доступен только как лабораторная копия приёмки 3.1; сценарий `scada_full.py` не запускался в этом цикле) |
| GPU | BLOCKED (драйвер NVIDIA) |

## 5. Часовой CPU-прогон кандидата

Прогон `_bench/run_soak.sh` (`transport_soak.py` из каталога приёмки 3.1, локальный стенд: RTSP H.264 через FFmpeg, внешний MQTT-брокер amqtt, loopback), профиль Balanced, CPU, 60,21 мин, старт 2026-11-30T20:29Z. **Код — `412dc2f`, а не итоговый SHA**: после него добавлены только 6 коммитов ревью безопасности весов (`app/config.py`, `app/vision.py`, `app/vision_engine/{estimators,registry}.py`, `scripts/diagnose_env.py`, тесты, отчёт) и документы; на итоговом SHA 60-минутный прогон **не** выполнялся (ограничение).

| Показатель | Результат |
|---|---|
| CPU p50 / p95 | 39,4 / 46,3 % |
| RSS старт / пик / конец | 802 / 913 / 728 МБ |
| loop_lag p95 | 20,3 мс (единичный максимум 1244,9 мс) |
| Health API | 3561 запрос, 0 ошибок |
| Modbus / predictive / optimizer / docx | 350/350, 116/116, 11/11, 11/11 |
| server_errors / tracebacks | 0 / 0 |
| MQTT | 15101 уникальных, 0 пропусков, 0 потерь в БД, 6 отключений внешнего брокера, итог pending 0, CONNECTED, peak_pending 367 |
| **RTSP-восстановления** | **6 из 6 по логу фикстуры** (`rtsp-fixture.log`): 6 пар «RTSP offline» / «RTSP online» (простой около 20 с каждые около 560 с), после каждого «online» клиент через 10,5–11,5 с снова «started playback» (плюс 2 начальных запуска). **Не подтверждено:** фактическое получение кадров и показаний приложением после каждого восстановления — `rtsp-ffmpeg.log` пуст, `rtsp-probe.log` содержит лишь ошибки декодера H.264 стартовой пробы (`non-existing PPS`), счётчиков RTSP в `result.json` нет |

**Контрольный 5-мин смоук итогового кода `7fd226a`** (`_bench/run_soak5.sh`, замок cpu-heavy взят и снят; `_bench/out/soak_5min_final*`): exit 0, 30 выборок, CPU p50/p95 45,9/54,2 %, RSS 812 / 861 (пик) / 814 МБ, health 304 запроса/0 ошибок, Modbus 30/30, predictive 9/9, optimizer 4/4, docx 4/4, server_errors 0, tracebacks 0, 3 отключения брокера, итог pending 0, delivered 1285. **Наблюдение:** подписчик стенда не получил 153 из 1285 сообщений (2 непрерывных окна совпадают с отключениями брокера); повтор: 167 из 1283. Тот же 5-мин сценарий на `412dc2f` дал 167 из 1261, то есть эффект связан с короткой конфигурацией отключений стенда, а не с ревью-коммитами; в 60-мин прогоне пропусков 0. Причина не исследована (новых аудитов не проводилось): по данным приложения сообщения доставлены (pending 0), но не зафиксированы подписчиком; для короткого сценария трактовать как PARTIAL.

## 6. Экспериментальные и неинтегрированные функции

См. `FEATURE_MATRIX.md`: калибровка PI (выключена), многопериодный MILP (OPTIONAL), `anomaly_diagnosis` и T²+Q (EXPERIMENTAL, не интегрированы), Assisted Calibration V3 (офлайн-инструмент, не интегрирован), геометрические CV-кандидаты (не интегрированы).

## 7. Остаточные риски

См. `INDEPENDENT_AUDIT_HANDOFF.md` § 6 (R-01…R-14) и `RELEASE_GATE_STATUS.md`.

## 8. Контрольный SHA и воспроизведение

- Код кандидата (изменения приложения): `7fd226a`; итоговый коммит с манифестом и локальный аннотированный тег `ng-candidate-c2` — `git rev-parse ng-candidate-c2`; `FINAL_CANDIDATE_MANIFEST.json` (`head_sha_at_manifest` — коммит непосредственно перед манифестом). Тег локальный, не опубликован.
- Влиты из ветки `review/model-security` (cherry-pick -x): `b941e13` как `efc5a47`, `765857b` как `f43b13e`, `2044b53` как `fe45fbc`, `d4586ce` как `b867a2b`, `1fdab46` как `08208cc`, `1d44c92` как `7fd226a`. Затронуты модули Sol (`app/vision.py`, `app/vision_engine/*`, `app/config.py`): **одобрено оркестратором по поручению пользователя, согласие Sol не запрашивалось** (разработка Sol завершена).
- Воспроизведение: `git -c safe.directory=* log --oneline 142f540..ng-candidate-c2`; тесты — команды § 7 `INDEPENDENT_AUDIT_HANDOFF.md`.

## 9. Готовность к независимому аудиту

Пакеты, перечень утверждений, протокол независимой CV-валидации и реестр рисков подготовлены (`INDEPENDENT_AUDIT_HANDOFF.md`). Независимый набор данных и хранитель данных не назначены — оценка CV на независимых данных **BLOCKED**. Аудит математики и инженерный аудит могут быть начаты по пакетам § 3–4 handoff.
