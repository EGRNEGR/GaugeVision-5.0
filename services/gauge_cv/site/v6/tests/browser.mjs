import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.GV_PLAYWRIGHT || 'playwright');
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const output = path.resolve(process.argv[2] || path.join(root, 'evidence'));
const base = pathToFileURL(root + path.sep).href;
const viewports = [[1920, 1080], [1440, 900], [1280, 720], [768, 1024], [390, 844]];
const results = [];
await fs.mkdir(output, { recursive: true });
const browser = await chromium.launch({ channel: process.env.GV_BROWSER || 'msedge', headless: true });

async function inspect(page) {
  await page.evaluate(() => document.fonts.ready);
  return page.evaluate(() => ({
    viewport: innerWidth,
    documentWidth: document.documentElement.scrollWidth,
    broken: [...document.images].filter((img) => img.complete && !img.naturalWidth).map((img) => img.src)
  }));
}

async function capture(page, name, options = {}) {
  await page.screenshot({ path: path.join(output, name + '.jpg'), type: 'jpeg', quality: 80, ...options });
}

async function prepare(context) {
  const errors = [];
  const external = [];
  const page = await context.newPage();
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('request', (request) => {
    if (!request.url().startsWith('file:') && !request.url().startsWith('blob:') && !request.url().startsWith('data:')) {
      external.push(request.url());
    }
  });
  return { page, errors, external };
}

try {
  for (const [width, height] of viewports) {
    const context = await browser.newContext({ viewport: { width, height }, offline: true, reducedMotion: 'reduce' });
    const { page, errors, external } = await prepare(context);
    await page.goto(base + 'previous.html');
    await page.locator('#vision').scrollIntoViewIfNeeded();
    const caseTab = page.getByRole('tab', { name: 'Показание 3.1' });
    await caseTab.click();
    assert.match(await page.locator('#vision [role=tabpanel]:visible').innerText(), /37,33/);
    await caseTab.press('ArrowLeft');
    assert.match(await page.locator('#vision [role=tabpanel]:visible').innerText(), /пиксели стрелки/);
    if (width === 1920 || width === 390) {
      await capture(page, 'vision-' + width);
      await page.evaluate(() => window.scrollTo(0, 0));
      await page.waitForFunction(() => window.scrollY === 0);
      await capture(page, 'site-' + width, { fullPage: true });
    }
    const result = await inspect(page);
    assert.equal(result.documentWidth, width);
    assert.equal(result.broken.length, 0);
    assert.equal(await page.locator('main > section').count(), 12);
    assert.deepEqual(errors, []);
    assert.deepEqual(external, []);
    results.push({ surface: 'site', width, height, ...result });
    await context.close();
  }

  const context = await browser.newContext({ viewport: { width: 1280, height: 720 }, offline: true, reducedMotion: 'reduce' });
  const { page, errors, external } = await prepare(context);
  await page.goto(base + 'previous.html?showcase=1');
  await page.locator('.gv-sc').waitFor({ state: 'visible' });
  for (let i = 0; i < 3; i++) await page.keyboard.press('ArrowRight');
  assert.match(await page.locator('.gv-sc__title').innerText(), /Показание Vision Engine/);
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('.gv-sc').isVisible(), false);
  await page.goto(base + 'previous.html?tweaks');
  await page.getByRole('button', { name: 'Tweaks' }).click();
  for (const [label, value] of [['Миллиметровка', 'graph'], ['Калька', 'tracing'], ['Журнальная', null]]) {
    await page.locator('label.gv-tw__opt', { hasText: label }).click();
    assert.equal(await page.locator('html').getAttribute('data-paper'), value);
  }
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#gv-tw-panel').isVisible(), false);
  assert.deepEqual(errors, []);
  assert.deepEqual(external, []);
  await context.close();

  for (const [width, height] of viewports) {
    const context = await browser.newContext({
      viewport: { width, height }, offline: true, reducedMotion: 'reduce', acceptDownloads: true
    });
    const { page, errors, external } = await prepare(context);
    for (let i = 1; i <= 16; i++) {
      await page.goto(base + 'showcase/previous.html#s' + i);
      await page.reload();
      assert.equal(await page.locator('#page').textContent(), i + ' / 16');
      const audit = await inspect(page);
      assert.equal(audit.documentWidth, width, i + ' / ' + width);
      if (width >= 1280) {
        const geometry = await page.evaluate(() => {
          const main = document.querySelector('.composition');
          const visual = document.querySelector('.visual').firstElementChild;
          const headline = document.querySelector('.copy');
          return {
            bottom: Math.max(visual.getBoundingClientRect().bottom, headline.getBoundingClientRect().bottom),
            footer: document.querySelector('.sheet-foot').getBoundingClientRect().top,
            top: Math.min(visual.getBoundingClientRect().top, headline.getBoundingClientRect().top),
            contentTop: main.getBoundingClientRect().top
          };
        });
        assert(geometry.bottom <= geometry.footer + 2 && geometry.top >= geometry.contentTop - 2,
          'Содержимое попало за рамки слайда ' + i + ' на ' + width + ': ' + JSON.stringify(geometry));
      }
      assert.deepEqual(audit.broken, []);
      if (width === 1280) await capture(page, 'slide-' + String(i).padStart(2, '0'), { clip: await page.locator('.screen').boundingBox() });
    }

    if (width === 1280) {
      await page.locator('#fullscreen').click();
      await page.waitForFunction(() => document.fullscreenElement === document.documentElement);
      await page.locator('#fullscreen').click();
      await page.waitForFunction(() => !document.fullscreenElement);
      await page.goto(base + 'showcase/previous.html#s7');
      await page.reload();
      await page.getByRole('button', { name: 'Отключить связь' }).click();
      await page.waitForFunction(() => Number(document.querySelector('.queue-metrics strong').textContent) >= 2);
      await page.locator('#pause').click();
      const paused = await page.locator('.queue-metrics strong').first().innerText();
      await page.waitForTimeout(1000);
      assert.equal(await page.locator('.queue-metrics strong').first().innerText(), paused);
      await page.getByRole('button', { name: 'Восстановить связь' }).click();
      await page.locator('#pause').click();
      await page.waitForFunction(() => document.querySelector('.queue-status').textContent === 'Связь установлена');
      await page.goto(base + 'showcase/previous.html#s11');
      await page.reload();
      await page.getByRole('button', { name: '70 000 ₽' }).click();
      assert.match(await page.locator('.budget-result').innerText(), /Не хватает/);
      await page.getByRole('button', { name: '450 000 ₽' }).click();
      assert.match(await page.locator('.budget-result').innerText(), /383\s*040/);
      await page.locator('#next').click();
      await page.getByRole('button', { name: 'Собрать черновик' }).click();
      const pending = page.waitForEvent('download');
      await page.getByRole('button', { name: 'Скачать Markdown' }).click();
      const file = await pending;
      assert.match(await fs.readFile(await file.path(), 'utf8'), /PI-102/);
      const docxPending = page.waitForEvent('download');
      await page.getByRole('link', { name: 'Скачать ТЗ лабораторного стенда, DOCX' }).click();
      const docx = await docxPending;
      assert.equal((await fs.readFile(await docx.path())).subarray(0, 2).toString(), 'PK');
      await page.locator('#reserve').click();
      assert(await page.locator('#backup').isVisible());
      assert.match(await page.locator('#reserve-video').getAttribute('src'), /hmi-3.1-capture.webm/);
      await page.waitForFunction(() => document.getElementById('reserve-video').readyState >= 1);
      await page.locator('#reserve-source').selectOption('shift');
      assert.match(await page.locator('#reserve-video').getAttribute('src'), /shift.scrub.mp4/);
      await page.locator('#reserve-fallback').click();
      assert.equal(await page.locator('#page').textContent(), '13 / 16');
    }
    assert.deepEqual(errors, []);
    assert.deepEqual(external, []);
    results.push({ surface: 'deck', width, height, slides: 16 });
    await context.close();
  }
  await fs.writeFile(path.join(output, 'browser.json'), JSON.stringify(results, null, 2));
  console.log(JSON.stringify(results));
} finally {
  await browser.close();
}
