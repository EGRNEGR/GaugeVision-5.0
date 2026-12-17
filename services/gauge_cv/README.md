# GaugeVision AI 3.1

**Интеллектуальная цифровизация периферийного промышленного оборудования без обязательной немедленной замены существующих аналоговых приборов.**

GaugeVision AI считывает показания с камер, ведёт цифровой журнал и показывает состояние приборов в едином операторском пульте. Предприятие получает данные для наблюдения, анализа отклонений и обоснования будущей модернизации.

![Пульт GaugeVision AI 3.1 на синтетическом стенде](docs/assets/screenshots/01-operator.jpg)

*Работающее приложение 3.1 на CPU. Объекты, значения и расходы относятся к демонстрационному сценарию.*

## Возможности

- **Одна камера — несколько приборов.** У каждого прибора своя шкала, история и уставки. Несколько видеоканалов объединяются в одном пульте.
- **Проверка качества измерения.** Собственная NeedleSegUNet выделяет стрелку, NeedleKeypointNet оценивает ключевые точки. Precision согласует результаты с геометрией OpenCV. Доступны Legacy, Eco, Balanced и Precision.
- **Журнал и повторная доставка.** Store-and-Forward буферизует отсчёты при временной потере связи. Для АСУ ТП предусмотрены Modbus TCP и MQTT.
- **Диагностика и прогноз.** Пульт показывает тревоги, состояние каналов и тренды. При достаточных данных доступен прогнозный интервал и оценка времени до уставки.
- **План модернизации и инженерные документы.** Оптимизатор выбирает работы в рамках бюджета и заданных ограничений. По плану инженер формирует редактируемый черновик ТЗ в DOCX или Markdown.
- **Автономность и безопасность.** Основной контур работает с локальными весами, SQLite и HTTPS. Поддерживаются роли, проверка целостности моделей и шифрование учётных данных источников. Основной черновик ТЗ формируется локально. Внешняя LLM может добавлять отдельный комментарий для редакторской проверки.

## Как работает система

| Этап | Результат |
| --- | --- |
| Видео с оборудования | RTSP, смартфон, USB или тестовый видеофайл в зависимости от конфигурации |
| Локализация и чтение | YOLOv8n, OpenCV, собственные нейросети стрелки и калиброванная шкала |
| Измерения и события | SQLite, журнал, контроль качества и телеметрический буфер |
| Пульт и АСУ ТП | История, тревоги, диагностика, Modbus TCP и MQTT |
| Инженерное решение | Прогноз тенденций, инвестиционный план и черновик ТЗ |

## Демонстрации GaugeVision 3.1

| Наблюдение | Аналитика и проектирование |
| --- | --- |
| [Multi-Gauge, восемь приборов в одном кадре](docs/assets/screenshots/02-multigauge.jpg) | [История стендовой серии](docs/assets/screenshots/07-measurement-history.jpg) |
| [Несколько независимых видеопотоков](docs/assets/screenshots/03-multicamera.jpg) | [Прогноз с интервалами](docs/assets/screenshots/08-predictive-analytics.jpg) |
| [CV-разметка, сегментация и сравнение Legacy/Precision](docs/DEMONSTRATION_MEDIA.md#meterfl) | [Оптимизатор](docs/assets/screenshots/09-optimizer.jpg), [сформированный черновик ТЗ](docs/assets/screenshots/10-engineering-document.jpg) |

## Подтверждённые результаты

| Проверка | Результат и условия |
| --- | --- |
| CV на историческом наборе Primary | Средняя абсолютная ошибка среди принятых показаний снизилась с **5,82% до 2,77% полной шкалы**. Legacy принял 210 из 315 кадров, Precision с новой схемой локализации — 267 из 315. [Протокол CV](reports/comprehensive_improvement/CV_ACCEPTANCE_RECHECK.md) |
| Непрерывная работа на CPU | 3 608,8 с, два локальных видеопотока и 16 калиброванных позиций. Modbus ответил на 355 из 355 запросов. Внутренняя очередь обработала пять имитаций обрыва. [Протокол стенда](reports/comprehensive_improvement/SOAK_60MIN_RECHECK.md) |
| Ignition 8.3.10 | Восемь Modbus-слотов и по 14 записей на слот в Tag Historian. Проверены Perspective и восстановление на лабораторном стенде 3.1. [Протокол SCADA](reports/comprehensive_improvement/SCADA_V31_RECHECK.md) |
| Оптимизатор | Результаты HiGHS и независимого полного перебора совпали на 1 500 сценариях в редакции 3.0. [Проверка решателя](reports/next_generation/ILP_INDEPENDENT_VERIFICATION.md) |

Профиль по умолчанию — Legacy. Для ограниченного инженерного пилота требуется калибровка, проверка CV на кадрах объекта и приёмка целевых каналов связи. Прогнозы используются для анализа тенденций. [Инженерная приёмка 3.1](reports/comprehensive_improvement/FINAL_ENGINEERING_ACCEPTANCE.md).

## Быстрый запуск

Для разрешённой рабочей копии требуются Python 3.12, зависимости и локальные веса из реестра моделей. В рабочей папке пользователя входом служит «Start Application.cmd».

    py -3.12 -m venv .venv
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt
    .\.venv\Scripts\python.exe -B run.py --host 127.0.0.1 --port 8443 --device cpu --demo

Откройте https://localhost:8443. Проверьте локальный сертификат. Параметры администратора и сетевого контура описаны в [шаблоне окружения](.env.example). Для установки без сети используйте [офлайн-инструкцию](docs/OFFLINE_DEPLOYMENT.md).

## Код и документация

| Компонент | Файлы |
| --- | --- |
| API, сбор данных и SQLite | [app/](app/), [архитектура](reports/cv_next_gen/ARCHITECTURE_AND_INTEGRATION_REPORT.md) |
| Пульт оператора | [static/](static/) |
| Модели и профили | [реестр](models/registry.json), [рекомендации](reports/comprehensive_improvement/CV_PROFILE_RECOMMENDATION.md) |
| Промышленные интерфейсы | [интеграции](integrations/), [карта Modbus](docs/MODBUS_REGISTER_MAP.md) |
| Приёмка и прогноз | [инженерный протокол](reports/comprehensive_improvement/FINAL_ENGINEERING_ACCEPTANCE.md), [оценка аналитики](reports/comprehensive_improvement/PREDICTIVE_ANALYTICS_REVIEW.md) |

## Сайт и презентация

- [Сайт](site/v6/index.html), [снимок сайта](docs/assets/screenshots/11-current-website.jpg), [инженерная часть](site/v6/engineering.html) и [региональные сценарии](site/v6/regional.html).
- [Презентация](site/v6/showcase/index.html), [снимок](docs/assets/screenshots/12-current-presentation.jpg), [PDF](site/v6/showcase/GAUGEVISION_EXECUTIVE.pdf), [сценарии выступления](site/v6/showcase/PERFORMANCE.md) и [Figma-пакет](site/v6/showcase/figma-executive/README.md).

Для интерактива откройте HTML из локальной копии или разрешённого автономного комплекта. Ссылки GitHub на HTML открывают исходники.

## История версий

| Версия | Изменения |
| --- | --- |
| [1.0](https://github.com/EGRNEGR/GaugeVisionAI/tree/GaugeVision-1.0) | Камера, калибровка и операторский пульт. Первое полное ядро 1efdbd9, стабилизированный снимок 906ef5d |
| [2.0](https://github.com/EGRNEGR/GaugeVisionAI/tree/GaugeVision-2.0) | Буферизация измерений, диагностика и выпуск черновика ТЗ |
| [3.0](https://github.com/EGRNEGR/GaugeVisionAI/tree/v3.0.0) | Multi-Gauge, несколько источников, Ignition SCADA, прогнозы и инвестиционный оптимизатор |
| [Исследования 3.1](https://github.com/EGRNEGR/GaugeVisionAI/tree/research/cv-next-gen) | Собственные нейросетевые модели, профили CV и расширенная инженерная приёмка |

## Лицензии

Исходники GaugeVision подчиняются условиям правообладателя. У сторонних моделей, библиотек, медиа и данных отдельные условия. Закрытое использование Ultralytics и распространение весов требуют проверки прав и подходящей лицензионной модели. [Лицензия проекта](LICENSE), [реестр моделей и данных](reports/cv_next_gen/MODEL_AND_DATA_LICENSES.md), [условия Ultralytics](https://www.ultralytics.com/license).
