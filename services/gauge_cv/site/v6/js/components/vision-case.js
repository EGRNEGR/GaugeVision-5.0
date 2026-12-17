(function () {
  'use strict';
  var GV = window.GV;
  GV.components = GV.components || {};

  function mount(body) {
    var u = GV.util, h = u.h, c = GV.content.vision;
    var prefix = u.uid('gv-vision');

    var list = h('div', { class: 'gv-vision__tabs', role: 'tablist', 'aria-label': 'Этап обработки кадра' },
      c.stages.map(function (stage, i) {
        return h('button', {
          id: prefix + '-tab-' + i, role: 'tab', type: 'button',
          'aria-controls': prefix + '-panel-' + i,
          'aria-selected': i === 0 ? 'true' : 'false',
          tabindex: i === 0 ? '0' : '-1'
        }, stage.title);
      }));

    var panels = c.stages.map(function (stage, i) {
      return h('div', {
        class: 'gv-vision__panel', id: prefix + '-panel-' + i,
        role: 'tabpanel', 'aria-labelledby': prefix + '-tab-' + i,
        hidden: i === 0 ? null : true, tabindex: '0'
      },
        h('figure', { class: 'gv-vision__figure' },
          h('img', { src: stage.image, alt: stage.alt, decoding: 'async', loading: 'lazy' })),
        h('div', { class: 'gv-vision__annotation' },
          h('span', { class: 'gv-mark', 'data-tone': 'done' }, c.caseLabel),
          h('h3', { class: 'gv-h3' }, stage.title),
          stage.value ? h('p', { class: 'gv-vision__reading gv-num' }, stage.value) : null,
          stage.value ? h('p', { class: 'gv-vision__reference' }, c.referenceLabel, ' ', c.reference) : null,
          h('p', { class: 'gv-body' }, stage.text)));
    });

    var links = h('p', { class: 'gv-caption gv-vision__sources' },
      GV.kit.extLink({ href: c.sourceHref, class: 'gv-src' }, c.photo),
      h('span', null, c.license),
      h('a', { href: 'assets/cv/case.json', class: 'gv-src' }, 'Показания и параметры'));
    var details = h('details', { class: 'gv-vision__details' },
      h('summary', null, 'Как устроен Vision Engine'),
      h('p', null, 'NeedleSegUNet выделяет пиксели стрелки. NeedleKeypointNet ищет её центр и кончик. Precision проверяет согласие оценок перед пересчётом угла по ручной калибровке.'),
      h('p', null, c.note));
    body.append(h('div', { class: 'gv-vision' }, list, panels, links, details));

    var tabs = u.rovingTabs(list, {
      selector: '[role="tab"]', initial: 0,
      onSelect: function (index) { panels.forEach(function (panel, i) { panel.hidden = i !== index; }); }
    });
    return { select: tabs.select, destroy: tabs.destroy };
  }

  GV.components.visionCase = { mount: mount };
}());
