const SVG = 'http://www.w3.org/2000/svg';
const colors = ['#52e5bb', '#90b8ff', '#ff9fa3', '#d3afff', '#ffce78', '#75d7ed'];
const commonPresets = [
  { label: '1개월', period: '1M' }, { label: '3개월', period: '3M' },
  { label: '6개월', period: '6M' }, { label: '1년', period: '1Y' },
  { label: '전체', period: 'ALL' },
];
let chartCount = 0;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function shape(tag, attributes) {
  const node = document.createElementNS(SVG, tag);
  Object.entries(attributes).forEach(([key, value]) => node.setAttribute(key, value));
  return node;
}

function button(text, title = text) {
  const node = element('button', '', text);
  node.type = 'button';
  if (text !== title) {
    node.setAttribute('aria-label', title);
    node.title = title;
  }
  return node;
}

export function chartDate(value) {
  if (value instanceof Date) return Number.isFinite(+value) ? value.toISOString().slice(0, 10) : '';
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}(?:$|T)/.test(value)) return '';
  const date = value.slice(0, 10);
  const parsed = new Date(`${date}T00:00:00Z`);
  return Number.isFinite(+parsed) && parsed.toISOString().slice(0, 10) === date ? date : '';
}

function number(value, precision = 3) {
  if (value !== 0 && Math.abs(value) < 0.001) return value.toExponential(2);
  return value.toLocaleString('ko-KR', { maximumFractionDigits: precision });
}

function normalize(input, mode) {
  return (input ?? []).map((raw, index) => {
    const samples = new Map();
    for (const point of raw.points ?? []) {
      const date = chartDate(point?.date);
      if (date) samples.set(date, Number.isFinite(point.value) ? point.value : null);
    }
    return {
      label: raw.label || `계열 ${index + 1}`,
      color: raw.color || colors[index % colors.length],
      type: raw.type ?? mode ?? 'line',
      dashed: raw.dashed === true,
      samples,
    };
  }).filter(series => [...series.samples.values()].some(Number.isFinite));
}

function presetWindow(dates, period) {
  const last = dates.length - 1;
  const only = typeof period === 'number' ? Math.max(1, Math.floor(period)) : 0;
  if (only) return [Math.max(0, dates.length - only), last];
  if (period && typeof period === 'object') {
    return [dates.findIndex(date => date >= period.start), dates.findLastIndex(date => date <= period.end)];
  }
  const match = /^(\d+)([DMY])$/i.exec(period ?? '');
  if (!match) return [0, last];
  const amount = Number(match[1]);
  const end = new Date(`${dates[last]}T00:00:00Z`);
  if (match[2].toUpperCase() === 'D') {
    end.setUTCDate(end.getUTCDate() - amount);
  } else {
    const day = end.getUTCDate();
    end.setUTCDate(1);
    end.setUTCMonth(end.getUTCMonth() - amount * (match[2].toUpperCase() === 'Y' ? 12 : 1));
    const lastDay = new Date(end);
    lastDay.setUTCMonth(lastDay.getUTCMonth() + 1, 0);
    end.setUTCDate(Math.min(day, lastDay.getUTCDate()));
  }
  const first = dates.findIndex(date => date >= chartDate(end));
  return [Math.max(first, 0), last];
}

function tickStep(range) {
  const approximate = range / 4;
  const power = 10 ** Math.floor(Math.log10(approximate));
  const leading = approximate / power;
  return (leading >= 7.5 ? 10 : leading >= 3.5 ? 5 : leading >= 1.5 ? 2 : 1) * power;
}

function bounds(values, includeZero, fixed) {
  if (fixed?.length === 2 && fixed.every(Number.isFinite) && fixed[0] < fixed[1]) return fixed;
  let low = values.length ? Math.min(...values) : 0;
  let high = values.length ? Math.max(...values) : 1;
  if (includeZero) {
    low = Math.min(0, low);
    high = Math.max(0, high);
  }
  if (low === high) {
    const spread = Math.abs(low) * 0.05 || 1;
    return [low - spread, high + spread];
  }
  const step = tickStep(high - low);
  return [Math.floor(low / step) * step, Math.ceil(high / step) * step];
}

function chartBars(series, dates, stacked) {
  const bars = series.filter(row => row.type === 'bar');
  return dates.map(date => {
    let positive = 0;
    let negative = 0;
    return bars.map((row, position) => {
      const value = row.samples.get(date);
      const from = stacked ? (value > 0 ? positive : negative) : 0;
      const to = Number.isFinite(value) ? from + value : from;
      if (Number.isFinite(value) && value > 0) positive = to;
      if (Number.isFinite(value) && value < 0) negative = to;
      return { row, position, from, to };
    });
  });
}

function dateLabel(date, wide, sameYear) {
  if (wide) return date;
  return sameYear ? date.slice(5) : date.slice(2);
}

/** Render dated values on a session axis. The optional chart controller can synchronize multiple plots. */
export function renderChart(container, options = {}) {
  const series = normalize(options.series, options.mode);
  const dates = [...new Set(series.flatMap(row => [...row.samples.keys()]))].sort();
  if (!dates.length) {
    container.append(element('p', 'rc-empty', '표시할 관측값이 없습니다.'));
    return null;
  }
  const label = options.label || '시계열 차트';
  const unit = options.unit || '';
  const format = typeof options.formatValue === 'function'
    ? options.formatValue : value => `${number(value)}${unit ? ` ${unit}` : ''}`;
  const axisFormat = typeof options.formatAxis === 'function' ? options.formatAxis : value => number(value, 5);
  const barMode = series.some(row => row.type === 'bar');
  const presets = options.presets ?? commonPresets;
  const initialPeriod = options.period ?? 'ALL';
  const selectedId = `rc-selected-${++chartCount}`;
  const group = element('div', 'rc');
  group.setAttribute('role', 'group');
  group.setAttribute('aria-label', label);
  const toolbar = element('div', 'rc-toolbar');
  const periods = element('div', 'rc-periods');
  periods.setAttribute('role', 'group');
  periods.setAttribute('aria-label', '차트 기간');
  const toolButtons = element('div', 'rc-tools');
  const panLeft = button('‹', '이전 구간');
  const panRight = button('›', '다음 구간');
  const zoomIn = button('+', '구간 확대');
  const zoomOut = button('−', '구간 축소');
  const enlarge = button('⛶', '확대 보기');
  const dateSelector = element('details', 'rc-custom');
  const dateSummary = element('summary', '', '날짜 선택');
  const form = element('form', 'rc-dates');
  const rangeError = element('p', 'rc-error');
  rangeError.setAttribute('role', 'status');
  rangeError.hidden = true;
  function dateInput(text) {
    const field = element('label', '', text);
    const input = element('input');
    input.type = 'date';
    input.min = dates[0];
    input.max = dates.at(-1);
    input.required = true;
    field.append(input);
    form.append(field);
    return input;
  }
  const startInput = dateInput('시작일');
  const endInput = dateInput('종료일');
  const submit = button('적용');
  submit.type = 'submit';
  form.append(submit, rangeError);
  dateSelector.append(dateSummary, form);
  toolButtons.append(panLeft, panRight, zoomIn, zoomOut, enlarge);
  if (presets.length) toolbar.append(periods);
  if (options.customRange !== false) toolbar.append(dateSelector);
  toolbar.append(toolButtons);
  if (options.controls !== false) group.append(toolbar);
  const status = element('p', 'rc-range');
  const readout = element('div', 'rc-readout');
  const picked = element('time');
  const readings = element('div', 'rc-values');
  const accessibleReading = element('span', 'rc-sr');
  accessibleReading.id = selectedId;
  accessibleReading.setAttribute('aria-live', 'polite');
  readout.append(picked, readings, accessibleReading);
  const plot = element('div', 'rc-plot');
  plot.tabIndex = 0;
  plot.setAttribute('role', 'slider');
  plot.setAttribute('aria-label', `${label} 거래일`);
  plot.setAttribute('aria-describedby', selectedId);
  plot.setAttribute('aria-description', '화살표 키로 관측일을 고르고, Shift와 화살표 키로 기간을 이동합니다.');
  const svg = shape('svg', { 'aria-hidden': 'true', focusable: 'false' });
  plot.append(svg);
  if (options.height) plot.style.height = `${options.height}px`;
  if (options.showRange !== false) group.append(status);
  group.append(plot, readout);
  const placeholder = element('div', 'rc-empty', '선택한 기간에 관측값이 없습니다.');
  placeholder.hidden = true;
  group.append(placeholder);
  container.append(group);

  let [first, last] = presetWindow(dates, initialPeriod);
  let selected = last;
  let activePreset = initialPeriod;
  let active = false;
  let width = 0;
  let height = 0;
  let metrics = null;
  let marker = null;
  let dialog = null;
  const pressed = new Map();
  let gesture = null;

  const presetButtons = presets.map(({ label: text, period }) => {
    const node = button(text);
    node.addEventListener('click', () => setWindow(...presetWindow(dates, period), { preset: period, notify: true }));
    periods.append(node);
    return [period, node];
  });

  function showSelection(announce) {
    const date = dates[selected];
    picked.dateTime = date;
    picked.textContent = date;
    const parts = series.map(row => {
      const value = row.samples.get(date);
      return `${row.label} ${Number.isFinite(value) ? format(value, row, date) : '—'}`;
    });
    readings.replaceChildren(...parts.map((text, index) => {
      const row = series[index];
      const chip = element('span', 'rc-reading', text);
      const key = element('i', row.dashed ? 'rc-key rc-key-dashed' : 'rc-key');
      key.setAttribute('aria-hidden', 'true');
      key.style.color = row.color;
      chip.prepend(key);
      return chip;
    }));
    plot.setAttribute('aria-valuenow', String(selected + 1));
    plot.setAttribute('aria-valuetext', `${date} · ${parts.join(' · ')}`);
    if (announce) accessibleReading.textContent = `${date} · ${parts.join(' · ')}`;
    positionMarker();
  }

  function positionMarker() {
    if (!marker || !metrics) return;
    const { x, y, data, top, bottom } = metrics;
    const at = x(selected - first);
    marker.setAttribute('transform', `translate(${at} 0)`);
    marker.replaceChildren(shape('line', { class: 'rc-cursor', x1: 0, x2: 0, y1: top, y2: bottom }));
    for (const row of series) {
      const value = row.samples.get(data[selected - first]);
      if (row.type !== 'bar' && Number.isFinite(value)) {
        marker.append(shape('circle', { class: 'rc-dot', cx: 0, cy: y(value), r: 3.5, fill: row.color }));
      }
    }
  }

  function select(index, { notify = true, announce = true } = {}) {
    if (first < 0 || last < first) return;
    const next = Math.max(first, Math.min(last, index));
    if (selected === next && !announce) return;
    selected = next;
    showSelection(announce);
    if (notify) options.onSelect?.(dates[selected]);
  }

  function setWindow(start, end, { preset = null, notify = false, preserve = false } = {}) {
    const previous = selected;
    first = start;
    last = end;
    activePreset = preset;
    const empty = first < 0 || last < first;
    plot.hidden = empty;
    readout.hidden = empty;
    status.hidden = empty;
    placeholder.hidden = !empty;
    for (const [period, node] of presetButtons) node.setAttribute('aria-pressed', String(period === activePreset));
    panLeft.disabled = empty || first === 0;
    panRight.disabled = empty || last === dates.length - 1;
    zoomIn.disabled = empty || last - first < 2;
    zoomOut.disabled = !empty && first === 0 && last === dates.length - 1;
    enlarge.disabled = empty;
    if (!empty) {
      status.textContent = `${dates[first]} ~ ${dates[last]} · ${last - first + 1}개 관측${unit ? ` · ${unit}` : ''}`;
      startInput.value = dates[first];
      endInput.value = dates[last];
      plot.setAttribute('aria-valuemin', String(first + 1));
      plot.setAttribute('aria-valuemax', String(last + 1));
      selected = preserve ? Math.max(first, Math.min(last, previous)) : last;
      draw();
      showSelection(notify);
      if (notify) {
        options.onRangeChange?.({ start: dates[first], end: dates[last] });
        options.onSelect?.(dates[selected]);
      }
    }
  }

  function draw() {
    if (!active || first < 0 || last < first || !plot.clientWidth) return;
    width = plot.clientWidth;
    height = plot.clientHeight;
    const data = dates.slice(first, last + 1);
    const bars = chartBars(series, data, options.stacked === true);
    const numbers = series.flatMap(row => row.type === 'bar' ? [] : data.map(date => row.samples.get(date)).filter(Number.isFinite));
    for (const day of bars) for (const bar of day) numbers.push(bar.from, bar.to);
    const fixed = typeof options.yDomain === 'function' ? options.yDomain(data[0], data.at(-1)) : options.yDomain;
    const [low, high] = bounds(numbers, barMode || options.zeroLine === true, fixed);
    const step = tickStep(high - low);
    const ticks = Array.from({ length: Math.min(8, Math.ceil((high - low) / step) + 1) }, (_, index) => {
      const tick = (Math.ceil(low / step - 1e-9) + index) * step;
      return Math.abs(tick) < step * 1e-6 ? 0 : Number(tick.toPrecision(8));
    }).filter(tick => tick <= high + step * 1e-6);
    const tickLabels = ticks.map(axisFormat);
    const left = Math.max(34, ...tickLabels.map(text => String(text).length * 6 + 10));
    const right = width - 12;
    const top = 11;
    const bottom = height - 25;
    const chartWidth = Math.max(right - left, 1);
    const slots = Math.max(1, data.length - 1);
    const x = index => (barMode || data.length === 1)
      ? left + chartWidth * (index + 0.5) / data.length : left + index * chartWidth / slots;
    const y = value => bottom - (value - low) / (high - low) * (bottom - top);
    metrics = { x, y, data, top, bottom };
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    const drawing = document.createDocumentFragment();
    ticks.forEach((tick, index) => {
      const at = y(tick);
      drawing.append(shape('line', { class: tick === 0 ? 'rc-zero' : 'rc-grid', x1: left, x2: right, y1: at, y2: at }));
      const name = shape('text', { class: 'rc-axis', x: left - 6, y: at, 'text-anchor': 'end', 'dominant-baseline': 'middle' });
      name.textContent = tickLabels[index];
      drawing.append(name);
    });
    const labelStep = width >= 560 ? 84 : 68;
    const wideDates = width >= 560;
    const sameYear = data[0].slice(0, 4) === data.at(-1).slice(0, 4);
    const tickCount = Math.min(data.length, Math.max(2, Math.floor(chartWidth / labelStep)));
    for (let tick = 0; tick < tickCount; tick += 1) {
      const index = tickCount === 1 ? 0 : Math.round(tick * (data.length - 1) / (tickCount - 1));
      const at = x(index);
      const align = tickCount === 1 ? 'middle' : tick === 0 ? 'start' : tick === tickCount - 1 ? 'end' : 'middle';
      const name = shape('text', { class: 'rc-axis', x: at, y: height - 7, 'text-anchor': align });
      name.textContent = dateLabel(data[index], wideDates, sameYear);
      drawing.append(name);
    }
    if (barMode) {
      const slot = chartWidth / data.length;
      const barWidth = Math.min(32, slot * 0.74);
      bars.forEach((day, index) => day.forEach(({ row, position, from, to }) => {
        if (from === to) return;
        const ownWidth = options.stacked ? barWidth : barWidth / day.length;
        const offset = options.stacked ? 0 : position * ownWidth;
        drawing.append(shape('rect', {
          x: x(index) - barWidth / 2 + offset,
          y: y(Math.max(from, to)),
          width: ownWidth,
          height: Math.max(1, Math.abs(y(from) - y(to))),
          rx: Math.min(2, ownWidth * 0.2), fill: row.color, class: 'rc-bar',
        }));
      }));
    }
    for (const row of series.filter(row => row.type !== 'bar')) {
      let connected = false;
      const paths = [];
      data.forEach((date, index) => {
        const value = row.samples.get(date);
        if (!Number.isFinite(value)) {
          // A series dated on its own calendar skips dates that belong only to other series.
          if (row.samples.has(date)) connected = false;
          return;
        }
        paths.push(`${connected ? 'L' : 'M'}${x(index).toFixed(1)},${y(value).toFixed(1)}`);
        connected = true;
      });
      if (row.type !== 'points') {
        drawing.append(shape('path', { d: paths.join(''), class: 'rc-line', stroke: row.color,
          ...(row.dashed ? { 'stroke-dasharray': '5 4' } : {}) }));
      }
      const isolated = row.type === 'points' ? paths : paths.filter((point, index) =>
        point.startsWith('M') && !paths[index + 1]?.startsWith('L'));
      for (const point of isolated) {
        const position = point.slice(1).split(',');
        drawing.append(shape('circle', { cx: position[0], cy: position[1], r: 3, fill: row.color }));
      }
    }
    marker = shape('g', {});
    drawing.append(marker);
    svg.replaceChildren(drawing);
    positionMarker();
  }

  function keepWindow(start, count) {
    const length = Math.min(dates.length, Math.max(2, count));
    const lower = Math.max(0, Math.min(dates.length - length, start));
    if (first === lower && last === lower + length - 1) return;
    setWindow(lower, lower + length - 1, { notify: true, preserve: true });
  }

  function pan(direction) {
    const count = last - first + 1;
    keepWindow(first + Math.round(count * 0.65) * direction, count);
  }

  function zoom(factor, center = selected) {
    if (last < first || first < 0 || dates.length < 2) return;
    const count = last - first + 1;
    const target = Math.min(dates.length, Math.max(2, factor < 1 ? Math.floor(count * factor) : Math.ceil(count * factor)));
    keepWindow(Math.round(center - (center - first) * target / count), target);
  }

  function pointerIndex(clientX) {
    if (!metrics) return selected;
    const origin = plot.getBoundingClientRect().left;
    const offset = metrics.x(0);
    const count = last - first + 1;
    const step = metrics.x(1) - offset || 1;
    return Math.max(first, Math.min(last, first + Math.round((clientX - origin - offset) / step)));
  }

  panLeft.addEventListener('click', () => pan(-1));
  panRight.addEventListener('click', () => pan(1));
  zoomIn.addEventListener('click', () => zoom(0.65));
  zoomOut.addEventListener('click', () => dates[first] && last >= first ? zoom(1.55) : setWindow(0, dates.length - 1, { preset: 'ALL', notify: true }));
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (startInput.value > endInput.value) {
      rangeError.textContent = '종료일은 시작일 이후여야 합니다.';
      rangeError.hidden = false;
      return;
    }
    rangeError.hidden = true;
    setWindow(...presetWindow(dates, { start: startInput.value, end: endInput.value }), { notify: true });
    dateSelector.open = false;
    dateSummary.focus();
  });

  plot.addEventListener('keydown', event => {
    const direction = event.key === 'ArrowLeft' || event.key === 'ArrowDown' ? -1 : 1;
    switch (event.key) {
      case 'ArrowLeft': case 'ArrowRight': case 'ArrowDown': case 'ArrowUp':
        if (event.shiftKey) pan(direction);
        else select(selected + direction);
        break;
      case 'Home': select(first); break;
      case 'End': select(last); break;
      case 'PageUp': case '+': case '=': zoom(0.65); break;
      case 'PageDown': case '-': zoom(1.55); break;
      default: return;
    }
    event.preventDefault();
  });

  plot.addEventListener('pointerdown', event => {
    if (event.button !== 0 || !active) return;
    plot.setPointerCapture(event.pointerId);
    pressed.set(event.pointerId, event.clientX);
    if (pressed.size === 1) gesture = { x: event.clientX, first, count: last - first + 1, moved: false };
    if (pressed.size === 2) {
      const [a, b] = pressed.values();
      gesture = { pinching: true, moved: true, span: Math.max(10, Math.abs(a - b)), first,
        count: last - first + 1, anchor: pointerIndex((a + b) / 2) };
    }
  });
  plot.addEventListener('pointermove', event => {
    if (!active) return;
    if (!pressed.has(event.pointerId)) {
      if (event.pointerType === 'mouse') select(pointerIndex(event.clientX), { announce: false });
      return;
    }
    pressed.set(event.pointerId, event.clientX);
    if (pressed.size === 2 && gesture.pinching) {
      const [a, b] = pressed.values();
      const count = Math.min(dates.length, Math.round(gesture.count * gesture.span / Math.max(10, Math.abs(a - b))));
      const start = Math.round(gesture.anchor - (gesture.anchor - gesture.first) * count / gesture.count);
      keepWindow(start, count);
    } else if (!gesture.pinching && Math.abs(event.clientX - gesture.x) > 5) {
      gesture.moved = true;
      if (gesture.count >= dates.length) select(pointerIndex(event.clientX), { announce: false });
      else {
        const pointsPerPixel = gesture.count / Math.max(100, width - 48);
        keepWindow(gesture.first + Math.round((gesture.x - event.clientX) * pointsPerPixel), gesture.count);
      }
    }
  });
  plot.addEventListener('pointerup', event => {
    if (!pressed.has(event.pointerId)) return;
    if (!gesture.moved) select(pointerIndex(event.clientX));
    pressed.delete(event.pointerId);
  });
  plot.addEventListener('pointercancel', event => pressed.delete(event.pointerId));
  plot.addEventListener('lostpointercapture', event => pressed.delete(event.pointerId));
  plot.addEventListener('wheel', event => {
    if (!event.altKey) return;
    event.preventDefault();
    zoom(event.deltaY < 0 ? 0.75 : 1.33, pointerIndex(event.clientX));
  }, { passive: false });

  enlarge.addEventListener('click', () => {
    if (dialog?.open) {
      dialog.close();
      return;
    }
    const home = element('span');
    home.hidden = true;
    group.before(home);
    dialog = element('dialog', 'rc-dialog');
    dialog.setAttribute('aria-label', label);
    const heading = element('div', 'rc-dialog-heading');
    const close = button('닫기');
    heading.append(element('h2', '', label), close);
    close.addEventListener('click', () => dialog.close());
    dialog.append(heading, group);
    document.body.append(dialog);
    enlarge.setAttribute('aria-label', '확대 보기 닫기');
    enlarge.title = '확대 보기 닫기';
    dialog.addEventListener('close', () => {
      home.replaceWith(group);
      dialog.remove();
      dialog = null;
      enlarge.setAttribute('aria-label', '확대 보기');
      enlarge.title = '확대 보기';
      enlarge.focus();
    }, { once: true });
    dialog.showModal();
    close.focus();
    draw();
  });

  setWindow(first, last, { preset: initialPeriod });
  observePlot(plot, () => {
    active = true;
    if (plot.clientWidth !== width || plot.clientHeight !== height) draw();
  });
  return {
    setRange(range) {
      const [start, end] = presetWindow(dates, range);
      if (first !== start || last !== end) setWindow(start, end);
    },
    setSelection(date) {
      const index = dates.indexOf(date);
      if (index !== -1) select(index, { notify: false, announce: false });
    },
  };
}

const plots = new WeakMap();
let intersection;
let resize;

function observePlot(plot, draw) {
  if (!('IntersectionObserver' in globalThis) || !('ResizeObserver' in globalThis)) {
    draw();
    return;
  }
  if (!intersection) {
    resize = new ResizeObserver(entries => entries.forEach(({ target }) => plots.get(target)?.()));
    intersection = new IntersectionObserver(entries => {
      for (const { target, isIntersecting } of entries) {
        if (!isIntersecting) continue;
        plots.get(target)?.();
        resize.observe(target);
        intersection.unobserve(target);
      }
    }, { rootMargin: '120px' });
    const nodesChanged = new MutationObserver(records => {
      const changedPlots = new Set();
      for (const record of records) {
        if (record.target instanceof SVGElement || record.target.closest?.('.rc')) continue;
        for (const node of [...record.removedNodes, ...record.addedNodes]) {
          if (!(node instanceof HTMLElement)) continue;
          if (plots.has(node)) changedPlots.add(node);
          else if (!node.closest('.rc')) node.querySelectorAll('.rc-plot').forEach(target => changedPlots.add(target));
        }
      }
      for (const target of changedPlots) {
        if (target.isConnected) intersection.observe(target);
        else {
          resize.unobserve(target);
          intersection.unobserve(target);
        }
      }
    });
    nodesChanged.observe(document.body, { childList: true, subtree: true });
  }
  plots.set(plot, draw);
  if (plot.isConnected) intersection.observe(plot);
}
