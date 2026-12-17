(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const slides = window.GVSlides;
  const { content, optimizerCore: solver } = window.GV;
  const number = (value) => new Intl.NumberFormat('ru-RU').format(value);
  const marks = { shift: 1, flow: 1, vision: 3, duel: 1, trend: 1, economics: 1, pilot: 2 };
  const fleet = solver.candidates(content.fleet, content.catalog, content.panel);
  const state = { slide: 0, step: 0, paused: false, budget: 450000, mandatory: true, panelCount: 1 };
  let dispose = () => {};
  const backups = {
    hmi: { source: '../assets/video/hmi-3.1-capture.webm', label: 'Запись реального пульта 3.1 с синтетическим щитом.' },
    shift: { source: '../assets/video/shift.scrub.mp4', label: 'Иллюстрация обхода и установки камеры.' }
  };

  function h(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) if (value != null) node.setAttribute(key, value);
    node.append(...children.filter((child) => child != null));
    return node;
  }

  function button(text, action, attrs) {
    const node = h('button', { type: 'button', ...attrs }, text);
    node.addEventListener('click', action);
    return node;
  }

  function photo(src, alt, caption, style) {
    return h('figure', { class: 'photo ' + (style || '') },
      h('img', { src, alt }), h('figcaption', null, caption));
  }

  function lineList(items, className) {
    return h('ol', { class: className || 'lines' }, ...items.map((text) => h('li', null, text)));
  }

  function numberMark(value, label) {
    return h('div', { class: 'measure' }, h('strong', null, value), h('span', null, label));
  }

  function budgetResult() {
    return solver.solve(fleet, {
      budget: state.budget, objective: 'max_risk_reduction', mandatory: { 'PI-102': state.mandatory }
    });
  }

  function identifiers(plan) {
    return plan.picked.map((code) => {
      const row = fleet.find((item) => item.code === code);
      return code + ' — ' + row.name;
    });
  }

  function budgetScene() {
    const budget = h('input', { type: 'number', min: 0, max: 10000000, step: 1000, value: state.budget });
    const mandatory = h('input', { type: 'checkbox' });
    mandatory.checked = state.mandatory;
    const output = h('div', { class: 'budget-result', 'aria-live': 'polite' });
    function update() {
      if (budget.value === '' || !budget.validity.valid && !budget.validity.stepMismatch) {
        output.replaceChildren(h('p', null, 'Укажите бюджет от 0 до 10 000 000 ₽.'));
        return;
      }
      const value = budget.valueAsNumber;
      if (!Number.isFinite(value) || value < 0 || value > 10000000) {
        output.replaceChildren(h('p', null, 'Укажите бюджет от 0 до 10 000 000 ₽.'));
        return;
      }
      state.budget = value;
      state.mandatory = mandatory.checked;
      const plan = budgetResult();
      if (plan.status === 'infeasible') {
        output.replaceChildren(numberMark(number(plan.deficit) + ' ₽', 'Не хватает на обязательные работы'));
      } else {
        output.replaceChildren(numberMark(number(plan.capex) + ' ₽', 'План на ' + plan.picked.length + ' поз.'),
          lineList(identifiers(plan)));
      }
    }
    budget.addEventListener('input', update);
    mandatory.addEventListener('change', update);
    const presets = h('div', { class: 'choices' }, ...[70000, 300000, 450000].map((value) =>
      button(number(value) + ' ₽', () => { budget.value = value; update(); })));
    update();
    return h('div', { class: 'budget' },
      h('label', { class: 'budget-label' }, 'Бюджет, ₽', budget), presets,
      h('label', { class: 'condition' }, mandatory, 'PI-102 обязательна'), output,
      h('small', null, 'Симуляция. Условный парк и стендовые цены.'));
  }

  function documentScene(slide) {
    const output = h('div', { class: 'document-result', 'aria-live': 'polite' }, 'В документ войдёт расчёт с предыдущего слайда.');
    const make = button('Собрать черновик', () => {
      const plan = budgetResult();
      if (plan.status === 'infeasible' || !plan.picked.length) {
        output.replaceChildren('Выберите выполнимый план с заменами на слайде бюджета.');
        return;
      }
      const sections = identifiers(plan);
      const documentText = ['# Черновик технического задания', '', 'Демонстрационный расчёт GaugeVision AI.', '',
        'Бюджет: ' + number(state.budget) + ' ₽.', 'Стоимость: ' + number(plan.capex) + ' ₽.', '',
        ...sections.map((text) => '- ' + text), '',
        'Проверить шкалу, диапазон измерения и совместимость с АСУ ТП. Подтвердить смету и условия монтажа.'].join('\n');
      const download = button('Скачать Markdown', () => {
        const url = URL.createObjectURL(new Blob([documentText], { type: 'text/markdown;charset=utf-8' }));
        const link = h('a', { href: url, download: 'gaugevision-showcase-plan.md' });
        document.body.append(link); link.click(); link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      });
      output.replaceChildren(h('strong', null, 'Проект замены КИПиА'), lineList(sections), download);
    });
    return h('div', { class: 'doc' },
      photo(slide.image, 'Рабочий экран конструктора ТЗ', slide.caption),
      h('div', { class: 'doc-controls' }, make, output,
        h('a', { href: '../assets/docs/stand-spec.docx', download: 'GaugeVision-стенд-ТЗ.docx' },
          'Скачать ТЗ лабораторного стенда, DOCX')));
  }

  function queueScene() {
    let queued = 0, delivered = 0, online = true, nextSequence = 1, recent = [];
    const status = h('p', { class: 'queue-status', role: 'status' });
    const entries = h('ol', { class: 'queue-rows' });
    const pending = h('strong'), sent = h('strong');
    const toggle = button('Отключить связь', () => { online = !online; update(); });
    function update() {
      status.textContent = online ? (queued ? 'Досылка из очереди' : 'Связь установлена') : 'Канал отключён';
      status.dataset.state = online ? 'online' : 'offline';
      toggle.textContent = online ? 'Отключить связь' : 'Восстановить связь';
      pending.textContent = queued;
      sent.textContent = delivered;
      entries.replaceChildren(...recent.map(([seq, action]) =>
        h('li', null, h('span', null, String(seq).padStart(3, '0')), h('span', null, action))));
    }
    const timer = setInterval(() => {
      if (state.paused) return;
      queued++;
      recent = [[nextSequence++, 'Измерение в журнале'], ...recent].slice(0, 4);
      if (online) {
        const send = Math.min(queued, 3);
        queued -= send;
        delivered += send;
      }
      update();
    }, 850);
    dispose = () => clearInterval(timer);
    update();
    return h('div', { class: 'queue' }, status, toggle,
      h('div', { class: 'queue-metrics' }, h('p', null, pending, ' В очереди'), h('p', null, sent, ' Доставлено')),
      entries, h('small', null, 'Симуляция Store-and-Forward.'));
  }

  function stageTabs(data, make, label) {
    const holder = h('div', { class: 'stage-work' });
    const buttons = data.map((item, i) => button(item.label, () => choose(i), { 'aria-pressed': 'false' }));
    function choose(i) {
      buttons.forEach((node, k) => node.setAttribute('aria-pressed', k === i));
      holder.replaceChildren(make(data[i], i));
    }
    const region = h('div', { class: 'stage-tabs' }, h('div', { class: 'choices', 'aria-label': label }, ...buttons), holder);
    return { region, choose };
  }

  function trend() {
    const trend = content.forecast;
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 600 290');
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', 'Схема роста давления, уставка и диапазон прогноза');
    const path = (d, css) => {
      const p = document.createElementNS(ns, 'path');
      p.setAttribute('d', d); p.setAttribute('class', css); svg.append(p);
    };
    path('M44 18 V245 H575 M44 94 H575 M44 169 H575', 'grid');
    path('M44 94 H575', 'threshold');
    path('M50 231 L87 230 L126 212 L158 215 L197 196 L231 186 L271 166', 'observed');
    if (state.step) {
      path('M271 166 L565 32 L565 137 Z', 'interval');
      path('M271 166 L565 86', 'prediction');
    }
    return h('div', { class: 'trend' }, svg, state.step
      ? numberMark(trend.eta.toFixed(2).replace('.', ',') + ' мин', 'Оценка до уставки в стендовом сценарии')
      : h('p', null, 'История давления'),
      h('small', null, 'Схема по результатам прогона 3.0. Ряды на схеме иллюстративные.'));
  }

  function renderVisual(slide) {
    switch (slide.type) {
      case 'cover':
      case 'final':
      case 'image':
        return photo(slide.image, slide.title, slide.caption, slide.type);
      case 'shift':
        return h('div', { class: 'shift-block' }, photo(slide.image, 'Запись показания в журнале', slide.caption),
          h('div', { class: 'shift-line' }, h('span', null, 'Обход'), state.step ? h('b', null, 'Отклонение') : null,
            h('span', null, 'Следующий обход')));
      case 'flow':
        return h('div', { class: 'flow' }, lineList(['Кадр камеры', 'Положение стрелки', 'Калибровка', 'Запись в журнал']),
          h('div', { class: 'journal-row' }, h('span', null, 'PI-102'), h('strong', null, '1,21 МПа'),
          h('span', null, state.step ? 'Записала камера' : 'Записал обходчик'), h('small', null, 'Иллюстрация')));
      case 'vision': {
        const stage = content.vision.stages[[0, 1, 3, 4][state.step]];
        return h('div', { class: 'vision-stage' }, photo('../' + stage.image, stage.alt, content.vision.photo),
          h('div', { class: 'vision-text' }, h('strong', null, stage.title), h('p', null, stage.text),
            stage.value ? numberMark(stage.value, 'Показание') : null));
      }
      case 'duel': {
        const stages = [content.vision.stages[2], content.vision.stages[4]];
        return h('div', { class: 'duel' }, ...stages.map((stage, i) =>
          h('div', { class: 'duel-item', 'data-active': i === state.step },
            photo('../' + stage.image, stage.alt, stage.title), numberMark(stage.value, 'Показание'),
            h('p', null, i ? 'Ошибка 0,17 %' : 'Ошибка 24,76 %'))),
          h('p', { class: 'duel-ref' }, 'Эталон 37,50 % полной шкалы'));
      }
      case 'panel': {
        const choices = [1, 2, 4, 8, 16].map((value) => ({ value, label: String(value) }));
        const tabs = stageTabs(choices, (item) => {
          state.panelCount = item.value;
          return photo('../assets/img/mg-' + String(item.value).padStart(2, '0') + '.jpg',
            'Щит с ' + item.value + ' приборами', slide.caption);
        }, 'Количество приборов');
        tabs.choose(choices.findIndex((item) => item.value === state.panelCount));
        return tabs.region;
      }
      case 'queue': return queueScene();
      case 'trend': return trend();
      case 'economics':
        return h('div', { class: 'decisions' },
          h('div', null, h('h2', null, 'Продолжить наблюдение'), h('p', null, 'Показания стабильны. Камера ведёт историю.')),
          state.step ? h('div', null, h('h2', null, 'Внести в план работ'),
            h('p', null, 'История выявила повторяющееся отклонение. Инженер проверяет причину и назначает работы.')) : null);
      case 'budget': return budgetScene();
      case 'document': return documentScene(slide);
      case 'proof': {
        const tests = content.evidence.key.map((item) => ({ ...item, label: item.value + ' ' + item.unit }));
        const tabs = stageTabs(tests, (item) => {
          const source = content.src[item.source];
          return h('div', { class: 'test-detail' }, numberMark(item.value, item.unit),
            h('p', null, item.label === item.value + ' ' + item.unit ? content.evidence.key[tests.indexOf(item)].label : item.label),
            h('a', { href: source.href, target: '_blank', rel: 'noopener' }, source.label));
        }, 'Результат испытаний');
        tabs.choose(0);
        return tabs.region;
      }
      case 'versions': {
        const options = content.evolution.versions.map((item) => ({ ...item, label: item.version }));
        const tabs = stageTabs(options, (item) => photo('../' + item.img, item.title, item.caption), 'Версия GaugeVision');
        tabs.choose(0);
        return tabs.region;
      }
      case 'pilot':
        return lineList(['Выбрать один щит и сверить показания со штатным прибором',
          'Проверить блики, ракурс, состояние стекла и потерю связи',
          'Согласовать критерии точности, доступности и ручной проверки'].slice(0, state.step + 1), 'lines pilot');
      default: return null;
    }
  }

  function render() {
    dispose();
    dispose = () => {};
    const slide = slides[state.slide];
    const visual = renderVisual(slide);
    const heading = h('h1', null, slide.title);
    const sheet = h('article', { class: 'sheet sheet--' + slide.type },
      h('header', { class: 'sheet-head' }, h('span', null, slide.topic || 'GaugeVision AI'),
        h('span', null, 'Лист ' + String(state.slide + 1).padStart(2, '0'))),
      h('div', { class: 'composition' },
        h('div', { class: 'copy' }, heading, h('p', { class: 'lead' }, slide.lead)),
        h('div', { class: 'visual' }, visual)),
      h('footer', { class: 'sheet-foot' }, h('span', null, 'Журнал измерений и модернизации'),
        h('span', null, Math.min(state.step + 1, (marks[slide.type] || 0) + 1) + ' / ' + ((marks[slide.type] || 0) + 1))));
    $('screen').replaceChildren(sheet);
    $('page').textContent = (state.slide + 1) + ' / ' + slides.length;
    $('prev').disabled = !state.slide && !state.step;
    $('next').disabled = state.slide === slides.length - 1;
    $('speaker').replaceChildren(h('p', null, slide.notes), h('p', null, slide.reveal));
    history.replaceState(null, '', '#s' + (state.slide + 1));
  }

  function go(index, step = 0) {
    state.slide = Math.min(slides.length - 1, Math.max(0, index));
    state.step = Math.min(step, marks[slides[state.slide].type] || 0);
    render();
  }

  function next() {
    if (state.step < (marks[slides[state.slide].type] || 0)) go(state.slide, state.step + 1);
    else if (state.slide < slides.length - 1) go(state.slide + 1);
  }

  function previous() {
    if (state.step) go(state.slide, state.step - 1);
    else if (state.slide) go(state.slide - 1);
  }

  function togglePause() {
    state.paused = !state.paused;
    document.documentElement.classList.toggle('paused', state.paused);
    $('pause').setAttribute('aria-pressed', state.paused);
    $('pause').textContent = state.paused ? 'Продолжить' : 'Пауза';
  }

  async function fullscreen() {
    try {
      if (document.fullscreenElement) await document.exitFullscreen();
      else await document.documentElement.requestFullscreen();
    } catch {
      $('fullscreen').textContent = 'Полный экран браузера (F11)';
    }
  }

  function chooseReserve() {
    const video = $('reserve-video');
    const reservation = backups[$('reserve-source').value];
    if (video.getAttribute('src') !== reservation.source) video.src = reservation.source;
    $('reserve-label').textContent = reservation.label;
  }

  function reserve() {
    chooseReserve();
    $('backup').showModal();
  }

  function toggleNotes() {
    const panel = $('speaker');
    panel.hidden = !panel.hidden;
    $('notes').setAttribute('aria-pressed', !panel.hidden);
  }

  $('next').addEventListener('click', next);
  $('prev').addEventListener('click', previous);
  $('pause').addEventListener('click', togglePause);
  $('restart').addEventListener('click', () => go(state.slide));
  $('fullscreen').addEventListener('click', fullscreen);
  $('notes').addEventListener('click', toggleNotes);
  $('reserve').addEventListener('click', reserve);
  $('reserve-source').addEventListener('change', chooseReserve);
  $('backup').addEventListener('close', () => $('reserve-video').pause());
  $('reserve-fallback').addEventListener('click', () => { $('backup').close(); go(12); });
  document.addEventListener('keydown', (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey || $('backup').open) return;
    if (event.target.matches('input, textarea, select, button, a') && [' ', 'Enter', 'ArrowLeft', 'ArrowRight'].includes(event.key)) return;
    const key = event.key.toLowerCase();
    if (key === 'arrowright' || key === 'pagedown' || key === ' ') next();
    else if (key === 'arrowleft' || key === 'pageup') previous();
    else if (key === 'home') go(0);
    else if (key === 'end') go(slides.length - 1);
    else if (key === 's' || key === 'ы') go(state.slide + 1);
    else if (key === 'f' || key === 'а') fullscreen();
    else if (key === 'p' || key === 'з') togglePause();
    else if (key === 'r' || key === 'к') go(state.slide);
    else if (key === 'b' || key === 'и') reserve();
    else if (key === 'n' || key === 'т') toggleNotes();
    else return;
    event.preventDefault();
  });
  const fromHash = /^#s(\d+)$/.exec(location.hash);
  go(fromHash ? Number(fromHash[1]) - 1 : 0);
}());
