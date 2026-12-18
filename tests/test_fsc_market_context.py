import json
import sqlite3
from datetime import date
from urllib.parse import parse_qs, urlsplit

import pytest

from roboquant.index_forecast.benchmark_sources import HttpResponse
from scripts import collect_fsc_market_context as fsc


def opt(kind, strike, volume, product="파생 옵션 코스피200", isin=None):
    return dict(basDt="20261202", prdCtg=product, itmsNm=f"코스피200 {kind} 202612 {strike}",
                trqu=volume, isinCd=isin or f"{kind}{strike}")


def test_options_require_complete_distinct_monthly_contracts_and_allow_real_zero():
    rows = [opt("P", "180.0", "0"), opt("C", "180.0", "5"),
            opt("P", "185.0", "25", product="파생 옵션 코스피200 위클리")]
    assert fsc.summarize_options(rows, "코스피200", "20261202") == {"call_volume": 5, "put_volume": 0, "put_call_ratio": 0}
    for bad in (rows[:1], rows + rows[:1], [rows[0], opt("C","180.0","-")]):
        with pytest.raises(ValueError):
            fsc.summarize_options(bad, "코스피200", "20261202")


def test_only_nearest_standard_future():
    def future(name, cat="파생 선물 코스피200 (주간)", close="320.25"):
        return dict(basDt="20261202", prdCtg=cat, itmsNm=name, clpr=close, opnint="15", trqu="0")
    rows = [future("코스피200 F 202703"), future("코스피200 F 202612"),
            future("코스피200 F 202511"),future("미니코스피200 F 202612", "파생 선물 미니코스피200")]
    assert fsc.near_future(rows, "코스피200", "20261202")["month"] == "202612"
    with pytest.raises(ValueError):
        fsc.near_future([future("코스피200 F 202612", close="-"),rows[0]], "코스피200", "20261202")


def test_pagination_refuses_truncation_and_inconsistent_counts():
    def request(_, params):
        return ([{"a":1},{"a":2}],3) if params["pageNo"] == 1 else ([],3)
    with pytest.raises(ValueError):
        fsc.all_rows(request,"endpoint",{},size=2)
    with pytest.raises(ValueError):
        fsc.all_rows(lambda _, p: ([{}],2 if p["pageNo"]==1 else 3),"",{},size=1)


def test_private_revisions_preserve_original_receipts_and_do_not_duplicate(tmp_path):
    path=tmp_path / "context.sqlite"
    for value,stamp in [(1,"01"),(1,"02"),(2,"03")]:
        fsc.record(path,"index_KOSPI",date(2026,12,2),{"close":value},stamp)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT received_at FROM observation ORDER BY rowid").fetchall() == [("01",),("03",)]


def test_fsc_publication_window_uses_completed_krx_sessions_and_kst_cutoff():
    from datetime import datetime

    for stamp, latest, expected in (
        ("2026-12-03T07:30:00+09:00", "2026-12-02", "2026-12-01"),
        ("2026-12-03T13:00:00+09:00", "2026-12-02", "2026-12-02"),
        ("2026-12-03T16:00:00+09:00", "2026-12-03", "2026-12-02"),
        ("2026-12-05T07:30:00+09:00", "2026-12-04", "2026-12-03"),
        ("2026-06-04T07:30:00+09:00", "2026-06-02", "2026-06-01"),
    ):
        dates, due = fsc.collection_sessions(datetime.fromisoformat(stamp))
        assert dates[0].isoformat() == latest
        assert due.isoformat() == expected


def test_exact_date_probes_differentiate_delayed_stale_and_missing(tmp_path):
    dates = [date(2026, 12, d) for d in (3, 2, 1)]
    expected = dates[1]

    def run(available):
        called = []

        def request(_, params):
            day = params["basDt"]
            called.append(day)
            if day not in available:
                return [], 0
            return [dict(basDt=day, idxNm="코스피", clpr="350.00")], 1

        result = fsc.check_series(("KOSPI", "코스피", "index"), request, dates, expected, {},
                                  tmp_path / "context.sqlite")
        return result, called

    result, called = run({"20261201", "20261202"})
    assert (result[1:3], called) == (("2026-12-02", "publication_lag"), ["20261203", "20261202"])
    assert run({"20261203"})[0][2] == "current"
    assert run({"20261201"})[0][2] == "stale"
    assert run(set())[0][2] == "unavailable"


def test_one_malformed_derivative_family_cannot_abort_other_series(tmp_path):
    day = date(2026, 12, 2)
    def request(endpoint, params):
        if endpoint == fsc.OPTIONS:
            row = opt("C", "1", "5")
            row["itmsNm"] = None
            return [row], 1
        return [dict(basDt="20261202", idxNm="코스피", clpr="350.00")], 1

    args = (request, [day], day, {}, tmp_path / "context.sqlite")
    assert fsc.check_series(("KOSPI200", "코스피200", "option"), *args)[2] == "unavailable"
    assert fsc.check_series(("KOSPI", "코스피", "index"), *args)[2] == "current"


def test_option_retry_resumes_the_failed_page_and_never_reports_a_partial_total(monkeypatch):
    pages = []

    def fetch(request, timeout):
        page = int(parse_qs(urlsplit(request.full_url).query)["pageNo"][0])
        pages.append(page)
        if pages == [1, 2]:
            raise fsc.SourceError("network_error")
        if pages == [1, 2, 2]:
            return HttpResponse(503, b"")
        body = {"totalCount": 2, "items": {"item": [opt("C" if page == 1 else "P", "180", "7")]}}
        return HttpResponse(200, json.dumps({"response": {"header": {"resultCode": "00"}, "body": body}}).encode())

    monkeypatch.setattr(fsc, "_fetch", fetch)
    monkeypatch.setattr(fsc, "sleep", lambda seconds: None)
    request = fsc.market_request("unused")
    result = fsc.all_rows(request, fsc.OPTIONS, {"basDt": "20261202"}, size=1)
    assert pages == [1, 2, 2, 2]
    assert fsc.summarize_options(result, "코스피200", "20261202")["put_call_ratio"] == 1


def test_fsc_credentials_and_invalid_responses_never_retry(monkeypatch):
    for status, reason in ((403, "authentication_failed"), (200, "invalid_response")):
        monkeypatch.setattr(fsc, "_fetch", lambda *args: HttpResponse(status, b"bad"))
        monkeypatch.setattr(fsc, "sleep", lambda _: pytest.fail("permanent error retried"))
        with pytest.raises(fsc.SourceError, match=reason):
            fsc.market_request("unused")(fsc.OPTIONS, {"basDt": "20261202"})


def test_request_spacing_is_shared_across_products_and_the_clock_is_bounded(monkeypatch):
    clock = [0.0]
    calls = []

    def fetch(request, timeout):
        calls.append((clock[0], timeout))
        return HttpResponse(200, b'{"response":{"header":{"resultCode":"00"},"body":{"totalCount":0}}}')

    monkeypatch.setattr(fsc, "monotonic", lambda: clock[0])
    monkeypatch.setattr(fsc, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))
    monkeypatch.setattr(fsc, "_fetch", fetch)
    request = fsc.market_request("unused")
    for endpoint in (fsc.FSC_ENDPOINT, fsc.FUTURES, fsc.OPTIONS):
        assert request(endpoint, {}) == ([], 0)
    assert calls[1][0] - calls[0][0] >= 1
    assert calls[2][0] - calls[1][0] >= 1
    clock[0] = 119
    with pytest.raises(fsc.SourceError, match="request_budget_exhausted"):
        request(fsc.OPTIONS, {})
    assert len(calls) == 3


def test_fsc_outage_never_commits_partial_option_pages(tmp_path, monkeypatch):
    calls = []

    def fetch(request, timeout):
        calls.append(timeout)
        if len(calls) == 1:
            body = {"totalCount": 3, "items": {"item": [opt("P", "180", "9"), opt("C", "180", "7")]}}
            return HttpResponse(200, json.dumps({"response": {"header": {"resultCode": "00"}, "body": body}}).encode())
        raise fsc.SourceError("network_error")

    monkeypatch.setattr(fsc, "_fetch", fetch)
    monkeypatch.setattr(fsc, "sleep", lambda _: None)
    db = tmp_path / "private.sqlite"
    day = date(2026, 12, 2)
    result = fsc.check_series(("KOSPI200", "코스피200", "option"), fsc.market_request("unused"), [day], day, {}, db)
    assert result == ("option_KOSPI200", "", "unavailable", "network_error")
    assert len(calls) == 4 and not db.exists()


def test_one_index_snapshot_per_day_preserves_exact_names_and_independent_lag(monkeypatch):
    days = [date(2026, 12, 3), date(2026, 12, 2)]
    queries = []

    def fetch(request, timeout):
        query = parse_qs(urlsplit(request.full_url).query)
        queries.append(query)
        day = query["basDt"][0]
        rows = [{"basDt": day, "idxNm": "코스피 200", "clpr": "987.65"}]
        if day == "20261202":
            rows.append({"basDt": day, "idxNm": "코스피", "clpr": "5050.21"})
        body = {"totalCount": len(rows), "items": {"item": rows}}
        return HttpResponse(200, json.dumps({"response": {"header": {"resultCode": "00"}, "body": body}}).encode())

    monkeypatch.setattr(fsc, "_fetch", fetch)
    monkeypatch.setattr(fsc, "sleep", lambda _: None)
    request = fsc.market_request("unused")
    main = fsc.collect_series(request, "KOSPI", "코스피", "index", days, {})
    large = fsc.collect_series(request, "KOSPI200", "코스피 200", "index", days, {})
    assert (main[0], main[1]["close"]) == (days[1], 5050.21)
    assert (large[0], large[1]["close"]) == (days[0], 987.65)
    assert len(queries) == 2 and all("idxNm" not in q for q in queries)


def test_options_use_a_large_page_and_still_honor_server_pagination():
    pages = []

    def request(endpoint, params):
        pages.append((params["pageNo"], params["numOfRows"]))
        return [opt("C" if params["pageNo"] == 1 else "P", "180", "1")], 2

    _, volumes = fsc.collect_series(request, "KOSPI200", "코스피200", "option", [date(2026, 12, 2)], {})
    assert volumes["put_call_ratio"] == 1
    assert pages == [(1, 5000), (2, 5000)]
