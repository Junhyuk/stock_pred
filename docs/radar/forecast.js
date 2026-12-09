import { renderChart } from './chart.js';
import {
  benchmarks, benchmarkConstituents, broadMarkets, forecastGrade, gradeLevels, readForecastFeeds,
  sameForecastB, seoulDay, seoulTime, verifiedForecastClose,
} from './forecast-data.js';

export { isMorningComplete } from './forecast-data.js';

const names = {KOSPI: '코스피', KOSDAQ: '코스닥', KOSPI200: '코스피 200', KOSDAQ150: '코스닥 150'};
const titles = {A: '방향 예측', B: '등락 강도', C: '급등락 확률'};
const baseline = '장후 검증 기준선 · 종가 유지';
const formats = {
  points: new Intl.NumberFormat('ko-KR', {minimumFractionDigits: 2, maximumFractionDigits: 2}),
  signed: new Intl.NumberFormat('ko-KR', {minimumFractionDigits: 2, maximumFractionDigits: 2, signDisplay: 'exceptZero'}),
  count: new Intl.NumberFormat('ko-KR'),
};
const levels = {verified: '검증됨', single_source: '단일 자료', stale: '지연', conflict: '신규 종가 자료 불일치', unavailable: '종가 자료 없음'};
const probability = value => (value * 100).toFixed(2) + '%';
const signedReturn = value => formats.signed.format(value * 100) + '%';
const points = value => Number.isFinite(value) ? formats.points.format(value) + ' pt' : '—';
const missing = '자료를 불러오지 못했습니다';
const responsibility = '모든 투자 판단과 그 결과에 대한 책임은 투자자 본인에게 있습니다.';

function el(tag, text, classes) {
  const element = document.createElement(tag);
  if (text != null) element.textContent = text;
  if (classes) element.className = classes;
  return element;
}
function link(label, url) {
  const anchor = el('a', label);
  anchor.href = url;
  return anchor;
}
function chips(label, ...links) {
  const navigation = el('nav', null, 'chips');
  navigation.setAttribute('aria-label', label);
  navigation.append(...links);
  return navigation;
}
function currentLink(label, url, current) {
  const anchor = link(label, url);
  if (current) anchor.setAttribute('aria-current', 'page');
  return anchor;
}
function card(title, className = '', tag = 'section') {
  const node = el(tag, null, className ? 'card ' + className : 'card');
  if (title) node.append(el('h2', title));
  return node;
}
function caption(text) {
  return el('p', text, 'muted forecast-caption');
}
function disclosure(label, body) {
  const details = el('details', null, 'forecast-disclosure');
  details.append(el('summary', label), body);
  return details;
}
function definition(list, label, value) {
  if (!value) return;
  const row = el('div');
  row.append(el('dt', label), el('dd', value));
  list.append(row);
}
function investmentNote() {
  const note = card('투자 유의사항', 'forecast-notice');
  note.append(caption('코스피와 코스닥의 지수 예측은 실제 결과와 다를 수 있습니다. 이 서비스는 특정 금융상품의 매수·매도를 권유하지 않습니다.'),
    el('p', responsibility, 'responsibility'));
  return note;
}
function fallbackPublication(now, day) {
  const weekday = new Date(day + 'T12:00:00+09:00').getUTCDay();
  if (weekday === 0 || weekday === 6) return '다음 거래일 예측 대기';
  if (now < Date.parse(day + 'T09:00:00+09:00')) return '오늘 장전 예측 대기';
  const [, month, dayOfMonth] = day.split('-');
  return `${Number(month)}월 ${Number(dayOfMonth)}일 장전 예측 미발행`;
}
function visibleStatus(state, feeds) {
  const {value: row, error} = state;
  if (!row || (row.targetDate && row.targetDate < feeds.day)) {
    return error && !row ? missing : fallbackPublication(feeds.now, feeds.day);
  }
  const parts = [];
  if (row.status.startsWith('blocked_')) parts.push('발행 중단');
  else if (row.status === 'not_ready') parts.push('이번 예측 미발행');
  else if (row.status === 'not_triggered') parts.push('급등락 발동 조건 미충족');
  else if (row.status === 'conflict') parts.push('자료 불일치');
  else if (row.status === 'unavailable') parts.push('자료 없음');
  else if (row.stage === 'postclose') parts.push('장후 연구용');
  else if (row.stage === 'premarket') parts.push('장전 연구용');
  else parts.push('연구용');
  if (row.carried) parts.push('이전 예측 유지');
  else if (row.targetCloseAt <= feeds.now && row.targetCloseAt != null) parts.push('지난 예측');
  if (error) parts.push('이전 저장 데이터');
  return parts.join(' · ');
}
function stageLabel(row) {
  if (row.stage === 'premarket') return '장전 연구용';
  if (row.stage === 'postclose') return '장후 연구용';
  return '연구용';
}
function modelState(feeds, market, model) {
  const state = feeds[model.toLowerCase()][market];
  if (model !== 'B') return state;
  const reviewed = feeds.review?.rows[market];
  if (!reviewed) return state;
  if (sameForecastB(reviewed, state.value)) return {...state, reviewed: true};
  if (reviewed.targetDate >= feeds.day && (!state.value || state.value.targetDate < reviewed.targetDate
      || (feeds.review.reviewDate === feeds.day && !feeds.reviewMarkets[market]))) {
    return {value: reviewed, error: state.error, reviewed: true};
  }
  return {...state, reviewedArchive: reviewed};
}
function dayCheck(feeds, market) {
  if (!feeds.checks[market]) return '오늘 점검 대기';
  return '오늘 점검 완료 · ' + seoulTime(feeds.review.checkedAt);
}
function publicationStrip(feeds) {
  const section = el('section', null, 'card forecast-publication');
  const count = broadMarkets.filter(market => feeds.checks[market]).length;
  const status = el('p', `오늘 자료 확인 · ${count}/${broadMarkets.length} 지수`, 'eyebrow');
  status.setAttribute('role', 'status');
  section.append(status);
  if (feeds.review?.reviewDate !== feeds.day) section.append(caption(fallbackPublication(feeds.now, feeds.day)));
  if (feeds.review) {
    const review = caption('');
    const checked = el('time', seoulTime(feeds.review.checkedAt));
    checked.dateTime = new Date(feeds.review.checkedAt).toISOString();
    const target = el('time', feeds.review.targetDate);
    target.dateTime = feeds.review.targetDate;
    review.append('최근 장전 검증 ', checked, ' · 대상일 ', target);
    section.append(review);
  } else {
    section.append(caption('매일 08:10 KST부터 점검합니다.'));
  }
  return section;
}
function closeHeadline(state) {
  const close = state.value;
  const shown = Number.isFinite(close?.close) ? close : state.retained;
  const section = el('div', null, 'forecast-close');
  section.append(el('p', '최근 종가' + (shown?.sessionDate ? ' · ' + shown.sessionDate : ''), 'eyebrow'),
    el('p', points(shown?.close), 'metric'));
  const status = close?.status ? levels[close.status] : missing;
  const stale = state.error || shown === state.retained && Boolean(shown);
  const notice = close?.status === 'conflict' && close.sessionDate ? status + ' · ' + close.sessionDate : status;
  section.append(caption([notice, stale && shown ? '이전 저장 데이터' : null].filter(Boolean).join(' · ')));
  return section;
}
function forecastMove(row) {
  return row.change ?? (Number.isFinite(row.expected) && row.close > 0 ? row.expected / row.close - 1 : null);
}
function gradeLabel(grade) {
  return grade.symbol + ' ' + grade.title;
}
function probabilityLabels(row, model) {
  if (model !== 'C') return [
    ['상승', row.pUp, 'up', ''], ['하락', row.pDown, 'down', ''],
  ];
  const threshold = Math.round(row.threshold * 100) + '%';
  return [
    ['급등', row.pUp, 'up', `+${threshold} 이상`],
    ['중립', row.pNormal, 'flat', `−${threshold} 초과 ~ +${threshold} 미만`],
    ['급락', row.pDown, 'down', `−${threshold} 이하`],
  ];
}
function showOnHome(row, feeds) {
  return row?.targetDate >= feeds.day && (row.targetCloseAt == null || row.targetCloseAt > feeds.now)
    && ['not_triggered', 'research_only'].includes(row.status);
}
function summaries(feeds, market, ctx) {
  const list = el('ul', null, 'forecast-model-list');
  for (const model of Object.keys(titles)) {
    const state = modelState(feeds, market, model);
    const row = state.value;
    const item = el('li');
    const anchor = link('', ctx.link(`report/${market}/${model}`));
    anchor.append(el('strong', `${model} ${titles[model]}`), el('span', '›', 'forecast-chevron'));
    anchor.lastChild.setAttribute('aria-hidden', 'true');
    item.append(anchor);
    if (showOnHome(row, feeds)) {
      const grade = model === 'B' ? forecastGrade(forecastMove(row)) : null;
      if (grade) item.append(el('p', gradeLabel(grade) + (row.variant === baseline ? ' · 기준선' : ''), 'forecast-grade-label'));
      if (row.status === 'research_only') {
        const threshold = model === 'C' ? '±' + Math.round(row.threshold * 100) + '% 기준 · ' : '';
        const odds = probabilityLabels(row, model).map(([label, value]) => label + ' ' + probability(value));
        item.append(caption(threshold + odds.join(' · ')));
      }
      item.append(caption(`대상 거래일 ${row.targetDate} · ${visibleStatus(state, feeds)}`));
    } else {
      const pastClose = row?.targetCloseAt != null && row.targetCloseAt <= feeds.now;
      const waiting = pastClose && ['not_triggered', 'research_only'].includes(row.status);
      item.append(caption(waiting ? '다음 거래일 예측 대기' : visibleStatus(state, feeds)));
    }
    list.append(item);
  }
  return list;
}
async function safeGet(ctx, name) {
  try { return await ctx.get('data/' + name); }
  catch { return null; }
}
function chartMarket(host, market, history, now, benchmark) {
  const day = seoulDay(now);
  const include = item => Array.isArray(item) && typeof item[0] === 'string'
    && (item[0] < day || (item[0] === day && now >= Date.parse(day + 'T15:30:00+09:00')))
    && Number.isFinite(item[1]) && item[1] > 0;
  const series = history?.schema_version === 'market_chart_history_v1' ? history.series?.[market.toLowerCase()] : null;
  const archived = benchmark?.schema_version === 1 ? benchmark.markets?.[market]?.chart?.points : null;
  const source = series?.points ?? (Array.isArray(archived) ? archived.map(row => [row.date, row.close]) : []);
  const observations = Array.isArray(source) ? source.filter(include).map(([date, value]) => ({date, value})) : [];
  if (!observations.length) {
    if (broadMarkets.includes(market)) host.append(caption('지수 종가 추이를 불러오지 못했습니다.'));
    return;
  }
  host.dataset.chartMarket = market;
  renderChart(host, {label: `${names[market]} 종가 추이`, unit: 'pt', period: '3M',
    presets: [{label: '1개월', period: '1M'}, {label: '3개월', period: '3M'}, {label: '1년', period: '1Y'}],
    series: [{label: names[market], points: observations}]});
}
function benchmarkAnchor(ctx, market, title) {
  return link(title ?? names[market] + ' 자세히 보기', ctx.link('benchmarks/' + market));
}
function sourceChartLink(market, label = names[market] + ' TradingView 차트 열기') {
  return link(label, `https://kr.tradingview.com/symbols/KRX-${market}/`);
}

export async function renderHome(container, ctx) {
  const [feeds, history] = await Promise.all([readForecastFeeds(ctx), safeGet(ctx, 'market-chart-history.json')]);
  const section = el('section', null, 'forecast-home');
  section.append(el('h2', '종합 지수'));
  const grid = el('div', null, 'grid');
  for (const market of broadMarkets) {
    const entry = el('article', null, 'card forecast-market');
    entry.dataset.market = market;
    const heading = el('h3');
    heading.append(el('span', names[market]), el('small', market));
    entry.append(heading, closeHeadline(feeds.close[market]));
    const chart = el('div', null, 'forecast-home-chart');
    chartMarket(chart, market, history, feeds.now);
    entry.append(chart, summaries(feeds, market, ctx), caption(dayCheck(feeds, market)),
      chips(names[market] + ' 바로가기', link(names[market] + ' 자세히 보기', ctx.link('report/' + market + '/B')),
        link('투자자 수급 보기', ctx.link('flow/' + market))));
    grid.append(entry);
  }
  section.append(grid);
  const benchmarkSection = el('section');
  benchmarkSection.append(el('h2', '대표 지수'));
  const benchmarkGrid = el('div', null, 'grid');
  for (const market of benchmarks) {
    const entry = el('article', null, 'card');
    entry.append(el('h3', names[market]), chips(names[market] + ' 바로가기',
      benchmarkAnchor(ctx, market), sourceChartLink(market, '최신 차트 열기')));
    benchmarkGrid.append(entry);
  }
  benchmarkSection.append(benchmarkGrid);
  container.append(publicationStrip(feeds), section, benchmarkSection, investmentNote());
}
function modelNav(ctx, market, model) {
  return chips('예측 모델 선택', ...Object.keys(titles).map(id => currentLink(
    id + ' ' + titles[id], ctx.link(`report/${market}/${id}`), id === model)));
}
function historyBlock(market, history, now) {
  const section = card('지수 종가 추이');
  const chart = el('div');
  chartMarket(chart, market, history, now);
  section.append(chart);
  return section;
}
function priceValues(row, actual, model) {
  const body = el('div', null, 'forecast-body');
  const list = el('dl', null, 'forecast-definitions');
  const change = forecastMove(row);
  const numberName = row.variant === baseline ? '기준선 종가' : '예상 종가';
  definition(list, numberName, row.expected == null ? '정보 없음' : points(row.expected));
  definition(list, '예측 기준 종가', points(row.close));
  definition(list, '기준 종가일', row.asOf);
  if (change !== null) definition(list, '예상 등락률', signedReturn(change));
  if (row.expected != null && row.close != null) definition(list, '예상 등락폭', formats.signed.format(row.expected - row.close) + ' pt');
  if (row.interval) definition(list, '80% 예측 구간', points(row.interval.low) + ' ~ ' + points(row.interval.high));
  else if (model === 'B') definition(list, '예측 범위', '정보 없음');
  body.append(list);
  if (row.interval) body.append(rangeGraphic(row, actual));
  const scale = el('dl', null, 'forecast-definitions');
  [...gradeLevels].reverse().forEach(([name, limits]) => definition(scale, name, limits));
  body.append(el('h3', '기준 종가 대비 예상 등락률'), scale);
  return disclosure('지수 수치와 등급 기준', body);
}
function rangeGraphic(row, actual) {
  const positionValues = [row.interval.low, row.interval.high, row.close, row.expected, actual].filter(Number.isFinite);
  const minimum = Math.min(...positionValues);
  const maximum = Math.max(...positionValues);
  const position = value => (maximum === minimum ? 50 : (value - minimum) / (maximum - minimum) * 100) + '%';
  const range = el('figure', null, 'forecast-range');
  const track = el('div', null, 'forecast-range-track');
  track.setAttribute('aria-hidden', 'true');
  const fill = el('span', null, 'forecast-range-fill');
  fill.style.left = position(row.interval.low);
  fill.style.right = `calc(100% - ${position(row.interval.high)})`;
  track.append(fill);
  const legend = el('figcaption', null, 'forecast-range-legend');
  const markers = [['기준 종가', row.close, 'close'], ['예상 종가', row.expected, 'expected'], ['대상일 확인 종가', actual, 'actual']];
  for (const [label, value, name] of markers) {
    if (!Number.isFinite(value)) continue;
    const marker = el('i', null, 'forecast-marker forecast-marker-' + name);
    marker.style.left = position(value);
    track.append(marker);
    legend.append(el('span', `${label} ${points(value)}`, 'forecast-marker-' + name));
  }
  range.append(track, legend);
  return range;
}
function gradeBlock(row) {
  const grade = forecastGrade(forecastMove(row));
  const block = el('div', null, 'forecast-grade');
  block.append(el('p', '예상 등급', 'eyebrow'));
  if (!grade) {
    block.append(caption('예상 등락 정보 없음'));
    return block;
  }
  const tone = grade.index === 4 ? 'flat' : grade.index > 4 ? 'up' : 'down';
  const steps = el('div', null, 'forecast-grade-steps');
  steps.setAttribute('aria-hidden', 'true');
  gradeLevels.forEach((_, index) => steps.append(el('i', null,
    `forecast-tone-${index === 4 ? 'flat' : index > 4 ? 'up' : 'down'}${index === grade.index ? ' selected' : ''}`)));
  block.append(el('p', gradeLabel(grade), `metric forecast-tone-${tone}`),
    caption('예상 등락률 ' + grade.limits), steps);
  if (row.interval) {
    const low = row.close > 0 ? forecastGrade(row.interval.low / row.close - 1) : null;
    const high = row.close > 0 ? forecastGrade(row.interval.high / row.close - 1) : null;
    if (low && high) block.append(caption(`80% 범위 · ${low.title} ~ ${high.title}`));
  }
  if (row.variant === baseline) block.append(caption('장후 기준선을 기준 종가에 맞췄습니다.'));
  return block;
}
function oddsBlock(row, model) {
  const list = el('ul', null, 'forecast-odds');
  for (const [label, value, tone, threshold] of probabilityLabels(row, model)) {
    const item = el('li', null, 'forecast-tone-' + tone);
    item.append(el('span', label), el('strong', probability(value)));
    if (threshold) item.append(el('small', threshold));
    list.append(item);
  }
  return list;
}
function inputsLink(ctx, market, model, row) {
  const query = new URLSearchParams({market, model});
  for (const [key, value] of [
    ['run_id', row?.runId], ['publication_id', row?.publicationId], ['forecast_id', row?.forecastId],
    ['asof_date', row?.asOf], ['target_date', row?.targetDate],
  ]) {
    if (value) query.set(key, value);
  }
  return link('관련 시장 지표', ctx.link('markets?' + query));
}
function metadata(ctx, market, model, row) {
  const body = el('div', null, 'forecast-body');
  const list = el('dl', null, 'forecast-definitions');
  definition(list, '방식', typeof row.variant === 'string' ? row.variant : null);
  definition(list, '입력 마감', seoulTime(row.cutoff));
  definition(list, '발행 시각', seoulTime(row.issued ?? row.generatedAt));
  definition(list, '대상 장마감 시각', seoulTime(row.targetCloseAt));
  if (row.n != null) definition(list, '2026년 검증 표본 수', formats.count.format(row.n));
  if (row.score != null) definition(list, model === 'B' ? '종가 평균 절대 오차' : '브라이어 점수',
    model === 'B' ? points(row.score) : formats.points.format(row.score));
  body.append(list, chips('관련 시장 지표', inputsLink(ctx, market, model, row)));
  return disclosure('모델 정보', body);
}
function detailBody(feeds, market, model, state, ctx, archived = false) {
  const body = el('div', null, 'forecast-body');
  const {value: row} = state;
  if (!row) return body;
  const dateInfo = el('dl', null, 'forecast-definitions');
  definition(dateInfo, '대상 거래일', row.targetDate);
  definition(dateInfo, '기준 종가일', row.asOf);
  if (row.status === 'research_only' || row.status === 'not_triggered') {
    definition(dateInfo, '발행 시각', seoulTime(row.issued ?? row.generatedAt));
  } else if (row.checkedAt != null) {
    definition(dateInfo, '공개 상태 확인', seoulTime(row.checkedAt));
  }
  body.append(dateInfo);
  if (state.reviewed) body.append(el('p', '장전 점검본', 'eyebrow'));
  if (archived) body.append(caption(row.status === 'not_triggered' ? '급등락 발동 조건 미충족 · 지난 예측' : stageLabel(row) + ' · 지난 예측'));
  if (row.status === 'not_triggered') {
    body.append(caption('기준일에 코스피와 코스닥 모두 ±3% 발동 기준에 도달하지 않았습니다.'));
  } else if (row.status === 'research_only') {
    const actual = verifiedForecastClose(feeds.close[market], row, feeds.now);
    if (model === 'C') body.append(el('p', `±${Math.round(row.threshold * 100)}% 기준`, 'eyebrow'));
    body.append(oddsBlock(row, model), gradeBlock(row));
    if (row.reconstructed && row.expected != null) body.append(caption('기준일 자료로 예상 종가와 구간을 사후 재구성했습니다.'));
    body.append(priceValues(row, actual, model));
    if (actual !== null) {
      const grade = row.close > 0 ? forecastGrade(actual / row.close - 1) : null;
      body.append(el('p', '대상일 확인 종가 ' + points(actual), 'forecast-result'));
      if (grade) body.append(caption('실제 결과 ' + gradeLabel(grade)));
    } else {
      const status = row.targetCloseAt == null ? '대상 장마감 시각 미확인'
        : feeds.now < row.targetCloseAt ? '대상 장마감 전' : '대상일 확인 종가 대기';
      body.append(caption('실제 종가 비교 · ' + status));
    }
  } else if (row.reference) {
    const reference = el('div', null, 'forecast-body');
    const data = el('dl', null, 'forecast-definitions');
    definition(data, '참고 예상 종가', points(row.reference.expected));
    if (row.reference.change != null) definition(data, '참고 예상 등락률', signedReturn(row.reference.change));
    definition(data, '참고 상승 확률', probability(row.reference.pUp));
    definition(data, '참고 하락 확률', probability(row.reference.pDown));
    reference.append(el('p', '연구용 · 기존 보정 결과', 'eyebrow'), data);
    body.append(disclosure('기존 보정 모델 참고값', reference));
  }
  if (row.runId) body.append(metadata(ctx, market, model, row));
  return body;
}
function modelDetail(feeds, market, model, ctx) {
  const state = modelState(feeds, market, model);
  const row = state.value;
  const section = card(`${model} ${titles[model]}`, 'forecast-detail');
  section.dataset.model = model;
  section.append(el('p', visibleStatus(state, feeds), 'eyebrow'));
  if (row?.targetDate && row.targetDate < feeds.day) {
    if (['research_only', 'not_triggered'].includes(row.status)) {
      section.append(disclosure('지난 예측 보기', detailBody(feeds, market, model, state, ctx, true)));
    }
  } else if (row) {
    section.append(detailBody(feeds, market, model, state, ctx));
  }
  if (state.archive) section.append(disclosure('지난 A 예측 보기',
    detailBody(feeds, market, model, {value: state.archive}, ctx, true)));
  if (state.reviewedArchive) {
    const reviewed = state.reviewedArchive;
    section.append(disclosure(`장전 점검본 보기 · ${reviewed.targetDate}`,
      detailBody(feeds, market, model, {value: reviewed}, ctx, true)));
  }
  const related = row?.targetDate && row.targetDate >= feeds.day ? row : null;
  section.append(chips('모델 관련 지표 바로가기', inputsLink(ctx, market, model, related)));
  return section;
}

export async function renderReport(container, ctx, market, model) {
  const [feeds, history] = await Promise.all([readForecastFeeds(ctx), safeGet(ctx, 'market-chart-history.json')]);
  const selected = Object.hasOwn(titles, model) ? model : 'B';
  const current = card(null, 'forecast-report-close');
  const state = feeds.close[market];
  current.append(closeHeadline(state), caption(dayCheck(feeds, market)));
  const details = el('dl', null, 'forecast-definitions');
  definition(details, '게시 시각', seoulTime(state.value?.publishedAt));
  definition(details, '수신 시각', seoulTime(state.value?.receivedAt));
  definition(details, '자료 검증 시각', seoulTime(state.value?.checkedAt));
  if (details.childElementCount) current.append(details);
  current.append(chips('투자자 수급 바로가기', link(names[market] + ' 투자자 수급 보기', ctx.link('flow/' + market))));
  container.append(chips('종합 지수 선택', ...broadMarkets.map(index => currentLink(names[index],
    ctx.link(`report/${index}/${selected}`), index === market))), current, modelNav(ctx, market, selected),
    modelDetail(feeds, market, selected, ctx), historyBlock(market, history, feeds.now), investmentNote());
}

export async function renderBenchmarks(container, ctx, market) {
  const [rawList, history, benchmark] = await Promise.all([safeGet(ctx, 'index_constituents.json'),
    safeGet(ctx, 'market-chart-history.json'), safeGet(ctx, 'benchmark_forecasts.json')]);
  const now = ctx.now().valueOf();
  const node = card('지수 차트');
  const chart = el('div');
  chartMarket(chart, market, history, now, benchmark);
  if (chart.childElementCount) node.append(chart);
  node.append(chips('대표 지수 차트', sourceChartLink(market)));
  const list = card('구성 종목', 'forecast-constituents');
  const constituents = benchmarkConstituents(rawList, market, seoulDay(now));
  if (!constituents) {
    list.append(caption('구성 종목을 불러오지 못했습니다.'));
  } else {
    const {asOf, items} = constituents;
    list.append(el('p', `명단 기준일 ${asOf} · ${formats.count.format(items.length)}종목`, 'eyebrow'));
    const label = el('label', '종목명 또는 종목 코드', 'forecast-stock-search');
    const input = el('input');
    input.type = 'search';
    input.placeholder = '종목 검색';
    label.append(input);
    const results = el('p', null, 'muted');
    results.setAttribute('role', 'status');
    results.hidden = true;
    const rows = el('ul', null, 'forecast-stock-list');
    const listItems = items.map(({name, code}) => {
      const item = el('li');
      item.append(el('span', name), el('small', code));
      rows.append(item);
      return {text: (name + ' ' + code).toLocaleLowerCase('ko-KR'), item};
    });
    input.addEventListener('input', () => {
      const search = input.value.trim().toLocaleLowerCase('ko-KR');
      let count = 0;
      for (const {item, text} of listItems) {
        item.hidden = !text.includes(search);
        if (!item.hidden) count++;
      }
      results.hidden = !search;
      results.textContent = search ? `검색 결과 ${formats.count.format(count)}종목` : '';
    });
    list.append(label, results, rows);
  }
  container.append(chips('대표 지수 선택', ...benchmarks.map(index => currentLink(names[index],
    ctx.link('benchmarks/' + index), index === market))), node, list, el('p', responsibility, 'responsibility'));
}
