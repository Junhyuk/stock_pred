import json
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from roboquant.index_forecast import official_credit as credit
from roboquant.index_forecast.official_credit import CreditSourceError, collect_credit_balances

HTML = """<html><body><dl><dt><a onclick="clickJisuMenu('OS0026')">신용융자</a></dt>
<dd><span class="dan">백만원</span> | <span class="date">11/18</span></dd>
<dd><span class="num1">26,266,366</span><span class="num2b">-67,489</span></dd>
</dl></body></html>"""


class Response:
    def __init__(self, body=HTML):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def read(self, size=-1):
        return self.body.encode("utf-8")


def fixed_time():
    return datetime(2026, 11, 19, 13, 20, tzinfo=UTC)


def test_official_homepage_returns_only_global_balance_with_actual_receipt():
    with (
        patch("roboquant.index_forecast.official_credit.urlopen", return_value=Response()) as fetch,
        patch("roboquant.index_forecast.official_credit._now_utc", fixed_time),
    ):
        rows = collect_credit_balances(as_of=datetime(2026, 11, 19, 9, 13, tzinfo=UTC))
    assert len(rows) == 1
    row = rows[0]
    assert row["market"] == "GLOBAL"
    assert row["series"] == "MARGIN_CREDIT_BALANCE"
    assert row["observation_date"] == "2026-11-18"
    assert row["value"] == 26_266_366_000_000
    assert row["unit"] == "KRW"
    assert row["source"] == "kofia_freesis_margin_credit"
    assert row["received_at"] == "2026-11-19T13:20:00+00:00"
    assert row["published_at"] is None and row["is_final"] is None
    assert row["availability_policy"] == "observed"
    assert fetch.call_args.kwargs["timeout"] <= 15


@pytest.mark.parametrize(
    "html",
    [
        HTML.replace("백만원", "억원"),
        HTML.replace("26,266,366", "-"),
        HTML.replace("OS0026", "OS0027"),
        HTML + HTML,
    ],
)
def test_invalid_unverified_or_ambiguous_html_fails_closed(html):
    with (
        patch("roboquant.index_forecast.official_credit.urlopen", return_value=Response(html)),
        patch("roboquant.index_forecast.official_credit._now_utc", fixed_time),
    ):
        with pytest.raises(CreditSourceError):
            collect_credit_balances(as_of=fixed_time())


def test_prior_cutoff_must_not_relabel_current_snapshot_as_historical():
    with (
        patch("roboquant.index_forecast.official_credit.urlopen", return_value=Response()),
        patch("roboquant.index_forecast.official_credit._now_utc", fixed_time),
    ):
        with pytest.raises(CreditSourceError):
            collect_credit_balances(as_of=datetime(2025, 11, 19, tzinfo=UTC))


def test_year_rollover_uses_recent_prior_year_without_fabricating_future_date():
    january = datetime(2027, 1, 2, 8, 0, tzinfo=UTC)
    with (
        patch(
            "roboquant.index_forecast.official_credit.urlopen",
            return_value=Response(HTML.replace("11/18", "12/31")),
        ),
        patch("roboquant.index_forecast.official_credit._now_utc", return_value=january),
    ):
        rows = collect_credit_balances(as_of=january)
    assert rows[0]["observation_date"] == "2026-12-31"


def period_sample():
    # The FreeSIS table's tmpV40=1000000 amounts are independently rounded to millions.
    return {"unit": "", "dsmHeader": "", "ds1": [
        {"TMPV1": "20261202", "TMPV2": 24510705, "TMPV3": 18783032, "TMPV4": 5727673},
        {"TMPV1": "20261201", "TMPV2": 24537574, "TMPV3": 18800000, "TMPV4": 5737573},
    ]}


def test_daily_table_is_first_keyless_and_keeps_all_dates_and_actual_receipt(monkeypatch):
    as_of = datetime(2026, 12, 3, 10, tzinfo=UTC)
    def fetch(url, payload):
        assert url == credit.PERIOD_URL
        assert payload["dmSearch"] == {
            "OBJ_NM": "STATSCU0100000070BO", "tmpV1": "D", "tmpV40": "1000000",
            "tmpV41": "1", "tmpV45": "20261103", "tmpV46": "20261203",
        }
        return json.dumps(period_sample()).encode(), as_of
    monkeypatch.setattr(credit, "_read", fetch)
    rows = collect_credit_balances(as_of=as_of, api_key="unused")
    assert len(rows) == 6 and {r["received_at"] for r in rows} == {as_of.isoformat()}
    assert {(r["market"], r["value"]) for r in rows if r["observation_date"] == "2026-12-02"} == {
        ("GLOBAL", 24510705000000), ("KOSPI", 18783032000000), ("KOSDAQ", 5727673000000),
    }


@pytest.mark.parametrize("bad", ["unit", "bad_sum", "duplicate", "future", "stale", "fraction", "missing"])
def test_invalid_period_does_not_emit_any_rows(monkeypatch, bad):
    sample = period_sample()
    if bad == "unit":
        sample["unit"] = "억원"
    elif bad == "duplicate":
        sample["ds1"].append(sample["ds1"][0])
    elif bad == "missing":
        del sample["ds1"][0]["TMPV3"]
    elif bad == "stale":
        sample["ds1"] = [{**sample["ds1"][0], "TMPV1": "20261115"}]
    else:
        col, value = {"bad_sum": ("TMPV2", 2), "future": ("TMPV1", "20261205"),
                      "fraction": ("TMPV4", 1.1)}[bad]
        sample["ds1"][0][col] = value
    as_of = datetime(2026, 12, 3, tzinfo=UTC)
    monkeypatch.setattr(credit, "_read", lambda *_: (json.dumps(sample).encode(), as_of))
    with pytest.raises(CreditSourceError):
        credit.collect_credit_period(as_of=as_of)


def test_dated_summary_succeeds_after_period_failure_and_ignores_other_credit_rows(monkeypatch):
    from datetime import timedelta
    as_of = datetime(2026, 12, 3, tzinfo=UTC)
    titles = {f"TMPV{6+i}": (as_of.date() - timedelta(days=i+1)).strftime("%Y%m%d") for i in range(15)}
    amounts = dict.fromkeys(titles, "24510705")
    data = {"code": "SUCCESS", "success": True, "dmTitle": titles, "dsResultList": [
        {"TMPV1": "신용공여", "TMPV2": "합계", **dict.fromkeys(titles, "9000")},
        {"TMPV1": "신용공여", "TMPV2": "신용거래융자", **amounts},
    ]}
    def fetch(url, payload):
        if url == credit.PERIOD_URL:
            raise TimeoutError
        assert url == credit.STOCK_SUMMARY_URL
        return json.dumps(data).encode(), as_of
    monkeypatch.setattr(credit, "_read", fetch)
    rows = collect_credit_balances(as_of=as_of)
    assert len(rows) == 15
    assert {(r["market"], r["value"]) for r in rows} == {("GLOBAL", 24510705000000)}


def fsc_sample():
    return {"response": {"header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE."},
                         "body": {"numOfRows": 100, "pageNo": 1, "totalCount": 1,
                                  "items": {"item": [{"basDt": "20260828", "crdTrFingWhl": "33337971124201",
                                                     "crdTrFingScrs": "26386088993063",
                                                     "crdTrFingKosdaq": "6951882131138"}]}}}}


def test_fsc_documented_sample_is_exact_and_source_independent(monkeypatch):
    from urllib.parse import parse_qs, urlsplit
    as_of = datetime(2026, 8, 31, tzinfo=UTC)
    def fetch(url):
        params = parse_qs(urlsplit(url).query)
        assert params["serviceKey"] == ["example+key/"]
        assert params["beginBasDt"] == ["20260801"] and params["endBasDt"] == ["20260901"]
        return json.dumps(fsc_sample()).encode(), as_of
    monkeypatch.setattr(credit, "_read", fetch)
    def unavailable(**_):
        raise CreditSourceError
    monkeypatch.setattr(credit, "collect_freesis_credit", unavailable)
    rows = collect_credit_balances(as_of=as_of, api_key="example%2Bkey%2F")
    assert [r["value"] for r in rows] == [33337971124201, 26386088993063, 6951882131138]
    assert all(r["source"] == credit.FSC_SOURCE and r["received_at"] == as_of.isoformat() for r in rows)
    free = [{**r, "value": ((r["value"] + 500000) // 1000000)*1000000, "source": credit.SOURCE} for r in rows]
    both = credit.reconcile_credit_sources(rows, free)
    assert credit.select_credit_rows(both) == rows
    assert len(credit.validate_credit_rows(both, as_of=as_of)) == 6
    free[0]["value"] += 1000000
    assert credit.reconcile_credit_sources(rows, free) == free


@pytest.mark.parametrize("fault", ["auth", "partial_page", "future", "fraction", "sum", "duplicates", "network"])
def test_fsc_errors_are_sanitized_and_freesis_still_works(monkeypatch, fault):
    as_of = datetime(2026, 8, 31, tzinfo=UTC)
    sample = fsc_sample()
    body = sample["response"]["body"]
    item = body["items"]["item"][0]
    if fault == "auth":
        sample["response"]["header"]["resultCode"] = "30"
    elif fault == "partial_page":
        body["totalCount"] = 7
    elif fault == "future":
        item["basDt"] = "20260901"
    elif fault == "fraction":
        item["crdTrFingWhl"] = "1.9"
    elif fault == "sum":
        item["crdTrFingKosdaq"] = 1
    elif fault == "duplicates":
        body["items"]["item"].append(item)
        body["totalCount"] = 2
    def fetch(url):
        if fault == "network":
            raise OSError(url)
        return json.dumps(sample).encode(), as_of
    monkeypatch.setattr(credit, "_read", fetch)
    with pytest.raises(CreditSourceError) as failure:
        credit.collect_fsc_credit(as_of=as_of, api_key="secret-test-value")
    assert "secret-test-value" not in str(failure.value) and failure.value.__cause__ is None
    free = [credit._row("GLOBAL", as_of.date(), 1000000, credit.SOURCE, as_of)]
    monkeypatch.setattr(credit, "collect_freesis_credit", lambda **_: free)
    assert collect_credit_balances(as_of=as_of, api_key="secret-test-value") == free
