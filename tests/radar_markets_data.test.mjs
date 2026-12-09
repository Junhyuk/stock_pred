import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  creditSnapshot, getMarketCatalog, indexOnCommonDay, normalizeQuote, sessionReturns, yieldMaturities,
} from '../docs/radar/markets-data.js';

const point = (date, value) => ({ date, value });
const jan = (day) => `2026-01-${String(day).padStart(2, '0')}`;

test('indexes both series at the first shared positive observation and preserves missing dates', () => {
  const indexed = indexOnCommonDay([
    [point(jan(2), 20), point(jan(3), 10), point(jan(4), null), point(jan(5), 12)],
    [point(jan(2), 0), point(jan(3), 80), point(jan(5), 88)],
  ]);
  assert.equal(indexed.date, jan(3));
  assert.deepEqual(indexed.series[0], [point(jan(3), 100), point(jan(4), null), point(jan(5), 120)]);
  assert.equal(indexOnCommonDay([[point(jan(1), 10)], [point(jan(2), 20)]]), null);
});

test('daily returns leave a gap after a known missing observation', () => {
  assert.deepEqual(sessionReturns([
    point(jan(1), 100), point(jan(2), null), point(jan(3), 110), point(jan(6), 121),
  ]).map((row) => [row.date, row.value === null ? null : Math.round(row.value)]), [
    [jan(1), null], [jan(2), null], [jan(3), null], [jan(6), 10],
  ]);
});

test('yield curve uses only values published on the selected observation date', () => {
  const maturities = yieldMaturities([
    [point(jan(1), 3), point(jan(2), 4)], [point(jan(1), 3.5)], [], [point(jan(2), 5)],
  ], jan(2));
  assert.deepEqual(maturities, [{ years: 1, value: 4 }, { years: 3, value: null }, { years: 5, value: null }, { years: 10, value: 5 }]);
});

test('falls back to reviewed catalog history when a series shard fails', async () => {
  const catalog = await getMarketCatalog(async (path) => {
    if (path.endsWith('index.json')) return {
      schema_version: 1, database_sha256: 'a'.repeat(64), series: [{id: 'kospi', label: 'KOSPI', category: '국내 지수'}],
    };
    if (path.includes('/series/')) throw new Error('missing shard');
    return {
      schema_version: 'market_indicator_catalog_v1',
      series: [{id: 'kospi', label: 'KOSPI', category: '국내 지수', points: [[jan(2), 4200]], missing_dates: [jan(3)]}],
      observation_archive: {kospi: {points: [[jan(1), 4100]]}},
    };
  });
  const history = await catalog.history('kospi');
  assert.equal(history.fallback, true);
  assert.deepEqual(history.points, [point(jan(1), 4100), point(jan(2), 4200), point(jan(3), null)]);
});

test('parses overseas quotes independently by symbol and exchange', () => {
  const document = {
    schema_version: 1, timezone: 'America/New_York', price_basis: 'split_adjusted_close_excluding_dividends',
    expected_session: jan(5), generated_at: `${jan(5)}T20:00:00Z`, instruments: {
      SKHY: {symbol: 'SKHY', last_session: jan(5), currency: 'USD', market: 'NASDAQ', status: 'ready', points: [{date: jan(5), close: 25}]},
      KORU: {symbol: 'KORU', last_session: jan(5), currency: 'KRW', market: 'NYSE Arca', status: 'ready', points: [{date: jan(5), close: 7}]},
    },
  };
  assert.equal(normalizeQuote(document, 'SKHY').points[0].value, 25);
  assert.equal(normalizeQuote(document, 'KORU'), null);
});

test('does not treat an inconsistent split as reviewed official credit', () => {
  const row = {as_of_date: jan(5), total_krw: 20_000_000, kospi_krw: 8_000_000, kosdaq_krw: 4_000_000};
  assert.equal(creditSnapshot({schema_version: 1, observation: row}, null).points.size, 0);
  const withReconciled = creditSnapshot({schema_version: 1, observation: {...row, kospi_krw: 16_000_000}}, null);
  assert.equal(withReconciled.points.get('margin_credit_total')[0].value, 20_000_000);
  assert.equal(withReconciled.points.get('margin_kospi')[0].date, jan(5));
});
