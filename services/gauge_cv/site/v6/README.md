# GaugeVision AI — цифровые данные до модернизации

Заходите через [сайт](index.html), [режим выступления сайта](index.html?showcase=1), [презентацию](showcase/index.html) или [короткий показ](showcase/index.html?short=1). Для работы из ZIP распакуйте его целиком и откройте нужный файл в Edge или Chromium. Шрифты, фотографии, калькуляторы, видео пульта и документы загружаются из комплекта.

## Перед выступлением

- [Сценарий и хронометраж](showcase/PERFORMANCE.md)
- [Реплики и действия спикера](showcase/SPEAKER_NOTES.md)
- [Резервный PDF](showcase/GAUGEVISION_EXECUTIVE.pdf) и [редактируемый комплект для Figma](showcase/figma-executive/README.md)
- [Результаты испытаний](engineering.html) и [региональные источники](regional.html)

Управление сценами — стрелки или Page Up/Page Down. P — пуск и пауза, R — повтор, F — полноэкранный режим, B — запись пульта, Home — вернуться к началу. В презентации N показывает заметки. В режиме выступления сайта Esc возвращает обычный просмотр.

## Подключение конкурсного видео

Пока раздел показывает раскадровку из локальных материалов. Поместите готовый файл в `assets/video/`, затем укажите относительный путь в [js/media.js](js/media.js). Например, `mp4: 'assets/video/contest.mp4'`. Поддерживаются MP4, WebM и отдельные субтитры WebVTT. Настройка применяется к сайту и презентации. При недоступном файле открывается раскадровка. Резервное видео — отдельная запись лабораторного пульта.

## Проверки

```powershell
node tests/check.js
node tests/components.test.js
$env:GV_PLAYWRIGHT = '<путь к playwright-core>'
node tests/marketing-browser.mjs ../../reports/website_v6/final_visual_evidence
```

Кадр стендового щита [mg-08-source.jpg](assets/img/mg-08-source.jpg) воспроизводится из `app/panel_sim.py` по сценарию `tests/test_multigauge.py`: восемь приборов с seed 8, 48 шагов с RNG seed 0, финальный кадр k=47. Значения в цифровом журнале переписаны из того же наложения. [Атрибуция фотографий MeterFL](assets/cv/ATTRIBUTION.md).

[Предыдущий журнал](previous.html), [предыдущая презентация](showcase/previous.html), [пакет прежней версии для Figma](showcase/figma/README.md) и [инструкция переноса на Tilda](TILDA.md) доступны в этой папке.
