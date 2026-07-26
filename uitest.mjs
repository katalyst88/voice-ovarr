/**
 * Visual + click test for Voice Ovarr.
 * Drives the real UI in Chrome, clicks every tab and control, and fails loudly
 * on console errors, failed requests, or panels that render empty.
 */
import puppeteer from 'puppeteer';
import { mkdirSync } from 'node:fs';

const BASE = process.env.VO_BASE || 'http://127.0.0.1:8099';
const PIN = (process.env.VO_PIN || '').trim();   // required only on a gated instance
const SHOTS = new URL('./screenshots/', import.meta.url).pathname.replace(/^\//, '');
mkdirSync(SHOTS, { recursive: true });

const problems = [];
const note = (s) => console.log('   ' + s);

const browser = await puppeteer.launch({ headless: 'new', args: ['--no-sandbox'] });
const page = await browser.newPage();
await page.setViewport({ width: 1280, height: 900 });

// A 401 from the deliberate wrong-PIN step is the app working correctly, not a
// defect. Everything else counts.
let expectAuthFailure = false;
page.on('console', (m) => {
  if (m.type() !== 'error') return;
  const t = m.text();
  if (expectAuthFailure && /401/.test(t)) return;
  problems.push(`console error: ${t}`);
});
page.on('pageerror', (e) => problems.push(`page error: ${e.message}`));
// Requests injected by a proxy in front of the app (Cloudflare's RUM beacon, for
// instance) are not ours and routinely abort. Judging the app by them would make
// the suite fail differently depending on how it is being reached.
const THIRD_PARTY = /\/cdn-cgi\/|googletagmanager|google-analytics/;
page.on('requestfailed', (r) => {
  if (THIRD_PARTY.test(r.url())) return;
  // ERR_ABORTED is what an in-flight poll looks like when the page navigates or
  // reloads underneath it. That is the browser tidying up, not a broken request.
  if (r.failure()?.errorText === 'net::ERR_ABORTED') return;
  problems.push(`request failed: ${r.url()} ${r.failure()?.errorText}`);
});
page.on('response', (r) => {
  const u = r.url();
  if (r.status() >= 500) problems.push(`server error ${r.status()} on ${u}`);
  if (r.status() === 404) problems.push(`missing resource (404): ${u}`);
  if (r.status() === 401 && !expectAuthFailure && !/\/api\/(gate|login)/.test(u)) {
    problems.push(`unexpected 401 on ${u}`);
  }
});

const shot = async (name) => {
  await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
  note(`screenshot: ${name}.png`);
};

console.log('\n== 1. gate ==');
await page.goto(BASE, { waitUntil: 'networkidle2' });
const gateVisible = await page.$eval('#gate', (e) => !e.hidden).catch(() => false);
if (!gateVisible) problems.push('PIN gate did not appear on a protected instance');
else note('gate shown as expected');
await shot('01-gate');

console.log('\n== 2. wrong PIN is rejected ==');
expectAuthFailure = true;
await page.type('#pin', 'definitely-wrong');
await page.click('#gate-form button[type=submit]');
await new Promise((r) => setTimeout(r, 900));
const errShown = await page.$eval('#gate-err', (e) => !e.hidden && e.textContent.length > 0).catch(() => false);
if (!errShown) problems.push('a wrong PIN produced no visible error');
else note('wrong PIN rejected with a message');
await shot('02-wrong-pin');

console.log('\n== 3. correct PIN ==');
expectAuthFailure = false;
await page.$eval('#pin', (e) => { e.value = ''; });
await page.type('#pin', PIN);
await Promise.all([
  page.waitForNavigation({ waitUntil: 'networkidle2' }).catch(() => {}),
  page.click('#gate-form button[type=submit]'),
]);
await new Promise((r) => setTimeout(r, 2500));
const appVisible = await page.$eval('#app', (e) => !e.hidden).catch(() => false);
if (!appVisible) problems.push('correct PIN did not reveal the app');
else note('unlocked');
// `hidden` is only as good as the CSS. Check what is actually PAINTED, because
// an author-level `display` rule beats the attribute and leaves the login card
// sitting above the app — which the attribute check alone happily passes.
const gateStillPainted = await page.$eval('#gate', (e) => {
  const r = e.getBoundingClientRect();
  return getComputedStyle(e).display !== 'none' && r.height > 0;
}).catch(() => false);
if (gateStillPainted) problems.push('the login card is still visible after unlocking');
else note('login card fully removed from the page');

console.log('\n== 3b. the page is not a stale cached build ==');
// A CDN served a months-old app.js under the same URL while the API reported the
// new setting, and every other check still passed. Assert something only the
// current build renders.
const modeText = await page.$eval('#mode-pill', (e) => e.textContent.trim()).catch(() => '');
if (!modeText) problems.push('action-mode pill is empty — the page is probably a stale cached build');
else note(`header reports: "${modeText}"`);
const stamped = await page.$$eval('script[src], link[rel=stylesheet]',
  (els) => els.map((e) => e.getAttribute('src') || e.getAttribute('href'))
              .filter((u) => u && u.startsWith('/static'))
              .every((u) => /\?v=/.test(u)));
if (!stamped) problems.push('static assets are not cache-stamped; a CDN will pin an old build');
else note('assets are content-stamped');

console.log('\n== 4. tabs ==');
for (const tab of ['review', 'scan', 'history', 'settings']) {
  await page.click(`.tab[data-tab="${tab}"]`);
  await new Promise((r) => setTimeout(r, 700));
  const shown = await page.$eval(`#tab-${tab}`, (e) => e.classList.contains('active'));
  if (!shown) problems.push(`tab ${tab} did not become active`);
  const text = await page.$eval(`#tab-${tab}`, (e) => e.innerText.trim());
  if (text.length < 20) problems.push(`tab ${tab} rendered almost nothing (${text.length} chars)`);
  else note(`${tab}: ${text.length} chars rendered`);
  await shot(`0${['review', 'scan', 'history', 'settings'].indexOf(tab) + 4}-${tab}`);
}

console.log('\n== 4b. history reads as something, not a bare header ==');
await page.click('.tab[data-tab="history"]');
await new Promise((r) => setTimeout(r, 1800));
const histOk = await page.evaluate(() => {
  const rows = document.querySelectorAll('#runs-tbl tbody tr').length;
  const emptyShown = !document.getElementById('runs-empty').hidden;
  const wrapShown = !document.getElementById('runs-wrap').hidden;
  // Exactly one of "here are the runs" or "nothing has run" must be on screen.
  return { rows, emptyShown, wrapShown, ok: (rows > 0) === wrapShown && emptyShown !== wrapShown };
});
if (!histOk.ok) problems.push(`history shows a table with ${histOk.rows} rows and no empty state`);
else note(`history: ${histOk.rows} run(s), empty-state ${histOk.emptyShown ? 'shown' : 'hidden'}`);
const logText = await page.$eval('#log-out', (e) => e.textContent.trim());
if (!logText || logText === 'Loading...') problems.push('the log panel never loaded');
else note(`log panel loaded (${logText.length} chars)`);

console.log('\n== 5. connections reported ==');
await page.click('.tab[data-tab="scan"]');
await new Promise((r) => setTimeout(r, 600));
const arrs = await page.$eval('#arrs', (e) => e.innerText);
note(arrs.replace(/\n/g, ' | '));
if (!/connected/i.test(arrs)) problems.push('neither Sonarr nor Radarr reported as connected');
const pm = await page.$eval('#pathmaps', (e) => e.innerText);
note(pm);
if (/No path translation/.test(pm)) problems.push('path translation not picked up');

console.log('\n== 6. settings are editable and persist ==');
await page.click('.tab[data-tab="settings"]');
await new Promise((r) => setTimeout(r, 600));
const inputs = await page.$$('#settings-detect input');
if (inputs.length < 3) problems.push(`settings panel rendered only ${inputs.length} controls`);
else note(`${inputs.length} detection controls rendered`);
// change MAX_ACTIONS_PER_RUN and confirm it survives a reload
const actInputs = await page.$$('#settings-act input');
if (actInputs.length) {
  await actInputs[0].click({ clickCount: 3 });
  await actInputs[0].type('5');
  await actInputs[0].evaluate((e) => e.dispatchEvent(new Event('change', { bubbles: true })));
  await new Promise((r) => setTimeout(r, 1200));
  await page.reload({ waitUntil: 'networkidle2' });
  await new Promise((r) => setTimeout(r, 2500));
  await page.click('.tab[data-tab="settings"]');
  await new Promise((r) => setTimeout(r, 800));
  const after = await page.$$eval('#settings-act input', (els) => els[0]?.value);
  if (after !== '5') problems.push(`setting did not persist (expected 5, got ${after})`);
  else note('setting saved and survived a reload');
}
await shot('08-settings-saved');

console.log('\n== 7. mobile layout ==');
await page.setViewport({ width: 390, height: 844 });
await page.click('.tab[data-tab="review"]');
await new Promise((r) => setTimeout(r, 800));
const overflow = await page.evaluate(() =>
  document.documentElement.scrollWidth - document.documentElement.clientWidth);
if (overflow > 4) problems.push(`page scrolls sideways on a phone by ${overflow}px`);
else note('no horizontal overflow at 390px');
await shot('09-mobile');

await browser.close();

console.log('\n===============================');
if (problems.length) {
  console.log(`FAILED with ${problems.length} problem(s):`);
  problems.forEach((p) => console.log('  - ' + p));
  process.exit(1);
}
console.log('All UI checks passed.');
