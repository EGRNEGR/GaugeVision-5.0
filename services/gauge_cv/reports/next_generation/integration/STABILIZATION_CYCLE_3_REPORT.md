# Цикл 3: целевая стабилизация (`ng-candidate-c3`)

Исполнитель интеграции, ветка `next-gen/stabilization-v4` от `72b64e6` (`ng-candidate-c2` неизменяем). Новых функций и изменений CV-алгоритмов нет. Всё локально, без push; приёмка автора, не независимая.

## 1. Перенесённые коммиты (`git cherry-pick -x`, по порядку)

| Источник | Коммиты (оригинал -> в ветке) | Содержание |
|---|---|---|
| Исполнитель (прямые) | `81c88f4` и документы | раннер: `junit_map.py`, NO_EVIDENCE, 11 тестов; раздел 9 `PERFORMANCE_ACCEPTANCE.md`, данные `evidence/perf_c3/` |
| `review/mqtt-reliability` | f56449e->9b218c5, 1faccb6->1229ad9, b63af8b->55fc6c9, f8ba1c0->e38d3fd, 2d37b7c->2df4be1, cdaa32d->c4d33c0, 2f156d9->e6bc790 | стенд, форензика, тесты; `app/` не менялся |
| `next-gen/math-fixes-v4` | 1d86ca4->d9ac8dd, d6d9764->faf1aff, e8ccc34->7323c4e, 06f820a->6e3530d, e36ecdd->62f3d15, 69551ed->707bea5, 88fc308->fd0597f (документы) | MATH-FIX-01; `app/` менялся в заявленных модулях плюс `app/db.py` (необязательные параметры `calibration_revs`/`units` для P-02) |
| Результаты | `7673d06` | приёмка C3c |

Контроль атрибуции: `git log --format='%an <%ae>|%B' 72b64e6..HEAD` — ИИ-подписей нет, автор — пользователь Git по умолчанию.

## 2. Результаты

**A. Раннер.** Причина: идентификатор узла строился заменой точек на `/`, тесты в классах не находились. Исправлено; новый статус NO_EVIDENCE; SEC-YOLO-01/02 и CV-HOUGH-01 теперь PASS (6/28/8). Раннер: 53 PASS / 3 FAIL -> 56 PASS / 0 FAIL, 1 PARTIAL, 7 BLOCKED. Подробности: `ACCEPTANCE_RUNNER_FIX.md`.

**B. IND-PERF-003 — FAIL (критерий не пересматривался).** Офлайн Hough: −46 % вызовов, −43 % времени. В сервисе 100 % вызовов идут из `_find_dial_circle` (эллипс не найден на 0/16 кадров), ветка пропуска недостижима; цена вызова 0,5–12 с; пул vision 2 потока при 335 % из 1600 % ядра; после прогрева детекции запускаются при серии промахов. Запрос Sol: REQ-C3-PERF-01. Подробности: раздел 9 `PERFORMANCE_ACCEPTANCE.md`.

**Reliability.** Пропуски MQTT в стенде вызваны гонкой готовности подписчика при перезапуске брокера; продукт корректен (PUBACK -> sent, at-least-once). Со шлюзом готовности потерь 0. RTSP на уровне приложения: 2/2 цикла PASS (восстановление 4,7 с). `MQTT_DELIVERY_FORENSICS.md`.

**MATH-FIX-01.** P-01, P-02, M-01, M-04, M-02 — FIXED (27 новых тестов, 26 падали на `72b64e6`), I-01 PARTIAL; открыты M-03, M-05–M-08, P-03, P-04, I-02, A-01, A-02, S-01, S-02. Научные метрики не изменились. `MATH_FIX_01_REPORT.md`.

## 3. Регрессия на `7673d06`

pytest (`clean-c2`): 296 passed, 1 skipped, 22 subtests (цикл 2: 251/1). CV `tests.test_cv_next_gen`: 8/8. Раннер: 56 PASS / 1 PARTIAL / 7 BLOCKED / 0 FAIL; скриптовые наборы входят в раннер. Soak 60,25 мин: MQTT 15 343 уникальных id, 0 пропусков, 0 дубликатов, 6 отключений брокера, Modbus 354/354, ошибок сервера 0 (`FINAL_SOAK_REPORT.md`).

## 4. Остаточные риски и ограничения

1. IND-PERF-003 FAIL; 256 приборов NOT_RUN; нужен владелец CV (REQ-C3-PERF-01).
2. Математическая независимая приёмка не проводилась; 12 дефектов аудита открыты; калибратор PI и T²+Q EXPERIMENTAL.
3. Ignition, объектовый брокер (нужна постоянная сессия потребителя), реальные камеры, GPU: BLOCKED.
4. Soak: первый прогон оборван перезагрузкой хоста (современный режим ожидания 10:46:32–10:47:54Z дал lag 56 с; в повторе не повторилось); возраст измерений и качество по приборам стенд не записывает; RTSP на уровне приложения подтверждён отдельной короткой проверкой.
5. Хост общий и нестабилен по питанию; шум измерений производительности до ±25 %.
6. F-4 (подпись реестра весов), R-03, R-15…R-21 цикла 2 без изменений.

## 5. Воспроизведение

```
$py = '..\_venvs\clean-c2\Scripts\python.exe'
& $py -m pytest -q -p no:cacheprovider
& 'C:/C1/GaugeVS/.venv/Scripts/python.exe' -m unittest tests.test_cv_next_gen
& $py tests/acceptance/run_acceptance.py --tiers extended,hardware,industrial,long,independent --out reports/next_generation/integration/ACCEPTANCE_RESULTS_C3c.json
# soak и RTSP: команды в MQTT_DELIVERY_FORENSICS.md, раздел 8 (под замком cpu-heavy)
git -c safe.directory=* log --oneline 72b64e6..ng-candidate-c3
```
