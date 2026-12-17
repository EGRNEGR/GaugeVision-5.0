import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.GV_PLAYWRIGHT || 'playwright');
const here = path.dirname(fileURLToPath(import.meta.url));
const entry = pathToFileURL(path.join(here, 'index.html')).href;
const dest = path.resolve(process.argv[2] || path.join(here, 'figma-executive'));
const width = 1920, height = 1080;
const paper = '#E9EBE4', rule = '#C7D1D3';
const assets = {}, slides = [], states = [];
const variants = {
  panel: ['Кадр', 'Разметка', 'Показания'],
  film: ['Ручная запись', 'Щит и камера', 'Распознавание', 'Цифровой журнал'],
  evolution: ['Один прибор', 'Щит', 'Независимые потоки'],
  vision: ['Фото', 'Legacy', 'Vision Engine', 'Проверка'],
  queue: ['Канал открыт', 'Обрыв', 'Локальная очередь', 'Восстановление', 'Доставка'],
  integration: ['Пульт', 'Ignition'],
  analytics: ['История', 'Интервал прогноза'],
  document: ['До расчёта', 'Черновик с позициями'],
  regions: ['Ингушетия', 'Башкортостан']
};

const xml = (str) => String(str).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
const outputName = (i, key) => String(i + 1).padStart(2, '0') + '-' + key;
const browser = await chromium.launch({ channel: process.env.GV_BROWSER || 'msedge', headless: true });

async function geometry(page) {
  return page.evaluate(async () => {
    await document.fonts.ready;
    const slide = document.querySelector('.deck-card:not([hidden])');
    await Promise.all([...slide.querySelectorAll('img')].map((img) => img.decode().catch(() => {})));
    const frame = slide.getBoundingClientRect();
    const box = (r) => ({ x: r.x - frame.x, y: r.y - frame.y, w: r.width, h: r.height });
    const layers = [];
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = 1;
    const colorContext = canvas.getContext('2d', { willReadFrequently: true });
    const colorCache = new Map();
    function color(input) {
      if (colorCache.has(input)) return colorCache.get(input);
      colorContext.clearRect(0, 0, 1, 1);
      colorContext.fillStyle = '#000';
      colorContext.fillStyle = input;
      colorContext.fillRect(0, 0, 1, 1);
      const [r, g, b, a] = colorContext.getImageData(0, 0, 1, 1).data;
      const hex = (n, bg) => Math.round((n * a + bg * (255 - a)) / 255).toString(16).padStart(2, '0');
      const output = a ? '#' + hex(r, 233) + hex(g, 235) + hex(b, 228) : null;
      colorCache.set(input, output);
      return output;
    }
    function text(value, style, bounds, name = value) {
      if (!value.trim() || !bounds.w || !bounds.h) return;
      layers.push({
        kind: 'text', text: value, name, ...bounds, family: style.fontFamily.split(',')[0].replace(/['"]/g, ''),
        fontSize: Number.parseFloat(style.fontSize), weight: Number.parseInt(style.fontWeight, 10),
        letterSpacing: Number.parseFloat(style.letterSpacing) || 0, color: color(style.color) || '#17191C'
      });
    }
    function shape(bounds, paint, name = 'Линия') {
      if (paint && bounds.w > 0.01 && bounds.h > 0.01) layers.push({ kind: 'shape', name, color: paint, ...bounds });
    }
    function common(node, style, bounds) {
      const label = node.classList?.[0] || node.tagName.toLowerCase();
      shape(bounds, color(style.backgroundColor), label);
      const [l, t, r, b] = ['Left', 'Top', 'Right', 'Bottom'].map((side) =>
        [Number.parseFloat(style['border' + side + 'Width']), color(style['border' + side + 'Color'])]);
      shape({ x: bounds.x, y: bounds.y, w: l[0], h: bounds.h }, l[1]);
      shape({ x: bounds.x, y: bounds.y, w: bounds.w, h: t[0] }, t[1]);
      shape({ x: bounds.x + bounds.w - r[0], y: bounds.y, w: r[0], h: bounds.h }, r[1]);
      shape({ x: bounds.x, y: bounds.y + bounds.h - b[0], w: bounds.w, h: b[0] }, b[1]);
    }
    const range = document.createRange();
    function textNode(node, style) {
      const value = node.data;
      let current = [];
      let previousY;
      for (const word of value.matchAll(/\S+/gu)) {
        range.setStart(node, word.index);
        range.setEnd(node, word.index + word[0].length);
        const rectangles = [...range.getClientRects()].filter((rect) => rect.width > 0 && rect.height > 0);
        const rect = rectangles[0];
        if (!rect) continue;
        if (current.length && Math.abs(rect.y - previousY) > 0.5) {
          renderLine();
          current = [];
        }
        current.push({ start: word.index, end: word.index + word[0].length, rect });
        previousY = rect.y;
      }
      renderLine();
      function renderLine() {
        if (!current.length) return;
        const first = current[0], last = current.at(-1);
        const r = first.rect;
        const formatted = value.slice(first.start, last.end).replace(/\s+/gu, ' ');
        text(formatted, style, { x: r.x - frame.x, y: r.y - frame.y, w: last.rect.right - r.x, h: r.height });
      }
    }
    function vector(svg, bounds) {
      const clone = svg.cloneNode(true);
      const labels = [];
      const properties = ['fill', 'stroke', 'stroke-width', 'stroke-dasharray', 'opacity', 'display'];
      const original = [...svg.querySelectorAll('*')];
      [...clone.querySelectorAll('*')].forEach((part, i) => {
        const element = original[i], style = getComputedStyle(element);
        if (part.tagName === 'text') {
          if (element.getClientRects().length) labels.push([element, style]);
          part.remove();
        } else {
          for (const prop of properties) part.setAttribute(prop, style.getPropertyValue(prop));
        }
      });
      clone.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
      clone.setAttribute('width', bounds.w);
      clone.setAttribute('height', bounds.h);
      layers.push({ kind: 'svg', ...bounds, name: svg.getAttribute('aria-label') || 'Схема', svg: clone.outerHTML });
      const scale = svg.viewBox.baseVal.width ? Math.min(bounds.w / svg.viewBox.baseVal.width, bounds.h / svg.viewBox.baseVal.height) : 1;
      for (const [element, style] of labels) {
        const r = box(element.getBoundingClientRect());
        const font = Number.parseFloat(style.fontSize) * scale;
        text(element.textContent, { fontSize: String(font), color: style.fill,
          fontFamily: style.fontFamily, fontWeight: style.fontWeight, letterSpacing: '0' }, r);
      }
    }
    function walk(node) {
      if (node.nodeType === Node.TEXT_NODE) {
        if (node.data.trim()) textNode(node, getComputedStyle(node.parentElement));
        return;
      }
      if (node.nodeType !== Node.ELEMENT_NODE) return;
      const style = getComputedStyle(node), bounds = box(node.getBoundingClientRect());
      if (node.hidden || style.display === 'none' || style.visibility === 'hidden' ||
        Number(style.opacity) < 0.1 || style.contentVisibility === 'hidden') return;
      if (bounds.w > 0 && bounds.h > 0) common(node, style, bounds);
      if (node instanceof HTMLImageElement) {
        if (node.naturalWidth) layers.push({ kind: 'image', name: node.alt || pathName(node.src), ...bounds,
          fit: style.objectFit === 'cover' ? 'cover' : 'contain', source: node.src, asset: pathName(node.src) });
        return;
      }
      if (node instanceof SVGSVGElement) {
        vector(node, bounds);
        return;
      }
      if (node instanceof HTMLInputElement && node.type === 'range') {
        const fraction = (node.valueAsNumber - Number(node.min)) / (Number(node.max) - Number(node.min));
        const center = bounds.y + bounds.h / 2;
        shape({ x: bounds.x, y: center - 1, w: bounds.w, h: 2 }, '#A4B2AE', 'Шкала');
        shape({ x: bounds.x, y: center - 1, w: bounds.w * fraction, h: 2 }, '#3A2C9C', 'Выбранный диапазон');
        shape({ x: bounds.x + bounds.w * fraction - 5, y: center - 5, w: 10, h: 10 }, '#3A2C9C', 'Ползунок');
      }
      if (node.classList.contains('ed-bar-fill')) {
        const fraction = Number(style.getPropertyValue('--fraction')) || 0;
        if (fraction > 0) shape(bounds, color(style.backgroundColor) || '#3A2C9C', 'Полоса диаграммы');
      }
      for (const child of node.childNodes) walk(child);
    }
    function pathName(src) { return decodeURIComponent(new URL(src).pathname.split('/').at(-1)); }

    for (const child of slide.childNodes) walk(child);
    return { width: frame.width, height: frame.height, layers };
  });
}

async function snapshot(page, master, state) {
  if (state !== null) {
    await page.evaluate(({ id, state }) => {
      const host = document.querySelector('.deck-card:not([hidden]) [data-demo]');
      const controller = window.GV.marketingScenes.get(host);
      if (controller?.choice) controller.choice(state);
      else if (id === 'integration' && state === 1) host.querySelectorAll('button')[1].click();
      else if (id === 'regions' && state === 1) host.querySelectorAll('button')[1].click();
      else if (id === 'document' && state === 1) controller.finish();
    }, { id: master.id, state });
  }
  const art = await geometry(page);
  for (const layer of art.layers.filter((item) => item.kind === 'image')) {
    if (!assets[layer.asset]) assets[layer.asset] = (await fs.readFile(fileURLToPath(layer.source))).toString('base64');
    delete layer.source;
  }
  return art;
}

function renderSvg(slide) {
  const L = [];
  const x = width / slide.width, y = height / slide.height;
  const dim = (value) => Number(value.toFixed(3));
  const rect = (a, b, c, d, fill) => '<rect x="' + dim(a) + '" y="' + dim(b) + '" width="' + dim(c) + '" height="' + dim(d) + '" fill="' + fill + '"/>';
  L.push(rect(0, 0, width, height, paper));
  for (let i = 32; i < height; i += 32) L.push(rect(0, i, width, 1, rule));
  for (const item of slide.layers) {
    const a = item.x * x, b = item.y * y, w = item.w * x, h = item.h * y;
    if (item.kind === 'image') {
      const ext = item.asset.endsWith('.png') ? 'png' : 'jpeg';
      const fit = item.fit === 'cover' ? 'slice' : 'meet';
      L.push('<image x="' + dim(a) + '" y="' + dim(b) + '" width="' + dim(w) + '" height="' + dim(h) +
        '" preserveAspectRatio="xMidYMid ' + fit + '" href="data:image/' + ext + ';base64,' + assets[item.asset] + '"/>');
    } else if (item.kind === 'text') {
      L.push('<text x="' + dim(a) + '" y="' + dim(b + h * .8) + '" fill="' + item.color + '" font-family="' + xml(item.family) +
        '" font-size="' + dim(item.fontSize * x) + '" font-weight="' + item.weight + '" letter-spacing="' + dim(item.letterSpacing * x) + '">' + xml(item.text) + '</text>');
    } else if (item.kind === 'svg') {
      L.push('<g transform="translate(' + dim(a) + ' ' + dim(b) + ') scale(' + x + ' ' + y + ')">' + item.svg + '</g>');
    } else {
      L.push(rect(a, b, w, h, item.color));
    }
  }
  return '<svg xmlns="http://www.w3.org/2000/svg" width="' + width + '" height="' + height + '" viewBox="0 0 ' + width + ' ' + height +
    '"><title>' + xml(slide.title) + '</title>' + L.join('\n') + '</svg>\n';
}

try {
  const page = await browser.newPage({ viewport: { width: 1920, height: 1148 }, offline: true, reducedMotion: 'reduce' });
  await page.goto(entry);
  const masters = await page.evaluate(() => window.GV.executiveSlides);
  assert.equal(masters.length, 13);
  await fs.mkdir(path.join(dest, 'svg', 'states'), { recursive: true });
  await fs.mkdir(path.join(dest, 'evidence'), { recursive: true });
  for (const [i, master] of masters.entries()) {
    const base = outputName(i, master.id);
    await page.goto(entry + '?slide=' + master.id);
    const names = variants[master.id] || [];
    const artStates = [];
    for (const [state, label] of names.entries()) {
      const art = await snapshot(page, master, state);
      artStates.push(art);
      const filename = base + '-' + (state + 1) + '.svg';
      await fs.writeFile(path.join(dest, 'svg', 'states', filename), renderSvg({ ...art, title: label }));
      states.push({ slide: i + 1, id: master.id, state, title: label, svg: 'svg/states/' + filename, ...art });
    }
    const primary = ['integration', 'regions'].includes(master.id) ? 0 : Math.max(0, artStates.length - 1);
    const art = artStates[primary] || await snapshot(page, master, null);
    assert.ok(art.layers.some((layer) => layer.kind === 'text'), master.id);
    const slide = { index: i + 1, ...master, ...art };
    slides.push(slide);
    await fs.writeFile(path.join(dest, 'svg', base + '.svg'), renderSvg(slide));
  }
  const payload = { schema: 'gaugevision-executive/1', width, height, paper, rule, assets, slides, states };
  await fs.writeFile(path.join(dest, 'slides.json'), JSON.stringify(payload, null, 2) + '\n');
  const md = await page.evaluate(() => {
    const m = window.GV.marketingModel;
    return m.documentText(m.plan(450000));
  });
  await fs.writeFile(path.join(dest, 'evidence', 'draft-450000.md'), md + '\n');
  await page.goto(entry + '?print=1');
  await page.evaluate(async () => {
    await document.fonts.ready;
    await Promise.all([...document.images].map((image) => image.decode().catch(() => {})));
  });
  await page.pdf({ path: path.resolve(dest, '..', 'GAUGEVISION_EXECUTIVE.pdf'), preferCSSPageSize: true, printBackground: true });
  console.log(JSON.stringify({ slides: slides.length, states: states.length, imageSources: Object.keys(assets).length, dest }, null, 2));
} finally {
  await browser.close();
}
