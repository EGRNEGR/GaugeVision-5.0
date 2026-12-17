# Исправление раннера приёмки (цикл 3)

**Причина.** `tests/acceptance/run_acceptance.py` строил идентификатор узла из junit как `classname.replace(".", "/") + ".py::" + name`. Для тестов в классах `classname` = `tests.test_x.TestC`, получалось `tests/test_x/TestC.py::test`, что не совпадало с целью `tests/test_x.py`. Случаи SEC-YOLO-01, SEC-YOLO-02, CV-HOUGH-01 получали FAIL «pytest не собрал ни одного теста для цели», хотя прямой запуск давал 42 passed (6 + 28 + 8). Дефект раннера, не продукта.

**Исправление.**
- Новый модуль `tests/acceptance/junit_map.py`: граница «файл/класс» определяется по реально существующему `.py`, вложенные классы и параметризация (`name[param]`) и подслучаи (`name [msg]`) относятся к цели `...::name`; префикс каталога (`tests/industrial`) не захватывает соседние (`industrial2`).
- Статусы узла: PASS, FAIL (failure/error, в т.ч. строгий xpass), XFAIL, SKIP. Итог по цели: FAIL > NO_EVIDENCE > PASS; PASS только если все узлы PASS; PASS вместе с skip/xfail — PARTIAL; только skip/xfail — NOT_RUN.
- Цель без результатов pytest получает новый статус **NO_EVIDENCE** («нет доказательства»), не PASS и не молчаливый успех; код возврата раннера ненулевой при FAIL или NO_EVIDENCE; `build_traceability.combine` учитывает NO_EVIDENCE.
- Ограничение: нестрогий XPASS в junit неотличим от PASS (формат pytest).
- Статусы вручную не менялись.

**Тесты** (`tests/test_acceptance_runner_junit.py`, 11, плюс `test_acceptance_framework.py` без изменений: вместе 19 passed): реальный запуск pytest во временном проекте: классы, вложенные классы, параметризация, падающий тест (FAIL со списком упавших; соседняя цель не затронута), skip (NOT_RUN), xfail и строгий xpass, пустой модуль и несуществующий тест (NO_EVIDENCE), синтаксическая ошибка при сборе (не PASS), разбор идентификаторов, правила `matches`, агрегация, реальные цели SEC-YOLO/CV-HOUGH.

**До / после** (команда `--tiers extended,hardware,industrial,long,independent`, CPU):

| | PASS | FAIL | PARTIAL | BLOCKED |
|---|---|---|---|---|
| До (`ACCEPTANCE_RESULTS_FINAL.json`) | 53 | 3 | 1 | 7 |
| После (`ACCEPTANCE_RESULTS_C3.json`, коммит 81c88f4 + код 72b64e6) | 56 | 0 | 1 | 7 |

SEC-YOLO-01 PASS (6), SEC-YOLO-02 PASS (28), CV-HOUGH-01 PASS (8). PARTIAL: IND-01 (78 passed, 1 skipped). BLOCKED (без изменений, ресурсов нет): CAM-HW-01/02, IND-SCADA-01, IND-MQTT-01, GPU-HW-01, LONG-01, IND-DATA-01. Результаты получены автором интеграции, это не независимый аудит. Логи: `_bench/out/acceptance_c3/`.
