(function () {
  'use strict';

  const GV = window.GV;
  const model = GV.marketingModel;
  const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
  const assetPrefix = document.body.dataset.assetPrefix || '';
  const instances = new Map();
  const state = { budget: model.plan(model.budget.initial) };

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value != null) node.setAttribute(key, String(value));
    }
    node.append(...children.filter((item) => item != null));
    return node;
  }

  const image = (file, alt, css) => el('img', { src: assetPrefix + file, alt, class: css, decoding: 'async' });
  const text = (css, value) => el('span', { class: css || null }, value);
  const outline = 'ed-button ed-outline';
  const solid = 'ed-button ed-solid';

  function button(label, action, css = outline) {
    const node = el('button', { type: 'button', class: css }, label);
    node.addEventListener('click', action);
    return node;
  }

  function row(label, value) {
    return el('div', { class: 'ed-data-row' }, el('dt', null, label), el('dd', null, value));
  }

  function range(label, values, format, onInput) {
    const input = el('input', { type: 'range', 'aria-label': label,
      min: values.min, max: values.max, step: values.step || 1, value: values.initial });
    const display = el('output');
    const group = el('label', { class: 'ed-slider' }, el('span', null, label, display), input);
    function update() {
      display.textContent = format(input.valueAsNumber);
      input.setAttribute('aria-valuetext', display.textContent);
      onInput(input.valueAsNumber);
    }
    input.addEventListener('input', update);
    return { group, input, update };
  }

  function timeline(update, delays) {
    let index = 0;
    let timer;
    let running = false;
    const last = delays.length;
    function select(value) {
      clearTimeout(timer);
      index = Math.max(0, Math.min(last, value));
      if (index === last) running = false;
      update(index);
      if (running) timer = setTimeout(() => select(index + 1), delays[index]);
    }
    function play() {
      if (running) return;
      running = true;
      select(index === last ? 0 : index);
    }
    function pause() {
      running = false;
      clearTimeout(timer);
    }
    function reset() { pause(); select(0); }
    function next() { pause(); select(index === last ? 0 : index + 1); }
    function choice(i) { pause(); select(i); }
    return { play, pause, reset, next, choice, finish: () => choice(last), get running() { return running; } };
  }

  function cameraIcon() {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 36 28');
    svg.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS(ns, 'path');
    path.setAttribute('d', 'M3 6h21v16H3z M24 11l8-4v14l-8-4 M7 18h5');
    svg.append(path);
    return svg;
  }

  const panelReadings = [
    ['PI-101', '10,25', 'МПа'], ['PI-102', '0,26', 'МПа'], ['PI-103', '58,51', 'кПа'], ['PI-104', '55,16', '°C'],
    ['PI-105', '2,01', 'МПа'], ['PI-106', '233,50', 'кПа'], ['PI-107', '200,53', '°C'], ['PI-108', '2,71', 'МПа']
  ];

  function panel(host) {
    const caption = el('strong');
    const raw = image('assets/img/mg-08-source.jpg', 'Кадр лабораторного щита с восемью стрелочными приборами');
    const processed = image('assets/img/mg-08.jpg', '', 'ed-camera-overlay');
    const cells = panelReadings.map(([code, reading, unit]) =>
      el('div', { class: 'ed-gauge-cell' }, text('ed-code', code), el('strong', null, reading), text('ed-unit', unit)));
    const readings = el('div', { class: 'ed-readings', 'aria-label': 'Показания по приборам' }, ...cells);
    const control = button('Показать следующий шаг', () => scene.next());
    const scene = timeline((step) => {
      host.dataset.step = step;
      caption.textContent = ['Камера видит весь щит', 'Калиброванные приборы выделены', 'У каждого прибора своё показание'][step];
      processed.setAttribute('aria-hidden', 'true');
      readings.inert = step < 2;
      control.textContent = ['Выделить приборы', 'Показать показания', 'Повторить сцену'][step];
    }, [950, 1200]);
    host.append(el('figure', { class: 'ed-panel' },
      el('div', { class: 'ed-scene-top' }, el('span', { class: 'ed-camera' }, cameraIcon(), 'Камера'), caption),
      el('div', { class: 'ed-camera-frame' }, raw, processed),
      readings,
      el('figcaption', { class: 'ed-scene-foot' }, text('', 'Стендовый щит. Охват зависит от обзора и размеров шкал.'), control)));
    scene.reset();
    return scene;
  }

  function film(host) {
    const full = GV.showFilm || {};
    const sources = [['webm', 'video/webm'], ['mp4', 'video/mp4']].filter(([key]) => full[key]);
    const frames = [
      ['Ручная запись', 'assets/img/shift-before.jpg'],
      ['Щит и камера', 'assets/img/mg-08-source.jpg'],
      ['Распознавание шкал', 'assets/img/mg-08.jpg'],
      ['Цифровой журнал', 'assets/img/hmi-31-panel.jpg']
    ];
    const photo = image(frames[0][1], frames[0][0], 'ed-film-back');
    const accent = el('strong');
    const steps = frames.map(([label], i) => button(label, () => storyboard.choice(i)));
    const poster = el('figure', { class: 'ed-film-poster' }, photo,
      el('figcaption', null, accent, el('span', null, 'Раскадровка ролика')));
    const strip = el('div', { class: 'ed-film-strip', 'aria-label': 'Кадры раскадровки' }, ...steps);
    const storyboard = timeline((step) => {
      const [label, file] = frames[step];
      accent.textContent = label;
      photo.src = assetPrefix + file;
      photo.alt = label;
      host.dataset.step = step;
      steps.forEach((node, i) => node.setAttribute('aria-pressed', i === step));
    }, [2350, 2450, 2450]);
    storyboard.reset();
    host.append(poster, strip);
    if (!sources.length) return storyboard;

    const video = el('video', { controls: '', playsinline: '', preload: 'metadata', poster: assetPrefix + 'assets/img/mg-08.jpg',
      'aria-label': 'Ролик о многоприборном наблюдении' },
      ...sources.map(([key, type]) => el('source', { src: assetPrefix + full[key], type })),
      full.captions ? el('track', { kind: 'captions', src: assetPrefix + full.captions, srclang: 'ru', label: 'Русский', default: '' }) : null);
    video.hidden = true;
    host.prepend(video);
    video.addEventListener('loadedmetadata', () => {
      storyboard.pause();
      video.hidden = false;
      poster.hidden = true;
      strip.hidden = true;
    });
    const fallback = () => { video.hidden = true; poster.hidden = false; strip.hidden = false; };
    video.addEventListener('error', fallback);
    video.querySelector('source:last-of-type').addEventListener('error', fallback);
    return {
      play: () => video.hidden ? storyboard.play() : video.play().catch(fallback),
      pause: () => { video.pause(); storyboard.pause(); },
      reset: () => { video.pause(); if (video.readyState) video.currentTime = 0; storyboard.reset(); },
      finish: storyboard.finish,
      get running() { return video.hidden ? storyboard.running : !video.paused; }
    };
  }

  function evolution(host) {
    const milestones = [
      ['Один прибор', 'Первая версия считывала отдельную шкалу.', 'assets/img/mg-01.jpg'],
      ['Целый щит', 'У каждого прибора своя калибровка, история и уставки.', 'assets/img/mg-08.jpg'],
      ['Несколько точек наблюдения', 'Независимые потоки сходятся в одном пульте.']
    ];
    const feeds = el('div', { class: 'ed-multi-preview', 'aria-label': 'Схема двух независимых видеопотоков' },
      ...[['Канал А', 'assets/img/mg-04.jpg'], ['Канал Б', 'assets/img/mg-08-source.jpg']].map(([label, src]) =>
        el('div', null, image(src, ''), el('b', null, label))));
    const cards = milestones.map(([title, description, src]) => el('li', { class: 'ed-milestone' },
      src ? image(src, '') : feeds, el('strong', null, title), el('span', null, description)));
    const captions = [
      ['Видеть точнее', 'Собственные нейросети, проверка показаний, экономичный и точный режимы.'],
      ['Сохранять данные', 'Локальный узел, восстановление связи и передача в диспетчерскую.'],
      ['Планировать замену', 'Диагностика, прогноз, бюджет и черновик технического задания.']
    ];
    const control = button('Следующий этап', () => scene.next());
    const scene = timeline((step) => {
      host.dataset.step = step;
      cards.forEach((card, i) => {
        card.dataset.current = i === step;
        if (i === step) card.setAttribute('aria-current', 'step');
        else card.removeAttribute('aria-current');
      });
      control.textContent = step === 2 ? 'Повторить развитие' : 'Следующий этап';
    }, [1050, 1350]);
    host.append(
      el('ol', { class: 'ed-evolution-route' }, ...cards),
      el('dl', { class: 'ed-evolution-capabilities' }, ...captions.map(([title, description]) =>
        el('div', null, el('dt', null, title), el('dd', null, description)))),
      el('div', { class: 'ed-scene-foot' },
        text('', 'Подходящие источники: IP-камера, USB, смартфон или существующий видеопоток.'), control));
    scene.reset();
    return scene;
  }

  const visionCases = [
    ['Фото', 'assets/cv/frame.jpg', 'Исходный кадр MeterFL', 'Эталон 37,50%', ''],
    ['Legacy', 'assets/cv/legacy.jpg', 'Прежнее определение направления стрелки', '62,26%', 'Стрелка определена неверно'],
    ['Vision Engine', 'assets/cv/engine.jpg', 'Результат новой обработки стрелки', '37,33%', 'Сегментация, ключевые точки и геометрия'],
    ['Проверка', 'assets/cv/engine.jpg', 'Принятое показание на примере MeterFL', '37,33%', 'Показание принято']
  ];

  function vision(host) {
    const photo = image(visionCases[0][1], visionCases[0][2]);
    const signal = el('strong');
    const detail = el('p', { class: 'ed-vision-detail' });
    const sceneTabs = visionCases.map(([label], i) => button(label, () => scene.choice(i)));
    const scene = timeline((step) => {
      const [, file, alt, value, description] = visionCases[step];
      photo.src = assetPrefix + file;
      photo.alt = alt;
      signal.textContent = value;
      detail.textContent = description;
      detail.hidden = !description;
      host.dataset.step = step;
      sceneTabs.forEach((node, i) => node.setAttribute('aria-pressed', i === step));
    }, [950, 1350, 1150]);
    host.append(el('figure', { class: 'ed-vision' }, el('div', { class: 'ed-vision-photo' }, photo),
      el('figcaption', null, el('div', { class: 'ed-switch', 'aria-label': 'Этапы обработки кадра' }, ...sceneTabs),
        signal, detail, el('p', null, 'MeterFL. Эталон 37,50% шкалы.'))));
    if (!reduced.matches) visionCases.slice(1, 3).forEach(([, file]) => { new Image().src = assetPrefix + file; });
    scene.reset();
    return scene;
  }

  function transition(host) {
    const examples = [
      ['Тепловой пункт', 'Давление и температура'],
      ['Насосная и водоподготовка', 'Давление на вспомогательной линии'],
      ['Производственный участок', 'Шкалы трубопроводов и компрессоров']
    ];
    host.append(el('figure', { class: 'ed-transition' },
      image('assets/img/shift-after.jpg', 'Иллюстрация установки камеры возле стрелочного прибора'),
      el('figcaption', null,
        el('strong', null, 'Сегодня — наблюдение. По графику — замена.'),
        el('ul', null, ...examples.map(([name, signal]) =>
          el('li', null, el('b', null, name), el('span', null, signal)))))));
    return {};
  }

  function integration(host) {
    const preview = image('assets/img/hmi-31-panel.jpg', 'Щит операторского пульта GaugeVision');
    const caption = el('span', null, 'Пульт GaugeVision 3.1. Лабораторный щит.');
    const video = el('video', { controls: '', playsinline: '', preload: 'none',
      src: assetPrefix + 'assets/video/hmi-3.1-capture.webm', 'aria-label': 'Стендовая запись интерфейса GaugeVision 3.1' });
    video.hidden = true;
    const record = button('Показать работу пульта', play);
    const scada = button('Показать Ignition', showScada);
    const consoleView = () => {
      video.pause();
      video.hidden = true;
      preview.hidden = false;
      preview.src = assetPrefix + 'assets/img/hmi-31-panel.jpg';
      preview.alt = 'Щит операторского пульта GaugeVision';
      caption.textContent = 'Пульт GaugeVision 3.1. Лабораторный щит.';
      scada.setAttribute('aria-pressed', 'false');
    };
    function play() {
      if (!video.hidden && video.ended) video.currentTime = 0;
      preview.hidden = true;
      video.hidden = false;
      scada.setAttribute('aria-pressed', 'false');
      caption.textContent = 'Запись GaugeVision 3.1. Щит, профили и калибровка.';
      video.play().catch(consoleView);
    }
    function showScada() {
      video.pause();
      video.hidden = true;
      preview.hidden = false;
      preview.src = assetPrefix + 'assets/img/scada-31-perspective.png';
      preview.alt = 'Лабораторная мнемосхема Ignition Perspective';
      caption.textContent = 'Ignition Perspective. Повторная проверка 3.1 по Modbus TCP.';
      scada.setAttribute('aria-pressed', 'true');
    }
    video.addEventListener('error', consoleView);
    scada.setAttribute('aria-pressed', 'false');
    host.append(el('figure', { class: 'ed-integration' }, el('div', { class: 'ed-integration-screen' }, preview, video),
      el('figcaption', null, caption),
      el('div', { class: 'ed-actions' }, record, scada)));
    return { play, pause: () => video.pause(), reset: () => { if (video.readyState) video.currentTime = 0; consoleView(); },
      get running() { return !video.hidden && !video.paused; } };
  }

  function chartElement(name, attrs, value) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', name);
    for (const [key, val] of Object.entries(attrs)) node.setAttribute(key, String(val));
    if (value) node.textContent = value;
    return node;
  }

  function analytics(host) {
    const f = GV.content.forecast;
    const x = (minute) => 190 + minute * 18;
    const y = (reading) => Math.round(210 - (reading - 1.15) * 580);
    const svg = chartElement('svg', { viewBox: '0 0 540 254', role: 'img', 'aria-label': 'Схема роста давления PI-102. История, прогноз, интервал и уставка.' });
    const path = (d, cls) => chartElement('path', { d, class: cls });
    const label = (at, top, value, cls) => chartElement('text', { x: at, y: top, class: cls }, value);
    const limit = y(f.alert);
    const observed = path('M' + x(-9) + ' ' + y(f.start) + 'L' + x(0) + ' ' + y(f.now), 'ed-chart-history');
    const estimate = chartElement('g', { class: 'ed-chart-forecast' });
    estimate.append(
      path('M' + x(0) + ' ' + y(f.now) + 'L' + x(f.ciLo) + ' ' + limit + 'L' + x(17) + ' ' + y(f.now + .33)
        + 'L' + x(17) + ' ' + y(f.now + .225) + 'L' + x(f.ciHi) + ' ' + limit + 'Z', 'ed-chart-band'),
      path('M' + x(0) + ' ' + y(f.now) + 'L' + x(17) + ' ' + y(f.now + 17 * f.slopeModel), 'ed-chart-estimate'),
      chartElement('circle', { cx: x(f.eta), cy: limit, r: 5, class: 'ed-chart-crossing' }),
      label(352, 178, 'Интервал прогноза', 'ed-chart-label'));
    svg.append(path('M28 23V223H516 M28 123H516 M190 23V223', 'ed-chart-grid'),
      path('M28 ' + limit + 'H516', 'ed-chart-limit'), label(38, limit - 8, 'Уставка', 'ed-chart-label'),
      observed, label(38, 151, 'История', 'ed-chart-label'), label(167, 247, 'Сейчас', 'ed-chart-label'),
      label(38, 32, 'Давление, МПа', 'ed-chart-label'), estimate);
    const report = el('strong');
    const control = button('Показать прогноз', () => scene.next());
    const scene = timeline((step) => {
      host.dataset.step = step;
      estimate.style.display = step ? '' : 'none';
      report.textContent = step ? 'Если рост продолжится, возможен выход на уставку' : 'Давление растёт между обходами';
      control.textContent = step ? 'Вернуться к истории' : 'Показать прогноз';
    }, [1450]);
    host.append(el('figure', { class: 'ed-analytics' }, svg,
      el('figcaption', null, report,
        el('span', null, 'PI-102. Схема по сценарию стендового дрейфа.')),
      el('div', { class: 'ed-scene-foot' }, text('', 'Информационное предупреждение'), control)));
    scene.reset();
    return scene;
  }

  const queueSteps = [
    ['Канал открыт', 0, 0], ['Связь прервалась', 1, 0], ['Данные остаются на узле', 3, 0],
    ['Связь восстановлена', 2, 1], ['Журнал доставлен', 0, 3]
  ];

  function queue(host) {
    const headline = el('strong');
    const local = el('strong');
    const delivered = el('strong');
    const network = text('ed-network-label', '');
    const packets = Array.from({ length: 3 }, (_, i) => text('ed-packet', '0' + (i + 1)));
    const control = button('Отключить связь', () => scene.next());
    const replay = button('Проиграть сцену', () => { scene.reset(); scene.play(); });
    const scene = timeline((step) => {
      const [label, waiting, sent] = queueSteps[step];
      host.dataset.step = step;
      headline.textContent = label;
      local.textContent = waiting;
      delivered.textContent = sent;
      network.textContent = step === 1 || step === 2 ? 'Обрыв' : 'Защищённый канал';
      packets.forEach((node, i) => { node.dataset.packet = i < sent ? 'sent' : i < sent + waiting ? 'local' : 'next'; });
      control.textContent = ['Отключить связь', 'Накопить измерения', 'Восстановить связь', 'Завершить передачу', 'Заново'][step];
    }, [1000, 850, 1300, 850]);
    host.append(el('div', { class: 'ed-queue' },
      el('p', { class: 'ed-queue-status' }, text('ed-status-dot', ''), headline),
      el('div', { class: 'ed-queue-diagram' }, el('div', null, text('', 'Локальный журнал'), local),
        el('div', { class: 'ed-network' }, network), el('div', null, text('', 'Диспетчерская'), delivered)),
      el('div', { class: 'ed-packets', 'aria-label': 'Порядок записей' }, ...packets),
      el('div', { class: 'ed-scene-foot' }, text('', 'Сценарий восстановления связи'), el('div', { class: 'ed-actions' }, control, replay))));
    scene.reset();
    return scene;
  }

  function economy(host) {
    const c = model.costs;
    const defaults = { instruments: 8, months: 36, group: c.perCamera };
    const values = { ...defaults };
    const summary = el('strong');
    const payoff = el('p');
    const breakdown = el('dl', { class: 'ed-breakdown' });
    const chart = el('div', { class: 'ed-bars', 'aria-label': 'Сравнение затрат и расчётной ценности' });
    function update() {
      const result = model.economy(values.instruments, values.months, values.group);
      summary.textContent = (result.net >= 0 ? '+' : '−') + model.money(Math.abs(result.net));
      payoff.textContent = result.payback == null ? 'Эксплуатационные затраты выше расчётного эффекта' :
        'Простая окупаемость — ' + result.payback + ' мес.' + (result.payback > values.months ? ' За пределами выбранного срока.' : '');
      breakdown.replaceChildren(row('Камер по сценарию', result.cameras), row('Запуск', model.money(result.start)),
        row('Сопровождение в месяц', model.money(result.monthly)));
      const max = Math.max(result.total, result.benefit);
      chart.replaceChildren(...[['Затраты за период', result.total], ['Ценность времени за период', result.benefit]].map(([label, val], i) => {
        const fill = el('div', { class: 'ed-bar-fill' });
        fill.style.setProperty('--fraction', String(val / max));
        return el('div', { class: 'ed-bar', 'data-bar': i }, el('div', null, label, el('strong', null, model.money(val))),
          el('div', { class: 'ed-bar-track' }, fill));
      }));
    }
    const set = (key) => (value) => { values[key] = value; update(); };
    const instruments = range('Приборы', { min: 1, max: 48, initial: defaults.instruments }, (v) => String(v), set('instruments'));
    const months = range('До плановой замены', { min: 6, max: 60, initial: defaults.months }, (v) => v + ' мес.', set('months'));
    const group = range('Приборов в зоне одной камеры', { min: 1, max: 8, initial: defaults.group }, (v) => String(v), set('group'));
    const value = el('p', { class: 'ed-economic-value' }, el('strong', null, 'Что даёт история: '),
      'видны изменения между обходами. Можно начать с одного щита и уточнить приоритеты плановой замены.');
    host.append(el('div', { class: 'ed-finance' },
      el('div', { class: 'ed-finance-controls' }, instruments.group, months.group, breakdown),
      el('div', { class: 'ed-finance-result' }, text('ed-result-name', 'Разница между ценностью времени и затратами'), summary, payoff, chart)),
      el('div', { class: 'ed-scene-foot ed-calc-foot' }, text('', 'Оценка стоимости времени. Цены и объём работ уточняют на объекте.'),
        el('details', { class: 'ed-advanced ed-reader-only' }, el('summary', null, 'Исходные допущения'), group.group,
          el('p', null, 'Узел — 52 000 ₽, установленная камера — 16 000 ₽, калибровка точки — 1 500 ₽. Сопровождение — 2 500 ₽ в месяц и 500 ₽ на камеру.'),
          el('p', null, 'Модель предполагает 3 минуты на прибор за рабочий день, 22 таких дня в месяц и оценку труда 750 ₽/ч. '
            + 'Эффект — стоимость времени, которое можно использовать для других задач. Плановая замена, аварии, налоги и дисконтирование в расчёт не входят.'),
          el('a', { href: assetPrefix + 'engineering.html#economy-proof' }, 'Методика расчёта'))), value);
    function reset() {
      [[instruments, 'instruments'], [months, 'months'], [group, 'group']].forEach(([control, key]) => {
        control.input.value = defaults[key];
        control.update();
      });
    }
    reset();
    return { reset };
  }

  function budgets(host) {
    const modelBudget = model.budget;
    const list = el('ol', { class: 'ed-plan-list' });
    const result = el('div', { class: 'ed-plan-summary' });
    const impact = el('p', { class: 'ed-plan-impact' });
    function update(value) {
      state.budget = model.plan(value);
      const plan = state.budget;
      list.replaceChildren(...plan.items.map((item) => el('li', null,
        el('span', null, item.name, item.mandatory ? el('small', null, 'Обязательная работа') : null),
        el('strong', null, model.money(item.capex)))));
      if (plan.status === 'infeasible') {
        result.replaceChildren(el('strong', null, model.money(plan.deficit)), text('', 'Не хватает на обязательную работу'));
        impact.textContent = 'Увеличьте бюджет хотя бы до ' + model.money(plan.minBudget) + '.';
      } else {
        result.replaceChildren(el('strong', null, model.money(plan.capex)), text('', 'В плане'), el('div', null,
          text('', 'Остаток'), el('strong', null, model.money(plan.remainder))));
        impact.textContent = 'План покрывает ' + Math.round(plan.riskShare * 100) + '% условных баллов риска этого парка.';
      }
      host.dispatchEvent(new CustomEvent('gv:budget', { bubbles: true, detail: plan }));
    }
    const slider = range('Бюджет модернизации', modelBudget, model.money, update);
    const doc = document.body.dataset.deck ? null :
      el('a', { href: '#spec', class: 'ed-button ed-solid ed-reader-only' }, 'Перейти к техническому заданию');
    host.append(el('div', { class: 'ed-plan' }, el('div', { class: 'ed-plan-controls' }, slider.group, result, impact, doc),
      el('div', { class: 'ed-plan-priority' }, el('h3', null, 'Очередность работ'), list)),
      el('div', { class: 'ed-scene-foot ed-calc-foot' }, text('', 'Демонстрационный парк. Цены и баллы риска условны.'),
        el('details', { class: 'ed-advanced ed-reader-only' }, el('summary', null, 'Условия плана'),
          el('p', null, 'Прибор PI-102 входит в обязательные работы. Коллектор PI-105 можно выбрать вместе с подготовкой общей линии PI-101. '
            + 'В стоимости учтены оборудование, монтаж и пусконаладка.'),
          el('a', { href: assetPrefix + 'engineering.html#budget-proof' }, 'Методика и ограничения'))));
    slider.input.value = state.budget.amount;
    slider.update();
    return { reset: () => { slider.input.value = modelBudget.initial; slider.update(); } };
  }

  function documentScene(host) {
    const result = el('div', { class: 'ed-document-result', 'aria-live': 'polite' });
    const pages = el('div', { class: 'ed-document-paper' }, el('p', null, 'GaugeVision AI'),
      el('strong', null, 'Черновик ТЗ'));
    const preview = el('ol', { class: 'ed-document-positions' });
    pages.append(preview);
    const make = button('Сформировать черновик', build, solid);
    function build() {
      const plan = state.budget;
      if (!plan.items.length) {
        result.textContent = 'Сначала выберите выполнимый бюджет.';
        host.dataset.complete = 'false';
        return;
      }
      const save = button('Скачать черновик, MD', () => {
        const url = URL.createObjectURL(new Blob([model.documentText(plan)], { type: 'text/markdown;charset=utf-8' }));
        const link = el('a', { href: url, download: 'gaugevision-draft.md' });
        document.body.append(link); link.click(); link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      });
      host.dataset.complete = 'true';
      preview.replaceChildren(...plan.items.map((item) => el('li', null, el('b', null, item.code), ' ' + item.name)));
      result.replaceChildren(el('p', null, plan.items.length + ' поз. — ' + model.money(plan.capex)), save);
    }
    function reset() {
      host.dataset.complete = 'false';
      preview.replaceChildren(...['Спецификация оборудования', 'Монтаж и интеграция', 'Порядок приёмки']
        .map((label) => el('li', null, label)));
      result.textContent = 'Состав работ берётся из текущего расчёта.';
    }
    document.addEventListener('gv:budget', reset);
    host.append(el('div', { class: 'ed-document' }, pages,
      el('div', { class: 'ed-document-controls' }, make, result,
        el('a', { class: 'ed-text-link', href: assetPrefix + 'assets/docs/stand-spec.docx', download: 'GaugeVision-stand-spec.docx' }, 'Пример ТЗ со стенда, DOCX'))));
    reset();
    return { play: build, reset, finish: build };
  }

  function regions(host) {
    const board = el('div', { class: 'ed-region-board' });
    const buttons = model.regions.map((region, i) => button(region.name, () => choose(i)));
    function choose(index) {
      const region = model.regions[index];
      buttons.forEach((item, i) => item.setAttribute('aria-pressed', index === i));
      board.replaceChildren(el('p', { class: 'ed-region-lead' }, region.lead),
        el('dl', null, ...region.opportunities.map(([title, description]) =>
          el('div', null, el('dt', null, title), el('dd', null, description)))));
    }
    host.append(el('div', { class: 'ed-switch', 'aria-label': 'Выбор региона' }, ...buttons,
      el('a', { class: 'ed-text-link ed-reader-only', href: assetPrefix + 'regional.html' }, 'Источники и критерии отбора')),
      board, el('p', { class: 'ed-figure-note' }, 'Варианты для обследования. Состав приборов уточняется на площадке.'));
    choose(0);
    return { reset: () => choose(0) };
  }

  const scenes = { panel, film, evolution, vision, transition, queue, integration, analytics, economy, budget: budgets, document: documentScene, regions };
  const auto = new Set(['panel', 'evolution', 'vision', 'queue', 'analytics']);
  const started = new WeakSet();
  const observer = new IntersectionObserver((entries) => {
    if (document.body.dataset.show || document.body.dataset.deck) return;
    for (const entry of entries) {
      const host = entry.target;
      if (entry.isIntersecting && !started.has(host)) {
        started.add(host);
        if (reduced.matches) instances.get(host).finish();
        else instances.get(host).play();
      }
    }
  }, { threshold: 0.28 });

  function mount(host) {
    if (instances.has(host)) return instances.get(host);
    const name = host.dataset.demo;
    const scene = scenes[name](host);
    instances.set(host, scene);
    if (auto.has(name)) observer.observe(host);
    return scene;
  }

  GV.marketingScenes = { mount, get: (host) => instances.get(host), el, button, state };
  document.querySelectorAll('[data-demo]').forEach(mount);
})();
