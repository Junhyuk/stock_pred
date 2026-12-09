import { chartDate, renderChart } from './chart.js';

const markets = ['KOSPI', 'KOSDAQ'];
const investors = [
  { key: 'institution_eok', label: '기관', color: '#68d6c9' },
  { key: 'personal_eok', label: '개인', color: '#ff9ca3' },
  { key: 'foreign_eok', label: '외국인', color: '#9ac0ff' },
];
const averageColor = '#d3acff';
const pageSize = 10;
const trendPresets = [{ label: '전체', period: 'ALL' }, { label: '60거래일', period: 60 }, { label: '20거래일', period: 20 }];
const dailyPresets = [10, 20, 40, 60].map(period => ({ label: `${period}거래일`, period }));

function el(tag, name, text) {
  const node = document.createElement(tag);
  if (name) node.className = name;
  if (text !== undefined) node.textContent = text;
  return node;
}

function btn(text) {
  const node = el('button', '', text);
  node.type = 'button';
  return node;
}

function card(name, title, heading = 'h3') {
  const node = el('section', `rf-card${name ? ` ${name}` : ''}`);
  if (title) node.append(el(heading, '', title));
  return node;
}

export function flowHistory(release, market) {
  if (release?.schema_version !== 'kospi_investor_flow_chart_v1' || release.unit !== '억원' ||
      release.source !== 'naver_investor_trend_unofficial' || release.production_weight !== 0 ||
      release.average_sessions !== 20 || !chartDate(release.window_start) ||
      chartDate(release.window_start) !== release.window_start || !Number.isFinite(Date.parse(release.snapshot_received_at))) return [];
  const rows = release.markets?.[market]?.sessions;
  if (!Array.isArray(rows)) return [];
  const scoped = rows.filter(row => !row || !chartDate(row.date) || row.date >= release.window_start);
  if (scoped.length < 20 || scoped.length > 640 || !scoped.every((row, index) => row && chartDate(row.date) === row.date &&
      (!index || scoped[index - 1].date < row.date) && investors.every(({ key }) => Number.isFinite(row[key])))) return [];
  const provisional = new Set(Array.isArray(release.provisional_dates) ? release.provisional_dates : []);
  const points = [];
  const running = investors.map(() => 0);
  for (const row of scoped) {
    const day = { date: row.date, provisional: provisional.has(row.date), daily: [], cumulative: [], average: [] };
    investors.forEach(({ key }, index) => {
      day.daily[index] = row[key];
      running[index] = Math.round((running[index] + row[key]) * 10) / 10;
      day.cumulative[index] = running[index];
      day.average[index] = points.length < 19 ? null :
        (points.slice(-19).reduce((total, point) => total + point.cumulative[index], 0) + running[index]) / 20;
    });
    points.push(day);
  }
  return points;
}

function amount(value, digits = 1) {
  if (!Number.isFinite(value)) return '—';
  return `${value > 0 ? '+' : ''}${(Object.is(value, -0) ? 0 : value).toLocaleString('ko-KR', { maximumFractionDigits: digits })}`;
}

function compact(value) {
  if (!Number.isFinite(value)) return '—';
  return Math.abs(value) >= 500
    ? `${amount(value / 10000, Math.abs(value) >= 10000 ? 2 : 3)}조원`
    : `${amount(value)}억원`;
}

function recent(points, index, count) {
  return points.length >= count ? points.slice(-count).reduce((sum, point) => sum + point.daily[index], 0) : null;
}

function changeTone(value) {
  if (value > 0) return 'rf-buy';
  if (value < 0) return 'rf-sell';
  return '';
}

function table(title, first, columns) {
  const wrapper = el('div', 'rf-table-wrap');
  wrapper.tabIndex = 0;
  wrapper.setAttribute('role', 'region');
  wrapper.setAttribute('aria-label', title);
  const grid = el('table', 'rf-table');
  grid.append(el('caption', 'rc-sr', title));
  const head = el('thead');
  const headings = el('tr');
  for (const label of [first, ...columns]) {
    const cell = el('th', '', label);
    cell.scope = 'col';
    headings.append(cell);
  }
  const body = el('tbody');
  head.append(headings);
  grid.append(head, body);
  wrapper.append(grid);
  return { wrapper, body };
}

function tableRow(label, values, digits = 1, colored = () => false) {
  const row = el('tr');
  const name = el('th', '', label);
  name.scope = 'row';
  row.append(name);
  values.forEach((value, index) => row.append(el('td', colored(index) ? changeTone(value) : '', amount(value, digits))));
  return row;
}

function historyTable(points, series, title, digits, getValues, colored) {
  const { wrapper, body } = table(title, '거래일', series);
  const component = el('div', 'rf-history');
  const pages = Math.ceil(points.length / pageSize);
  const navigation = el('div', 'rf-pages');
  const newest = btn('최신');
  const previous = btn('‹ 최근');
  const next = btn('과거 ›');
  const oldest = btn('처음');
  const status = el('span', 'rf-page-count');
  status.setAttribute('aria-live', 'polite');
  navigation.append(newest, previous, status, next, oldest);
  component.append(wrapper, navigation);
  let page = 0;
  const latestFirst = [...points].reverse();
  function display(nextPage) {
    page = nextPage;
    const shown = latestFirst.slice(page * pageSize, (page + 1) * pageSize);
    body.replaceChildren(...shown.map(day => tableRow(`${day.date}${day.provisional ? ' · 잠정' : ''}`, getValues(day), digits, colored)));
    status.textContent = `${page + 1} / ${pages}쪽`;
    newest.disabled = previous.disabled = page === 0;
    oldest.disabled = next.disabled = page === pages - 1;
  }
  newest.addEventListener('click', () => display(0));
  previous.addEventListener('click', () => display(page - 1));
  next.addEventListener('click', () => display(page + 1));
  oldest.addEventListener('click', () => display(pages - 1));
  display(0);
  return component;
}

function totalsCard(points) {
  const summary = card('rf-recent', '최근 순매수 합계');
  summary.append(el('p', 'rf-subtle', '단위 억원'));
  const { wrapper, body } = table('최근 순매수 합계, 단위 억원', '기간', investors.map(row => row.label));
  for (const count of [5, 20]) {
    body.append(tableRow(`${count}거래일`, investors.map((_, index) => recent(points, index, count)), 1, () => true));
  }
  summary.append(wrapper);
  return summary;
}

function valueList(values) {
  const list = el('dl', 'rf-values');
  for (const [label, value] of values) {
    const pair = el('div');
    pair.append(el('dt', '', label), el('dd', changeTone(value), compact(value)));
    list.append(pair);
  }
  return list;
}

function trendSeries(points, index, includeAverage = true) {
  const { label, color } = investors[index];
  const line = { label: `${label} 누적`, color, points: points.map(row => ({ date: row.date, value: row.cumulative[index] / 10000 })) };
  return includeAverage ? [line, {
    label: '4주 이동평균', color: averageColor, dashed: true,
    points: points.map(row => ({ date: row.date, value: row.average[index] === null ? null : row.average[index] / 10000 })),
  }] : [line];
}

const trendFormat = (value, series) => `${amount(value * 10000, series.dashed ? 3 : 1)}억원`;

function basis(points, close) {
  const latest = points.at(-1);
  const copy = el('div', 'rf-basis');
  copy.append(el('span', '', `기준일 ${latest.date}`));
  if (latest.provisional) copy.append(el('span', 'rf-flag', '잠정'));
  if (close && close > latest.date) copy.append(el('span', 'rf-flag', '최신 종가보다 이전 수급'));
  return copy;
}

function emptyMarket() {
  return card('rf-empty', '수급 자료를 불러오지 못했습니다.');
}

function marketOverview(market, points, close, selectedMarket) {
  const section = el('section', 'rf-market');
  section.dataset.market = market;
  section.dataset.selected = String(market === selectedMarket);
  const header = el('header', 'rf-market-head');
  header.append(el('h2', '', market));
  section.append(header);
  if (!points.length) {
    section.append(emptyMarket());
    return section;
  }
  const latest = points.at(-1);
  header.append(basis(points, close));
  header.append(el('p', 'rf-subtle', `누적 시작 ${points[0].date} · ${points.length}거래일`));
  section.append(totalsCard(points));
  investors.forEach(({ label, color }, index) => {
    const title = `${label} 누적 순매수`;
    const trend = card('rf-trend', title);
    trend.style.setProperty('--investor', color);
    renderChart(trend, { series: trendSeries(points, index), label: `${market} ${title}`, unit: '조원',
      period: 'ALL', presets: trendPresets, zeroLine: true, formatValue: trendFormat });
    trend.append(valueList([
      ['최신 누적', latest.cumulative[index]], ['기준일', latest.daily[index]],
      ['전 거래일', points.at(-2)?.daily[index]],
    ]));
    section.append(trend);
  });
  const history = el('details', 'rf-card rf-cumulative-history');
  history.append(el('summary', '', '날짜별 누적 순매수'));
  history.append(el('p', 'rf-subtle', '단위 억원 · 최신순'));
  history.append(historyTable(points, investors.map(o => o.label), '날짜별 누적 순매수, 단위 억원', 1, row => row.cumulative));
  section.append(history);
  return section;
}

function navButtons(parent, choices, name, update) {
  const group = el('div', 'rf-segments');
  group.setAttribute('role', 'group');
  group.setAttribute('aria-label', name);
  const buttons = choices.map(([key, label]) => {
    const node = btn(label);
    node.addEventListener('click', () => update(key));
    group.append(node);
    return [key, node];
  });
  parent.append(group);
  return key => buttons.forEach(([id, node]) => node.setAttribute('aria-pressed', String(id === key)));
}

function dailyCharts(market, points) {
  const daily = card('rf-daily-chart', '당일 순매수 · 투자자별 막대');
  const charts = el('div', 'rf-bars');
  const sum = el('p', 'rf-daily-total');
  const source = investors.map(({ label, color }, index) => ({ label, color,
    points: points.map(row => ({ date: row.date, value: row.daily[index] })) }));
  const dateRows = new Map(points.map(row => [row.date, row]));
  let selected = points.at(-1).date;
  let windowRange = null;
  function select(date) {
    selected = date;
    const row = dateRows.get(date);
    if (!row) return;
    const total = row.daily.reduce((value, net) => value + net, 0);
    sum.textContent = `${date}${row.provisional ? ' · 잠정' : ''} 세 투자자 합계 ${amount(total)}억원`;
  }
  const toggle = navButtons(daily, [['stacked', '합쳐 보기'], ['split', '나눠 보기']], `${market} 막대 배치`, layout);
  daily.append(charts, sum, el('p', 'rf-subtle', '0선 위는 순매수, 아래는 순매도입니다. 세 투자자 합계에서 기타법인 순매수는 제외합니다.'));
  function layout(mode) {
    toggle(mode);
    const split = mode === 'split';
    charts.replaceChildren();
    const panels = [];
    function syncRange(range, owner) {
      windowRange = range;
      panels.forEach(({ controller }, index) => { if (index !== owner) controller?.setRange(range); });
    }
    const scale = (start, end) => {
      const values = points.filter(day => day.date >= start && day.date <= end).flatMap(day => day.daily);
      return [Math.min(0, ...values), Math.max(0, ...values)];
    };
    for (const [index, series] of (split ? source.map(row => [row]) : [source]).entries()) {
      const box = el('div', 'rf-bar-panel');
      if (split) box.append(el('h4', '', series[0].label));
      const controller = renderChart(box, {
        series, mode: 'bar', stacked: !split, yDomain: split ? scale : null, period: 20, presets: dailyPresets,
        controls: index === 0, showRange: index === 0, label: `${market} ${split ? series[0].label : '투자자별'} 당일 순매수`,
        unit: '억원', height: split ? 138 : 214, formatValue: value => `${amount(value)}억원`,
        onRangeChange: range => syncRange(range, index),
        onSelect(date) {
          select(date);
          panels.forEach(({ controller: peer }, target) => { if (target !== index) peer?.setSelection(date); });
        },
      });
      panels.push({ controller });
      if (windowRange) controller?.setRange(windowRange);
      controller?.setSelection(selected);
      charts.append(box);
    }
    select(selected);
  }
  layout('stacked');
  return daily;
}

function dailyDetail(market, points, close) {
  const section = el('section', 'rf-daily');
  const head = el('header', 'rf-market-head');
  head.append(el('h2', '', market));
  section.append(head);
  if (!points.length) {
    section.append(emptyMarket());
    return section;
  }
  head.append(basis(points, close));
  const latest = points.at(-1);
  const highlights = el('div', 'rf-highlights');
  const trend = card('rf-detail-trend');
  let compare = false;
  let investor = 2;
  investors.forEach(({ label, color }, index) => {
    const summary = card('rf-highlight');
    summary.style.setProperty('--investor', color);
    const choose = btn(label);
    choose.className = 'rf-investor-choice';
    choose.addEventListener('click', () => {
      investor = index;
      compare = false;
      setType('trend');
    });
    summary.append(choose, valueList([
      ['기준일', latest.daily[index]], ['전 거래일', points.at(-2)?.daily[index]],
      ['최근 5일', recent(points, index, 5)], ['최근 20일', recent(points, index, 20)],
    ]));
    highlights.append(summary);
  });
  const history = card('rf-daily-history', '거래일별 수급 표');
  const historyData = el('div');
  history.append(el('p', 'rf-subtle', '단위 억원 · 최신순'), historyData);
  section.append(highlights);
  const chooseType = navButtons(section, [['bars', '일별 막대'], ['trend', '누적 추이']], `${market} 상세 차트`, setType);
  const bars = dailyCharts(market, points);
  section.append(bars, trend, history);

  function setType(type) {
    chooseType(type);
    bars.hidden = type !== 'bars';
    trend.hidden = type !== 'trend';
    highlights.querySelectorAll('button').forEach((node, index) => {
      node.setAttribute('aria-pressed', String(type === 'trend' && !compare && investor === index));
    });
    if (type === 'trend') {
      const title = compare ? '투자자별 누적 순매수 비교' : `${investors[investor].label} 누적 순매수`;
      const toggle = btn('세 투자자 비교');
      toggle.setAttribute('aria-pressed', String(compare));
      toggle.addEventListener('click', () => { compare = !compare; setType('trend'); trend.querySelector('button')?.focus(); });
      trend.replaceChildren(el('h3', '', title), toggle);
      const series = compare ? investors.flatMap((_, index) => trendSeries(points, index, false)) : trendSeries(points, investor);
      renderChart(trend, { series, unit: '조원', label: `${market} ${title}`, period: 'ALL', presets: trendPresets,
        formatValue: trendFormat, zeroLine: true });
    }
    const across = type === 'bars' || compare;
    historyData.replaceChildren(historyTable(points, across ? investors.map(row => row.label) : ['당일', '누적', '20일 평균'],
      '거래일별 수급, 단위 억원', across ? 1 : 3, row => type === 'bars' ? row.daily : compare ? row.cumulative :
        [row.daily[investor], row.cumulative[investor], row.average[investor]], column => type === 'bars' || (!compare && column === 0)));
  }
  setType('bars');
  return section;
}

function sourceCard(data) {
  const source = card('rf-source', '자료 안내', 'h2');
  const received = new Date(data?.snapshot_received_at);
  const receipt = [];
  if (data?.snapshot_received_at && Number.isFinite(+received)) {
    const time = received.toLocaleString('ko-KR', { timeZone: 'Asia/Seoul', dateStyle: 'medium', timeStyle: 'short' });
    receipt.push(`수신 ${time} KST`);
  }
  if (Array.isArray(data?.provisional_dates) && data.provisional_dates.some(chartDate)) receipt.push('잠정 거래일 포함');
  if (receipt.length) source.append(el('p', 'rf-subtle', receipt.join(' · ')));
  source.append(el('p', 'rf-subtle', '거래소 확정 통계와 차이가 생길 수 있습니다. 누적은 공개 자료의 첫 거래일부터 합산합니다. 4주 이동평균은 누적 순매수의 최근 20거래일 평균입니다. 기관은 금융투자·보험·투신·사모·은행·기타금융·연기금을 합산하고 외국인은 기타외국인을 포함합니다.'));
  return source;
}

export async function renderFlow(container, ctx, market = 'KOSPI') {
  const current = markets.includes(market) ? market : 'KOSPI';
  const loading = el('p', 'rf-subtle', '수급 자료를 불러오는 중…');
  loading.setAttribute('role', 'status');
  container.append(loading);
  const [data, closes] = await Promise.all([
    ctx.get('data/kospi_investor_flow_chart.json').catch(() => null),
    ctx.get('data/market_closes.json').catch(() => null),
  ]);
  const kstToday = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit', day: '2-digit' }).format(ctx.now());
  const latestClose = key => {
    const row = closes?.markets?.[key];
    return ['verified', 'single_source', 'stale'].includes(row?.status) && Number.isFinite(row.close) &&
      chartDate(row.session_date) && row.session_date <= kstToday ? row.session_date : null;
  };
  const flow = el('div', 'rf');
  const marketTabs = el('nav', 'rf-market-tabs rf-segments');
  marketTabs.setAttribute('aria-label', '수급 시장');
  const links = markets.map(key => {
    const tab = el('a', '', key);
    if (key === current) tab.setAttribute('aria-current', 'page');
    marketTabs.append(tab);
    return [key, tab];
  });
  const selectMode = navButtons(flow, [['overview', '누적 순매수'], ['daily', '일별·상세']], '수급 보기', setMode);
  const overview = el('div', 'rf-overview');
  const points = new Map(markets.map(key => [key, flowHistory(data, key)]));
  const detail = el('div', 'rf-detail');
  flow.append(marketTabs, overview, detail, sourceCard(data));
  function setMode(mode) {
    flow.dataset.mode = mode;
    selectMode(mode);
    overview.hidden = mode !== 'overview';
    detail.hidden = mode !== 'daily';
    for (const [key, tab] of links) tab.href = ctx.link(`flow/${key}${mode === 'daily' ? '?view=daily' : ''}`);
    if (mode === 'overview' && !overview.childElementCount) {
      overview.append(...markets.map(key => marketOverview(key, points.get(key), latestClose(key), current)));
    }
    if (mode === 'daily' && !detail.childElementCount) detail.append(dailyDetail(current, points.get(current), latestClose(current)));
  }
  setMode(ctx.query?.get('view') === 'daily' ? 'daily' : 'overview');
  loading.replaceWith(flow);
}
