import fs from 'node:fs/promises';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.GV_PLAYWRIGHT || 'playwright');
const here = path.dirname(fileURLToPath(import.meta.url));
const url = pathToFileURL(path.join(here, 'previous.html')).href;
const browser = await chromium.launch({ channel: process.env.GV_BROWSER || 'msedge', headless: true });
const context = await browser.newContext({ viewport: { width: 1920, height: 1148 }, offline: true, reducedMotion: 'reduce' });
const page = await context.newPage();
const scenes = [];
const assets = {};
const escape = (s) => s.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
try {
  await page.goto(url);
  const slides = await page.evaluate(() => window.GVSlides);
  for (const [index, slide] of slides.entries()) {
    await page.goto(url + '#s' + (index + 1));
    await page.reload();
    await page.evaluate(() => document.fonts.ready);
    const art = await page.evaluate(async () => {
      const max = { shift: 1, flow: 1, vision: 3, duel: 1, trend: 1, economics: 1, pilot: 2 };
      const index = Number(location.hash.slice(2)) - 1;
      const type = window.GVSlides[index].type;
      for (let i = 0; i < (max[type] || 0); i++) document.getElementById('next').click();
      if (type === 'panel') document.querySelector('.choices button:nth-child(4)').click();
      if (type === 'document') document.querySelector('.doc-controls button').click();
      if (type === 'versions') document.querySelector('.choices button:nth-child(4)').click();
      const sheet = document.querySelector('.sheet');
      await Promise.all([...sheet.images || sheet.querySelectorAll('img')].map((img) => img.decode().catch(() => {})));
      const rect = sheet.getBoundingClientRect();
      const box = (bounds) => ({ x: bounds.x - rect.x, y: bounds.y - rect.y, w: bounds.width, h: bounds.height });
      const layers = [];
      for (const img of sheet.querySelectorAll('img')) {
        let bounds = box(img.getBoundingClientRect());
        if (getComputedStyle(img).objectFit === 'contain') {
          const k = Math.min(bounds.w / img.naturalWidth, bounds.h / img.naturalHeight);
          const w = img.naturalWidth * k, h = img.naturalHeight * k;
          bounds = { x: bounds.x + (bounds.w - w) / 2, y: bounds.y + (bounds.h - h) / 2, w, h };
        }
        layers.push({ kind: 'image', name: img.alt, asset: img.getAttribute('src'), ...bounds });
      }
      for (const svg of sheet.querySelectorAll('svg')) {
        const clone = svg.cloneNode(true);
        for (const [i, part] of [...svg.children].entries()) {
          const style = getComputedStyle(part), element = clone.children[i];
          for (const prop of ['fill', 'stroke', 'stroke-width', 'stroke-dasharray']) {
            element.setAttribute(prop, style.getPropertyValue(prop));
          }
        }
        clone.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
        layers.push({ kind: 'svg', name: svg.getAttribute('aria-label'), svg: clone.outerHTML, ...box(svg.getBoundingClientRect()) });
      }
      for (const line of sheet.querySelectorAll('.sheet-head,.sheet-foot,.lines li,.duel-item,.journal-row,.shift-line')) {
        const style = getComputedStyle(line), bounds = box(line.getBoundingClientRect());
        for (const [edge, y] of [['Top', bounds.y], ['Bottom', bounds.y + bounds.h]]) {
          const width = Number.parseFloat(style['border' + edge + 'Width']);
          if (width) layers.push({ kind: 'rule', x: bounds.x, y, w: bounds.w, h: width,
            color: style['border' + edge + 'Color'] });
        }
      }
      const walker = document.createTreeWalker(sheet, NodeFilter.SHOW_TEXT);
      while (walker.nextNode()) {
        const text = walker.currentNode, el = text.parentElement;
        if (!text.textContent.trim() || el.closest('svg,button,.choices,.condition,input')) continue;
        const style = getComputedStyle(el);
        const fontSize = Number.parseFloat(style.fontSize);
        const family = style.fontFamily.split(',')[0].replaceAll('"', '').replaceAll("'", '');
        const range = document.createRange();
        const rows = [];
        for (let c = 0; c < text.length; c++) {
          range.setStart(text, c); range.setEnd(text, c + 1);
          const b = range.getBoundingClientRect();
          if (!b.height) continue;
          const prev = rows.at(-1);
          if (prev && Math.abs(prev.y - b.y) < 2) { prev.text += text.data[c]; prev.width = b.right - prev.x; }
          else rows.push({ text: text.data[c], x: b.x, y: b.y, width: b.width, height: b.height });
        }
        for (const row of rows.filter((x) => x.text.trim())) {
          layers.push({ kind: 'text', name: row.text, text: row.text, x: row.x - rect.x, y: row.y - rect.y,
            w: row.width + 6, h: row.height, fontSize, family, weight: Number(style.fontWeight),
            color: style.color });
        }
      }
      const clone = sheet.cloneNode(true);
      clone.querySelectorAll('.choices,.condition,button').forEach((node) => node.remove());
      clone.querySelectorAll('input').forEach((node) => node.replaceWith(node.value));
      return { markup: clone.outerHTML, layers, width: rect.width, height: rect.height };
    });
    for (const layer of art.layers.filter((layer) => layer.kind === 'image')) {
      if (!assets[layer.asset]) assets[layer.asset] = (await fs.readFile(path.resolve(here, layer.asset))).toString('base64');
    }
    scenes.push({ index: index + 1, ...slide, ...art });
  }
  await fs.mkdir(path.join(here, 'figma'), { recursive: true });
  await fs.mkdir(path.join(here, 'figma', 'svg'), { recursive: true });
  const slideData = { schema: 'gaugevision-slides/1', width: 1920, height: 1080,
    paper: '#E9EBE4', rule: '#B7C3BF', ink: '#17191C', accent: '#3A2C9C', assets,
    slides: scenes.map(({ markup, ...rest }) => rest) };
  await fs.writeFile(path.join(here, 'figma', 'slides.json'), JSON.stringify(slideData));
  for (const slide of slideData.slides) {
    const layers = slide.layers.map((item) => {
      if (item.kind === 'image') {
        return `<image x="${item.x}" y="${item.y}" width="${item.w}" height="${item.h}" href="data:image/jpeg;base64,${assets[item.asset]}"/>`;
      }
      if (item.kind === 'rule') {
        return `<rect x="${item.x}" y="${item.y}" width="${item.w}" height="${item.h}" fill="${item.color}"/>`;
      }
      if (item.kind === 'svg') {
        return `<g transform="translate(${item.x} ${item.y})">${item.svg.replace('<svg ', `<svg width="${item.w}" height="${item.h}" `)}</g>`;
      }
      return `<text x="${item.x}" y="${item.y + item.fontSize * .82}" font-family="${escape(item.family)}, sans-serif" font-size="${item.fontSize}" font-weight="${item.weight}" fill="${item.color}">${escape(item.text)}</text>`;
    });
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${slide.width} ${slide.height}" width="${slide.width}" height="${slide.height}">
<title>${escape(slide.title)}</title><desc>${escape(slide.notes)}</desc>
<defs><pattern id="paper" width="10" height="69" patternUnits="userSpaceOnUse"><path d="M0 68.5h10" stroke="${slideData.rule}" stroke-width="1"/></pattern></defs>
<rect width="100%" height="100%" fill="${slideData.paper}"/><rect width="100%" height="100%" fill="url(#paper)"/><path d="M41 0v1080" stroke="${slideData.rule}"/>
${layers.join('\n')}
</svg>`;
    await fs.writeFile(path.join(here, 'figma', 'svg', 'slide-' + String(slide.index).padStart(2, '0') + '.svg'), svg);
  }
  const notes = scenes.map(({ index, title, notes, reveal, image, caption }) =>
    ['## ' + index + '. ' + title, '', notes, '', reveal, '', image ? 'Материал — `' + image + '`. ' + caption : ''].join('\n')).join('\n\n');
  await fs.writeFile(path.join(here, 'SPEAKER_NOTES.md'), '# Заметки спикера\n\n' + notes + '\n');
  const markup = scenes.map(({ markup, notes, reveal }) =>
    '<section class="static-item"><div class="screen">' + markup + '</div><details><summary>Подсказка спикеру</summary><p>' +
    escape(notes) + '</p><p>' + escape(reveal) + '</p></details></section>').join('\n');
  const html = `<!doctype html>
<html lang="ru">
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>GaugeVision AI — редактируемые слайды</title>
<link rel="stylesheet" href="../css/fonts.css"><link rel="stylesheet" href="../css/tokens.css"><link rel="stylesheet" href="stage.css">
<style>
.static { width: min(90rem, 100%); margin: auto; }
.static-item { margin: 1.2rem 0; background: var(--paper); }
.static-item details { padding: .6rem 1rem; }
.static-edit { position: sticky; z-index: 2; top: 0; padding: .7rem 1rem; background: var(--paper-deep); display: flex; flex-wrap: wrap; align-items: center; gap: .6rem; }
[data-editing="true"] .copy,.static[data-editing="true"] .visual { outline: 1px dashed var(--violet); outline-offset: .2rem; }
@page { size: 16in 9in; margin: 0; }
@media print {
  .static { width: 100%; margin: 0; }
  .static-item { break-inside: avoid; break-after: page; margin: 0; }
  .static-item:last-child { break-after: auto; }
  .static-item details, .static-edit { display: none; }
  .sheet { print-color-adjust: exact; }
}
</style>
<body><div class="static-edit"><a href="index.html">Интерактивная версия</a><button id="edit">Редактировать текст</button><button id="save">Сохранить HTML</button><button id="print">Печать / PDF</button></div>
<main class="static" id="slides">${markup}</main>
<script>
const editable = document.getElementById('slides');
document.getElementById('edit').onclick = () => {
  const on = editable.dataset.editing !== 'true';
  editable.dataset.editing = on;
  editable.querySelectorAll('.copy,.visual').forEach((el) => el.contentEditable = on ? 'plaintext-only' : 'false');
  document.getElementById('edit').textContent = on ? 'Завершить правку' : 'Редактировать текст';
};
document.getElementById('save').onclick = () => {
  const copy = document.documentElement.cloneNode(true);
  copy.querySelector('#slides').removeAttribute('data-editing');
  copy.querySelectorAll('[contenteditable]').forEach((el) => el.removeAttribute('contenteditable'));
  const blob = new Blob(['<!doctype html>' + copy.outerHTML], {type:'text/html;charset=utf-8'});
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a'); a.href=url; a.download='GaugeVision-slides.html'; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
};
document.getElementById('print').onclick = () => window.print();
</script></body></html>`;
  await fs.writeFile(path.join(here, 'static.html'), html);
  console.log('Exported', scenes.length, 'editable pages and Figma slide layers');
} finally {
  await browser.close();
}
