import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.PW);
const home = new URL(process.env.HMI_URL);
const output = process.env.HMI_OUT;
const source = process.env.HMI_SOURCE;
const profiles = ['legacy', 'eco', 'balanced', 'precision'];
const sizes = [[1920, 1080], [1440, 900], [1280, 720]];
const browser = await chromium.launch({ channel: 'msedge', headless: true });
const report = { screens: [], mobile: {}, issues: [] };

async function create(options) {
  const ctx = await browser.newContext({ ignoreHTTPSErrors: true, ...options });
  await ctx.addCookies([{ name: 'gv_session', value: process.env.HMI_COOKIE, url: home.href }]);
  await ctx.route('**/*', (route) => {
    const { origin } = new URL(route.request().url());
    if (origin === home.origin) return route.continue();
    report.issues.push('External request: ' + origin);
    return route.abort();
  });
  return ctx;
}
try {
  for (const [width, height] of sizes) {
    const tag = width + 'x' + height;
    const ctx = await create({ viewport: { width, height },
      ...(width === 1280 ? { recordVideo: { dir: output, size: { width: 1280, height: 720 } } } : {})
    });
    const page = await ctx.newPage();
    const errors = [];
    let websockets = 0, wsMessages = 0;
    page.on('pageerror', (error) => errors.push(error.message));
    page.on('websocket', (ws) => {
      websockets++;
      ws.on('framereceived', () => { wsMessages++; });
    });
    const row = { viewport: tag, profiles: [], calibration: false, sourceRows: 0, overlay: false };
    report.screens.push(row);
    try {
      await page.goto(home.href);
      const select = page.locator('#selVisionProfile');
      await page.waitForFunction(() => document.querySelector('#selVisionProfile')?.dataset.bound === '1');
      for (const name of profiles) {
        if (await select.inputValue() !== name) {
          const response = page.waitForResponse((res) =>
            res.url().endsWith('/api/vision/profile') && res.request().method() === 'POST');
          await select.selectOption(name);
          const result = await response;
          assert.equal(result.status(), 200);
          assert.equal((await result.json()).profile, name);
        }
        const snapshot = await page.evaluate(async () => (await fetch('/api/vision/status')).json());
        assert.equal(snapshot.profile, name);
        row.profiles.push(name);
        if (width === 1280) await page.screenshot({ path: path.join(output, tag + '-profile-' + name + '.jpg') });
      }
      await page.locator('.nav-tab[data-view="panel"]').click();
      await page.selectOption('#mgSource', source);
      await page.waitForFunction(() => {
        const frame = document.querySelector('#mgFrameImg');
        return frame?.dataset.empty === 'false' && frame.complete && frame.naturalWidth > 1;
      });
      await page.waitForFunction(() => document.querySelectorAll('#mgTable tbody tr').length === 8);
      row.sourceRows = await page.locator('#mgTable tbody tr').count();
      assert.equal(row.sourceRows, 8);
      row.overlay = await page.evaluate(() => document.querySelector('#mgFrameImg').naturalWidth > 1);
      assert(row.overlay);
      await page.screenshot({ path: path.join(output, tag + '-panel.jpg') });
      await page.locator('.nav-tab[data-view="calibration"]').click();
      row.calibration = await page.locator('#btnCalPresetMtp').isVisible();
      await page.screenshot({ path: path.join(output, tag + '-calibration.jpg') });
      assert(row.calibration);
    } catch (error) {
      row.error = error.message;
      report.issues.push(tag + ': ' + error.message.split('\n')[0]);
    } finally {
      row.websockets = websockets;
      row.wsMessages = wsMessages;
      row.errors = errors;
      const video = page.video();
      await ctx.close();
      if (video) await video.saveAs(path.join(output, 'hmi-3.1-capture.webm'));
    }
  }
  const mobile = await create({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  const capture = await mobile.newPage();
  const route = new URL('/capture', home);
  const reply = await capture.goto(route.href);
  report.mobile = await capture.evaluate(() => ({
    width: innerWidth, docWidth: document.documentElement.scrollWidth,
    hasVideo: document.getElementById('video') instanceof HTMLVideoElement,
    hasCameraControls: document.querySelector('.cap-panel') !== null
  }));
  report.mobile.httpStatus = reply.status();
  await capture.screenshot({ path: path.join(output, '390x844-capture.jpg') });
  await mobile.close();
} finally {
  await fs.writeFile(path.join(output, 'profiles_browser.json'), JSON.stringify(report, null, 2));
  await browser.close();
}
console.log(JSON.stringify(report, null, 2));
process.exitCode = report.issues.length ? 1 : 0;
