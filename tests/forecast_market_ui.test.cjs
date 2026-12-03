const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright-core');

const docs = path.resolve(__dirname, '../docs');
const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.json': 'application/json', '.svg': 'image/svg+xml', '.png': 'image/png' };
const server = http.createServer((req, res) => {
  const filename = path.resolve(docs, '.' + decodeURIComponent(new URL(req.url, 'http://localhost').pathname));
  if (!filename.startsWith(docs + path.sep)) { res.writeHead(403).end(); return; }
  fs.readFile(filename, (err, content) => {
    if (err) { res.writeHead(404).end(); return; }
    res.writeHead(200, { 'Content-Type': mime[path.extname(filename)] || 'application/octet-stream' });
    res.end(content);
  });
});

async function checkPreview(browser, base, modelC) {
  const now = new Date('2026-11-29T22:05:00Z');
  const generated = '2026-11-29T21:15:00Z';
  const cutoff = '2026-11-29T21:00:00Z';
  const c = { ...modelC, issue_stage: 'preview', trigger_returns: { KOSPI: .03, KOSDAQ: -.02 },
    generated_at: generated, prediction_cutoff: cutoff,
    markets: modelC.markets.map(row => ({...row, prediction_cutoff: cutoff,
      expected_index: row.close * 1.01, expected_return: .01,
      interval: {level: .8, low: row.close * .95, high: row.close * 1.05}})) };
  const b = { ...c, schema_version: 'model_b_forecast_v1',
    markets: c.markets.map(row => ({...row, p_up: .6, p_down: .4})) };
  const preview = { schema_version: 'bc_preview_v1', asof_date: b.asof_date, target_date: b.target_date,
    us_session_date: '2026-11-27', generated_at: generated, prediction_cutoff: cutoff, model_b: b, model_c: c };
  const regularB = { ...b, issue_stage: 'postclose' };
  const regularC = { ...c, issue_stage: 'postclose' };
  const quiet = { ...c, status: 'not_triggered', markets: [], trigger_returns: { KOSPI: .01, KOSDAQ: -.02 } };
  let envelope = preview, officialB = regularB, officialC = regularC;
  async function openPage(width) {
    const page = await browser.newPage({ viewport: { width, height: 900 } });
    await page.clock.install({ time: now });
    await page.route('**/data/bc-preview.json', route => route.fulfill({ json: envelope }));
    await page.route('**/data/model_b_forecast.json', route => route.fulfill({ json: officialB }));
    await page.route('**/data/model_c_forecast.json', route => route.fulfill({ json: officialC }));
    return page;
  }
  for (const width of [360, 1440]) {
    officialB = regularB;
    officialC = regularC;
    const page = await openPage(width);
    await page.goto(base, { waitUntil: 'networkidle' });
    for (const id of ['b', 'c']) {
      const section = page.locator('#model-' + id);
      const text = await section.innerText();
      assert.match(text, /시험 예측/);
      assert.match(text, /실제 생성 2026-11-30 06:15 KST/);
      assert.match(text, /입력 마감 2026-11-30 06:00 KST/);
      assert.match(text, /한국 종가 2026-11-27/);
      if (id === 'b') assert.match(text, /미국 종가 2026-11-27/);
      assert.match(text, /대상 거래일 2026-11-30/);
      assert.equal(await section.locator('article').count(), 2);
      assert.match(text, /예상 종가/);
    }
    assert.match(await page.locator('#model-c-cards').innerText(), /3% 이상 상승/);
    assert.match(await page.locator('#model-c-cards').innerText(), /10.00%/);
    assert.match(await page.locator('#manual-model-b-cards').innerText(), /60.00%/);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    officialB = { ...b, issue_stage: 'premarket',
      markets: b.markets.map(row => ({...row, expected_index: 3456.78})) };
    officialC = { ...quiet, issue_stage: 'premarket' };
    await page.clock.fastForward(6 * 60000);
    await page.locator('#model-b-status').filter({ hasText: '장전 예측' }).waitFor({timeout: 5000});
    assert.match(await page.locator('#manual-model-b-cards').innerText(), /3,456.78/);
    assert.equal(await page.locator('#model-c').isVisible(), false);
    officialC = {...officialC, status: 'not_ready'};
    await page.reload({waitUntil: 'networkidle'});
    assert.doesNotMatch(await page.locator('#model-b').innerText(), /시험 예측/);
    await page.close();
  }
  officialB = regularB;
  officialC = regularC;
  const page = await openPage(360);
  for (envelope of [
    {...preview, schema_version: 'old'},
    {...preview, model_b: {...b, markets: b.markets.slice(0, 1)}},
    {...preview, model_c: {...c, markets: c.markets.slice(0, 1)}},
    {...preview, model_c: {...c, target_date: '2026-12-01'}},
    {...preview, model_b: {...b, markets: b.markets.map(row => ({...row, p_up: 1.5}))}},
  ]) {
    await page.goto(base, {waitUntil: 'networkidle'});
    for (const id of ['b', 'c']) {
      assert.match(await page.locator('#model-' + id + '-status').innerText(), /장후 예측/);
    }
  }
  envelope = {...preview, model_c: quiet};
  await page.goto(base, {waitUntil: 'networkidle'});
  assert.match(await page.locator('#model-b-status').innerText(), /시험 예측/);
  assert.equal(await page.locator('#model-c').isVisible(), false);
  await page.clock.fastForward(new Date(b.target_close_at) - now);
  await page.locator('#model-b-status').filter({hasText: '장후 예측'}).waitFor({timeout: 5000});
  assert.equal(await page.locator('#model-c').isVisible(), true);
  await page.close();
}

async function main() {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_BIN || '/usr/bin/google-chrome', args: ['--no-sandbox'] });
  const base = `http://127.0.0.1:${server.address().port}/reliable-index-forecast.html`;
  try {
    const modelC = {
      schema_version: 'model_c_forecast_v1', status: 'ready', production_weight: 0,
      probability_mode: 'three_way', threshold: 0.03, issue_stage: 'premarket',
      asof_date: '2026-11-27', target_date: '2026-11-30',
      target_close_at: '2026-11-30T06:30:00Z', generated_at: '2026-11-28T00:00:00Z',
      markets: [
        { market: 'KOSPI', asof_date: '2026-11-27', target_date: '2026-11-30', close: 2500,
          p_up: 0.1, p_normal: 0.7, p_down: 0.2, expected_index: 2490, expected_return: -0.004,
          interval: { level: 0.8, low: 2350, high: 2600 } },
        { market: 'KOSDAQ', asof_date: '2026-11-27', target_date: '2026-11-30', close: 800,
          p_up: 0.2, p_normal: 0.6, p_down: 0.2 },
      ],
    };
    await checkPreview(browser, base, modelC);
    for (const width of [360, 1440]) {
      const page = await browser.newPage({ viewport: { width, height: 900 } });
      page.setDefaultTimeout(5000);
      await page.route('**/data/bc-preview.json', route => route.fulfill({status: 404}));
      await page.route('**/data/model_c_forecast.json', route => route.fulfill({ json: {
        ...modelC, trigger_returns: { KOSPI: 0.03, KOSDAQ: -0.029 },
      } }));
      await page.goto(base, { waitUntil: 'networkidle' });
      const kr = page.locator('#market-tab-kr');
      const us = page.locator('#market-tab-us');
      await kr.waitFor();
      assert.equal(await kr.getAttribute('aria-selected'), 'true', `KR default at ${width}`);
      assert.equal(await kr.getAttribute('aria-controls'), 'market-kr');
      assert.equal(await us.getAttribute('aria-controls'), 'market-us');
      assert.equal(await page.locator('#market-kr').isVisible(), true);
      assert.equal(await page.locator('#market-us').isVisible(), false);
      assert.equal(await page.locator('#model-b').isVisible(), true);
      assert.equal(await page.locator('#model-b').evaluate(el => el.compareDocumentPosition(document.querySelector('#model-a')) & Node.DOCUMENT_POSITION_FOLLOWING), 4);
      assert.equal(await page.locator('#model-c').isVisible(), true, 'C is eligible at 3%');
      assert.match(await page.locator('#model-c-target').innerText(), /2026-11-30/);
      assert.doesNotMatch(await page.locator('#model-c-cards').innerText(), /대상 거래일/);
      assert.match(await page.locator('#model-c-cards').innerText(), /예상 종가/);
      assert.match(await page.locator('#model-c-cards').innerText(), /80% 예측 구간/);
      assert.equal(await page.locator('#benchmark-indices img').count(), 0, 'benchmark snapshots are not displayed');
      for (const code of ['KOSPI200', 'KOSDAQ150']) {
        const card = page.locator(`[data-benchmark="${code}"]`);
        assert.equal(await card.locator(`a[href="https://kr.tradingview.com/symbols/KRX-${code}/"]`).count(), 1);
        assert.equal(await card.locator('.benchmark-close').count(), 0);
      }
      assert.match(await page.locator('#model-bc-range summary').innerText(), /과거.*2026-11-25/);
      assert.match(await page.locator('main').innerText(), /투자[^\n]*책임/);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, `page overflow at ${width}`);
      await us.click();
      assert.equal(await us.getAttribute('aria-selected'), 'true');
      assert.equal(await page.locator('#market-us').isVisible(), true);
      assert.equal(await page.locator('#market-kr').isVisible(), false);
      assert.equal(await page.locator('#model-b').isVisible(), false);
      assert.equal(await page.locator('#model-a-us').isVisible(), true);
      assert.match(await page.locator('main').innerText(), /투자[^\n]*책임/, 'research disclosure visible in US');
      await us.press('ArrowLeft');
      assert.equal(await kr.getAttribute('aria-selected'), 'true');
      await page.goto(`${base}#model-b`, { waitUntil: 'networkidle' });
      assert.equal(await page.locator('#model-b').isVisible(), true, `model B deep link at ${width}`);
      await page.goto(`${base}#model-c`, { waitUntil: 'networkidle' });
      assert.equal(await page.locator('#model-c').isVisible(), true, `eligible C deep link at ${width}`);
      await page.goto(`${base}#model-a-us`, { waitUntil: 'networkidle' });
      assert.equal(await page.locator('#market-tab-us').getAttribute('aria-selected'), 'true');
      assert.equal(await page.locator('#model-a-us').isVisible(), true);
      await page.goto(`${base}#model-a-us-title`, { waitUntil: 'networkidle' });
      assert.equal(await page.locator('#market-tab-us').getAttribute('aria-selected'), 'true');
      assert.equal(await page.locator('#model-a-us-title').isVisible(), true);
      await page.goto(`${base}#model-compare`, { waitUntil: 'networkidle' });
      assert.equal(await page.locator('#market-tab-kr').getAttribute('aria-selected'), 'true');
      assert.equal(await page.locator('#model-compare').isVisible(), true);
      await page.goto(`${base}#benchmark-indices`, { waitUntil: 'networkidle' });
      assert.equal(await page.locator('#benchmark-indices').isVisible(), true);
      await page.close();
    }
    const gated = await browser.newPage();
    await gated.route('**/data/bc-preview.json', route => route.fulfill({status: 404}));
    await gated.route('**/data/model_c_forecast.json', route => route.fulfill({ json: {
      ...modelC, trigger_returns: { KOSPI: 0.029, KOSDAQ: -0.029 },
    } }));
    await gated.goto(base, { waitUntil: 'networkidle' });
    assert.equal(await gated.locator('#model-c').isVisible(), false, 'C remains gated without a 3% move');
    assert.equal(await gated.locator('#model-c-nav').isVisible(), false);
    await gated.close();
    console.log('Forecast market UI passed at mobile and desktop widths.');
  } finally {
    await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; server.close(); });
