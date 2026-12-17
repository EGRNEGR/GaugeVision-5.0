(function () {
  'use strict';

  const { el, mount, get } = window.GV.marketingScenes;
  const stage = document.getElementById('deck');
  const nav = document.querySelector('.ed-stage-nav');
  const notes = document.getElementById('ed-deck-notes');
  const backup = document.getElementById('ed-deck-backup');
  const commands = Object.fromEntries([...document.querySelectorAll('[data-deck-command]')].map(
    (button) => [button.dataset.deckCommand, button]));
  let index = 0;

  const slides = [
    {
      id: 'panel', title: 'Одна камера. Целый щит.',
      lead: 'У каждой шкалы своё показание, история и уставки.',
      notes: 'Нажмите P. На прошлом этапе мы считывали одну шкалу. Теперь взгляните на весь щит. После разметки ждём карточки показаний. Восемь — состав данного стенда. Инженер подтверждает калибровку на площадке.',
      reveal: 'Три состояния: общий кадр; разметка; все показания.',
      transfer: 'Два исходных кадра, нативные подписи и три состояния появления. Сохранить подпись о стенде.'
    },
    {
      id: 'film', title: 'Весь щит в одном кадре',
      notes: 'Нажмите P. Дайте сцене десять секунд. Если ролик ещё не подключён, раскадровка проведёт от ручной записи к цифровому журналу. Остановиться на журнале.',
      reveal: 'Ручная запись, щит и камера, распознавание, журнал.',
      transfer: 'Вставить предоставленный MP4 как видео. До получения ролика — четыре редактируемых состояния с исходными фото.'
    },
    {
      id: 'evolution', title: 'От одной стрелки к цифровому контуру',
      lead: 'Видим больше. Сохраняем данные. Планируем замену.',
      notes: 'Нажмите P. Один прибор, группа в кадре, независимые потоки. Отдельно назовите собственные нейросети, локальный контур и проектирование замены. Камеру и профиль обработки выбираем под задачу.',
      reveal: 'Последовательно выделяются прибор, щит, несколько точек. Три результата видны постоянно.',
      transfer: 'Редактируемые текст, фото и линии. Переход движения акцента собрать нативными состояниями.'
    },
    {
      id: 'vision', title: 'Показание проходит проверку',
      lead: 'Собственные нейросети и геометрия шкалы сверяют результат.',
      metric: ['5,82% → 2,77%', 'Средняя ошибка в долях шкалы. Primary, принятые показания.'],
      notes: 'Нажмите P. На MeterFL Legacy ошибается в направлении, Vision Engine даёт 37,33% при эталоне 37,50%. Команда обучила сети для контура и ключевых точек стрелки. Агрегат на слайде из отдельного исторического сравнения.',
      reveal: 'Фото; Legacy; Vision Engine; итоговая отметка «Показание принято».',
      transfer: 'Три исходных фото, нативные подписи. Результат встроить как четыре состояния. Основной показатель оставить редактируемым.'
    },
    {
      id: 'transition', title: 'Данные нужны до модернизации',
      lead: 'Подключите наблюдение к действующим приборам и сохраните график их плановой замены.',
      notes: 'На теплоузле, в насосной или на вспомогательном трубопроводе пригодятся данные уже сейчас. GaugeVision помогает накопить историю между обходами и понять, что менять первым. Зафиксируйте, что прямой цифровой сигнал остаётся долгосрочной целью.',
      reveal: 'Статичный разворот: варианты участков, текущий и плановый этап.',
      transfer: 'Нативный текст и фотография. Три строки сценариев оставить редактируемыми.'
    },
    {
      id: 'queue', title: 'Связь прервалась. Измерения сохранились.',
      lead: 'Обработка на площадке. Локальная запись и доставка после восстановления.',
      notes: 'Нажмите P. При обрыве связи с диспетчерской очередь растёт, при восстановлении опустошается. Свежесть видеопотоков и переподключение контролируются отдельно. На стенде 3.1 проверили два потока, час работы и пять имитаций обрыва.',
      reveal: 'Канал открыт; обрыв; накопление; восстановление; доставка.',
      transfer: 'Пять нативных состояний очереди или запись демонстрации. Работающий модуль оставить ссылкой.'
    },
    {
      id: 'integration', title: 'Показания в вашей диспетчерской',
      lead: 'Единый пульт, доступ по ролям и история на площадке. Обмен с Ignition SCADA проверен на стенде.',
      notes: 'Нажмите P или «Показать работу пульта», затем при необходимости «Показать Ignition». Пульт показывает приборы и состояние потоков. Назовите журнал действий, локальную обработку и передачу показаний по Modbus TCP. Согласование конкретной диспетчерской — часть пилота.',
      reveal: 'Снимок пульта; стендовая запись; по кнопке — фактический снимок Ignition 3.1.',
      transfer: 'Снимок пульта и отдельный снимок Ignition. Запись WebM приложена, в Figma вставить совместимое видео вручную.'
    },
    {
      id: 'analytics', title: 'Инженер видит, что меняется',
      lead: 'История, диагностика и оценка времени до уставки дают инженеру основание для проверки.',
      notes: 'Нажмите P. Сначала давление в истории, затем продолжение и интервал. Прогноз помогает выбрать, что проверить раньше. Отклонение технологического параметра и низкое качество изображения оцениваются отдельно. График по стендовому дрейфу.',
      reveal: 'История; прогнозная линия и интервал; информационное предупреждение.',
      transfer: 'Диаграмма в SVG с редактируемой геометрией. Сделать два состояния раскрытия; подпись вынести в нативный текст.'
    },
    {
      id: 'economy', title: 'Что даёт переходный период',
      notes: 'Передвиньте один ползунок. Сумма — разница между оценочной стоимостью времени и затратами. Ценность истории между обходами в рубли здесь не переведена. Плановый график замены сохраняется.',
      reveal: 'Два входа, живой пересчёт, подпись о ценности истории.',
      transfer: 'Нативный пример 8 приборов и 36 месяцев. Живой калькулятор открыть локальным HTML.'
    },
    {
      id: 'budget', title: 'Назовите бюджет',
      notes: 'Попросите сумму. Передвиньте ползунок. Покажите обязательную работу, зависимость и остаток. Проверенные примеры: 50, 450 и 600 тысяч рублей. Дайте плану появиться, затем откройте черновик следующим слайдом.',
      reveal: 'Один ползунок; выбранные работы и остаток; состояние недостаточного бюджета.',
      transfer: 'Нативный снимок плана как редактируемые строки и суммы. Реакцию на сумму показывать в локальном HTML.'
    },
    {
      id: 'document', title: 'План превращается в ТЗ',
      lead: 'Выбранные позиции, требования к интеграции и порядок приёмки.',
      notes: 'Нажмите «Сформировать черновик». Сверьте позиции с бюджетным планом, покажите скачиваемый Markdown. По запросу откройте отдельный пример DOCX со стенда. Это черновик для инженерного согласования.',
      reveal: 'Шаблон; реальные позиции сценария; ссылка на черновик.',
      transfer: 'Нативные строки ТЗ, отдельный DOCX и исходный Markdown. Живую генерацию показать в связке с модулем бюджета.'
    },
    {
      id: 'regions', title: 'Первый участок в Ингушетии',
      notes: 'Начните с котельной или действующего насосного узла. Назовите водоподготовку и тепличные системы как дополнительные варианты. По аудитории переключитесь на Башкортостан. Это сценарии обследования.',
      reveal: 'Основные варианты Ингушетии. Ручное переключение на Башкортостан.',
      transfer: 'Два редактируемых состояния региона. Сохранить источники в заметках и приложении.'
    },
    {
      id: 'pilot', title: 'Начните с одного щита',
      lead: 'Выберите участок. Сверьте показания. Решите, куда расширять цифровое наблюдение.',
      notes: 'Предложите заказчику выбрать конкретный щит и назначить инженера от участка. Согласуем контрольные измерения, условия съёмки и передачу данных. На пилоте проверим пользу и стоимость следующего шага.',
      visual: 'pilot',
      reveal: 'Предложение пилота и карточка обследования.',
      transfer: 'Нативные текст, правила и ссылка на карточку пилота.'
    }
  ];
  window.GV.executiveSlides = slides;

  function pilotPlate() {
    return el('div', { class: 'deck-pilot' },
      el('ol', { class: 'ed-pilot-list' },
        el('li', null, el('strong', null, 'Щит'), el('span', null, 'Доступные шкалы и контрольные значения.')),
        el('li', null, el('strong', null, 'Наблюдение'), el('span', null, 'Камера, проверка показаний и передача в историю.')),
        el('li', null, el('strong', null, 'Решение'), el('span', null, 'Что оставить под наблюдением и что заменить.'))),
      el('a', { href: '../pilot-brief.md', download: '', class: 'ed-button ed-solid' }, 'Карточка для первого выезда'));
  }

  const big = new Set(['film', 'evolution', 'economy', 'budget', 'regions']);
  const cards = slides.map((slide, i) => {
    const head = el('header', null, el(i === 0 ? 'h1' : 'h2', { tabindex: '-1', id: 'slide-' + slide.id }, slide.title),
      slide.lead ? el('p', null, slide.lead) : null,
      slide.metric ? el('div', { class: 'ed-callout deck-metric' }, el('strong', null, slide.metric[0]), el('p', null, slide.metric[1])) : null);
    const host = slide.visual === 'pilot' ? pilotPlate() : el('div', { 'data-demo': slide.id });
    return el('section', { 'data-slide': slide.id, 'aria-labelledby': 'slide-' + slide.id,
      class: 'deck-card' + (big.has(slide.id) ? ' deck-wide' : '') }, head, host);
  });
  stage.append(...cards);
  cards.forEach((card) => {
    const host = card.querySelector('[data-demo]');
    if (host) mount(host);
  });

  const query = new URLSearchParams(location.search);
  const compact = ['panel', 'film', 'evolution', 'vision', 'transition', 'queue', 'budget', 'document', 'pilot'];
  const order = slides.map((slide, i) => i).filter((i) => !query.has('short') || compact.includes(slides[i].id));
  const current = () => get(cards[order[index]].querySelector('[data-demo]'));

  function go(value, focus = true) {
    current()?.pause?.();
    index = Math.max(0, Math.min(order.length - 1, value));
    const active = order[index];
    cards.forEach((card, i) => { card.hidden = i !== active; });
    if (focus) cards[active].querySelector('h1, h2').focus({ preventScroll: true });
    stage.scrollTop = 0;
    nav.querySelector('output').textContent = (index + 1) + ' / ' + order.length;
    notes.textContent = slides[active].notes;
    commands.previous.disabled = index === 0;
    commands.next.disabled = index === order.length - 1;
    commands.play.disabled = !current()?.play;
    commands.reset.disabled = !current()?.reset;
  }

  const full = () => {
    const request = document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen?.();
    request?.catch(() => {});
  };

  const actions = {
    first: () => { cards.forEach((card) => get(card.querySelector('[data-demo]'))?.reset?.()); go(0); },
    previous: () => go(index - 1),
    next: () => go(index + 1),
    play: () => {
      if (current()?.running) current().pause();
      else current()?.play?.();
    },
    reset: () => { current()?.reset?.(); current()?.play?.(); },
    full,
    backup: () => { current()?.pause?.(); backup.showModal(); },
    notes: () => { notes.hidden = !notes.hidden; commands.notes.setAttribute('aria-expanded', !notes.hidden); },
    skip: () => { backup.close(); go(order.findIndex((i) => slides[i].id === 'document')); }
  };
  const keys = { ArrowLeft: 'previous', PageUp: 'previous', ArrowRight: 'next', PageDown: 'next', Home: 'first',
    ' ': 'play', p: 'play', з: 'play', r: 'reset', к: 'reset', f: 'full', а: 'full', b: 'backup', и: 'backup', n: 'notes', т: 'notes' };
  Object.entries(commands).forEach(([name, item]) => item.addEventListener('click', actions[name]));
  backup.addEventListener('close', () => backup.querySelector('video').pause());
  document.addEventListener('keydown', (event) => {
    if (backup.open || event.ctrlKey || event.altKey || event.metaKey || event.shiftKey ||
        event.target.matches('input, select, textarea, video, [contenteditable]')) return;
    if (event.key === ' ' && event.target.matches('a, button, summary')) return;
    const name = keys[event.key] || keys[event.key.toLowerCase()];
    if (name) { event.preventDefault(); actions[name](); }
  });
  if (query.has('print')) {
    document.body.dataset.print = 'on';
    cards.forEach((card) => get(card.querySelector('[data-demo]'))?.finish?.());
  } else {
    const requested = order.findIndex((i) => slides[i].id === query.get('slide'));
    go(Math.max(0, requested), false);
  }
})();
