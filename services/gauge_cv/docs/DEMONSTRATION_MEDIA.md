# Демонстрационные материалы GaugeVision 3.1

Снимки пульта получены в Edge на изолированном экземпляре GaugeVision AI 3.1, технический источник 9fe9db7, CPU. Для Multi-Gauge и Multi-Camera использованы два сгенерированных калибровочных видео. История и прогноз основаны на стендовых данных. Расчёты оптимизатора и проект ТЗ иллюстрируют сценарий с демонстрационными паспортами и ценами.

| Кадр | Что показывает |
| --- | --- |
| [Операторский пульт](assets/screenshots/01-operator.jpg) | Действующие панели мониторинга, состояния и тренды стенда |
| [Multi-Gauge](assets/screenshots/02-multigauge.jpg) | Восемь приборов, каждый со своим отсчётом |
| [Многокамерность](assets/screenshots/03-multicamera.jpg) | Два независимых файла наблюдения в одном HMI |
| [История](assets/screenshots/07-measurement-history.jpg) | 119 помеченных синтетических отсчётов и график |
| [Прогноз](assets/screenshots/08-predictive-analytics.jpg) | Результат расчёта на пригодном стендовом ряду, график и интервалы |
| [Оптимизатор](assets/screenshots/09-optimizer.jpg) | Решение при заданном бюджете и кривая покрытия риска |
| [Техническое задание](assets/screenshots/10-engineering-document.jpg) | Сформированный и скачанный черновик, показанный в конструкторе |
| [Сайт](assets/screenshots/11-current-website.jpg) и [презентация](assets/screenshots/12-current-presentation.jpg) | Согласованные локальные материалы d0a5615, снятые после переноса |

## MeterFL

Один кадр исторического Primary. Фото, локализация, сегментация и направления стрелки показаны отдельно. Разметка сформирована локальным повторным прогоном на 9fe9db7. Сравниваются исследовательские рецепты Legacy и Precision с новой локализацией. [Данные кадра](assets/cv/case.json), [атрибуция и изменения](assets/cv/ATTRIBUTION.md).

| Локализация | Сегментация |
| --- | --- |
| ![Разметка циферблата](assets/cv/roi.jpg) | ![Маска стрелки](assets/cv/mask.jpg) |

| Legacy | Precision |
| --- | --- |
| ![Стрелка по Legacy](assets/cv/legacy.jpg) | ![Стрелка по Precision](assets/cv/engine.jpg) |

## Ignition

Лабораторный интеграционный прогон 6482e70, Ignition 8.3.10, Balanced, восемь Modbus-слотов. Оригинальный снимок Perspective сохранён в локальных медиа и относится к этому прогону. [Протокол и результат](../reports/comprehensive_improvement/SCADA_V31_RECHECK.md).
