(function () {
  'use strict';

  const GV = window.GV;
  const main = document.getElementById('gv-main');
  const sections = [...main.querySelectorAll(':scope > section')];
  const stage = document.querySelector('.ed-stage-nav');
  const backup = document.getElementById('ed-backup');
  const trigger = document.querySelector('[data-start-show]');
  const hint = stage.querySelector('output');
  const actions = Object.fromEntries([...document.querySelectorAll('[data-show-action]')].map(
    (element) => [element.dataset.showAction, element]));
  let turn = 0;
  let savedScroll = 0;

  const current = () => GV.marketingScenes.get(sections[turn].querySelector('[data-demo]'));
  const active = () => document.body.dataset.show === 'on';

  function update() {
    actions.prev.disabled = turn === 0;
    actions.next.disabled = turn === sections.length - 1;
    actions.play.disabled = !current()?.play;
    actions.replay.disabled = !current()?.reset;
    hint.textContent = (turn + 1) + ' / ' + sections.length;
  }

  function go(i, focus = true) {
    current()?.pause?.();
    turn = Math.min(sections.length - 1, Math.max(0, i));
    sections.forEach((section, k) => { section.hidden = k !== turn; });
    main.scrollTop = 0;
    if (focus) {
      const title = sections[turn].querySelector('h1, h2');
      title.tabIndex = -1;
      title.focus({ preventScroll: true });
    }
    update();
  }

  function resetAll() {
    sections.forEach((section) => GV.marketingScenes.get(section.querySelector('[data-demo]'))?.reset?.());
  }

  function start() {
    if (active()) return;
    savedScroll = window.scrollY;
    document.body.dataset.show = 'on';
    stage.hidden = false;
    resetAll();
    go(0);
  }

  function exit() {
    current()?.pause?.();
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    stage.hidden = true;
    delete document.body.dataset.show;
    sections.forEach((section) => { section.hidden = false; });
    window.scrollTo(0, savedScroll);
    trigger.focus({ preventScroll: true });
  }

  function full() {
    const transition = document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen?.();
    transition?.catch(() => {});
  }

  const commands = {
    first: () => { resetAll(); go(0); },
    prev: () => go(turn - 1),
    next: () => go(turn + 1),
    play: () => {
      const scene = current();
      if (scene?.running) scene.pause();
      else scene?.play?.();
    },
    replay: () => { current()?.reset?.(); current()?.play?.(); },
    full,
    backup: () => { current()?.pause?.(); if (!backup.open) backup.showModal(); },
    skip: () => { backup.close(); go(sections.findIndex((section) => section.id === 'spec')); },
    exit
  };

  const keys = {
    ArrowLeft: 'prev', PageUp: 'prev', ArrowRight: 'next', PageDown: 'next', Home: 'first', ' ': 'play',
    p: 'play', з: 'play', r: 'replay', к: 'replay', f: 'full', а: 'full', b: 'backup', и: 'backup', Escape: 'exit'
  };

  trigger.addEventListener('click', start);
  Object.entries(actions).forEach(([name, element]) => element.addEventListener('click', commands[name]));
  backup.addEventListener('close', () => backup.querySelector('video').pause());
  document.addEventListener('keydown', (event) => {
    if (!active() || backup.open || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    if (event.target.matches('input, select, textarea, video, [contenteditable]') && event.key !== 'Escape') return;
    if (event.key === ' ' && event.target.matches('a, button, summary')) return;
    const command = keys[event.key] || keys[event.key.toLowerCase()];
    if (!command) return;
    event.preventDefault();
    commands[command]();
  });

  const params = new URLSearchParams(location.search);
  const html = document.documentElement;
  try {
    if (params.has('tweaks')) {
      if (params.get('tweaks') === 'off') localStorage.removeItem('gv.tweaks.on');
      else localStorage.setItem('gv.tweaks.on', '1');
    }
    if (localStorage.getItem('gv.tweaks.on') === '1') html.dataset.tweaks = 'on';
    const store = JSON.parse(localStorage.getItem('gv.tweaks') || '{}');
    if ([0.9, 1, 1.1, 1.25].includes(store.scale)) html.style.setProperty('--ui-scale', String(store.scale));
    if (['graph', 'tracing'].includes(store.paper)) html.dataset.paper = store.paper;
  } catch {
    if (params.has('tweaks') && params.get('tweaks') !== 'off') html.dataset.tweaks = 'on';
  }
  GV.tweaks.mount(document.getElementById('gv-tweaks'));
  if (params.has('showcase') && params.get('showcase') !== '0') start();
})();
