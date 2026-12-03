const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require('playwright-core');

const docs = path.resolve(__dirname, '../docs');
const server = http.createServer((req, res) => {
  const file = path.resolve(docs, '.' + new URL(req.url, 'http://localhost').pathname);
  if (!file.startsWith(docs + path.sep)) return res.writeHead(403).end();
  fs.readFile(file, (err, body) => {
    if (err) return res.writeHead(404).end();
    const types = { '.html': 'text/html', '.js': 'text/javascript', '.json': 'application/json', '.css': 'text/css' };
    res.writeHead(200, { 'Content-Type': types[path.extname(file)] || 'application/octet-stream' }).end(body);
  });
});

async function main() {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROME_BIN || '/usr/bin/google-chrome', args: ['--no-sandbox'] });
  const url = `http://127.0.0.1:${server.address().port}/reliable-index-forecast.html#benchmark-indices`;
  try {
    for (const width of [360, 1440]) for (const javaScriptEnabled of [true, false]) {
      const context = await browser.newContext({ viewport: { width, height: 900 }, javaScriptEnabled });
      const page = await context.newPage();
      let requests = 0;
      await page.route('**/data/benchmark_forecasts.json', route => { requests++; return route.fulfill({ json: { schema_version: 1, markets: { KOSPI200: { close: 9999 } } } }); });
      await page.goto(url, { waitUntil: 'networkidle' });
      const section = page.locator('#benchmark-indices');
      assert.equal(await section.locator('article').count(), 2);
      assert.equal(await section.locator('img, .benchmark-close, [data-model]').count(), 0);
      assert.doesNotMatch(await section.innerText(), /758\.51|1,198\.25|2026-11-27|9999|예측|모델/);
      for (const code of ['KOSPI200', 'KOSDAQ150']) {
        const link = section.locator(`[data-benchmark="${code}"]`).getByRole('link', { name: /최신 차트/ });
        assert.equal(await link.getAttribute('href'), `https://kr.tradingview.com/symbols/KRX-${code}/`);
        await link.focus();
        assert.equal(await link.evaluate(el => document.activeElement === el), true);
      }
      assert.equal(requests, 0);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      await context.close();
    }
    console.log('Benchmark links passed with and without JavaScript at mobile and desktop widths.');
  } finally {
    await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; server.close(); });
