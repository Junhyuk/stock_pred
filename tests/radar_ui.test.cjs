// Run against the staged Pages artifact (RADAR_SITE), or a deployed site's root (RADAR_BASE_URL).
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require('playwright-core');

const mime = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.css': 'text/css',
  '.json': 'application/json', '.svg': 'image/svg+xml', '.png': 'image/png' };

async function site() {
  if (process.env.RADAR_BASE_URL) return { base: process.env.RADAR_BASE_URL.replace(/\/$/, '') + '/', stop: () => {} };
  const root = path.resolve(process.env.RADAR_SITE || '_site');
  await fs.access(path.join(root, 'data/radar-markets/index.json'));
  const server = http.createServer(async (req, res) => {
    try {
      const url = new URL(req.url, 'http://localhost');
      if (!url.pathname.startsWith('/stock_pred/')) return res.writeHead(404).end();
      let rel = decodeURIComponent(url.pathname.slice('/stock_pred/'.length));
      if (!rel || rel.endsWith('/')) rel += 'index.html';
      const file = path.resolve(root, rel);
      if (!file.startsWith(root + path.sep)) return res.writeHead(403).end();
      const body = await fs.readFile(file);
      res.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream' }).end(body);
    } catch { res.writeHead(404).end(); }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  return { base: 'http://127.0.0.1:' + server.address().port + '/stock_pred/', stop: () => server.close() };
}

const waitReady = page => page.locator('#outlet > .view:not([aria-busy])').waitFor();
async function noOverflow(page, label) {
  const dims = await page.evaluate(() => [document.documentElement.scrollWidth, innerWidth]);
  assert.ok(dims[0] <= dims[1] + 1, label + ' page overflow ' + dims.join('/'));
}
async function nav(page, section) {
  await page.locator('.destinations [data-section="' + section + '"]').click();
  await page.locator('.destinations [data-section="' + section + '"][aria-current=page]').waitFor();
  await waitReady(page);
}

async function runWidth(browser, base, width) {
  const page = await browser.newPage({ viewport: {width, height: width < 500 ? 844 : 900}, hasTouch: width < 1000 });
  const errors = [];
  page.setDefaultTimeout(12000);
  page.on('pageerror', error => errors.push(error.message));
  page.on('response', response => {
    if (response.url().startsWith(base) && response.status() >= 400) errors.push(response.status() + ' ' + response.url());
  });
  try {
    await page.goto(base + 'reliable-index-forecast.html', {waitUntil: 'domcontentloaded'});
    const entry = page.getByRole('link', {name: '증시레이더 앱형 보기'});
    await entry.click();
    const dialog = page.getByRole('dialog', {name: '예측 안내'});
    await dialog.waitFor();
    assert.match(await dialog.innerText(), /책임은 투자자 본인/);
    await dialog.getByRole('button', {name: '확인', exact: true}).click();
    await waitReady(page);
    await page.getByRole('link', {name: '개인정보처리방침'}).waitFor();
    assert.match(await page.locator('#outlet').innerText(), /코스피|KOSPI/);
    assert.match(await page.locator('#outlet').innerText(), /코스닥|KOSDAQ/);
    const closes = await (await page.request.get(base + 'data/market_closes.json')).json();
    for (const [market, row] of Object.entries(closes.markets)) {
      if (row.status !== 'verified') continue;
      const actual = await page.locator('.forecast-market[data-market="' + market + '"] .forecast-close').innerText();
      assert.ok(actual.includes(row.session_date), 'verified session ' + market);
      assert.ok(actual.includes(row.close.toLocaleString('ko-KR', {minimumFractionDigits:2, maximumFractionDigits:2})), 'verified close ' + market);
    }
    await noOverflow(page, 'home ' + width);

    await nav(page, 'report');
    for (const model of ['A', 'C', 'B']) {
      const modelLink = page.locator('#outlet a[href="#/report/KOSPI/' + model + '"]').first();
      await modelLink.click();
      await page.waitForURL('**/#/report/KOSPI/' + model);
      await waitReady(page);
      assert.ok((await page.locator('#outlet').innerText()).includes(model), 'model ' + model);
    }
    await noOverflow(page, 'forecasts ' + width);

    await nav(page, 'flow');
    const flow = page.locator('#outlet');
    assert.match(await flow.innerText(), /누적/);
    assert.match(await flow.innerText(), /외국인/);
    const plot = flow.getByRole('slider', {name: /KOSPI 기관/}).first();
    await plot.scrollIntoViewIfNeeded();
    await plot.press('End');
    const curve = plot.locator('..');
    const latestValue = await plot.getAttribute('aria-valuetext');
    await curve.getByRole('button', { name: '20거래일', exact: true }).click();
    assert.equal(await plot.getAttribute('aria-valuetext'), latestValue, 'zoom retains the published cumulative basis');
    await curve.getByRole('button', {name: '확대 보기', exact: true}).click();
    await page.getByRole('dialog').filter({has: page.getByRole('slider')}).waitFor();
    await page.keyboard.press('Escape');
    await plot.waitFor();
    const latest = await plot.getAttribute('aria-valuetext');
    await plot.press('ArrowLeft');
    const prior = await plot.getAttribute('aria-valuetext');
    assert.notEqual(prior, latest, 'previous flow observation');
    await noOverflow(page, 'flows ' + width);

    await nav(page, 'benchmarks');
    assert.match(await page.locator('#outlet').innerText(), /구성 종목/);
    assert.ok(await page.locator('#outlet a[href*="KRX-KOSPI200"]').count() > 0);
    const constituentFile = await (await page.request.get(base + 'data/index_constituents.json')).json();
    assert.equal(await page.locator('.forecast-stock-list li').count(), constituentFile.indices.KOSPI200.count);
    await page.goBack();
    await page.waitForURL('**/#/flow/KOSPI');
    await waitReady(page);
    assert.equal(await plot.getAttribute('aria-valuetext'), prior, 'Back restores selected date');

    await nav(page, 'markets');
    const markets = await page.locator('#outlet').innerText();
    for (const label of ['KORU', 'SK', '신용', 'CFD', '금리', '경제']) assert.ok(markets.includes(label), 'missing ' + label);
    const catalog = await (await page.request.get(base + 'data/radar-markets/index.json')).json();
    assert.equal(await page.locator('.market-series').count(), catalog.series.length, 'every published indicator has a card');
    for (const symbol of ['KORU', 'SKHY']) {
      assert.match(await page.locator('#quote-' + symbol).innerText(), /USD|시세 자료/);
    }
    await page.getByLabel('모든 지표 바로가기').selectOption('series-kospi');
    const kospi = page.locator('#series-kospi');
    await kospi.getByRole('slider').waitFor();
    assert.ok(await kospi.getByRole('slider').getAttribute('aria-valuetext'));
    await page.getByRole('button', {name: '지표 비교', exact: true}).click();
    await page.locator('#market-compare').getByRole('slider').waitFor();
    assert.match(await page.locator('#market-compare').innerText(), /기준일.*100/);
    await page.getByRole('button', {name: '경제 일정', exact: true}).click();
    await noOverflow(page, 'markets ' + width);
    const screenshotDir = process.env.RADAR_CAPTURE_DIR;
    if (screenshotDir) await page.screenshot({path: path.join(screenshotDir, 'markets-' + width + '.png')});
    assert.deepEqual(errors, [], 'browser errors ' + width);
    console.log('Radar links, forecasts, flow observation, history, benchmarks, markets and width passed at ' + width + ' px');
  } finally { await page.close(); }
}

async function isolatedFailure(browser, base) {
  const page = await browser.newPage({viewport: {width: 390, height: 844}});
  try {
    await page.addInitScript(() => localStorage.setItem('stock-radar-notice-v1', 'yes'));
    await page.route('**/data/overseas-market-prices.json', route => route.fulfill({status: 503, body: ''}));
    await page.goto(base + 'radar/#/markets');
    await waitReady(page);
    await page.locator('#quote-SKHY').getByText(/시세 자료를 불러오지 못했습니다/).waitFor();
    await page.getByLabel('모든 지표 바로가기').selectOption('series-kospi');
    await page.locator('#series-kospi').getByRole('slider').waitFor();
    await page.unroute('**/data/overseas-market-prices.json');
    const day = '2026-12-08';
    await page.route('**/data/overseas-market-prices.json', route => route.fulfill({json: {
      schema_version: 1, timezone: 'America/New_York', price_basis: 'split_adjusted_close_excluding_dividends',
      expected_session: day, generated_at: day + 'T22:00:00Z', instruments: {SKHY: {
        symbol: 'SKHY', market: 'NASDAQ', currency: 'USD', status: 'ready', last_session: day,
        points: [{date: day, close: 25}],
      }},
    }}));
    await page.getByRole('button', {name:'자료 새로고침'}).click();
    await page.locator('#quote-SKHY .metric').getByText('25.00 USD').waitFor();
    console.log('Individual feed failure, independent index history and recovery passed');
  } finally { await page.close(); }
}

async function main() {
  const {base, stop} = await site();
  let browser;
  try {
    browser = await chromium.launch({ executablePath: process.env.CHROME_BIN || '/usr/bin/google-chrome', headless: true, args: ['--no-sandbox'] });
    for (const width of [390, 820, 1440]) await runWidth(browser, base, width);
    await isolatedFailure(browser, base);
  } finally { await browser?.close(); stop(); }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
