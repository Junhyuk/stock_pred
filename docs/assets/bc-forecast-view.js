(() => {
  'use strict';
  const markets = ['KOSPI', 'KOSDAQ'];
  const stamp = value => typeof value === 'string' && /(?:Z|[+-]\d{2}:\d{2})$/.test(value)
    ? Date.parse(value) : NaN;
  const day = value => {
    if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
    const date = new Date(value + 'T00:00:00Z');
    return Number.isFinite(date.valueOf()) && date.toISOString().slice(0, 10) === value;
  };
  const hasBothMarkets = rows => Array.isArray(rows) && rows.length === markets.length &&
    markets.every(market => rows.some(row => row?.market === market));
  const quietC = data => data?.schema_version === 'model_c_forecast_v1' && data.status === 'not_triggered'
    && data.production_weight === 0 && data.probability_mode === 'three_way' && data.threshold === .03
    && Array.isArray(data.markets) && data.markets.length === 0
    && markets.every(market => Number.isFinite(data.trigger_returns?.[market]) && Math.abs(data.trigger_returns[market]) < .03);
  const hasEstimate = row => Number.isFinite(row.close) && row.close > 0
    && Number.isFinite(row.expected_index) && row.expected_index > 0 && Number.isFinite(row.expected_return)
    && row.interval?.level === .8 && Number.isFinite(row.interval.low) && Number.isFinite(row.interval.high)
    && row.interval.low > 0 && row.interval.high >= row.interval.low;

  function validPreview(p) {
    if (p?.schema_version !== 'bc_preview_v1' || !day(p.asof_date) || !day(p.target_date) ||
        !day(p.us_session_date) || p.asof_date >= p.target_date || p.us_session_date >= p.target_date) return false;
    const b = p.model_b, c = p.model_c;
    if (!modelBView.valid(b) || !hasBothMarkets(b.markets) || !c || !Array.isArray(c.markets)) return false;
    const generated = stamp(p.generated_at), cutoff = stamp(p.prediction_cutoff), close = stamp(b.target_close_at);
    if (!(cutoff <= generated && generated <= Date.now() && Date.now() < close)
        || formatKstClock(close).slice(0, 10) !== p.target_date) return false;
    if (![b, c].every(model => model.issue_stage === 'preview' && model.production_weight === 0 &&
        model.asof_date === p.asof_date && model.target_date === p.target_date && stamp(model.target_close_at) === close &&
        model.generated_at === p.generated_at && model.prediction_cutoff === p.prediction_cutoff &&
        model.markets.every(row => row?.asof_date === p.asof_date && row.target_date === p.target_date &&
          row.prediction_cutoff === p.prediction_cutoff && !row.carried_forward && hasEstimate(row)))) return false;
    return b.markets.every(row => [row.p_up, row.p_down].every(v => Number.isFinite(v) && v >= 0 && v <= 1)
      && Math.abs(row.p_up + row.p_down - 1) <= .001)
      && (quietC(c) || (hasBothMarkets(c.markets) && modelCView.valid(c)));
  }

  function superseded(p, b, c) {
    if ([b, c].some(model => day(model?.target_date) && model.target_date > p.target_date)) return true;
    const unavailableC = c?.schema_version === 'model_c_forecast_v1' && c.status === 'not_ready'
      && c.production_weight === 0 && Array.isArray(c.markets) && c.markets.length === 0;
    return modelBView.valid(b) && (modelCView.valid(c) || quietC(c) || unavailableC)
      && [b, c].every(model => model.issue_stage === 'premarket' && model.target_date === p.target_date
        && model.asof_date === p.asof_date) && b.publication_id === c.publication_id;
  }

  async function load(name) {
    try {
      const response = await fetch('data/' + name + '.json', {cache: 'no-store'});
      return response.ok ? await response.json() : null;
    } catch {
      return null;
    }
  }

  let preview, regularB, regularC, refreshing = false;
  async function refresh() {
    if (refreshing) return;
    refreshing = true;
    try {
      const [b, c, envelope] = await Promise.all([
        load('model_b_forecast'), load('model_c_forecast'), preview || load('bc-preview'),
      ]);
      regularB = b ?? regularB;
      regularC = c ?? regularC;
      if (validPreview(envelope) && !superseded(envelope, regularB, regularC)) {
        if (preview) return;
        preview = envelope;
        const anchor = '한국 종가 ' + preview.asof_date;
        const cutoff = '입력 마감 ' + formatKstClock(preview.prediction_cutoff) + ' KST';
        const inputs = {
          inputsB: `<div>${anchor} · 미국 종가 ${preview.us_session_date} · ${cutoff}</div>`,
          inputsC: `<div>${anchor} · ${cutoff}</div>`,
        };
        modelBView.show(preview.model_b, inputs);
        modelCView.show(preview.model_c, inputs);
      } else {
        preview = null;
        modelBView.show(regularB);
        modelCView.show(regularC);
      }
    } finally {
      refreshing = false;
    }
  }
  // Poll only while an active preview can still be replaced by the morning publication.
  const checkPreview = () => { if (preview && !document.hidden) refresh(); };
  setInterval(checkPreview, 60000);
  window.addEventListener('focus', checkPreview);
  document.addEventListener('visibilitychange', checkPreview);
  refresh();
})();
