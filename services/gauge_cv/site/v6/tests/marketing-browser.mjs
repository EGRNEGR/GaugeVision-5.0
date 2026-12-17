import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.GV_PLAYWRIGHT || 'playwright');
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const target = path.resolve(process.argv[2] || 'marketing-evidence');
const url = (folder, page) => pathToFileURL(path.join(folder, page)).href;
const models = [
  [3200, 2000, 1], [2560, 1600, 1.25], [1920, 1200, 1.5], [1920, 1080, 1],
  [1600, 1000, 2], [1592, 916, 2], [1440, 900, 1.25], [1280, 720, 1],
  [390, 844, 3], [360, 740, 2]
];
const output = { breakpoints: [], checks: [] };
await fs.mkdir(target, { recursive: true });
const launch = (headless) => chromium.launch({
  channel: process.env.GV_BROWSER || 'msedge', headless, args: headless ? [] : ['--start-maximized']
});

async function open(context, route = 'index.html') {
  const page = await context.newPage();
  const errors = [], requests = [];
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('request', (request) => {
    if (/^https?:/.test(request.url())) requests.push(request.url());
  });
  await page.goto(url(root, route.split('?')[0]) + (route.includes('?') ? '?' + route.split('?')[1] : ''));
  await page.evaluate(() => document.fonts.ready);
  return { page, finish: () => { assert.deepEqual(errors, []); assert.deepEqual(requests, []); } };
}

async function screenshot(page, name) {
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await page.screenshot({ path: path.join(target, name + '.jpg'), type: 'jpeg', quality: 80, scale: 'css', animations: 'disabled' });
}

async function sceneBounds(page, selector, parent) {
  return page.evaluate(([section, parent]) => {
    const block = document.querySelector(section), space = document.querySelector(parent);
    const margin = space.clientWidth;
    const rect = block.getBoundingClientRect();
    const children = [...block.children].map((node) => node.getBoundingClientRect());
    return {
      scene: block.dataset.slide || block.id,
      scroll: space.scrollHeight - space.clientHeight,
      wide: document.documentElement.scrollWidth > document.documentElement.clientWidth,
      blockClipX: rect.width > margin + 1,
      clippedChild: children.some((item) => item.left < rect.left - 1 || item.right > rect.right + 1 ||
        item.top < rect.top - 1 || item.bottom > rect.bottom + 1)
    };
  }, [selector, parent]);
}

async function checkLayout(context, basis, screenshots = false) {
  const { page, finish } = await open(context);
  const [width, height, dpr] = basis;
  if (screenshots) {
    for (const id of ['panel', 'film', 'evolution', 'accuracy', 'transition', 'reliability', 'integration', 'analytics', 'economy', 'modernization', 'spec', 'regions', 'pilot']) {
      const section = page.locator('#' + id);
      await section.evaluate((node) => {
        node.scrollIntoView();
        const host = node.querySelector('[data-demo]');
        window.GV.marketingScenes.get(host)?.finish?.();
      });
      await screenshot(page, 'site-' + width + '-' + id);
    }
  }
  const source = await page.evaluate(() => ({
    inner: [innerWidth, innerHeight], visual: [visualViewport.width, visualViewport.height],
    screen: [screen.width, screen.height], measuredDpr: devicePixelRatio,
    width: document.documentElement.scrollWidth, client: document.documentElement.clientWidth,
    broken: [...document.images].filter((img) => img.complete && !img.naturalWidth).map((img) => img.src),
    slides: document.querySelectorAll('main > section').length
  }));
  assert.equal(source.width, source.client);
  assert.deepEqual(source.broken, []);
  assert.equal(source.slides, 13);
  await page.locator('[data-start-show]').click();
  const site = [];
  for (let i = 0; i < 13; i++) {
    const selector = 'main > section:not([hidden])';
    const initial = await sceneBounds(page, selector, 'main');
    await page.evaluate((selector) => {
      const host = document.querySelector(selector + ' [data-demo]');
      window.GV.marketingScenes.get(host)?.finish?.();
    }, selector);
    const final = await sceneBounds(page, selector, 'main');
    site.push({ ...final, scroll: Math.max(initial.scroll, final.scroll), wide: initial.wide || final.wide,
      blockClipX: initial.blockClipX || final.blockClipX, clippedChild: initial.clippedChild || final.clippedChild });
    if (screenshots && [2, 3, 5, 6, 7, 9, 10].includes(i)) await screenshot(page, 'stage-' + width + '-' + final.scene);
    if (i < 12) await page.keyboard.press('ArrowRight');
  }
  if (screenshots) {
    await screenshot(page, 'stage-' + width + '-pilot');
    await page.keyboard.press('Home');
    await page.locator('[data-demo=panel] button').click();
    await page.locator('[data-demo=panel] button').click();
    await screenshot(page, 'stage-' + width + '-panel');
  }
  finish();
  await page.close();
  const deck = await open(context, 'showcase/index.html');
  const slides = [];
  for (let i = 0; i < 13; i++) {
    const selector = '.deck-card:not([hidden])';
    const initial = await sceneBounds(deck.page, selector, '#deck');
    await deck.page.evaluate((selector) => {
      const host = document.querySelector(selector + ' [data-demo]');
      window.GV.marketingScenes.get(host)?.finish?.();
    }, selector);
    const final = await sceneBounds(deck.page, selector, '#deck');
    slides.push({ ...final, scroll: Math.max(initial.scroll, final.scroll), wide: initial.wide || final.wide,
      blockClipX: initial.blockClipX || final.blockClipX, clippedChild: initial.clippedChild || final.clippedChild });
    if (screenshots) await screenshot(deck.page, 'deck-' + width + '-' + final.scene);
    if (i < 12) await deck.page.keyboard.press('ArrowRight');
  }
  assert.deepEqual(site.map(({ scene }) => scene), [
    'panel', 'film', 'evolution', 'accuracy', 'transition', 'reliability', 'integration',
    'analytics', 'economy', 'modernization', 'spec', 'regions', 'pilot'
  ]);
  assert.deepEqual(slides.map(({ scene }) => scene), [
    'panel', 'film', 'evolution', 'vision', 'transition', 'queue', 'integration',
    'analytics', 'economy', 'budget', 'document', 'regions', 'pilot'
  ]);
  deck.finish();
  await deck.page.close();
  output.breakpoints.push({ width, height, dpr, ...source, site, deck: slides });
}

async function checkActions(browser) {
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 720 }, offline: true, acceptDownloads: true });
  const site = await open(ctx);
  const page = site.page;
  const panel = page.locator('[data-demo=panel]');
  await page.waitForFunction(() => document.querySelector('[data-demo=panel]').dataset.step === '2');
  assert.equal(await panel.locator('.ed-gauge-cell').count(), 8);
  await page.locator('#accuracy').scrollIntoViewIfNeeded();
  await page.waitForFunction(() => document.querySelector('[data-demo=vision]').dataset.step === '3');
  await page.getByRole('button', { name: 'Legacy' }).click();
  assert.match(await page.locator('.ed-vision figcaption strong').innerText(), /62,26/);
  await page.getByRole('button', { name: 'Vision Engine' }).click();
  assert.match(await page.locator('.ed-vision figcaption strong').innerText(), /37,33/);
  await page.locator('#reliability').scrollIntoViewIfNeeded();
  await page.waitForFunction(() => document.querySelector('[data-demo=queue]').dataset.step === '4');
  assert.deepEqual(await page.locator('.ed-queue-diagram strong').allTextContents(), ['0','3']);
  const set = async (locator, value) => locator.evaluate((input, val) => {
    input.value = val;
    input.dispatchEvent(new Event('input', { bubbles: true }));
  }, value);
  const film = page.locator('[data-demo=film]');
  await film.getByRole('button', { name: 'Цифровой журнал' }).click();
  assert.equal(await film.getAttribute('data-step'), '3');
  await page.locator('#evolution').scrollIntoViewIfNeeded();
  await page.waitForFunction(() => document.querySelector('[data-demo=evolution]').dataset.step === '2');
  assert.match(await page.locator('.ed-milestone[aria-current=step]').innerText(), /Несколько точек/);
  const integration = page.locator('[data-demo=integration]');
  await integration.getByRole('button', { name: 'Показать работу пульта' }).click();
  await integration.locator('video').evaluate((video) => video.play());
  assert.ok(await integration.locator('video').evaluate((video) => video.duration > 0));
  await integration.getByRole('button', { name: 'Показать Ignition' }).click();
  assert.match(await integration.locator('figcaption').innerText(), /Ignition Perspective/);
  assert.equal(await integration.locator('video').isHidden(), true);
  const analytics = page.locator('[data-demo=analytics]');
  await analytics.scrollIntoViewIfNeeded();
  await page.waitForFunction(() => document.querySelector('[data-demo=analytics]').dataset.step === '1');
  assert.equal(await analytics.locator('.ed-chart-forecast').isVisible(), true);
  await analytics.getByRole('button', { name: 'Вернуться к истории' }).click();
  assert.equal(await analytics.locator('.ed-chart-forecast').isHidden(), true);
  const economics = page.locator('[data-demo=economy]');
  const before = await economics.locator('.ed-finance-result > strong').textContent();
  await set(economics.locator('input').first(), 21);
  await set(economics.locator('input').nth(1), 18);
  assert.notEqual(await economics.locator('.ed-finance-result > strong').textContent(), before);
  assert.match(await economics.locator('.ed-breakdown').innerText(), /Камер по сценарию\s+3/);
  await economics.getByText('Исходные допущения').click();
  await set(economics.locator('input').nth(2), 4);
  assert.match(await economics.locator('.ed-breakdown').innerText(), /Камер по сценарию\s+6/);
  const budget = page.getByRole('slider', { name: 'Бюджет модернизации' });
  await set(budget, 50000);
  assert.match(await page.locator('.ed-plan-summary').innerText(), /Не хватает/);
  await page.getByRole('button', { name: 'Сформировать черновик' }).click();
  assert.match(await page.locator('.ed-document-result').innerText(), /выполнимый/);
  await set(budget, 303000);
  const expected = await page.evaluate(() => window.GV.marketingScenes.state.budget);
  assert.ok(expected.capex <= 303000 && expected.items.length > 0);
  await page.getByRole('button', { name: 'Сформировать черновик' }).click();
  assert.equal(await page.locator('.ed-document-positions > li').count(), expected.items.length);
  const draft = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Скачать черновик, MD' }).click();
  const download = await draft;
  const md = await fs.readFile(await download.path(), 'utf8');
  expected.items.forEach(({ code }) => assert.ok(md.includes(code)));
  assert.ok(md.includes('303') && md.includes('Приёмка'));
  const doc = page.waitForEvent('download');
  await page.locator('[data-demo=document] a[download]').click();
  assert.match((await doc).suggestedFilename(), /\.docx$/i);
  await page.getByRole('button', { name: 'Башкортостан' }).click();
  assert.match(await page.locator('.ed-region-board').innerText(), /Водоподготовка ТЭЦ/);
  await page.getByRole('button', { name: 'Ингушетия' }).click();
  assert.equal(await page.locator('.ed-region-board dt').count(), 4);
  await page.locator('[data-start-show]').click();
  await page.keyboard.press('p');
  await page.waitForFunction(() => document.querySelector('[data-demo=panel]').dataset.step === '2');
  await page.keyboard.press('r');
  assert.equal(await panel.getAttribute('data-step'), '0');
  await page.keyboard.press('f');
  await page.waitForFunction(() => document.fullscreenElement !== null);
  await page.keyboard.press('f');
  await page.waitForFunction(() => document.fullscreenElement === null);
  await page.keyboard.press('b');
  assert.equal(await page.locator('#ed-backup').isVisible(), true);
  await page.locator('#ed-backup video').evaluate((video) => video.play());
  await page.getByRole('button', { name: 'Перейти к заданию' }).click();
  assert.equal(await page.locator('main > section:not([hidden])').getAttribute('id'), 'spec');
  await page.keyboard.press('Home');
  assert.equal(await page.locator('main > section:not([hidden])').getAttribute('id'), 'panel');
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('main > section:visible').count(), 13);
  site.finish();
  await page.close();
  const talk = await open(ctx, 'showcase/index.html');
  for (let i = 0; i < 9; i++) await talk.page.keyboard.press('ArrowRight');
  await set(talk.page.locator('[data-demo=budget] input'), 344000);
  await talk.page.locator('[data-deck-command=next]').click();
  await talk.page.getByRole('button', { name: 'Сформировать черновик' }).click();
  assert.equal(await talk.page.getByRole('button', { name: 'Скачать черновик, MD' }).isVisible(), true);
  assert.equal(await talk.page.evaluate(() => window.GV.marketingScenes.state.budget.amount), 344000);
  await talk.page.keyboard.press('n');
  assert.equal(await talk.page.locator('#ed-deck-notes').isVisible(), true);
  await talk.page.keyboard.press('b');
  assert.equal(await talk.page.locator('#ed-deck-backup').isVisible(), true);
  talk.finish();
  await talk.page.close();
  const short = await open(ctx, 'showcase/index.html?short=1');
  for (let i = 0; i < 6; i++) await short.page.keyboard.press('ArrowRight');
  assert.equal(await short.page.locator('.deck-card:not([hidden])').getAttribute('data-slide'), 'budget');
  assert.equal(await short.page.locator('.ed-stage-nav output').innerText(), '7 / 9');
  await short.page.setViewportSize({ width: 1592, height: 916 });
  assert.equal(await short.page.locator('.deck-card:not([hidden])').getAttribute('data-slide'), 'budget');
  assert.equal((await sceneBounds(short.page, '.deck-card:not([hidden])', '#deck')).scroll, 0);
  await short.page.keyboard.press('ArrowRight');
  await short.page.keyboard.press('ArrowRight');
  assert.equal(await short.page.locator('.deck-card:not([hidden])').getAttribute('data-slide'), 'pilot');
  short.finish();
  await ctx.close();
  output.checks.push('auto-panel', 'auto-vision', 'auto-queue', 'film-storyboard', 'evolution-scale', 'hmi-and-scada', 'history-and-forecast',
    'calculator-assumptions', 'budget-minimum',
    'linked-draft-and-docx', 'regional-switch', 'stage-keys-and-fullscreen', 'reserve-video', 'deck-budget-handoff', 'speaker-notes', 'short-deck-and-resize');
}

async function checkFilm(browser) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'gaugevision-film-'));
  const page = await browser.newPage({ offline: true });
  try {
    await fs.cp(root, dir, { recursive: true });
    const media = (webm, mp4) => 'window.GV.showFilm = ' + JSON.stringify({ webm, mp4, captions: '' });
    for (const [webm, mp4] of [
      ['assets/video/hmi-3.1-capture.webm', ''], ['', 'assets/video/shift.scrub.mp4'], ['assets/video/missing.webm', '']
    ]) {
      await fs.writeFile(path.join(dir, 'js', 'media.js'), media(webm, mp4));
      await page.goto(url(dir, 'index.html'));
      if (webm.includes('missing')) {
        await page.waitForTimeout(300);
        assert.equal(await page.locator('.ed-film-poster').isVisible(), true);
        assert.equal(await page.locator('[data-demo=film] video').isVisible(), false);
      } else {
        const video = page.locator('[data-demo=film] video');
        await video.waitFor({ state: 'visible' });
        await video.evaluate((node) => node.play());
        assert.ok(await video.evaluate((node) => node.duration > 0));
      }
    }
  } finally {
    await page.close();
    await fs.rm(dir, { recursive: true, force: true });
  }
  output.checks.push('replaceable-webm', 'replaceable-mp4', 'unavailable-film-fallback');
}

const browser = await launch(true);
try {
  for (const basis of models) {
    const [width, height, deviceScaleFactor] = basis;
    const ctx = await browser.newContext({ viewport: { width, height }, deviceScaleFactor, offline: true, reducedMotion: 'reduce' });
    await checkLayout(ctx, basis, [1592, 1280, 390].includes(width));
    await ctx.close();
  }
  if (!process.env.GV_LAYOUT_ONLY) {
    await checkActions(browser);
    await checkFilm(browser);
  }
} finally {
  await browser.close();
  await fs.writeFile(path.join(target, 'marketing-browser.json'), JSON.stringify(output, null, 2) + '\n');
}

if (!process.env.GV_LAYOUT_ONLY) {
  const ui = await launch(false);
  try {
    const context = await ui.newContext({ viewport: null, offline: true, reducedMotion: 'reduce' });
    const app = await open(context);
    output.hardware = await app.page.evaluate(() => ({
      inner: [innerWidth, innerHeight], outer: [outerWidth, outerHeight], available: [screen.availWidth, screen.availHeight],
      screen: [screen.width, screen.height], visual: [visualViewport.width, visualViewport.height], viewportScale: visualViewport.scale, dpr: devicePixelRatio
    }));
    await screenshot(app.page, 'edge-laptop-actual');
    await app.page.locator('[data-start-show]').click();
    output.hardware.stage = [];
    for (let i = 0; i < 13; i++) {
      output.hardware.stage.push(await sceneBounds(app.page, 'main > section:not([hidden])', 'main'));
      if (i < 12) await app.page.keyboard.press('ArrowRight');
    }
    app.finish();
    const presentation = await open(context, 'showcase/index.html');
    output.hardware.deck = [];
    for (let i = 0; i < 13; i++) {
      output.hardware.deck.push(await sceneBounds(presentation.page, '.deck-card:not([hidden])', '#deck'));
      if (i < 12) await presentation.page.keyboard.press('ArrowRight');
    }
    await screenshot(presentation.page, 'edge-laptop-deck');
    presentation.finish();
  } finally {
    await ui.close();
    await fs.writeFile(path.join(target, 'marketing-browser.json'), JSON.stringify(output, null, 2) + '\n');
  }
}
const clipped = output.breakpoints.flatMap((x) => [...x.site, ...x.deck]
  .filter((y) => y.wide || y.blockClipX || y.clippedChild || x.width >= 1000 && y.scroll > 2)
  .map((y) => ({ width: x.width, ...y })));
assert.deepEqual(clipped, []);
assert.ok(!output.hardware || [...output.hardware.stage, ...output.hardware.deck].every((y) => y.scroll <= 2 && !y.wide && !y.blockClipX && !y.clippedChild));
console.log(JSON.stringify({ matrix: output.breakpoints.length, checks: output.checks, hardware: output.hardware?.visual }, null, 2));
