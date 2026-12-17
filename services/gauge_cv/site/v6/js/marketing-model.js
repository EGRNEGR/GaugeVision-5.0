(function () {
  'use strict';

  const root = typeof window === 'undefined' ? globalThis : window;
  const GV = root.GV;
  const solver = GV.optimizerCore;
  const currency = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 0 });
  const money = (value) => currency.format(value) + ' ₽';

  const costs = {
    perCamera: 8, camera: 16000, base: 52000, setup: 1500, monthlyBase: 2500,
    monthlyCamera: 500, workingDays: 22, minutes: 3, rate: 750
  };
  function economy(instruments, months, groupSize = costs.perCamera) {
    const cameras = Math.ceil(instruments / groupSize);
    const start = costs.base + cameras * costs.camera + instruments * costs.setup;
    const monthly = costs.monthlyBase + cameras * costs.monthlyCamera;
    const labor = instruments * costs.minutes / 60 * costs.workingDays * costs.rate;
    const total = start + monthly * months;
    const benefit = labor * months;
    const net = benefit - total;
    const payback = labor > monthly ? Math.ceil(start / (labor - monthly)) : null;
    return { cameras, start, monthly, labor, total, benefit, net, payback };
  }

  const fleet = solver.candidates(GV.content.fleet, GV.content.catalog, GV.content.panel);
  const dependencies = { 'PI-105': ['PI-101'] };
  const budget = { min: 50000, max: 1000000, step: 1000, initial: 450000 };

  function plan(amount) {
    const result = solver.solve(fleet, {
      budget: amount, objective: 'max_risk_reduction', requires: dependencies
    });
    const items = result.picked.map((code) => fleet.find((item) => item.code === code));
    items.sort((a, b) => Number(b.mandatory) - Number(a.mandatory) || b.risk - a.risk);
    if (items.some((item) => item.code === 'PI-105')) {
      const dependentIndex = items.findIndex((item) => item.code === 'PI-105');
      const requiredIndex = items.findIndex((item) => item.code === 'PI-101');
      if (requiredIndex > dependentIndex) items.splice(dependentIndex, 0, ...items.splice(requiredIndex, 1));
    }
    return { ...result, items, remainder: amount - result.capex, amount };
  }

  function documentText(result) {
    const rows = result.items.flatMap((item) => {
      const catalog = GV.content.catalog[item.kind];
      const point = GV.content.panel.find((row) => row.code === item.code);
      return [
        '### ' + item.code + ' — ' + item.name,
        '',
        '- Оборудование: ' + catalog.label + '.',
        '- Рабочая шкала стенда: ' + point.min + '–' + point.max + ' ' + point.unit + '.',
        '- Требования из стендового каталога: ' + catalog.accuracy + ', ' + catalog.ip + ', ' + catalog.signal + '.',
        '- Смета позиции: ' + money(item.capex) + ' с монтажом и пусконаладкой.',
        ''
      ];
    });
    return [
      '# Черновик технического задания GaugeVision AI', '',
      'Демонстрационный сценарий. Исходные данные и цены подлежат согласованию по результатам обследования.', '',
      '- Доступный бюджет: ' + money(result.amount) + '.',
      '- Стоимость выбранных работ: ' + money(result.capex) + '.',
      '- Остаток: ' + money(result.remainder) + '.', '',
      '## Оборудование', '', ...rows,
      '## Монтаж и интеграция', '',
      '- Согласовать диапазоны, присоединения, условия эксплуатации и безопасное окно работ.',
      '- Сверить тип сигнала, питание и привязку каналов к диспетчерской системе.',
      ...(result.picked.includes('PI-105') ? ['- Работы по общей линии выполнить до подключения коллектора PI-105.'] : []), '',
      '## Приёмка', '',
      '- Проверить шкалу и контрольные точки, запись в историю и восстановление канала.',
      '- Зафиксировать исполнительную документацию, порядок обслуживания и итоговую смету.', ''
    ].join('\n');
  }

  const regions = [
    {
      name: 'Ингушетия',
      lead: 'Практичный первый пилот — отдельный действующий узел теплоснабжения или водного хозяйства, где обзор можно оценить до монтажа.',
      opportunities: [
        ['Котельная или тепловой пункт', 'История давления и температуры на открытом щите. Сначала проверить освещение при сезонных режимах.'],
        ['Насосный узел водоснабжения', 'История давления на всасывании и нагнетании, если нужные шкалы видны с одной точки.'],
        ['Водоподготовка и очистка', 'Наблюдение за подходящими шкалами вспомогательной линии. Проверить блики и конденсат.'],
        ['Тепличный комплекс', 'Условный сценарий для насосов полива или отопления. Проверить состав приборов и обзор.']
      ]
    },
    {
      name: 'Башкортостан',
      lead: 'Для генерирующей компании пилот уместен на вспомогательной линии, обновление которой запланировано отдельно от основного оборудования.',
      opportunities: [
        ['Водоподготовка ТЭЦ', 'История давления на доступных щитах фильтрации и подпитки.'],
        ['Охлаждение и вспомогательные насосы', 'Наблюдение по читаемым шкалам в согласованных точках, с передачей в действующую диспетчерскую.'],
        ['Локальный тепловой узел', 'Сравнение истории параметров до и после плановых работ.']
      ]
    }
  ];
  GV.marketingModel = { costs, economy, plan, budget, documentText, regions, money };
})();
