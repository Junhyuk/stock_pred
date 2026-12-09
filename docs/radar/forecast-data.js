export const broadMarkets = ['KOSPI', 'KOSDAQ'];
export const benchmarks = ['KOSPI200', 'KOSDAQ150'];

const CLOSE = 'market_closes.json';
const A = 'reliable_index_forecast.json';
const B = 'model_b_forecast.json';
const C = 'model_c_forecast.json';
const datePattern = /^\d{4}-\d{2}-\d{2}$/;
const stampPattern = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/;
const shaPattern = /^[0-9a-f]{64}$/;
const timeZone = 'Asia/Seoul';
const kstDay = new Intl.DateTimeFormat('sv-SE', { timeZone, year: 'numeric', month: '2-digit', day: '2-digit' });
const kstMinute = new Intl.DateTimeFormat('sv-SE', {
  timeZone, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});
const cache = new WeakMap();
const inFlight = new WeakMap();

export const seoulDay = now => kstDay.format(now);
export const seoulTime = value => Number.isFinite(value) ? kstMinute.format(value) + ' KST' : '';
const nonempty = value => typeof value === 'string' && value.trim().length > 0;
const number = value => Number.isFinite(value) ? value : null;
const positive = value => Number.isFinite(value) && value > 0;
const probability = value => Number.isFinite(value) && value >= 0 && value <= 1;
const probabilities = (...values) => values.every(probability) && Math.abs(values.reduce((a, b) => a + b) - 1) <= .001;
const date = value => typeof value === 'string' && datePattern.test(value)
  && Number.isFinite(Date.parse(value)) && new Date(value).toISOString().slice(0, 10) === value ? value : null;
const stamp = value => typeof value === 'string' && stampPattern.test(value) && date(value.slice(0, 10))
  ? number(Date.parse(value)) : null;
const onDate = (day, time) => Date.parse(day + 'T' + time + ':00+09:00');
const scheduledClose = (value, day) => {
  const instant = stamp(value);
  return instant !== null && seoulDay(instant) === day ? instant : null;
};

function requireValid(valid) {
  if (!valid) throw Error('자료 검증 실패');
}
async function sha256(raw) {
  const hash = await globalThis.crypto.subtle.digest('SHA-256', new TextEncoder().encode(raw));
  return Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('');
}
async function payload(ctx, name) {
  const raw = await ctx.getText('data/' + name);
  return { raw, root: JSON.parse(raw) };
}
async function publication(ctx, data, name, file, schema, now) {
  const receipt = await ctx.get('data/' + file);
  const checkedAt = stamp(receipt?.publication_checked_at);
  requireValid(receipt?.schema_version === schema && nonempty(data.root.run_id)
    && receipt.run_id === data.root.run_id && checkedAt !== null && checkedAt <= now
    && receipt.payload_checksums?.[name] === await sha256(data.raw));
  return checkedAt;
}
function marketRows(rows, parse) {
  requireValid(Array.isArray(rows));
  return Object.fromEntries(broadMarkets.map(market => {
    const found = rows.filter(row => row?.market === market);
    return [market, found.length === 1 ? parse(found[0]) : null];
  }));
}
function forecastDates(row) {
  const asOf = date(row?.asof_date);
  const targetDate = date(row?.target_date);
  return asOf && targetDate && asOf < targetDate ? { asOf, targetDate } : null;
}
function interval(range, expected) {
  return range?.level === .8 && positive(range.low) && positive(range.high) && range.low <= range.high
    && (expected === null || (expected >= range.low && expected <= range.high)) ? {low: range.low, high: range.high} : null;
}
function issueIdentity(row, root, generatedAt) {
  if (!['run_id', 'publication_id', 'issued_at'].some(key => Object.hasOwn(row, key))) {
    return {runId: root.run_id, publicationId: root.publication_id, generatedAt};
  }
  const issuedAt = stamp(row.issued_at);
  return nonempty(row.run_id) && nonempty(row.publication_id) && issuedAt !== null && issuedAt <= generatedAt
    ? {runId: row.run_id, publicationId: row.publication_id, generatedAt: issuedAt} : null;
}
function parseB(data, now) {
  const { root } = data;
  const targetDate = date(root?.target_date);
  const targetCloseAt = scheduledClose(root?.target_close_at, targetDate);
  const generatedAt = stamp(root?.generated_at);
  requireValid(root?.schema_version === 'model_b_forecast_v1' && targetCloseAt !== null && generatedAt !== null
    && generatedAt <= targetCloseAt && generatedAt <= now && nonempty(root.run_id) && nonempty(root.publication_id));
  const rows = marketRows(root.markets, row => {
    const dates = forecastDates(row);
    const identity = issueIdentity(row, root, generatedAt);
    const carried = row.carried_forward === true;
    const expected = number(row.expected_index);
    if (!dates || (!carried && dates.targetDate !== targetDate) || !identity || !positive(row.close)
      || !probabilities(row.p_up, row.p_down) || (expected !== null && !positive(expected))) return null;
    return {...dates, ...identity, targetCloseAt: dates.targetDate === targetDate ? targetCloseAt : null,
      status: 'research_only', stage: root.issue_stage, carried, close: row.close, expected,
      change: number(row.expected_return), pUp: row.p_up, pDown: row.p_down,
      interval: interval(row.interval, expected), variant: row.variant, cutoff: stamp(row.prediction_cutoff),
      n: number(row.evaluation_2026?.n), score: number(row.evaluation_2026?.close_mae)};
  });
  return { ...data, rows, generatedAt, stage: root.issue_stage };
}
function parseC(root, now) {
  const status = root?.status;
  requireValid(root?.schema_version === 'model_c_forecast_v1' && nonempty(status));
  const dates = forecastDates(root);
  const generatedAt = stamp(root.generated_at);
  if ((root.generated_at != null && generatedAt === null) || generatedAt > now) throw Error('자료 검증 실패');
  if (status === 'not_ready' || status === 'unavailable' || status.startsWith('blocked_')) {
    return Object.fromEntries(broadMarkets.map(market => [market, {...dates, generatedAt, status}]));
  }
  const targetCloseAt = scheduledClose(root.target_close_at, dates?.targetDate);
  const triggers = root.trigger_returns;
  const triggerValues = triggers && Object.values(triggers);
  const triggered = Array.isArray(triggerValues) && triggerValues.some(value => Math.abs(value) >= .03);
  requireValid(dates && generatedAt !== null && targetCloseAt !== null && generatedAt <= targetCloseAt
    && nonempty(root.run_id) && nonempty(root.publication_id) && root.production_weight === 0
    && root.probability_mode === 'three_way' && root.threshold === .03 && Array.isArray(root.markets)
    && triggerValues?.length && triggerValues.every(Number.isFinite));
  if (status === 'not_triggered') {
    requireValid(!triggered && root.markets.length === 0 && Object.keys(triggers).length === broadMarkets.length
      && broadMarkets.every(market => Object.hasOwn(triggers, market)));
    return Object.fromEntries(broadMarkets.map(market => [market,
      {...dates, status, generatedAt, targetCloseAt, stage: root.issue_stage, threshold: .03,
        runId: root.run_id, publicationId: root.publication_id}]));
  }
  requireValid(status === 'ready' && triggered);
  return marketRows(root.markets, row => {
    const rowDates = forecastDates(row);
    const identity = issueIdentity(row, root, generatedAt);
    if (!identity || rowDates?.asOf !== dates.asOf || rowDates?.targetDate !== dates.targetDate
      || !positive(row.close) || !probabilities(row.p_up, row.p_normal, row.p_down)) return null;
    const estimate = number(row.expected_index);
    const range = interval(row.interval, estimate);
    const hasEstimate = positive(estimate) && number(row.expected_return) !== null && range !== null;
    return {...dates, ...identity, targetCloseAt, status: 'research_only', stage: root.issue_stage, close: row.close,
      expected: hasEstimate ? estimate : null, change: hasEstimate ? row.expected_return : null,
      interval: hasEstimate ? range : null, pUp: row.p_up, pNormal: row.p_normal, pDown: row.p_down,
      threshold: .03, variant: row.variant, reconstructed: row.close_estimate_reconstructed === true,
      cutoff: stamp(row.prediction_cutoff),
      n: number(row.evaluation_2026?.n), score: number(row.evaluation_2026?.brier)};
  });
}
function incumbent(row, dates) {
  if (!row?.calibration_ready || row.role !== 'retrospective_reference_not_live_model' || row.production_weight !== 0
    || row.asof_date !== dates.asOf || row.target_date !== dates.targetDate || !positive(row.expected_index)
    || !probabilities(row.p_up, row.p_down, row.p_flat ?? 0)) return null;
  return {expected: row.expected_index, change: number(row.expected_return), pUp: row.p_up, pDown: row.p_down};
}
async function loadA(ctx, now) {
  const data = await payload(ctx, A);
  const { root } = data;
  requireValid(root?.schema_version === 'reliable_index_forecast_v1' && nonempty(root.run_id));
  if (root.status?.startsWith('blocked_')) {
    return Object.fromEntries(broadMarkets.map(market => [market, {status: root.status}]));
  }
  const checkedAt = await publication(ctx, data, A, 'reliable_publication.json', 'reliable_publication_v1', now);
  return marketRows(root.markets, row => {
    const {context, forecast} = row;
    const dates = forecastDates(context);
    if (!dates || !nonempty(forecast?.status)
      || (forecast.target_date != null && dates.targetDate !== forecast.target_date)
      || (forecast.asof_date != null && dates.asOf !== forecast.asof_date)
      || (context.expected_asof_date != null && dates.asOf !== context.expected_asof_date)) return null;
    const targetCloseAt = scheduledClose(context.target_close_at ?? forecast.target_close_at, dates.targetDate);
    if ((context.target_close_at != null || forecast.target_close_at != null) && targetCloseAt === null) return null;
    if (forecast.target_close_at != null && scheduledClose(forecast.target_close_at, dates.targetDate) !== targetCloseAt) return null;
    const carried = row.carried_forward === true;
    const issued = stamp(forecast.issued_at ?? context.issued_at) ?? (carried ? null : checkedAt);
    const status = forecast.status;
    const absent = status === 'not_ready' || status === 'unavailable' || status === 'conflict' || status.startsWith('blocked_');
    const generatedAt = stamp(forecast.artifact_written_at) ?? issued ?? checkedAt;
    if (generatedAt > checkedAt || (issued !== null && issued > checkedAt)) return null;
    const details = {...dates, carried, targetCloseAt, generatedAt, checkedAt, runId: root.run_id,
      stage: context.stage, cutoff: stamp(context.prediction_cutoff),
      forecastId: forecast.forecast_id};
    if (absent) return {...details, status, reference: status === 'not_ready' ? incumbent(row.incumbent_reference, dates) : null};
    const expected = number(forecast.expected_index);
    if (!probabilities(forecast.p_up, forecast.p_down) || (expected !== null && !positive(expected))) return null;
    return {...details, status: 'research_only', variant: forecast.family, issued, close: number(forecast.latest_close),
      expected, change: number(forecast.expected_return), pUp: forecast.p_up, pDown: forecast.p_down,
      interval: interval({low: forecast.index_range_low, high: forecast.index_range_high, level: .8}, expected)};
  });
}
async function loadCloses(ctx, now) {
  const data = await payload(ctx, CLOSE);
  requireValid(data.root?.schema_version === 'market_closes_v1' && data.root.markets && !Array.isArray(data.root.markets));
  const checkedAt = await publication(ctx, data, CLOSE, 'market_closes_publication.json', 'market_closes_publication_v1', now);
  return Object.fromEntries(broadMarkets.map(market => {
    const row = data.root.markets[market];
    const sessionDate = date(row?.session_date);
    const receivedAt = stamp(row?.received_at);
    const publishedAt = stamp(row?.published_at);
    const status = row?.status;
    if (!sessionDate || sessionDate > seoulDay(now) || receivedAt > now || publishedAt > now
      || !['verified', 'single_source', 'conflict', 'stale', 'unavailable'].includes(status)
      || (row.close !== null && !positive(row.close))) return [market, null];
    const close = status === 'conflict' || status === 'unavailable' ? null : row.close;
    return [market, {sessionDate, close, status, checkedAt, receivedAt, publishedAt, source: row.source}];
  }));
}
async function loadReview(ctx, now) {
  const [review, reviewedB] = await Promise.all([
    ctx.get('data/stock-radar-morning-v1.json'),
    payload(ctx, 'stock-radar-morning-model-b-v1.json'),
  ]);
  const checkedAt = stamp(review?.checked_at);
  const reviewDate = date(review?.kst_date);
  const checksums = review?.payload_checksums;
  const names = [A, B, C, 'reliable_publication.json'];
  requireValid(review?.schema_version === 1 && review.complete === true && reviewDate
    && /^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/actions\/runs\/[1-9]\d*$/.test(review.run_url ?? '')
    && checkedAt !== null && checkedAt <= now && seoulDay(checkedAt) === reviewDate && checkedAt >= onDate(reviewDate, '07:30')
    && checksums && Object.keys(checksums).length === names.length && names.every(name => shaPattern.test(checksums[name]))
    && checksums[B] === await sha256(reviewedB.raw));
  const parsed = parseB(reviewedB, now);
  const rows = broadMarkets.map(market => parsed.rows[market]);
  requireValid(parsed.stage === 'premarket' && rows.every(row => row?.targetDate >= reviewDate && !row.carried
    && positive(row.expected) && row.generatedAt <= checkedAt && row.targetCloseAt > checkedAt)
    && rows.every(row => row.asOf === rows[0].asOf && row.targetDate === rows[0].targetDate));
  return {...parsed, checkedAt, reviewDate, targetDate: rows[0].targetDate};
}
export function sameForecastB(a, b) {
  if (!a || !b) return false;
  const fields = ['asOf', 'targetDate', 'targetCloseAt', 'generatedAt', 'runId', 'publicationId',
    'carried', 'close', 'expected', 'change', 'pUp', 'pDown', 'variant', 'n', 'score'];
  return fields.every(field => a[field] === b[field])
    && a.interval?.low === b.interval?.low && a.interval?.high === b.interval?.high;
}
function isCompatibleReview(review, next, market, day) {
  if (!review || !next || review.reviewDate !== day) return false;
  if (review.raw === next.raw) return true;
  const old = review.rows[market];
  const row = next.rows[market];
  return Boolean(next.stage === 'postclose' && next.generatedAt > review.checkedAt && row && !row.carried
    && row.asOf >= old.asOf && row.targetDate >= old.targetDate
    && (sameForecastB(row, old) || row.generatedAt > review.checkedAt));
}
function checkMarket(close, b, day, now) {
  return Boolean(close && b && !close.error && !b.error && !b.value?.carried && positive(b.value?.expected)
    && b.value?.targetDate >= day && b.value?.targetCloseAt > now && b.value?.asOf === close.value?.sessionDate
    && ['verified', 'single_source'].includes(close.value?.status) && positive(close.value?.close)
    && nonempty(close.value.source) && close.value.receivedAt !== null);
}
function remember(ctx, key, incoming) {
  const session = ctx.sessionState ?? ctx;
  if (!cache.has(session)) cache.set(session, {});
  const saved = cache.get(session);
  const old = saved[key] ?? {};
  const current = Object.fromEntries(broadMarkets.map(market => {
    const next = incoming?.[market];
    const previous = old[market];
    const day = next?.targetDate ?? next?.sessionDate;
    const previousDay = previous?.value?.targetDate ?? previous?.value?.sessionDate;
    const sequence = next?.checkedAt ?? next?.generatedAt;
    const previousSequence = previous?.value?.checkedAt ?? previous?.value?.generatedAt;
    const regressed = day && previousDay && (day < previousDay
      || (day === previousDay && sequence != null && previousSequence != null && sequence < previousSequence));
    if (!next || regressed) return [market, {...previous, value: previous?.value ?? null, error: true}];
    const blocked = next.status.startsWith('blocked_');
    const archive = !blocked && key === 'a' && next.status === 'not_ready'
      ? (previous?.value?.status === 'research_only' && previous.value.issued != null && !previous.value.carried
        ? previous.value : previous?.archive) : null;
    const retained = key === 'close' && !positive(next.close)
      ? (positive(previous?.value?.close) ? previous.value : previous?.retained) : null;
    return [market, {value: next, error: false, archive, retained}];
  }));
  saved[key] = current;
  return current;
}
async function safely(load) {
  try {
    return await load();
  } catch {
    return null;
  }
}
function readCore(ctx, now) {
  const active = inFlight.get(ctx);
  if (active) return active;
  const pending = (async () => {
    const [latest, review, nextCloses] = await Promise.all([
      safely(async () => parseB(await payload(ctx, B), now)),
      safely(() => loadReview(ctx, now)),
      safely(() => loadCloses(ctx, now)),
    ]);
    const close = remember(ctx, 'close', nextCloses);
    const b = remember(ctx, 'b', latest?.rows);
    const day = seoulDay(now);
    const reviewMarkets = Object.fromEntries(broadMarkets.map(market => [market, isCompatibleReview(review, latest, market, day)]));
    const reviewCurrent = now >= onDate(day, '08:10') && broadMarkets.every(market => reviewMarkets[market]);
    const checks = Object.fromEntries(broadMarkets.map(market => [market,
      reviewCurrent && checkMarket(close[market], b[market], day, now)]));
    return {close, b, review, reviewMarkets, checks};
  })().finally(() => inFlight.delete(ctx));
  inFlight.set(ctx, pending);
  return pending;
}

export async function isMorningComplete(ctx) {
  const { checks, b } = await readCore(ctx, ctx.now().valueOf());
  return broadMarkets.every(market => checks[market])
    && broadMarkets.every(market => b[market].value.asOf === b.KOSPI.value.asOf && b[market].value.targetDate === b.KOSPI.value.targetDate);
}
export async function readForecastFeeds(ctx) {
  const now = ctx.now().valueOf();
  const [core, nextA, nextC] = await Promise.all([
    readCore(ctx, now),
    safely(() => loadA(ctx, now)),
    safely(async () => parseC(await ctx.get('data/' + C), now)),
  ]);
  return {...core, now, day: seoulDay(now), a: remember(ctx, 'a', nextA), c: remember(ctx, 'c', nextC)};
}
export function verifiedForecastClose(state, forecast, now) {
  const {value, error} = state ?? {};
  const end = forecast?.targetCloseAt;
  if (!value || error || !Number.isFinite(end) || now < end || value.status !== 'verified'
    || value.sessionDate !== forecast.targetDate || !positive(value.close)
    || value.receivedAt === null || value.receivedAt < end || value.receivedAt > now
    || value.checkedAt === null || value.checkedAt < end || value.checkedAt > now) return null;
  return value.close;
}
export function benchmarkConstituents(feed, market, day) {
  const row = feed?.indices?.[market];
  const asOf = date(row?.as_of);
  const items = row?.constituents;
  if (feed?.schema_version !== 1 || !benchmarks.includes(market) || !asOf || asOf > day
    || !Array.isArray(items) || row.count !== items.length) return null;
  const bounds = market === 'KOSPI200' ? [180, 230] : [130, 180];
  if (items.length < bounds[0] || items.length > bounds[1]
    || !items.every(item => typeof item?.code === 'string' && /^[0-9A-Z]{6}$/.test(item.code)
      && nonempty(item.name) && item.name.trim() === item.name && item.name.length <= 80 && !/[\x00-\x1f]/.test(item.name))
    || new Set(items.map(item => item.code)).size !== items.length) return null;
  return {asOf, items};
}

export const gradeLevels = [
  ['강하락', '−2% 이하'],
  ['중하락', '−2% 초과 ~ −1% 이하'],
  ['약하락', '−1% 초과 ~ −0.3% 이하'],
  ['약보합', '−0.3% 초과 ~ −0.1% 이하'],
  ['보합', '−0.1% 초과 ~ +0.1% 미만'],
  ['강보합', '+0.1% 이상 ~ +0.3% 미만'],
  ['약상방', '+0.3% 이상 ~ +1% 미만'],
  ['중상방', '+1% 이상 ~ +2% 미만'],
  ['강상방', '+2% 이상'],
];
export function forecastGrade(change) {
  if (!Number.isFinite(change)) return null;
  const hundredths = Math.round(Math.abs(change) * 10_000);
  const steps = [10, 30, 100, 200].filter(edge => hundredths >= edge).length;
  const index = 4 + Math.sign(change) * steps;
  const [title, limits] = gradeLevels[index];
  return {title, limits, index, symbol: index === 4 ? '―' : index > 4 ? '▲' : '▼'};
}
