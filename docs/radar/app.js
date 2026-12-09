import { nextCheck, clockPhase } from './clock.js';

const sessionState = {};
const site = new URL('../', import.meta.url);
const outlet = document.querySelector('#outlet');
const heading = document.querySelector('#page-title');
const loading = document.querySelector('#loading');
const forecastPage = () => import('./forecast.js');
const refresh = document.querySelector('#refresh');
const connection = document.querySelector('#connection');
const notice = document.querySelector('#notice');
const now = () => new Date();
const link = route => '#/' + route;
const broad = { KOSPI: '코스피', KOSDAQ: '코스닥' };
const benchmarks = { KOSPI200: '코스피 200', KOSDAQ150: '코스닥 150' };

function routeFor(hash) {
  const value = hash.startsWith('#/') ? hash.slice(2) : 'home';
  const at = value.indexOf('?');
  const path = at < 0 ? value : value.slice(0, at);
  const query = new URLSearchParams(at < 0 ? '' : value.slice(at + 1));
  const [name, market, model] = path.split('/');
  let title, render;
  if (name === 'markets') {
    title = '시장 지표';
    render = async (el, ctx) => (await import('./markets.js')).renderMarkets(el, ctx);
  } else if (name === 'flow' && Object.hasOwn(broad, market)) {
    title = '투자자 수급';
    render = async (el, ctx) => (await import('./flow.js')).renderFlow(el, ctx, market);
  } else if (name === 'report' && Object.hasOwn(broad, market) && (!model || ['A','B','C'].includes(model))) {
    title = broad[market] + ' 지수 예측';
    render = async (el, ctx) => (await forecastPage()).renderReport(el, ctx, market, model || 'B');
  } else if (name === 'benchmarks' && Object.hasOwn(benchmarks, market)) {
    title = benchmarks[market];
    render = async (el, ctx) => (await forecastPage()).renderBenchmarks(el, ctx, market);
  } else {
    return { name: 'home', key: 'home', title: '국내 시장 리포트', query: new URLSearchParams(),
      render: async (el, ctx) => (await forecastPage()).renderHome(el, ctx) };
  }
  return { name, key: value, title, render, query };
}

// Keep the exact response bytes available to the forecast checksum verifier.
function dataSession() {
  const texts = new Map();
  const payloads = new Map();
  const failed = new Set();
  const fetchText = path => {
    if (!texts.has(path)) {
      const url = new URL(path, site);
      if (url.origin !== site.origin || !url.pathname.startsWith(site.pathname)) throw new Error('Invalid data path');
      const request = fetch(url, { cache: 'no-cache', signal: AbortSignal.timeout(18000) }).then(async response => {
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const text = await response.text();
        failed.delete(path);
        return text;
      }).catch(error => {
        failed.add(path);
        texts.delete(path);
        throw error;
      });
      texts.set(path, request);
    }
    return texts.get(path);
  };
  return {
    sessionState, failed, getText: fetchText, fetch: window.fetch.bind(window), link, now,
    get(path) {
      if (!payloads.has(path)) {
        const parsed = fetchText(path).then(JSON.parse).catch(error => {
          failed.add(path);
          texts.delete(path);
          payloads.delete(path);
          throw error;
        });
        payloads.set(path, parsed);
      }
      return payloads.get(path);
    }
  };
}

let data = dataSession();
const views = new Map();
let active, timer, observation, revision;
let phase = clockPhase(now());
let lastRead = 0;
let completed;
history.scrollRestoration = 'manual';

function visit({ reset = false, preserveScroll = false } = {}) {
  if (active) active.scroll = window.scrollY;
  const route = routeFor(location.hash);
  const position = preserveScroll && active?.key === route.key ? active.scroll : 0;
  if (reset) views.clear();
  let view = views.get(route.key);
  heading.textContent = route.title;
  document.title = route.title + ' · 증시레이더';
  for (const tab of document.querySelectorAll('.destinations a')) {
    if (tab.dataset.section === route.name) tab.setAttribute('aria-current', 'page');
    else tab.removeAttribute('aria-current');
  }
  if (!view) {
    const el = document.createElement('div');
    el.className = 'view';
    el.dataset.route = route.key;
    el.setAttribute('aria-busy', 'true');
    view = { el, key: route.key, scroll: position };
    views.set(route.key, view);
    outlet.replaceChildren(el);
    const ctx = { ...data, query: route.query };
    Promise.resolve().then(() => route.render(el, ctx)).catch(() => {
      const p = document.createElement('p');
      p.textContent = '화면을 불러오지 못했습니다. 새로고침으로 다시 시도해 주세요.';
      el.append(p);
    }).finally(() => {
      el.removeAttribute('aria-busy');
      if (active === view) loading.hidden = true;
      if (active === view && position && window.scrollY === 0) window.scrollTo(0, position);
    });
  } else {
    outlet.replaceChildren(view.el);
  }
  loading.hidden = !view.el.hasAttribute('aria-busy');
  active = view;
  window.scrollTo(0, view.scroll);
  if (!reset && !notice.open && document.activeElement?.closest('.view') === null) {
    document.querySelector('#main').focus({ preventScroll: true });
  }
}

async function observe(manual = false) {
  if (observation) return observation;
  clearTimeout(timer);
  refresh.disabled = true;
  observation = (async () => {
    const fresh = lastRead ? dataSession() : data;
    let revisionFailed = false;
    const record = await fresh.get('market-release.json').catch(() => { revisionFailed = true; });
    const newRevision = typeof record?.revision === 'string' ? record.revision : null;
    const currentPhase = clockPhase(now());
    const changed = revision !== undefined && newRevision && newRevision !== revision;
    // A failed or missing receipt must continue morning retries, even on an unchanged release.
    const due = await import('./forecast-data.js')
      .then(module => module.isMorningComplete(fresh)).catch(() => false);
    if (manual || changed || (completed !== undefined && completed !== due) || currentPhase !== phase || (lastRead && (data.failed.size || !newRevision))) {
      data = fresh;
      visit({ reset: true, preserveScroll: true });
    }
    if (newRevision) revision = newRevision;
    completed = due;
    phase = currentPhase;
    lastRead = Date.now();
    connection.textContent = revisionFailed ? '배포 상태를 확인하지 못했습니다. 각 자료의 기준일을 확인해 주세요.' : '';
    connection.hidden = !revisionFailed;
    if (!document.hidden) timer = setTimeout(() => observe(), nextCheck(now(), due));
  })().finally(() => {
    refresh.disabled = false;
    observation = null;
  });
  return observation;
}

document.querySelector('.skip-link').addEventListener('click', event => {
  event.preventDefault();
  document.querySelector('#main').focus();
});
window.addEventListener('hashchange', () => visit());
refresh.addEventListener('click', () => observe(true));
document.addEventListener('visibilitychange', () => {
  if (document.hidden) clearTimeout(timer);
  else observe();
});
window.addEventListener('pageshow', event => { if (event.persisted) observe(); });
window.addEventListener('online', () => { if (!document.hidden) observe(true); });
document.querySelector('#show-notice').addEventListener('click', () => notice.showModal());
notice.addEventListener('close', () => {
  if (notice.returnValue === 'accept') {
    try { localStorage.setItem('stock-radar-notice-v1', 'yes'); } catch { /* storage can be disabled */ }
  }
});
let acknowledged = false;
try { acknowledged = localStorage.getItem('stock-radar-notice-v1') === 'yes'; } catch { /* use the dialog for this visit */ }
if (!acknowledged) notice.showModal();
visit();
observe();
// A verified morning may schedule the next network check for tomorrow. Update the UI at KST close/midnight as well.
setInterval(() => { if (!document.hidden && phase !== clockPhase(now())) observe(); }, 60000);
