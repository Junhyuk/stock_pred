import { renderChart } from './chart.js';
import {
  CREDIT_SERIES, FEATURED, TENORS, creditSnapshot, getEconomicCalendar, getMarketCatalog,
  indexOnCommonDay, isDate, mergeCreditHistory, normalizeQuote, periodStart, seoulDate,
  sessionReturns, yieldMaturities,
} from './markets-data.js';

const CREDIT_CATEGORY = '신용·CFD';
const CATEGORY_IDS = {
  '국내 지수': 'domestic', '해외 지수': 'global', '환율·원자재': 'fx-commodities',
  '금리': 'rates', '경제지표': 'economy', '수급': 'flows', [CREDIT_CATEGORY]: 'balances',
  '파생상품 통계': 'derivatives',
};
const PERIODS = [
  ['1M', '1개월'], ['3M', '3개월'], ['6M', '6개월'], ['1Y', '1년'], ['3Y', '3년'], ['ALL', '전체'],
];
const STATUS = { stale: '이전 자료', pending: '발표 대기', unavailable: '현재 자료 없음' };
const COUNTRIES = { KR: '한국', US: '미국', JP: '일본', EA: '유로지역', EU: '유로지역' };
const BASIS = {
  session_date: '거래일', reference_month: '기준월', effective_date: '적용일',
  settlement_date: '결제일', observation_date: '관측일',
};
const UNITS = {
  percent: '%', index: 'pt', index_points: 'pt', KRW: '원', krw: '원', USD: 'USD',
  'USD/bbl': '달러/배럴', 'USD/oz': '달러/온스', 'USD/lb': '달러/파운드',
  thousand_persons: '천 명', ratio: '비율',
};
const currency = new Intl.NumberFormat('ko-KR', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const numbers = new Intl.NumberFormat('ko-KR', { maximumFractionDigits: 8 });
const color = { buy: '#ff9994', sell: '#90bfff', SKHY: '#79dfc5', KORU: '#edc58d' };

function node(tag, text, className) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (className) el.className = className;
  return el;
}

function section(tag, label, id, className = 'card') {
  const el = node('section', null, className);
  el.id = id;
  const title = node(tag, label);
  title.tabIndex = -1;
  el.append(title);
  return el;
}

function status(message, warning = false) {
  return node('p', message, warning ? 'market-warning' : 'muted');
}

function button(label, action) {
  const el = node('button', label);
  el.type = 'button';
  el.addEventListener('click', action);
  return el;
}

function jump(id) {
  const target = document.getElementById(id);
  if (!target) return;
  target.firstElementChild?.focus({ preventScroll: true });
  target.scrollIntoView({ block: 'start' });
}

function select(label, options, selected, callback) {
  const wrapper = node('label', null, 'market-field');
  const input = node('select');
  for (const [value, name] of options) input.add(new Option(name, value));
  if (selected != null) input.value = selected;
  input.addEventListener('change', () => callback(input.value));
  wrapper.append(node('span', label), input);
  return { wrapper, input };
}

function jumpSelect(label, items) {
  const { wrapper, input } = select(label, [['', '지표 선택'], ...items], '', (id) => {
    if (id) jump(id);
    input.value = '';
  });
  return wrapper;
}

function sharedPeriod() {
  let value = '1Y';
  const subscribers = new Set();
  return {
    get value() { return value; },
    set(valueToUse) {
      value = valueToUse;
      subscribers.forEach((apply) => apply(value));
    },
    subscribe(apply) { subscribers.add(apply); },
  };
}

function lazyLoader() {
  const callbacks = new WeakMap();
  const run = (el) => {
    const load = callbacks.get(el);
    callbacks.delete(el);
    observer?.unobserve(el);
    if (load) {
      el.replaceChildren(status('차트 자료를 불러오는 중입니다.'));
      Promise.resolve().then(load).catch(() => {
        el.replaceChildren(status('이 차트의 자료를 불러오지 못했습니다.', true));
      });
    }
  };
  const observer = typeof IntersectionObserver === 'function' ? new IntersectionObserver((entries) => {
    entries.filter((entry) => entry.isIntersecting).forEach(({ target }) => run(target));
  }, { rootMargin: '320px 0px' }) : null;
  return (el, load) => {
    callbacks.set(el, load);
    el.classList.add('market-lazy');
    el.append(button('차트 불러오기', () => run(el)));
    observer?.observe(el);
  };
}

function unit(item) { return UNITS[item] ?? item ?? ''; }
function readable(value, valueUnit) {
  if (!Number.isFinite(value)) return '자료 없음';
  const suffix = unit(valueUnit);
  return numbers.format(value) + (suffix === '%' ? '%' : suffix ? ' ' + suffix : '');
}
function dateLabel(date, basis) {
  return basis === 'reference_month' ? date?.slice(0, 7) : date;
}
function timeLabel(value) {
  const date = new Date(value);
  return value && Number.isFinite(date.getTime()) ?
    date.toLocaleString('sv-SE', { timeZone: 'Asia/Seoul', hour12: false }).slice(0, 16) + ' KST' : null;
}

function chartOptions(item, extra = {}) {
  return {
    label: item.label,
    unit: unit(item.unit),
    period: '1Y',
    presets: PERIODS.map(([period, label]) => ({ period, label })),
    mode: item.chart_kind,
    ...extra,
  };
}

function syncedChart(host, options, points, shared, monthly = false) {
  const first = points.find((point) => point.value !== null)?.date;
  const last = points.findLast((point) => point.value !== null)?.date;
  const explicitRange = (value) => typeof value === 'object' ? value : {
    start: periodStart(last, value, monthly) || first, end: last,
  };
  const initial = typeof shared.value === 'object' || monthly ? explicitRange(shared.value) : shared.value;
  const chart = renderChart(host, { ...options, period: initial });
  if (chart) shared.subscribe((value) => chart.setRange(explicitRange(value)));
}

function renderQuote(box, quote, name, cached, shared) {
  if (!quote) {
    box.append(status('해외 시세 자료를 불러오지 못했습니다.', true));
    return;
  }
  const close = quote.points.at(-1);
  const latest = node('p', currency.format(close.value) + ' USD', 'metric');
  latest.style.color = color[name];
  box.append(latest, status([name, quote.market, '미국 거래일 ' + close.date].join(' · ')));
  if (cached || quote.status === 'stale') box.append(status('이전 시세', true));
  box.append(status('주식분할 반영 · 배당 미반영'));
  const checked = timeLabel(quote.checked_at);
  if (checked) box.append(status('해외 시세 발행처 확인 ' + checked));
  const plot = node('div');
  box.append(plot);
  syncedChart(plot, chartOptions({ label: FEATURED[name].label, unit: 'USD' }, {
    series: [{ label: name, points: quote.points, color: color[name] }],
  }), quote.points, shared);
}

async function loadQuotes(root, ctx, shared) {
  const data = await ctx.get('data/overseas-market-prices.json').catch(() => null);
  for (const name of Object.keys(FEATURED)) {
    const box = root.querySelector('#quote-' + name);
    let previous;
    try { previous = JSON.parse(localStorage.getItem('radar-quote-' + name)); } catch { /* storage can be disabled */ }
    const current = normalizeQuote(data, name);
    const old = normalizeQuote(previous, name);
    const useCurrent = current && (!old || (current.last_session >= old.last_session &&
      Date.parse(current.generated_at) >= Date.parse(old.generated_at) && Date.parse(current.checked_at) >= Date.parse(old.checked_at)));
    if (useCurrent) {
      try {
        localStorage.setItem('radar-quote-' + name, JSON.stringify({ ...data, instruments: { [name]: data.instruments[name] } }));
      } catch { /* storage can be disabled */ }
    }
    box.lastElementChild.remove();
    renderQuote(box, useCurrent ? current : old, name, !useCurrent, shared);
  }
}

function balanceGroup(id) {
  if (Object.hasOwn(CREDIT_SERIES, id) || id.startsWith('official_margin_credit_balance_')) return 'settlement';
  if (id.startsWith('cfd_disclosed_')) return 'disclosed';
  if (/^cfd_(with|without)_margin_/.test(id)) return 'notional';
  return '';
}
const BALANCE_GROUPS = [
  ['settlement', '신용융자 잔고'],
  ['notional', 'CFD 매수·매도 명목잔고'],
  ['disclosed', '국내 공시 종목 CFD 잔고'],
];

function displaySeries(item) {
  const id = item.id;
  const credit = Object.hasOwn(CREDIT_SERIES, id) ? CREDIT_SERIES[id] : null;
  if (credit) return {
    ...item, label: credit.label + ' · 신용융자 잔고', date_basis: 'settlement_date',
    note: '결제일 기준이며 공표까지 시차가 있습니다.',
  };
  if (id.startsWith('official_margin_credit_balance_')) return {
    ...item, date_basis: 'observation_date', note: '공식 출처에서 수집한 관측 잔고를 별도로 표시합니다.',
  };
  if (balanceGroup(id) === 'disclosed') return {
    ...item, label: item.label + ' · 매수·매도 미분류',
    note: '해당 시장에서 공시된 국내 종목의 잔고를 합산합니다.',
  };
  return item;
}

function cumulativeFlow(points) {
  let sum = 0;
  let window = [];
  return points.map(({ date, value }) => {
    if (value === null) {
      sum = 0;
      window = [];
      return { date, value: null, average: null };
    }
    sum += value;
    window.push(sum);
    if (window.length > 20) window.shift();
    return { date, value: sum, average: window.length === 20 ? window.reduce((a, b) => a + b, 0) / 20 : null };
  });
}

function periodPicker(value, callback, shared = null, label = '조회 기간') {
  const panel = node('div', null, 'market-period');
  const custom = node('div', null, 'market-fields');
  const inputs = ['시작일', '종료일'].map((name) => {
    const label = node('label', null, 'market-field');
    const input = node('input');
    input.type = 'date';
    label.append(node('span', name), input);
    custom.append(label);
    return input;
  });
  const selection = select(label, [...PERIODS, ['custom', '직접 선택']], value, (period) => {
    custom.hidden = period !== 'custom';
    if (period !== 'custom') callback(period);
  });
  const feedback = status('');
  feedback.setAttribute('role', 'status');
  custom.append(button('기간 적용', () => {
    const [start, end] = inputs.map((input) => input.value);
    feedback.textContent = '';
    if (!isDate(start) || !isDate(end) || start > end) {
      feedback.textContent = '시작일과 종료일을 순서대로 선택해 주세요.';
      return;
    }
    callback({ start, end });
  }), feedback);
  function sync(period) {
    const explicit = typeof period === 'object';
    selection.input.value = explicit ? 'custom' : period;
    custom.hidden = !explicit;
    if (explicit) {
      inputs[0].value = period.start;
      inputs[1].value = period.end;
    }
  }
  sync(value);
  shared?.subscribe((period) => { sync(period); callback(period); });
  panel.append(selection.wrapper, custom);
  return panel;
}

function filtered(points, period, last) {
  const start = typeof period === 'object' ? period.start : periodStart(last, period);
  const end = typeof period === 'object' ? period.end : last;
  return points.filter((point) => point.date >= start && point.date <= end);
}

function flowChart(host, item, points, shared) {
  let mode = 'cumulative';
  let period = shared.value;
  const plot = node('div');
  const help = status('');
  const cumulativeHistory = cumulativeFlow(points);
  const draw = () => {
    const latest = points.findLast((point) => point.value !== null).date;
    const window = filtered(points, period, latest);
    const cumulative = filtered(cumulativeHistory, period, latest);
    const average = {
      label: '누적 20회 이동평균', points: cumulative.map(({ date, average }) => ({ date, value: average })),
    };
    const series = {
      daily: [{ label: item.label, points: window, type: 'bar' }],
      cumulative: [{ label: item.label + ' 누적', points: cumulative }, average],
      average: [average],
    };
    help.textContent = mode === 'daily' ? '' : '전체 이력의 첫 관측부터 합산합니다. 누락 이후에는 다시 시작하며 이동평균에는 연속된 누적값 20개를 사용합니다.';
    plot.replaceChildren();
    renderChart(plot, chartOptions(item, {
      series: series[mode], controls: false, period: 'ALL', mode: mode === 'daily' ? 'bar' : 'line', zeroLine: true,
    }));
  };
  const selector = select('표시 방식', [['cumulative', '누적'], ['daily', '일별'], ['average', '누적 20회 평균']], mode, (value) => {
    mode = value;
    draw();
  });
  const ranges = periodPicker(period, (value) => { period = value; draw(); }, shared);
  host.append(selector.wrapper, ranges, help, plot);
  draw();
}

function renderSeries(rawItem, history, creditRequest, lazy, shared) {
  const item = displaySeries(rawItem);
  const isCredit = Object.hasOwn(CREDIT_SERIES, item.id);
  const card = section('h3', item.label, 'series-' + item.id, 'card market-series');
  const quote = node('p', null, 'market-reading');
  const freshness = status('');
  const plot = node('div');
  const format = (date, value) => {
    const observed = dateLabel(date, item.date_basis);
    quote.textContent = readable(value, item.unit) + (observed ? ' · ' + (BASIS[item.date_basis] ?? '관측일') + ' ' + observed : '');
  };
  function updateStatus(state) {
    const caption = state === 'pending' ? item.status_label ?? STATUS.pending : STATUS[state];
    freshness.classList.toggle('market-warning', state === 'stale' || state === 'unavailable');
    freshness.textContent = [caption, state === 'pending' && item.expected_date ? '예상 기준일 ' + item.expected_date : ''].filter(Boolean).join(' · ');
  }
  format(item.last_date, item.latest_value);
  updateStatus(item.status);
  card.append(quote, freshness);
  if (item.note) card.append(status(item.note));
  if (item.date_basis === 'effective_date') {
    card.append(status(item.verified_through ? '효력 확인일 ' + item.verified_through : '마지막 적용일 이후 효력 확인일 미공개'));
  }
  card.append(plot);
  if (item.first_date && item.last_date) {
    card.append(status('자료 범위 ' + dateLabel(item.first_date, item.date_basis) + ' ~ ' + dateLabel(item.last_date, item.date_basis)));
  }
  if (isCredit) {
    void creditRequest.then((credit) => {
      const supplemental = mergeCreditHistory(item, [], credit).at(-1);
      if (supplemental) format(supplemental.date, supplemental.value);
      if (item.id !== 'margin_credit_total' || !credit.check) return;
      const checked = timeLabel(credit.check.checked_at);
      if (checked) quote.after(status('잔고 확인 ' + (credit.check.status === 'success' ? '완료' : '실패') + ' · ' + checked));
    });
  }
  if (item.point_count === 0 && !isCredit) {
    plot.append(status('관측값이 없습니다.'));
    return card;
  }
  lazy(plot, async () => {
    let data;
    let failed = false;
    try { data = await history(item.id); } catch { data = { points: [] }; failed = true; }
    const points = isCredit ? mergeCreditHistory(item, data.points, await creditRequest) : data.points;
    plot.replaceChildren();
    if (failed || data.fallback) {
      plot.append(status(failed ? '이 지표의 전체 자료를 불러오지 못했습니다.' : '공개 카탈로그의 관측 이력 표시', failed));
    }
    if (!points.some((point) => point.value !== null)) {
      plot.append(status('관측값이 없습니다.'));
      return;
    }
    if (item.id.startsWith('flow_')) flowChart(plot, item, points, shared);
    else {
      const chart = node('div');
      plot.append(chart);
      syncedChart(chart, chartOptions(item, {
        series: [{ label: item.label, points }],
        zeroLine: item.chart_kind === 'bar',
      }), points, shared, item.date_basis === 'reference_month');
    }
  });
  return card;
}

const COMPARISONS = [
  ['국내 지수', ['kospi', 'kosdaq'], ['base', 'daily', 'weekly', 'monthly', 'volatility']],
  ['미국 지수', ['sp500', 'nasdaq', 'sox'], ['base', 'daily']],
  ['원유', ['wti', 'brent'], ['price', 'base']],
  ['BTC·ETH', ['btc', 'eth'], ['base', 'price']],
  ['금·구리', ['gold', 'copper'], ['base']],
  ['미국 선물', ['es_futures', 'nq_futures'], ['base']],
];
const MODES = {
  base: ['기준 100', ''], price: ['가격', ''], daily: ['1거래일 수익률', '_return'],
  weekly: ['5거래일 수익률', '_return_5d'], monthly: ['20거래일 수익률', '_return_20d'],
  volatility: ['20거래일 변동성', '_volatility'],
};

async function historyGroup(ids, catalog, items) {
  return Promise.all(ids.map(async (id) => {
    const item = items.get(id);
    if (!item) return null;
    try { return { ...item, ...await catalog.history(id) }; } catch { return { ...item, points: [], failed: true }; }
  }));
}

function comparison(host, catalog, items, shared) {
  let group = 0;
  let mode = 'base';
  let period = shared.value;
  let request = 0;
  const plot = node('div', null, 'market-comparison-plot');
  const draw = async () => {
    const ticket = ++request;
    const [name, ids] = COMPARISONS[group];
    const [modeLabel, suffix] = MODES[mode];
    const deriveReturns = name === '미국 지수' && mode === 'daily';
    const wanted = name === '국내 지수' ? ids.map((id) => id + suffix) : ids;
    plot.replaceChildren(status('비교 자료를 불러오는 중입니다.'));
    const rows = await historyGroup(wanted, catalog, items);
    if (ticket !== request) return;
    plot.replaceChildren();
    const available = rows.filter((item) => item?.points.some((point) => point.value !== null));
    const missing = rows.flatMap((item, i) => available.includes(item) ? [] : [item?.label ?? items.get(ids[i])?.label ?? ids[i]]);
    if (missing.length) plot.append(status('자료 없음 · ' + missing.join(' · '), true));
    if (available.length < 2) {
      plot.append(status('비교할 두 개 이상의 관측 이력이 필요합니다.'));
      return;
    }
    const latest = available.map((item) => item.points.findLast((point) => point.value !== null).date).sort().at(-1);
    let points = available.map((item) => filtered(deriveReturns ? sessionReturns(item.points) : item.points, period, latest));
    let displayUnit = unit(available[0].unit);
    if (mode === 'base') {
      const rebased = indexOnCommonDay(points);
      if (!rebased) {
        plot.append(status('선택한 기간에 공통 기준일이 없습니다.'));
        return;
      }
      plot.append(status('공통 기준일 ' + rebased.date + ' = 100 · 각 지표의 실제 관측일만 표시'));
      points = rebased.series;
      displayUnit = '기준 100';
    } else if (new Set(available.map((item) => unit(item.unit))).size !== 1) {
      plot.append(status('같은 단위의 이력으로 비교할 수 없습니다.'));
      return;
    } else if (mode === 'volatility') {
      plot.append(status('최근 20거래일 일간 수익률의 연율화 표준편차 (√252)'));
    } else if (mode === 'price') {
      plot.append(status('관측 가격 · ' + displayUnit));
    } else {
      displayUnit = '%';
      plot.append(status('각 지수의 ' + modeLabel.replace(' 수익률', '') + ' 전 종가 대비 수익률'));
    }
    if (available.some((item) => item.fallback)) plot.append(status('공개 카탈로그의 관측 이력 표시'));
    const chart = node('div');
    plot.append(chart);
    renderChart(chart, {
      label: name + ' · ' + modeLabel, unit: displayUnit, period: 'ALL', controls: false,
      series: available.map((item, i) => ({ label: item.label, points: points[i] })),
    });
  };
  const modePicker = select('비교 방식', [], null, (value) => { mode = value; void draw(); });
  const setModes = () => {
    modePicker.input.replaceChildren(...COMPARISONS[group][2].map((key) => new Option(MODES[key][0], key)));
    mode = modePicker.input.value;
  };
  const groupPicker = select('비교 대상', COMPARISONS.map(([name], i) => [i, name]), group, (value) => {
    group = Number(value);
    setModes();
    void draw();
  });
  setModes();
  const control = node('div', null, 'market-fields');
  control.append(groupPicker.wrapper, modePicker.wrapper, periodPicker(period, (value) => { period = value; void draw(); }, shared));
  host.replaceChildren(control, plot);
  void draw();
}

function maturityChart(rows, day) {
  const points = yieldMaturities(rows.map((row) => row?.points), day);
  const container = node('div', null, 'market-maturity');
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const element = (tag, attrs, text) => {
    const part = document.createElementNS(svg.namespaceURI, tag);
    Object.entries(attrs).forEach(([name, value]) => part.setAttribute(name, value));
    if (text != null) part.textContent = text;
    svg.append(part);
    return part;
  };
  svg.setAttribute('viewBox', '0 0 520 175');
  svg.setAttribute('aria-hidden', 'true');
  const values = points.filter((point) => point.value !== null).map((point) => point.value);
  if (values.length) {
    const min = Math.min(...values);
    const max = Math.max(...values);
    const spread = Math.max(.1, max - min);
    const positions = points.map(({ years, value }) => ({
      x: 55 + (years - 1) * 48,
      y: value === null ? null : 120 - (value - min + spread / 8) / spread * 76,
      years, value,
    }));
    element('line', { x1: 46, y1: 139, x2: 499, y2: 139, class: 'market-maturity-axis' });
    positions.forEach(({ x, y, years, value }, i) => {
      if (y != null) {
        const last = positions[i - 1];
        if (last?.y != null) element('line', { x1: last.x, y1: last.y, x2: x, y2: y, class: 'market-maturity-line' });
        element('circle', { cx: x, cy: y, r: 5 });
        element('text', { x, y: y - 12 }, readable(value, 'percent'));
      }
      element('text', { x, y: 159 }, years + '년');
    });
    container.append(svg);
  }
  const key = node('dl');
  points.forEach(({ years, value }) => {
    const entry = node('div');
    entry.append(node('dt', years + '년'), node('dd', readable(value, 'percent')));
    key.append(entry);
  });
  container.append(key);
  return container;
}

function yieldViews(host, catalog, items, shared) {
  let country = 'KR';
  let mode = 'maturity';
  let period = shared.value;
  let ticket = 0;
  const plot = node('div', null, 'market-comparison-plot');
  const draw = async () => {
    const current = ++ticket;
    plot.replaceChildren(status('국채 금리 자료를 불러오는 중입니다.'));
    const ids = TENORS.map((years) => country.toLowerCase() + '_' + years + 'y');
    const histories = await historyGroup(ids, catalog, items);
    if (ticket !== current) return;
    const valid = histories.map((row) => unit(row?.unit) === '%' ? row : null);
    const dates = [...new Set(valid.flatMap((row) => row?.points.filter((p) => p.value !== null).map((p) => p.date) ?? []))].sort();
    const selected = filtered(dates.map((date) => ({ date })), period, dates.at(-1)).map(({ date }) => date);
    plot.replaceChildren();
    if (!selected.length) {
      plot.append(status('선택한 기간에 국채 관측값이 없습니다.'));
      return;
    }
    plot.append(status(COUNTRIES[country] + ' · 국채 1·3·5·10년 공식 관측 금리 (%)'));
    if (valid.some((item) => item?.fallback)) plot.append(status('공개 카탈로그의 관측 이력 표시'));
    if (mode === 'history') {
      const chart = node('div');
      plot.append(chart);
      renderChart(chart, {
        label: COUNTRIES[country] + ' 국채 금리 추이', unit: '%', period: 'ALL', controls: false,
        series: valid.flatMap((row, i) => row ? [{
          label: TENORS[i] + '년', points: filtered(row.points, period, dates.at(-1)),
        }] : []),
      });
      return;
    }
    let index = selected.length - 1;
    const curve = node('div');
    const navigation = node('div', null, 'market-fields');
    const date = select('같은 기준일', selected.map((day, i) => [i, day]).reverse(), index, (value) => {
      index = Number(value);
      showCurve();
    });
    const back = button('이전 날짜', () => { index--; showCurve(); });
    const forward = button('다음 날짜', () => { index++; showCurve(); });
    function showCurve() {
      date.input.value = index;
      back.disabled = index === 0;
      forward.disabled = index === selected.length - 1;
      curve.replaceChildren(maturityChart(valid, selected[index]));
    }
    navigation.append(date.wrapper, back, forward);
    plot.append(navigation, curve);
    showCurve();
  };
  const controls = node('div', null, 'market-fields');
  controls.append(
    select('국가', Object.entries(COUNTRIES).slice(0, 3), country, (value) => { country = value; void draw(); }).wrapper,
    select('보기', [['maturity', '같은 날 만기 비교'], ['history', '금리 추이']], mode, (value) => { mode = value; void draw(); }).wrapper,
    periodPicker(period, (value) => { period = value; void draw(); }, shared),
  );
  host.replaceChildren(controls, plot);
  void draw();
}

function cfdViews(host, catalog, items, shared) {
  let market = '';
  let definition = 'with';
  let change = false;
  let period = shared.value;
  let ticket = 0;
  const plot = node('div', null, 'market-comparison-plot');
  const sides = ['매수', '매도'];
  const draw = async () => {
    const current = ++ticket;
    const marketLabel = market ? market.slice(1).toUpperCase() : '전체 보고 시장(해외 포함)';
    const ids = ['buy', 'sell'].map((side) => 'cfd_' + definition + '_margin' + market + '_' + side);
    plot.replaceChildren(status('CFD 명목잔고 자료를 불러오는 중입니다.'));
    const rows = await historyGroup(ids, catalog, items);
    if (ticket !== current) return;
    plot.replaceChildren(status(marketLabel + ' · ' + (definition === 'with' ? '증거금 포함' : '증거금 차감')));
    if (change) plot.append(status('매수·매도 각각의 선택 기간 첫 관측값을 기준으로 잔고 차이를 계산합니다.'));
    const latest = rows.flatMap((item) => item?.points.findLast((point) => point.value !== null)?.date ?? []).sort().at(-1);
    const stacked = node('div', null, 'market-cfd-plots');
    rows.forEach((item, i) => {
      const side = node('div');
      side.append(node('h4', sides[i]));
      stacked.append(side);
      if (!item || unit(item.unit) !== '원') {
        side.append(status('잔고 자료 없음'));
        return;
      }
      const points = filtered(item.points, period, latest);
      const observed = points.filter((point) => point.value !== null);
      const latestDate = item.points.findLast((point) => point.value !== null)?.date;
      if (latestDate) side.append(status('최근 관측일 ' + latestDate + (STATUS[item.status] ? ' · ' + STATUS[item.status] : '')));
      if (item.fallback) side.append(status('공개 카탈로그의 관측 이력 표시'));
      if (!observed.length || (change && observed.length < 2)) {
        side.append(status(change ? '증감을 계산하려면 선택 기간에 관측값이 두 개 이상 필요합니다.' : '선택 기간에 관측값이 없습니다.'));
        return;
      }
      if (change) side.append(status('기준일 ' + observed[0].date));
      const chart = node('div');
      side.append(chart);
      renderChart(chart, {
        label: sides[i] + ' CFD 명목잔고', unit: '원', period: 'ALL', controls: false, zeroLine: change,
        series: [{
          label: sides[i], color: i === 0 ? color.buy : color.sell,
          points: change ? points.map(({ date, value }) => ({ date, value: value === null ? null : value - observed[0].value })) : points,
        }],
      });
    });
    plot.append(stacked);
  };
  const controls = node('div', null, 'market-fields');
  controls.append(
    select('대상 시장', [['', '전체 보고 시장(해외 포함)'], ['_kospi', 'KOSPI'], ['_kosdaq', 'KOSDAQ']], market,
      (value) => { market = value; void draw(); }).wrapper,
    select('잔고 정의', [['with', '증거금 포함'], ['without', '증거금 차감']], definition,
      (value) => { definition = value; void draw(); }).wrapper,
    select('표시 방식', [['level', '잔고'], ['change', '기간 시작 대비 증감']], 'level',
      (value) => { change = value === 'change'; void draw(); }).wrapper,
    periodPicker(period, (value) => { period = value; void draw(); }, shared),
  );
  host.replaceChildren(controls, plot);
  void draw();
}

const RELEASE_TYPE = { revised: '수정 발표값', first_release: '최초 발표값', current_snapshot: '관측 당시 값' };
const EVENT_STATUS = { confirmed: '확정', scheduled: '예정', released: '발표됨', cancelled: '취소' };
const EVENT_TITLES = {
  'FOMC policy decision': '미 연준 금리 결정 (FOMC)', 'ECB monetary policy decision': '유럽중앙은행 통화정책 결정',
  'Bank of Japan monetary policy meeting decision': '일본은행 통화정책 결정', 'Japan national CPI release': '일본 소비자물가지수 발표',
  'Japan Labour Force Survey release': '일본 노동력조사 발표', 'Personal Income and Outlays (PCE)': '미국 개인소득·개인소비지출 발표',
};
const MEASURES = {
  cpi_core_yoy: '근원 소비자물가 전년 대비', cpi_headline_yoy: '소비자물가 전년 대비',
  cpi_headline_mom: '소비자물가 전월 대비', cpi_core_mom: '근원 소비자물가 전월 대비',
  core_pce_yoy: '근원 PCE 물가 전년 대비', core_pce_mom: '근원 PCE 물가 전월 대비',
  pce_headline_yoy: 'PCE 물가 전년 대비', pce_headline_mom: 'PCE 물가 전월 대비',
  employment_yoy_change: '취업자 전년 대비 증감', nfp_monthly_change: '비농업 고용 전월 대비 증감',
  total_nonfarm_employment: '비농업 고용', unemployment_rate: '실업률',
  policy_rate_lower: '기준금리 하단', policy_rate_upper: '기준금리 상단',
  cpi_yoy: '소비자물가 전년 대비', cpi_mom: '소비자물가 전월 대비', policy_rate: '기준금리',
  gdp_yoy: '국내총생산 전년 대비', gdp_qoq: '국내총생산 전기 대비',
};

function referencePeriod(value) {
  const meeting = /^(\d{4})-(?:FOMC|MPM)-(\d{2})$/.exec(value);
  if (meeting && Number(meeting[2])) return meeting[1] + '년 제' + Number(meeting[2]) + '차 회의';
  const month = /^(\d{4})-(0[1-9]|1[0-2])$/.exec(value);
  if (month) return '기준월 ' + month[1] + '년 ' + Number(month[2]) + '월';
  return isDate(value) ? '기준일 ' + value : null;
}

function drawCalendar(host, data, today) {
  let view = 'upcoming';
  let limit = 20;
  const listing = node('div');
  const controls = node('div', null, 'chips market-calendar-options');
  const modes = { upcoming: '예정 일정', past: '지난 일정', release: '발표 결과' };
  const tabs = Object.entries(modes).map(([value, label]) => button(label, () => {
    view = value;
    limit = 20;
    draw();
  }));
  controls.append(...tabs);
  host.append(controls, listing);

  const time = (event) => (event.scheduled_at ? seoulDate(event.scheduled_at) : null) ?? event.scheduled_date;
  const events = data.events.filter((row) => row && typeof row === 'object').sort((a, b) =>
    (time(a) ?? '9999').localeCompare(time(b) ?? '9999') || String(a.scheduled_at ?? '').localeCompare(b.scheduled_at ?? ''));
  const releases = data.releases.filter((row) => row && typeof row === 'object').sort((a, b) =>
    String(b.actual_release_at ?? b.actual_release_date ?? '').localeCompare(a.actual_release_at ?? a.actual_release_date ?? ''));
  function draw() {
    tabs.forEach((tab, i) => tab.setAttribute('aria-pressed', Object.keys(modes)[i] === view));
    const rows = {
      upcoming: events.filter((event) => !time(event) || time(event) >= today),
      past: events.filter((event) => time(event) && time(event) < today).reverse(),
      release: releases,
    }[view];
    listing.replaceChildren();
    if (!rows.length) {
      listing.append(status({ upcoming: '예정된 일정이 없습니다.', past: '지난 일정이 없습니다.', release: '제공된 실제 발표가 없습니다.' }[view]));
      return;
    }
    const list = node('ul', null, 'market-calendar-list');
    for (const row of rows.slice(0, limit)) {
      const detail = node('li');
      const country = COUNTRIES[row.country];
      if (view === 'release') {
        const title = [country, MEASURES[row.measure] ?? '경제지표'].filter(Boolean).join(' ');
        const date = timeLabel(row.actual_release_at) ?? row.actual_release_date;
        const type = row.revision_of ? '수정 발표값' : RELEASE_TYPE[row.vintage] ?? '관측값';
        detail.append(node('h3', title), node('p', type + ' · ' + readable(row.value, row.unit)),
          status([date ? '발표일 ' + date : '발표일 미확인', referencePeriod(row.reference_period)].filter(Boolean).join(' · ')));
      } else {
        const date = timeLabel(row.scheduled_at) ?? (row.scheduled_date ? row.scheduled_date + (row.country === 'KR' ? '' : ' (현지 날짜)') : '미정');
        detail.append(node('h3', EVENT_TITLES[row.title] ?? row.title ?? '경제 일정'),
          node('p', [country, date].filter(Boolean).join(' · ')),
          status([EVENT_STATUS[row.status] ?? '일정 확인 필요', referencePeriod(row.reference_period)].filter(Boolean).join(' · ')));
      }
      list.append(detail);
    }
    listing.append(list);
    if (rows.length > limit) {
      listing.append(button(view === 'release' ? '발표 더 보기' : '일정 더 보기', () => {
        const next = limit;
        limit += 20;
        draw();
        const firstNew = listing.querySelectorAll('li')[next];
        if (firstNew) {
          firstNew.tabIndex = -1;
          firstNew.focus();
        }
      }));
    }
  }
  draw();
}

function modelEvidence(host, catalog, items, query) {
  const market = query?.get('market');
  const model = query?.get('model');
  if (!['KOSPI', 'KOSDAQ'].includes(market) || !['A', 'B', 'C'].includes(model)) return;
  const panel = section('h2', market + ' · 모델 ' + model + ' 예측 입력', 'market-model-inputs');
  const all = (catalog.model_links ?? []).filter((row) => row.market === market && row.model === model && row.run_id);
  const fields = ['run_id', 'asof_date', 'target_date', 'publication_id'];
  const matching = all.filter((row) => fields.every((key) => {
    const expected = query.get(key) ?? (key === 'asof_date' ? query.get('as_of_date') : null);
    return !expected || expected === row[key] || (model === 'C' && key === 'publication_id' && !row[key]);
  }));
  const newest = matching.slice().sort((a, b) =>
    String(b.target_date).localeCompare(a.target_date) || String(b.prediction_cutoff).localeCompare(a.prediction_cutoff))[0];
  if (newest) {
    panel.append(status([newest.asof_date && '예측 기준일 ' + newest.asof_date, newest.target_date && '대상일 ' + newest.target_date].filter(Boolean).join(' · ')));
    const list = node('ul', null, 'market-evidence');
    const sameRun = (item) => fields.slice(0, 3).every((key) => item[key] === newest[key]) &&
      (item.publication_id === newest.publication_id || (model === 'C' && (!item.publication_id || !newest.publication_id)));
    for (const row of matching.filter(sameRun)) {
      const item = items.get(row.series_id);
      const ratioReturn = row.unit === 'ratio' && /^return(?:1|5|20)$/.test(row.transform);
      const label = row.label ?? item?.label ?? '입력 지표';
      const value = Number.isFinite(row.value) ? readable(ratioReturn ? row.value * 100 : row.value, ratioReturn ? '%' : row.unit ?? item?.unit) : '값 미상';
      const entry = node('li');
      entry.append(node('span', [label, row.date, value].filter(Boolean).join(' · ')));
      if (item) entry.append(button('차트 보기', () => jump('series-' + item.id)));
      list.append(entry);
    }
    panel.append(list);
  } else panel.append(status('이 예측에 연결된 공개 지표가 없습니다.'));
  host.append(panel);
}

function seriesOrder(items) {
  const supplemental = (item) => /^(snapshot|official|release)_/.test(item.id);
  const rank = (item) => item.id === 'kospi' ? 0 : item.id === 'kosdaq' ? 1 : supplemental(item) ? 3 : 2;
  return [...items].sort((a, b) => rank(a) - rank(b));
}

function categoryId(category) { return 'markets-category-' + (CATEGORY_IDS[category] ?? encodeURIComponent(category)); }

function categoryPanel(category, slices, catalog, items, credit, lazy, shared) {
  const id = categoryId(category);
  const panel = section('h2', category, id, 'market-category');
  panel.append(jumpSelect(category + ' 지표 바로가기', slices.map((item) => ['series-' + item.id, item.label])));
  const stack = node('div', null, 'market-series-stack');
  if (category === '금리') {
    const yields = section('h3', '국채 금리 비교', 'market-yields');
    const content = node('div');
    yields.append(content);
    lazy(content, () => yieldViews(content, catalog, items, shared));
    stack.append(yields);
  }
  if (category === CREDIT_CATEGORY) {
    for (const [key, label] of BALANCE_GROUPS) {
      const members = slices.filter((item) => balanceGroup(item.id) === key);
      if (!members.length) continue;
      const heading = node('h3', label, 'market-subheading');
      stack.append(heading);
      if (key === 'settlement') {
        const notice = status('');
        stack.append(notice);
        void credit.then((snapshot) => {
          if (!snapshot.points.size) notice.textContent = '최신 독립 잔고 확인 자료를 불러오지 못했습니다. 카탈로그의 관측 이력을 표시합니다.';
        });
      }
      if (key === 'notional') {
        const cfd = section('h4', 'CFD 매수·매도 비교', 'market-cfd');
        const content = node('div');
        cfd.append(content);
        lazy(content, () => cfdViews(content, catalog, items, shared));
        stack.append(cfd);
      }
      for (const item of members) stack.append(renderSeries(item, catalog.history, credit, lazy, shared));
    }
    for (const item of slices.filter((item) => !balanceGroup(item.id))) {
      stack.append(renderSeries(item, catalog.history, credit, lazy, shared));
    }
  } else {
    for (const item of slices) stack.append(renderSeries(item, catalog.history, credit, lazy, shared));
  }
  panel.append(stack);
  return panel;
}

export async function renderMarkets(container, ctx) {
  const lazy = lazyLoader();
  const shared = sharedPeriod();
  const navigation = node('nav', null, 'card market-jumps');
  navigation.setAttribute('aria-label', '시장 지표 바로가기');
  const jumpList = node('div', null, 'chips');
  const preferences = node('div', null, 'market-fields');
  preferences.append(periodPicker(shared.value, (value) => shared.set(value), null, '전체 차트 조회 기간'));
  navigation.append(jumpList, preferences);
  const featured = section('h2', '해외 종목', 'market-quotes', 'market-quotes');
  const quotes = node('div', null, 'market-series-stack');
  featured.append(quotes);
  for (const [symbol, data] of Object.entries(FEATURED)) {
    const card = section('h3', data.label + ' (' + symbol + ')', 'quote-' + symbol);
    card.append(status('해외 시세를 불러오는 중입니다.'));
    quotes.append(card);
  }
  const evidence = node('div', null, 'market-evidence-slot');
  const charts = node('div', null, 'market-catalog');
  charts.append(status('시장 지표를 불러오는 중입니다.'));
  const compare = section('h2', '지표 비교', 'market-compare');
  compare.append(status('비교할 지표를 불러오는 중입니다.'));
  const calendar = section('h2', '경제 일정', 'market-calendar');
  calendar.append(status('경제 일정을 불러오는 중입니다.'));
  container.append(evidence, navigation, featured, charts, compare, calendar);
  const drawJumps = (categoryNames) => {
    jumpList.replaceChildren(
      ...['SKHY', 'KORU'].map((symbol) => button(symbol, () => jump('quote-' + symbol))),
      ...categoryNames.map((name) => button(name, () => jump(categoryId(name)))),
      button('지표 비교', () => jump(compare.id)), button('경제 일정', () => jump(calendar.id)),
    );
  };
  drawJumps([]);
  const credit = Promise.all([
    ctx.get('data/stock-radar-credit-v1.json').catch(() => null),
    ctx.get('data/margin_credit_chart.json').catch(() => null),
  ]).then(([pages, legacy]) => creditSnapshot(pages, legacy, seoulDate(ctx.now?.())));
  const quoteTask = loadQuotes(featured, ctx, shared);
  const calendarTask = getEconomicCalendar(ctx.get).then((data) => {
    calendar.lastElementChild.remove();
    drawCalendar(calendar, data, seoulDate(ctx.now?.()));
  }).catch(() => {
    calendar.lastElementChild.replaceWith(status('경제 일정 자료를 불러오지 못했습니다.', true));
  });

  const catalog = await getMarketCatalog(ctx.get).catch(() => null);
  charts.replaceChildren();
  compare.lastElementChild.remove();
  if (catalog) {
    const items = new Map(catalog.series.map((item) => [item.id, item]));
    modelEvidence(evidence, catalog, items, ctx.query);
    const categories = new Map();
    for (const item of seriesOrder(catalog.series)) {
      if (!categories.has(item.category)) categories.set(item.category, []);
      categories.get(item.category).push(item);
    }
    const globalSelect = jumpSelect('모든 지표 바로가기', []);
    const globalInput = globalSelect.querySelector('select');
    for (const [category, members] of categories) {
      const group = node('optgroup');
      group.label = category;
      group.append(...members.map((item) => new Option(displaySeries(item).label, 'series-' + item.id)));
      globalInput.append(group);
    }
    preferences.append(globalSelect);
    drawJumps([...categories.keys()]);
    const date = catalog.as_of_date;
    if (isDate(date)) charts.append(status('카탈로그 기준일 ' + date));
    for (const [category, members] of categories) {
      charts.append(categoryPanel(category, members, catalog, items, credit, lazy, shared));
    }
    const plot = node('div');
    compare.append(plot);
    lazy(plot, () => comparison(plot, catalog, items, shared));
  } else {
    charts.append(status('시장 지표 카탈로그를 불러오지 못했습니다.', true));
    compare.append(status('지표 비교 자료를 불러오지 못했습니다.', true));
    const snapshot = await credit;
    if (snapshot.points.size) {
      const available = [...snapshot.points].map(([id, points]) => ({
        id, category: CREDIT_CATEGORY, unit: 'KRW', label: CREDIT_SERIES[id].label,
        last_date: points.at(-1).date, latest_value: points.at(-1).value, point_count: points.length,
      }));
      const supplement = { async history(id) { return { points: snapshot.points.get(id) ?? [] }; } };
      charts.append(categoryPanel(CREDIT_CATEGORY, available, supplement, new Map(), credit, lazy, shared));
      drawJumps([CREDIT_CATEGORY]);
    }
  }
  await Promise.all([quoteTask, calendarTask]);
}
