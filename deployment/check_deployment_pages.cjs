// Browser check for /updated and /strategy against deployment/preview_deployment_pages.py.
//   python deployment/preview_deployment_pages.py 8791      (leave running), then:
//   PLAYWRIGHT_MODULE=<path> PORT=8791 OUT=<screenshot dir> node deployment/check_deployment_pages.cjs
// Run it against a FRESH preview server: the Strategy part creates and retires a deployment.
// The dashboard's strict CSP stays on (no eval), so this also proves the vendored chart library loads.
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const PORT = process.env.PORT || 8791, BASE = `http://127.0.0.1:${PORT}`;
const OUT = process.env.OUT || require('node:os').tmpdir();
const until = async (page, fn, arg, timeout = 10000) => {
  const end = Date.now() + timeout;
  for (;;) {
    if (await page.evaluate(fn, arg)) return;
    if (Date.now() > end) throw new Error('timeout waiting for: ' + fn.toString().slice(0, 140));
    await new Promise(r => setTimeout(r, 100));
  }
};

(async () => {
  const browser = await chromium.launch({ channel: 'msedge', headless: true });
  const problems = [];
  try {
    for (const [label, viewport, scheme] of [['desktop-dark', { width: 1440, height: 1000 }, 'dark'],
                                              ['desktop-light', { width: 1440, height: 1000 }, 'light'],
                                              ['mobile-dark', { width: 390, height: 844 }, 'dark']]) {
      const ctx = await browser.newContext({ viewport, colorScheme: scheme, httpCredentials: { username: 'op', password: 'pw' } });
      const page = await ctx.newPage(), requests = [];
      page.on('pageerror', e => problems.push(`${label} pageerror: ${e.message}`));
      page.on('console', m => { if (m.type() === 'error' && !/status of 404/.test(m.text())) problems.push(`${label} console: ${m.text()}`); });
      page.on('response', r => { if (r.status() >= 400 && !r.url().endsWith('/favicon.ico')) problems.push(`${label} HTTP ${r.status()} ${r.url()}`); });
      page.on('request', r => { if (r.url().includes('/api/candles')) requests.push(r.url()); });

      // ---------------- Updated Dashboard ----------------
      await page.goto(`${BASE}/updated`);
      await page.waitForSelector('.card .pnl .main');
      await until(page, () => document.querySelectorAll('.card').length === 6);
      await until(page, () => document.querySelectorAll('.chart canvas').length >= 4, null, 15000);
      assert.equal(await page.evaluate(() => typeof window.LightweightCharts), 'object', 'vendored chart library loaded');
      const titles = await page.$$eval('.card h2', els => els.map(e => e.textContent));
      assert.deepEqual(titles, ['Nifty Quick Scalp', 'Sensex Quick Scalp', 'Nifty Supertrend (N2)',
                                'Nifty scalp · 2 lots', 'N2 · 5m exit', 'Sensex slow chart']);
      const summary = await page.textContent('#summary');
      assert(/Today · all strategies/.test(summary) && /Paper P&L/.test(summary) && /Live P&L/.test(summary));
      // the open N2 position renders its block; flat cards say so
      assert(/NIFTY-22500-PE/.test(await page.textContent('.card:nth-child(3) .posbox')));
      assert(/Flat|Paused/.test(await page.textContent('.card:nth-child(1) .posbox')));
      // booked + floating: N2 booked 715, floating (118-121)*130 = -390  => +325
      assert(/\+₹325/.test(await page.textContent('.card:nth-child(3) .pnl .main')), 'net P&L = booked + floating');
      // the pending (202) chart explains itself instead of looking broken
      assert(/Loading (candles|chart)/.test(await page.textContent('.card:nth-child(6) .chart')));
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false, `${label}: horizontal scroll`);

      // view + timeframe switching refetches the right series
      const first = page.locator('.card').first();
      const before = requests.length;
      await first.locator('[data-v="index"]').click();
      await first.locator('[data-t="3"]').click();
      await page.waitForTimeout(600);
      assert(requests.slice(before).some(u => u.includes('security_id=13') && u.includes('tf=3')), 'index 3m candles requested');
      assert((await first.locator('[data-t="3"]').getAttribute('class')) === 'on');
      await first.locator('details.trades summary').click();
      assert((await first.locator('tbody tr').count()) >= 2, 'today trades listed');

      // theme toggle flips the palette without errors
      await page.click('#theme');
      await page.waitForTimeout(150);
      await page.screenshot({ path: path.join(OUT, `updated-${label}.png`), fullPage: true });
      await ctx.close();
    }

    // ---------------- Strategy page ----------------
    for (const [label, viewport] of [['desktop', { width: 1366, height: 900 }], ['mobile', { width: 390, height: 844 }]]) {
      const ctx = await browser.newContext({ viewport, colorScheme: 'dark', httpCredentials: { username: 'op', password: 'pw' } });
      const page = await ctx.newPage();
      page.on('pageerror', e => problems.push(`strategy ${label} pageerror: ${e.message}`));
      page.on('console', m => { if (m.type() === 'error' && !/status of 422|status of 40/.test(m.text())) problems.push(`strategy ${label} console: ${m.text()}`); });
      await page.goto(`${BASE}/strategy`);
      await page.waitForSelector('.dep');
      assert.equal(await page.locator('.dep').count(), label === 'desktop' ? 3 : 3);
      assert(/3 of 6 active/.test(await page.textContent('#cap')));
      // parameter form is generated from the server schema and prefilled from the live strategy
      assert.equal(await page.locator('#newFields [data-k]').count(), 7);        // Quick Scalp fields
      assert.equal(await page.inputValue('#new_entry_lots'), '3');                // from existing_strategy.trade_controls
      await page.check('input[name=type][value=N2]');
      assert.equal(await page.locator('#newFields [data-k]').count(), 12);        // N2 fields
      await page.check('input[name=type][value=QS_NIFTY]');
      assert(await page.locator('input[name=mode][value=live]').isDisabled(), 'live is disabled in release 1');

      // validation errors from the server are shown, not swallowed
      await page.fill('#name', 'Bad lots');
      await page.fill('#new_entry_lots', '0');
      await page.click('#deploy');
      await page.waitForSelector('#newErr.on');
      assert(/Lots must be between/.test(await page.textContent('#newErr')));
      // empty name is caught client-side
      await page.fill('#name', '');
      await page.click('#deploy');
      assert(/Give the deployment a name/.test(await page.textContent('#newErr')));

      // successful deploy -> appears paused in the list
      await page.fill('#name', 'My new scalp');
      await page.fill('#new_entry_lots', '2');
      await page.click('#deploy');
      await page.waitForSelector('#newOk.on');
      await until(page, () => document.querySelectorAll('.dep').length === 4);
      const fresh = page.locator('.dep', { hasText: 'My new scalp' });
      assert(/PAUSED/.test(await fresh.textContent()));
      await fresh.locator('[data-a=start]').click();
      await until(page, () => [...document.querySelectorAll('.dep')].some(d => /My new scalp/.test(d.textContent) && d.querySelector('[data-a=pause]')));

      // edit parameters in place
      await fresh.locator('[data-a=edit]').click();
      await fresh.locator('[data-edit] [data-k=entry_lots]').fill('5');
      await fresh.locator('[data-a=save]').click();
      await until(page, () => [...document.querySelectorAll('.dep')].some(d => /My new scalp/.test(d.textContent) && /Lots\s*5/.test(d.textContent)));

      // retire needs a second, explicit click
      await fresh.locator('[data-a=retire]').click();
      assert.equal(await page.locator('.dep').count(), 4, 'first click only arms the button');
      assert(/Confirm retire/.test(await fresh.locator('[data-a=retire]').textContent()));
      await fresh.locator('[data-a=retire]').click();
      await until(page, () => document.querySelectorAll('.dep').length === 3);
      assert(/Retired \([1-9]\)/.test(await page.textContent('#retiredSum')));
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false, `strategy ${label}: horizontal scroll`);
      await page.screenshot({ path: path.join(OUT, `strategy-${label}.png`), fullPage: true });
      await ctx.close();
    }
  } finally { await browser.close(); }
  if (problems.length) { console.error('PROBLEMS:\n' + problems.join('\n')); process.exit(1); }
  console.log('Updated Dashboard and Strategy pages OK');
})().catch(e => { console.error(e); process.exit(1); });
