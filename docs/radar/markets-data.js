const ASSET_ROOT = 'data/radar-markets';
const FULL_CATALOG = 'data/market-indicator-catalog.json';
const CATALOG_SCHEMA = 'market_indicator_catalog_v1';
const CREDIT_SOURCE = 'kofia_freesis_margin_credit';
const CREDIT_OFFICIAL = 'fsc_kofia_margin_credit';
const CREDIT_URLS = {
  [CREDIT_SOURCE]: 'https://freesis.kofia.or.kr/stat/main.do',
  [CREDIT_OFFICIAL]: 'https://www.data.go.kr/data/15094809/openapi.do',
};

export const FEATURED = {
  SKHY: { label: 'SK하이닉스 ADR', market: 'NASDAQ' },
  KORU: { label: 'Direxion 한국 3배 ETF', market: 'NYSE Arca' },
};

export const CREDIT_SERIES = {
  margin_credit_total: { label: '유가증권·코스닥 합계', field: 'total_krw' },
  margin_kospi: { label: 'KOSPI', field: 'kospi_krw' },
  margin_kosdaq: { label: 'KOSDAQ', field: 'kosdaq_krw' },
};

export const TENORS = [1, 3, 5, 10];
const PERIODS = { '1M': 1, '3M': 3, '6M': 6, '1Y': 12, '3Y': 36 };

const datePattern = /^\d{4}-\d{2}-\d{2}$/;
const seriesPattern = /^[a-z0-9_]+$/;
export function isDate(value) {
  if (typeof value !== 'string' || !datePattern.test(value)) return false;
  const parsed = new Date(value);
  return Number.isFinite(parsed.getTime()) && parsed.toISOString().slice(0, 10) === value;
}

function pointRows(rows) {
  return rows.flatMap(([date, value]) => (
    isDate(date) && (value === null || Number.isFinite(value)) ? [{ date, value }] : []
  ));
}

function checkedSeries(rows) {
  if (!Array.isArray(rows) || !rows.length || rows.some((row) =>
    !seriesPattern.test(row?.id ?? '') || typeof row.label !== 'string' || typeof row.category !== 'string') ||
    new Set(rows.map((row) => row.id)).size !== rows.length) throw new Error('Invalid market catalog');
  return rows;
}

function catalogHistory(catalog, id) {
  const row = catalog.series.find((item) => item.id === id);
  if (!row) throw new Error('Market history unavailable');
  const archive = catalog.observation_archive?.[id];
  const sorted = new Map([
    ...(archive?.points ?? []), ...(row.points ?? []), ...(row.missing_dates ?? []).map((day) => [day, null]),
  ]);
  return pointRows([...sorted].sort(([a], [b]) => a.localeCompare(b)));
}

export async function getMarketCatalog(get) {
  let legacyRequest;
  const legacy = () => legacyRequest ??= get(FULL_CATALOG).then((data) => {
    if (data?.schema_version !== CATALOG_SCHEMA) throw new Error('Invalid market catalog');
    checkedSeries(data.series);
    return data;
  });
  try {
    const index = await get(`${ASSET_ROOT}/index.json`);
    if (index?.schema_version !== 1 || !/^[a-f0-9]{64}$/.test(index.database_sha256)) {
      throw new Error('Invalid market index');
    }
    checkedSeries(index.series);
    const known = new Set(index.series.map((row) => row.id));
    return {
      ...index,
      async history(id) {
        if (!known.has(id)) throw new Error('Unknown series');
        try {
          const asset = await get(`${ASSET_ROOT}/series/${id}.json?v=${index.database_sha256}`);
          if (asset?.schema_version !== 1 || asset.database_sha256 !== index.database_sha256 || asset.id !== id ||
              !Array.isArray(asset.points)) throw new Error('Invalid market series');
          const points = pointRows(asset.points);
          if (points.length !== asset.points.length || points.some((point, i) => i > 0 && point.date <= points[i - 1].date)) {
            throw new Error('Invalid market observations');
          }
          return { points };
        } catch {
          return { points: catalogHistory(await legacy(), id), fallback: true };
        }
      },
    };
  } catch {
    const catalog = await legacy();
    return {
      as_of_date: catalog.as_of_date,
      generated_at: catalog.generated_at,
      model_links: catalog.model_links,
      series: catalog.series.map((row) => {
        const points = catalogHistory(catalog, row.id).filter((point) => point.value !== null);
        return {
          ...row,
          first_date: points[0]?.date,
          last_date: points.at(-1)?.date,
          latest_value: points.at(-1)?.value,
          point_count: points.length,
        };
      }),
      async history(id) { return { points: catalogHistory(catalog, id), fallback: true }; },
    };
  }
}

export async function getEconomicCalendar(get) {
  const checked = (data, version) => {
    if (data?.schema_version !== version || !Array.isArray(data.events) || !Array.isArray(data.releases)) {
      throw new Error('Invalid market calendar');
    }
    return data;
  };
  try {
    return checked(await get(`${ASSET_ROOT}/calendar.json`), 1);
  } catch {
    return checked(await get(FULL_CATALOG), CATALOG_SCHEMA);
  }
}

export function normalizeQuote(data, symbol) {
  const row = data?.instruments?.[symbol];
  const generated = Date.parse(data?.generated_at);
  const checked = Date.parse(data?.checked_at ?? data?.generated_at);
  if (data?.schema_version !== 1 || data.timezone !== 'America/New_York' ||
    data.price_basis !== 'split_adjusted_close_excluding_dividends' || !isDate(data.expected_session) ||
    !Number.isFinite(generated) || !Number.isFinite(checked) || (checked < generated && data.status !== 'partial') ||
    !row || row.symbol !== symbol || row.market !== FEATURED[symbol]?.market || row.currency !== 'USD' ||
    (row.status !== 'ready' && row.status !== 'stale') || !Array.isArray(row.points) || !row.points.length ||
    row.points.some((point, i) => !isDate(point?.date) || point.date > data.expected_session ||
      (i > 0 && point.date <= row.points[i - 1].date) || !Number.isFinite(point.close) || point.close <= 0) ||
    row.points.at(-1)?.date !== row.last_session || (row.status === 'ready' && row.last_session !== data.expected_session)) {
    return null;
  }
  return {
    ...row,
    generated_at: data.generated_at,
    checked_at: data.checked_at ?? data.generated_at,
    points: row.points.map(({ date, close }) => ({ date, value: close })),
  };
}

export function seoulDate(value = new Date()) {
  const date = new Date(value);
  return Number.isFinite(date.getTime()) ? date.toLocaleDateString('sv-SE', { timeZone: 'Asia/Seoul' }) : null;
}

function checkedCreditTotal(row, check, today) {
  const receipt = Date.parse(row?.received_at);
  const checked = Date.parse(check?.checked_at);
  return isDate(row?.date) && row.date <= seoulDate(receipt) && seoulDate(receipt) <= today &&
    Number.isSafeInteger(row.balance_krw) && row.balance_krw > 0 && CREDIT_URLS[row.source] === row.source_url &&
    ['success', 'failed'].includes(check?.status) && receipt <= checked && seoulDate(checked) <= today ? row : null;
}

export function creditSnapshot(pages, legacy, today = seoulDate()) {
  const points = new Map();
  const row = pages?.schema_version === 1 ? pages.observation : null;
  const official = legacy?.schema_version === 'margin_credit_chart_v1' && legacy.unit === 'KRW' ?
    checkedCreditTotal(legacy.official_latest_total, legacy.official_last_check, today) : null;
  const freeSIS = legacy?.schema_version === 'margin_credit_chart_v1' && legacy.unit === 'KRW' ?
    checkedCreditTotal(legacy.latest_total, legacy.last_check, today) : null;
  const useOfficial = official && (!freeSIS || official.date >= freeSIS.date);
  const latest = useOfficial ? official : freeSIS;
  const check = latest && (useOfficial ? legacy.official_last_check : legacy.last_check);
  if (latest) points.set('margin_credit_total', [{ date: latest.date, value: latest.balance_krw, receipt: latest.received_at }]);
  if (isDate(row?.as_of_date) && row.as_of_date <= today && row.total_krw > 0 &&
    Object.values(CREDIT_SERIES).every(({ field }) => Number.isSafeInteger(row[field]) && row[field] >= 0) &&
    Math.abs(row.total_krw - row.kospi_krw - row.kosdaq_krw) <= 1_000_000) {
    for (const [id, { field }] of Object.entries(CREDIT_SERIES)) {
      const applied = (points.get(id) ?? []).filter((point) => point.date !== row.as_of_date);
      points.set(id, [...applied, { date: row.as_of_date, value: row[field] }].sort((a, b) => a.date.localeCompare(b.date)));
    }
  }
  return { points, check };
}

export function mergeCreditHistory(item, points, credit) {
  const additions = credit.points.get(item.id) ?? [];
  const byDate = new Map(points.map((point) => [point.date, point]));
  for (const point of additions) {
    if (point.date > (item.last_date ?? '') || (point.date === item.last_date &&
      (!point.receipt || !item.updated_at || Date.parse(point.receipt) >= Date.parse(item.updated_at)))) byDate.set(point.date, point);
  }
  return [...byDate.values()].sort((a, b) => a.date.localeCompare(b.date));
}

export function periodStart(end, period, monthly = false) {
  const months = PERIODS[period];
  if (!months || !isDate(end)) return '';
  const last = new Date(end);
  const year = last.getUTCFullYear();
  const month = last.getUTCMonth() - months;
  if (monthly) return new Date(Date.UTC(year, month + 1, 1)).toISOString().slice(0, 10);
  const days = new Date(Date.UTC(year, month + 1, 0)).getUTCDate();
  return new Date(Date.UTC(year, month, Math.min(last.getUTCDate(), days) + 1)).toISOString().slice(0, 10);
}

export function indexOnCommonDay(series) {
  if (series.length < 2) return null;
  const values = series.map((points) => new Map(points.filter((p) => p.value > 0).map((p) => [p.date, p.value])));
  const date = [...values[0].keys()].find((day) => values.every((map) => map.has(day)));
  if (!date) return null;
  return {
    date,
    series: series.map((points, i) => points.filter((p) => p.date >= date).map((p) => ({
      ...p, value: p.value === null ? null : (p.value / values[i].get(date)) * 100,
    }))),
  };
}

export function sessionReturns(points) {
  return points.map((point, i) => ({ ...point, value: i > 0 && points[i - 1].value > 0 && point.value > 0 ?
    (point.value / points[i - 1].value - 1) * 100 : null }));
}

export function yieldMaturities(histories, date) {
  return TENORS.map((years, i) => ({ years, value: histories[i]?.find((point) => point.date === date)?.value ?? null }));
}
