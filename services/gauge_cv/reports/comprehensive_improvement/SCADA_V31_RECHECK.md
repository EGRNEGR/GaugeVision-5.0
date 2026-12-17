# Проверка GaugeVision 3.1 с Ignition 8.3.10

Повторный прогон выполнен на `6482e70`, профиль Balanced, лабораторный восьмиприборный щит. Испытание включало реально запущенные Ignition Gateway, Perspective и Tag Historian с loopback Modbus TCP.

| Контроль | Итог |
|---|---|
| Приборы | 8 приборов, Modbus-слоты 0–7 |
| История Ignition | По 14 записей на каждый из 8 слотов. 21 точка heartbeat |
| Потеря связи | Историк зарегистрировал потерю через 0,49 с после остановки источника |
| Возврат связи | Зарегистрирован в течение 15,02 с после начала восстановления |
| Перезапуск GaugeVision | Идентификаторы, слоты и история сохранены |
| Perspective | HTTP 200, сохранён снимок браузера |
| Аналитика и ТЗ | Predictive, Optimizer, DOCX и Markdown вернули HTTP 200 |

[JSON результата](evidence/acceptance_31/scada_final/ignition_recheck.json). В локальном каталоге `evidence/acceptance_31/scada_final/` также находятся снимок Perspective и отчёты DOCX и Markdown.

Тест охватывает тракт GaugeVision → Modbus → Ignition → историк и локальный перезапуск. Внешний брокер и источник RTSP не входили в данный прогон.
