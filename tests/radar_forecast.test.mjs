import { createHash } from 'node:crypto';
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  isMorningComplete, readForecastFeeds, verifiedForecastClose, benchmarkConstituents, forecastGrade,
} from '../docs/radar/forecast-data.js';

const markets = ['KOSPI', 'KOSDAQ'];
const sha = raw => createHash('sha256').update(raw).digest('hex');
const fixtureB = {
  schema_version: 'model_b_forecast_v1', issue_stage: 'premarket', run_id: 'morning',
  generated_at: '2026-12-04T22:41:00Z', target_close_at: '2026-12-07T06:30:00Z',
  publication_id: 'morning-pub', asof_date: '2026-12-04', target_date: '2026-12-07',
  markets: markets.map((market, index) => ({market, asof_date: '2026-12-04', target_date: '2026-12-07',
    close: 1500 + index * 1000, expected_index: 1510 + index * 1000, p_up: .55, p_down: .45})),
};
const savedMorning = JSON.stringify(fixtureB);
const receiptMorning = JSON.stringify({
  schema_version: 1, complete: true, checked_at: '2026-12-04T22:48:00Z', kst_date: '2026-12-05',
  run_url: 'https://github.com/Junhyuk/stock_pred/actions/runs/123',
  payload_checksums: {
    'model_b_forecast.json': sha(savedMorning),
    'model_c_forecast.json': sha('C'),
    'reliable_index_forecast.json': sha('A'),
    'reliable_publication.json': sha('receipt'),
  },
});
const closeFile = 'data/market_closes.json';

function fixture(now = '2026-12-04T23:20:00Z') {
  const files = new Map();
  const ctx = {
    sessionState: {},
    now: () => new Date(now),
    getText: async path => {
      if (!files.has(path)) throw Error('missing');
      return files.get(path);
    },
  };
  ctx.get = async path => JSON.parse(await ctx.getText(path));
  function putClose(closes) {
    const raw = JSON.stringify({schema_version: 'market_closes_v1', run_id: 'close',
      markets: closes});
    const publication = JSON.stringify({schema_version: 'market_closes_publication_v1', run_id: 'close',
      publication_checked_at: Object.values(closes)[0].received_at,
      payload_checksums: {'market_closes.json': sha(raw)}});
    files.set(closeFile, raw);
    files.set('data/market_closes_publication.json', publication);
  }
  putClose(Object.fromEntries(fixtureB.markets.map(row => [row.market, {session_date: row.asof_date,
    close: row.close, status: 'verified', source: 'test', received_at: '2026-12-04T06:31:00Z'}])));
  files.set('data/stock-radar-morning-v1.json', receiptMorning);
  files.set('data/stock-radar-morning-model-b-v1.json', savedMorning);
  files.set('data/model_b_forecast.json', savedMorning);
  return {ctx, files, putClose};
}

function quietC() {
  return {...fixtureB, schema_version: 'model_c_forecast_v1', status: 'not_triggered',
    production_weight: 0, probability_mode: 'three_way', threshold: .03,
    trigger_returns: {KOSPI: .01, KOSDAQ: -.01}, markets: []};
}

test('morning completion proves the same KST date, pinned raw bytes and matching verified close dates', async () => {
  const {ctx, files} = fixture();
  assert.equal(await isMorningComplete(ctx), true);
  const feeds = await readForecastFeeds(ctx);
  assert.equal(feeds.review.targetDate, '2026-12-07');
  assert.equal(feeds.checks.KOSPI, true);
  assert.equal(feeds.checks.KOSDAQ, true);
  files.set('data/stock-radar-morning-model-b-v1.json', savedMorning + '\n');
  assert.equal(await isMorningComplete(ctx), false);
  assert.equal(await isMorningComplete(fixture('2026-12-04T23:05:00Z').ctx), false);
});

test('latest postclose B retains its chronology and keeps the validated morning comparison', async () => {
  const {ctx, files, putClose} = fixture('2026-12-07T10:00:00Z');
  const fresh = {...fixtureB, issue_stage: 'postclose', asof_date: '2026-12-07', target_date: '2026-12-08',
    generated_at: '2026-12-07T09:00:00Z', target_close_at: '2026-12-08T06:30:00Z'};
  fresh.markets = fresh.markets.map(row => ({...row, asof_date: fresh.asof_date, target_date: fresh.target_date}));
  files.set('data/model_b_forecast.json', JSON.stringify(fresh));
  putClose(Object.fromEntries(markets.map(market => [market, {session_date: fresh.asof_date, close: 5444,
    status: 'verified', source: 'test', received_at: '2026-12-07T06:31:00Z'}])));
  const feeds = await readForecastFeeds(ctx);
  assert.equal(feeds.b.KOSPI.value.targetDate, '2026-12-08');
  assert.equal(feeds.review.rows.KOSPI.targetDate, '2026-12-07');
  assert.equal(verifiedForecastClose(feeds.close.KOSPI, feeds.review.rows.KOSPI, ctx.now()), 5444);
  assert.equal(verifiedForecastClose(feeds.close.KOSPI, feeds.b.KOSPI.value, ctx.now()), null);
  assert.equal(await isMorningComplete(ctx), false);
});

test('postclose replacements qualify only with a target that is still open and monotonic publication chronology', async () => {
  const {ctx, files} = fixture();
  const replacement = {
    ...fixtureB, issue_stage: 'postclose', generated_at: '2026-12-04T23:15:00Z', run_id: 'later',
    markets: fixtureB.markets.map(row => ({...row, issued_at: '2026-12-04T23:15:00Z', run_id: 'later', publication_id: 'later-pub'})),
  };
  files.set('data/model_b_forecast.json', JSON.stringify(replacement));
  assert.equal(await isMorningComplete(ctx), true);
  replacement.generated_at = '2026-12-04T22:30:00Z';
  files.set('data/model_b_forecast.json', JSON.stringify(replacement));
  assert.equal(await isMorningComplete(ctx), false);
});

test('a valid postclose B replacement remains visible even when its other market row is missing', async () => {
  const {ctx, files} = fixture();
  const replacement = {
    ...fixtureB, issue_stage: 'postclose', generated_at: '2026-12-04T23:15:00Z',
    run_id: 'replacement', publication_id: 'replacement-pub', markets: fixtureB.markets.slice(0, 1),
  };
  files.set('data/model_b_forecast.json', JSON.stringify(replacement));
  const feeds = await readForecastFeeds(ctx);
  assert.equal(feeds.reviewMarkets.KOSPI, true);
  assert.equal(feeds.reviewMarkets.KOSDAQ, false);
  assert.equal(await isMorningComplete(ctx), false);
});

test('actual close needs post-close verification, freshness and the exact target', async () => {
  const {ctx, files, putClose} = fixture('2026-12-07T06:35:00Z');
  const close = {session_date: '2026-12-07', close: 5444, status: 'verified',
    source: 'test', received_at: '2026-12-07T06:29:00Z'};
  putClose({KOSPI: close});
  let feeds = await readForecastFeeds(ctx);
  const forecast = feeds.review.rows.KOSPI;
  assert.equal(verifiedForecastClose(feeds.close.KOSPI, forecast, ctx.now()), null);
  putClose({KOSPI: {...close, status: 'single_source', received_at: '2026-12-07T06:31:00Z'}});
  feeds = await readForecastFeeds(ctx);
  assert.equal(verifiedForecastClose(feeds.close.KOSPI, forecast, ctx.now()), null);
  putClose({KOSPI: {...close, received_at: '2026-12-07T06:32:00Z'}});
  feeds = await readForecastFeeds(ctx);
  assert.equal(verifiedForecastClose(feeds.close.KOSPI, forecast, ctx.now()), 5444);
  files.delete(closeFile);
  feeds = await readForecastFeeds({...ctx});
  assert.equal(feeds.close.KOSPI.value.close, 5444);
  assert.equal(verifiedForecastClose(feeds.close.KOSPI, forecast, ctx.now()), null);
});

test('an A outage and a partial B feed leave other market records and C no-trigger visible', async () => {
  const {ctx, files} = fixture();
  const c = quietC();
  files.set('data/model_c_forecast.json', JSON.stringify(c));
  const b = {...fixtureB, markets: fixtureB.markets.slice(0, 1)};
  files.set('data/model_b_forecast.json', JSON.stringify(b));
  let feeds = await readForecastFeeds(ctx);
  assert.equal(feeds.a.KOSPI.error, true);
  assert.equal(feeds.b.KOSPI.value.pUp, fixtureB.markets[0].p_up);
  assert.equal(feeds.review.rows.KOSDAQ.pUp, fixtureB.markets[1].p_up);
  assert.equal(feeds.checks.KOSDAQ, false);
  assert.equal(feeds.c.KOSPI.value.status, 'not_triggered');
  assert.equal(feeds.c.KOSDAQ.value.pNormal, undefined);
  c.generated_at = '2026-12-06T00:00:00Z';
  files.set('data/model_c_forecast.json', JSON.stringify(c));
  feeds = await readForecastFeeds(ctx);
  assert.equal(feeds.c.KOSPI.value.status, 'not_triggered');
  assert.equal(feeds.c.KOSPI.error, true);
});

test('benchmark names and counts come from the exact validated market list', () => {
  const list = count => ({as_of: '2026-12-08', count,
    constituents: Array.from({length: count}, (_, index) => ({
      name: '테스트 ' + index, code: String(index).padStart(6, '0'),
    })),
  });
  const feed = {schema_version: 1, indices: {KOSPI200: list(201), KOSDAQ150: list(150)}};
  assert.equal(benchmarkConstituents(feed, 'KOSPI200', '2026-12-09').items.length, 201);
  assert.equal(benchmarkConstituents(feed, 'KOSDAQ150', '2026-12-09').items.length, 150);
  assert.equal(benchmarkConstituents(feed, 'KOSDAQ150', '2026-12-07'), null);
  assert.equal(benchmarkConstituents(feed, 'KOSPI', '2026-12-09'), null);
});

test('grade matches the displayed percent precision around flat and extreme edges', () => {
  assert.equal(forecastGrade(.00094).title, '보합');
  assert.equal(forecastGrade(.00095).title, '강보합');
  assert.equal(forecastGrade(-.0299).title, '강하락');
  assert.equal(forecastGrade(null), null);
});
