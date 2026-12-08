import json
import subprocess
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import refresh_cfd_dashboard as daily

CHECK = datetime(2026, 11, 25, 9, tzinfo=UTC)
DOC = SimpleNamespace(
    document_ref="788",
    observation_date="2026-11-24",
    posted_date="2026-11-25",
    source_url="https://www.kofia.or.kr/brd/m_198/view.do?seq=788",
    attachment_url="https://www.kofia.or.kr/brd/m_198/down.do?seq=788",
)


def frees_is_row(day):
    return {
        "date": day, "total_krw": 109, "kospi_krw": 22, "kosdaq_krw": 33,
        "buy_krw": 100, "sell_krw": 9, "kospi_buy_krw": 20, "kospi_sell_krw": 2,
        "kosdaq_buy_krw": 30, "kosdaq_sell_krw": 3,
    }


def test_without_reuse_confirmation_only_official_post_metadata_is_exported(tmp_path, monkeypatch):
    calls = []

    def fetch(url):
        calls.append(url)
        return b"board"

    monkeypatch.setattr(daily, "discover_disclosures", lambda html, limit: [DOC])
    def free(*_):
        pytest.fail("FreeSIS balance fetch requires source approval")

    status = daily.refresh(tmp_path, as_of=CHECK, fetch=fetch, fetch_total=free)
    assert status["status"] == "source_current"
    assert status["data_status"] == "source_permission_unconfirmed"
    assert status["latest"]["observation_date"] == "2026-11-24"
    assert calls == [daily.KOFIA_INDEX_URL]
    assert not (tmp_path / "cfd_market_history.json").exists()
    assert not (tmp_path / "cfd_frees_is_history.json").exists()


def test_verified_refresh_publishes_aggregates_and_retains_them_on_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(daily, "discover_disclosures", lambda html, limit: [DOC])
    rows = [
        SimpleNamespace(market="KOSPI", value_krw=10_000, ticker="000660", quantity=12),
        SimpleNamespace(market="KOSPI", value_krw=50_000, ticker="005930", quantity=55),
        SimpleNamespace(market="KOSDAQ", value_krw=20_000, ticker="099111", quantity=2),
    ]
    monkeypatch.setattr(daily, "parse_pdf", lambda data, observation_date: rows)
    monkeypatch.setattr(daily, "which", lambda name: "/usr/bin/pdftotext")
    kwargs = {"as_of": CHECK, "permit_aggregates": True}
    status = daily.refresh(tmp_path, fetch=lambda url: b"official", **kwargs)
    assert status["data_status"] == "ready"
    p = tmp_path / "cfd_market_history.json"
    successful = p.read_bytes()
    assert (
        b"000660" not in successful and b"005930" not in successful and b"099111" not in successful
    )
    assert b"60000" in successful and b"20000" in successful

    def failed(url):
        if url == daily.KOFIA_INDEX_URL:
            return b"board"
        raise OSError("provider unavailable")

    status = daily.refresh(tmp_path, fetch=failed, **kwargs)
    assert status["data_status"] == "stale"
    assert p.read_bytes() == successful


def test_frees_is_still_refreshes_when_pdf_source_is_unavailable(tmp_path):
    def failed(url):
        raise OSError("board unavailable")

    def free(first, last):
        return {definition: [frees_is_row(last)] for definition in daily.FREESIS_DEFINITIONS}

    status = daily.refresh(
        tmp_path, as_of=CHECK, fetch=failed, permit_aggregates=True, fetch_totals=free
    )
    assert status["status"] == "source_unavailable"
    assert status["frees_is_status"] == "ready"
    assert (tmp_path / "cfd_frees_is_history.json").is_file()
    assert not (tmp_path / "cfd_market_history.json").exists()


def test_bad_prior_document_url_does_not_interrupt_frees_is(tmp_path):
    row = {
        "date": "2026-11-24", "posted_date": "2026-11-25", "received_at": CHECK.isoformat(),
        "source_url": "https://[", "document_sha256": "0" * 64,
        "value_krw": 20_000, "valid_count": 2,
    }
    (tmp_path / daily.HISTORY).write_text(json.dumps({
        "schema_version": "cfd_market_history_v1", "unit": "KRW",
        "markets": {market: [row] for market in daily.MARKETS},
    }))
    result = daily.refresh(tmp_path, as_of=CHECK, fetch=lambda _: b"bad board",
                           permit_aggregates=True, fetch_total=lambda *args: [frees_is_row(args[-1])])
    assert result["data_status"] == "unavailable"
    assert result["frees_is_status"] == "ready"


def test_frees_is_not_ready_when_one_definition_is_stale(tmp_path):
    def totals(definition, first, last):
        return [frees_is_row(last if definition == "with_margin" else "2026-11-23")]

    result = daily.refresh(
        tmp_path, as_of=CHECK, fetch=lambda _: b"bad board", permit_aggregates=True, fetch_total=totals
    )
    assert result["frees_is_status"] == "stale"
    assert result["frees_is_series_status"] == {"with_margin": "ready", "without_margin": "stale"}
    assert result["frees_is_latest_observation_dates"] == {
        "with_margin": "2026-11-24", "without_margin": "2026-11-23"
    }


@pytest.mark.parametrize("bad_rows", [
    None,
    [frees_is_row("2026-11-24"), frees_is_row("2026-11-24")],
    [frees_is_row("2026-11-24"), frees_is_row("2026-11-23")],
    [frees_is_row("2026-11-25")],
    [dict(frees_is_row("2026-11-24"), sell_krw=8)],
    [dict(frees_is_row("2026-11-24"), sell_krw=-1)],
    [dict(frees_is_row("2026-11-24"), sell_krw=float("inf"))],
    [dict(frees_is_row("2026-11-24"), buy_krw=2**53, total_krw=2**53 + 9)],
])
def test_bad_frees_is_definition_keeps_its_own_last_good_row(tmp_path, bad_rows):
    kwargs = {"as_of": CHECK, "fetch": lambda _: b"bad board", "permit_aggregates": True}
    daily.refresh(tmp_path, fetch_total=lambda *_: [frees_is_row("2026-11-23")], **kwargs)

    def totals(definition, first, last):
        if definition == "with_margin":
            if bad_rows is None:
                raise OSError("FreeSIS margin query unavailable")
            return bad_rows
        return [dict(frees_is_row(last), ticker="PRIVATE")]

    result = daily.refresh(tmp_path, fetch_total=totals, **kwargs)
    assert result["frees_is_series_status"] == {"with_margin": "stale", "without_margin": "ready"}
    target = tmp_path / daily.FREESIS_HISTORY
    assert "PRIVATE" not in target.read_text()
    series = json.loads(target.read_text())["series"]
    assert series["with_margin"] == [frees_is_row("2026-11-23")]
    assert series["without_margin"][-1] == frees_is_row("2026-11-24")


def test_bad_domestic_market_keeps_the_previous_document_for_both_markets(tmp_path, monkeypatch):
    monkeypatch.setattr(daily, "discover_disclosures", lambda html, limit: [DOC])
    monkeypatch.setattr(daily, "which", lambda _: "/usr/bin/pdftotext")
    valid = [
        SimpleNamespace(market="KOSPI", value_krw=50_000),
        SimpleNamespace(market="KOSDAQ", value_krw=20_000),
    ]
    monkeypatch.setattr(daily, "parse_pdf", lambda *_: valid)
    kwargs = {"as_of": CHECK, "permit_aggregates": True}
    daily.refresh(tmp_path, fetch=lambda _: b"first", **kwargs)
    history = tmp_path / daily.HISTORY
    original = history.read_bytes()

    # The source PDF expresses amounts in ten-thousands of KRW.
    valid[1].value_krw = 20_001
    result = daily.refresh(tmp_path, fetch=lambda _: b"revision", **kwargs)
    assert result["pdf_failures"] == 1
    assert result["data_status"] == "stale"
    assert result["domestic_latest_observation_date"] == "2026-11-24"
    assert history.read_bytes() == original

    monkeypatch.setattr(daily, "which", lambda _: None)
    result = daily.refresh(tmp_path, fetch=lambda _: b"second revision", **kwargs)
    assert result["data_status"] == "stale"
    assert history.read_bytes() == original


@pytest.mark.parametrize("missing", ["none", "all", "side", "session"])
def test_frees_is_backfills_only_if_prior_side_history_is_incomplete(tmp_path, missing):
    def source_rows(first, last):
        _, sessions = daily.exchange_schedule("XKRX", date.fromisoformat(first), date.fromisoformat(last))
        return [frees_is_row(day.date().isoformat()) for day in sessions]

    target = tmp_path / "cfd_frees_is_history.json"
    rows = source_rows("2024-11-22", "2026-11-23")
    if missing == "side":
        rows[100].pop("sell_krw")
    elif missing == "session":
        del rows[100]
    if missing != "all":
        target.write_text(json.dumps({
            "schema_version": "cfd_frees_is_history_v1",
            "unit": "KRW",
            "series": {"with_margin": rows, "without_margin": rows},
        }))

    calls = []

    def free(definition, first, last):
        calls.append((first, last))
        return source_rows(first, last)

    result = daily.refresh(
        tmp_path, as_of=CHECK, fetch=lambda _: b"bad board", permit_aggregates=True, fetch_total=free
    )
    assert result["frees_is_status"] == "ready"
    (first, last), second = calls
    assert (first, last) == second
    assert last == "2026-11-24"
    if missing == "none":
        assert first == "2026-11-04"
    else:
        assert first <= "2024-11-22"
    series = json.loads(target.read_text())["series"]
    assert series["with_margin"][-1]["sell_krw"] == 9
    assert next(row for row in series["with_margin"] if row["date"] == "2024-11-22")["buy_krw"] == 100
    assert len([row for row in series["with_margin"] if row["date"] >= "2024-11-22"]) == 487


def test_ui_shows_stale_frees_is_status():
    script = Path(__file__).resolve().parents[1] / "docs/assets/cfd-balance.js"
    program = r"""
const vm = require('node:vm');
const fs = require('node:fs');
const status = {textContent: ''}, charts = {append() {}};
const info = {schema_version: 'cfd_status_v1', status: 'source_current', data_status: 'ready', frees_is_status: 'stale'};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), {
  document: {getElementById: id => id === 'cfd-status' ? status : charts, createElement: () => ({})},
  fetch: async path => ({ok: path.includes('cfd_status'), json: async () => info}),
});
setImmediate(() => console.log(status.textContent));
"""
    output = subprocess.check_output(["node", "-e", program, str(script)], text=True)
    assert "FreeSIS" in output and "지난 자료" in output


def test_ui_shows_signed_two_year_side_changes_with_legacy_and_outage_fallback():
    script = Path(__file__).resolve().parents[1] / "docs/assets/cfd-balance.js"
    program = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const JS = fs.readFileSync(process.argv[1], 'utf8');
const el = () => ({
  textContent: '', children: [], append(...nodes) { this.children.push(...nodes); },
  replaceChildren(...nodes) { this.children = nodes; }, setAttribute() {},
  addEventListener(name, callback) { const previous = this[name]; this[name] = () => { if (previous) previous(); callback(); }; },
  createTHead() { const heading = el(); this.append(heading); return heading; },
  createTBody() { const body = el(); this.append(body); return body; },
  insertRow() { const row = el(); this.append(row); return row; },
  getContext() { return null; },
});
const all = node => [node, ...node.children.flatMap(all)];
const u = 1e8;
function row(date, buy, sell, kospiBuy) {
  return {date, total_krw: (buy + sell) * u, buy_krw: buy * u, sell_krw: sell * u,
    kospi_krw: kospiBuy * u, kospi_buy_krw: kospiBuy * u, kospi_sell_krw: 0,
    kosdaq_krw: 0, kosdaq_buy_krw: 0, kosdaq_sell_krw: 0};
}
const dates = [];
for (let d = Date.UTC(2024, 10, 22); d < Date.UTC(2026, 10, 24); d += 7 * 86400000) {
  dates.push(new Date(d).toISOString().slice(0, 10));
}
const points = [{date: '2024-11-19', total_krw: 3 * u},
  ...dates.map(date => row(date, 10, 15, 5)), row('2026-11-24', 16, 11, 2)];

async function render(mode) {
  const status = el(), charts = el(), calls = [];
  const info = {schema_version: 'cfd_status_v1', status: 'source_current',
    data_status: 'source_permission_unconfirmed',
    frees_is_status: mode === 'gated' ? 'source_permission_unconfirmed' : 'ready'};
  const legacy = points.map(({date, total_krw}) => ({date, total_krw}));
  const partial = points.map(({sell_krw, ...row}) => row);
  const history = {schema_version: 'cfd_frees_is_history_v1',
    series: {with_margin: mode === 'legacy' ? legacy : mode === 'partial' ? partial : points, without_margin: legacy}};
  vm.runInNewContext(JS, {
    document: {getElementById: id => id === 'cfd-status' ? status : charts, createElement: el},
    fetch: async path => {
      calls.push(path);
      return {ok: true, json: async () => path.includes('cfd_status') ? info : history};
    },
  });
  await new Promise(resolve => setImmediate(resolve));
  return {charts, calls, body: () => all(charts).map(node => node.textContent).join(' ')};
}

(async () => {
  const actual = await render('sides');
  assert.match(actual.body(), /2년 매수·매도 명목잔고 누적 변화/);
  assert.match(actual.body(), /2024-11-22.*2026-11-24/);
  assert.match(actual.body(), /\+6\.00억 원/);
  assert.match(actual.body(), /-4\.00억 원/);
  const select = all(actual.charts).filter(node => node.change).at(-1);
  assert.ok(select);
  select.value = 'KOSPI';
  select.change();
  assert.match(actual.body(), /코스피 CFD 매수 명목잔고/);
  assert.match(actual.body(), /매수·매도 합계/);
  assert.match(actual.body(), /비교 시작일 2024-11-22/);
  assert.match(actual.body(), /증거금 차감.*자료 없음/);
  assert.match(actual.body(), /-3\.00억 원/);

  const legacy = await render('legacy');
  assert.match(legacy.body(), /FreeSIS 전체 명목잔고/);
  assert.doesNotMatch(legacy.body(), /2년 매수·매도 명목잔고 누적 변화/);

  const gated = await render('gated');
  assert.ok(gated.calls.includes('data/cfd_frees_is_history.json'));
  assert.match(gated.body(), /2년 매수·매도 명목잔고 누적 변화/);

  const partial = await render('partial');
  assert.match(partial.body(), /CFD 매수 명목잔고.*16\.00억 원/);
  assert.match(partial.body(), /CFD 매도 명목잔고.*자료 없음/);
  assert.match(partial.body(), /비교 시작일 2024-11-22/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    subprocess.run(["node", "-e", program, str(script)], check=True)


@pytest.mark.parametrize("error", [
    subprocess.TimeoutExpired("pdftotext", 30),
    subprocess.CalledProcessError(1, "pdftotext"),
])
def test_pdf_process_failure_keeps_prior_balance_and_refreshes_frees_is(tmp_path, monkeypatch, error):
    monkeypatch.setattr(daily, "discover_disclosures", lambda html, limit: [DOC])
    monkeypatch.setattr(daily, "which", lambda name: "/usr/bin/pdftotext")
    rows = [SimpleNamespace(market=market, value_krw=100_000) for market in daily.MARKETS]
    monkeypatch.setattr(daily, "parse_pdf", lambda *_: rows)
    daily.refresh(tmp_path, as_of=CHECK, fetch=lambda _: b"pdf", permit_aggregates=True)
    history = tmp_path / daily.HISTORY
    original = history.read_bytes()

    def failed(*_):
        raise error

    def totals(definition, first, last):
        return [frees_is_row(last)]

    monkeypatch.setattr(daily, "parse_pdf", failed)
    result = daily.refresh(tmp_path, as_of=CHECK, fetch=lambda _: b"pdf", permit_aggregates=True, fetch_total=totals)
    assert result["pdf_failures"] == 1
    assert result["data_status"] == "stale"
    assert result["frees_is_status"] == "ready"
    assert history.read_bytes() == original
    assert (tmp_path / "cfd_frees_is_history.json").exists()


def test_ui_loads_valid_history_even_when_status_lookup_fails():
    script = Path(__file__).resolve().parents[1] / "docs/assets/cfd-balance.js"
    program = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const el = () => ({textContent: '', children: [], append(...x) {this.children.push(...x)},
  replaceChildren(...x) {this.children = x}, setAttribute() {}, addEventListener() {},
  createTHead() {const e = el(); this.append(e); return e},
  createTBody() {const e = el(); this.append(e); return e},
  insertRow() {const e = el(); this.append(e); return e}, getContext() {return null}});
const status = el(), charts = el();
const row = {date: '2026-11-24', total_krw: 268359918, buy_krw: 200000000, sell_krw: 68359918,
  kospi_krw: 200000000, kospi_buy_krw: 200000000, kospi_sell_krw: 0,
  kosdaq_krw: 0, kosdaq_buy_krw: 0, kosdaq_sell_krw: 0};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), {
  document: {getElementById: id => id === 'cfd-status' ? status : charts, createElement: el},
  fetch: async path => {
    if (path.includes('status') || path.includes('market_history')) throw Error('unavailable');
    return {ok: true, json: async () => ({schema_version: 'cfd_frees_is_history_v1', series: {with_margin: [row, {...row, date: '2026-11-25', sell_krw: -1}]}})};
  },
});
const flatten = n => [n, ...n.children.flatMap(flatten)];
setImmediate(() => {
  const body = flatten(charts).map(n => n.textContent).join(' ');
  assert.match(body, /2026-11-24/);
  assert.match(body, /매수/);
  assert.match(body, /매도/);
  assert.match(body, /1개 관측/);
  assert.match(body, /0\.68359918억 원/);
  assert.doesNotMatch(body, /2026-11-25/);
  assert.doesNotMatch(body, /2년 매수·매도 명목잔고 누적 변화/);
});
"""
    subprocess.run(["node", "-e", program, str(script)], check=True)


def test_ui_explains_when_no_valid_balance_history_exists():
    script = Path(__file__).resolve().parents[1] / "docs/assets/cfd-balance.js"
    program = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const status = {textContent: ''}, charts = {children: [], append(x) {this.children.push(x)}};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), {
  document: {getElementById: id => id === 'cfd-status' ? status : charts,
    createElement: () => ({textContent: '', className: ''})},
  fetch: async () => ({ok: false}),
});
setImmediate(() => assert.equal(charts.children[0]?.textContent, '확인된 잔고 자료가 없습니다.'));
"""
    subprocess.run(["node", "-e", program, str(script)], check=True)


def _dated_doc(ref, day):
    return SimpleNamespace(document_ref=str(ref), observation_date=day, posted_date=day,
                           source_url=f"https://www.kofia.or.kr/brd/m_198/view.do?seq={ref}",
                           attachment_url=f"https://www.kofia.or.kr/brd/m_198/down.do?seq={ref}")


def test_board_walks_to_older_history_gap_and_prefers_latest_correction(monkeypatch):
    sessions = sorted(daily._session_dates("2026-11-02", "2026-11-24"))
    rows = [_dated_doc(100 + i, day) for i, day in enumerate(sessions)]
    pages = [rows[-10:][::-1], rows[:-10][::-1]]
    newer = _dated_doc(200, rows[-1].observation_date)
    pages[0].insert(0, newer)
    # An exchange session missing in the middle must trigger traversal even when the latest is present.
    points = dict.fromkeys(sessions)
    del points[sessions[2]]
    monkeypatch.setattr(daily, "discover_disclosures", lambda raw, limit: pages[int(raw)])
    calls = []

    def fetch(url):
        calls.append(url)
        return b"1" if "?page=2" in url else b"0"

    listed, incomplete = daily._board_disclosures(fetch, CHECK.date(), points, sessions[-1], True)
    assert calls == [daily.KOFIA_INDEX_URL, daily.KOFIA_INDEX_URL + "?page=2"]
    assert not incomplete and listed[0] == newer
    assert rows[2] in listed and rows[-1] not in listed


@pytest.fixture
def official_receipt(tmp_path, monkeypatch):
    days = ["2026-11-20", "2026-11-23", "2026-11-24"]
    docs = [_dated_doc(790 - i, day) for i, day in enumerate(reversed(days))]
    monkeypatch.setattr(daily, "discover_disclosures", lambda raw, limit: docs)
    monkeypatch.setattr(daily, "which", lambda _: "pdftotext")
    monkeypatch.setattr(daily, "parse_pdf", lambda *_: [
        SimpleNamespace(market=m, value_krw=10000) for m in daily.MARKETS
    ])
    receipt = tmp_path / "receipt.json"
    daily.refresh(tmp_path / "local", as_of=CHECK, fetch=lambda url: url.encode(), permit_aggregates=True,
                  fetch_total=lambda *_: [frees_is_row(d) for d in days], export_receipt=receipt)
    return receipt, docs


def test_hosted_checkout_recovers_with_receipt_and_keeps_original_clocks(tmp_path, official_receipt):
    receipt, _ = official_receipt

    def offline(*_):
        raise OSError("provider unreachable")

    hosted = tmp_path / "hosted"
    checked = CHECK.replace(hour=11)
    result = daily.refresh(hosted, as_of=checked, fetch=offline, fetch_total=offline,
                           permit_aggregates=True, fallback_receipt=receipt)
    assert result["data_status"] == result["frees_is_status"] == "ready"
    assert set(result["input_sources"].values()) == {"local_receipt"}
    assert set(result["direct_observation_dates"].values()) == {None}
    assert result["checked_at"] == checked.isoformat() and result["fallback_checked_at"] == CHECK.isoformat()
    state = json.loads((hosted / daily.FREESIS_HISTORY).read_bytes())
    assert state["series_received_at"] == dict.fromkeys(daily.FREESIS_DEFINITIONS, CHECK.isoformat())
    history = json.loads((hosted / daily.HISTORY).read_bytes())
    assert all(row["received_at"] == CHECK.isoformat() for v in history["markets"].values() for row in v)

    next_day = daily.refresh(hosted, as_of=checked.replace(day=26), fetch=offline, fetch_total=offline,
                             permit_aggregates=True, fallback_receipt=receipt)
    assert next_day["status"] == "source_delayed"
    assert next_day["frees_is_status"] == next_day["data_status"] == "stale"


def test_local_receipt_fills_gap_even_when_hosted_has_today_and_direct_correction_wins(tmp_path, official_receipt, monkeypatch):
    receipt, docs = official_receipt
    hosted = tmp_path / "hosted"
    # Direct list and FreeSIS response both omit the middle session.
    monkeypatch.setattr(daily, "discover_disclosures", lambda raw, limit: [docs[0], docs[2]])
    day = docs[0].observation_date
    correction = dict(frees_is_row(day), total_krw=110, buy_krw=101)
    kwargs = dict(permit_aggregates=True, fallback_receipt=receipt)
    current = CHECK.replace(hour=12)
    def free(definition, *_):
        return [correction] if definition == "with_margin" else []
    result = daily.refresh(hosted, as_of=current, fetch=lambda _: b"new PDF", fetch_total=free, **kwargs)
    assert result["input_sources"] == {"board": "direct", "domestic": "direct",
                                       "with_margin": "direct", "without_margin": "local_receipt"}
    assert result["data_status"] == result["frees_is_status"] == "ready"
    state = json.loads((hosted / daily.FREESIS_HISTORY).read_bytes())
    assert [r["date"] for r in state["series"]["with_margin"]] == sorted(d.observation_date for d in docs)
    assert state["series"]["with_margin"][-1] == correction
    assert state["series_received_at"]["with_margin"] == current.isoformat()
    assert docs[1].observation_date in result["receipt_backfill_dates"]["domestic"]
    assert docs[1].observation_date in result["receipt_backfill_dates"]["with_margin"]
    for path in (daily.FREESIS_HISTORY, daily.HISTORY):
        before = (hosted / path).read_bytes()
        def offline(*_):
            raise OSError
        result = daily.refresh(hosted, as_of=current.replace(hour=13), fetch=offline, fetch_total=offline, **kwargs)
        assert before == (hosted / path).read_bytes()
        assert result["input_sources"]["with_margin"] == "retained"
        assert result["input_sources"]["domestic"] == "retained"


@pytest.mark.parametrize("change", [
    lambda d: d.update(unit="million KRW"),
    lambda d: d["sources"].update(total_with_margin="https://elsewhere.example"),
    lambda d: d.update(checked_at="2026-11-26T00:00:00+00:00"),
    lambda d: d["series"]["with_margin"][0].update(received_at="2035-01-01T00:00:00+00:00"),
    lambda d: d["series"]["with_margin"][0].update(total_krw=5),
    lambda d: d["series"]["with_margin"][0].update(date="2026-11-21"),
    lambda d: d["markets"]["KOSPI"][0].update(source_url="https://other.example/view"),
    lambda d: d["markets"]["KOSPI"][0].update(document_sha256="a" * 64),
    lambda d: d["markets"]["KOSPI"][0].update(value_krw=10001),
    lambda d: d["markets"]["KOSPI"][0].update(ticker="PRIVATE"),
])
def test_tampered_local_receipt_is_rejected_without_blocking_direct(tmp_path, official_receipt, change):
    receipt, _ = official_receipt
    data = json.loads(receipt.read_bytes())
    change(data)
    receipt.write_text(json.dumps(data))
    result = daily.refresh(tmp_path / "host", as_of=CHECK, fetch=lambda url: url.encode(),
                           permit_aggregates=True, fetch_total=lambda *_: [frees_is_row("2026-11-24")],
                           fallback_receipt=receipt)
    assert result["fallback_receipt_status"] == "invalid"
    assert set(result["input_sources"].values()) == {"direct"}


def test_incomplete_local_collection_preserves_previous_receipt(tmp_path, official_receipt):
    receipt, _ = official_receipt
    original = receipt.read_bytes()
    with pytest.raises(ValueError, match="incomplete direct CFD"):
        daily.refresh(tmp_path / "local", as_of=CHECK, fetch=lambda url: url.encode(),
                      permit_aggregates=True, fetch_total=lambda *_: [], export_receipt=receipt)
    assert receipt.read_bytes() == original
