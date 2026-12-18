#!/usr/bin/env python3
"""Collect official Korean index and derivative observations for private, receipt-dated checks."""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from http.client import IncompleteRead
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from urllib.parse import unquote, urlencode
from urllib.request import Request
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from roboquant.index_forecast.benchmark_sources import FSC_ENDPOINT, SourceError, _fetch, _json_response
from roboquant.index_forecast.market_calendar import exchange_schedule

DERIVATIVES = "https://apis.data.go.kr/1160100/GetDerivativeProductInfoService_V2/"
FUTURES = DERIVATIVES + "getStockFuturesPriceInfo_V2"
OPTIONS = DERIVATIVES + "getOptionsPriceInfo_V2"
INDICES = {"KOSPI": "코스피", "KOSDAQ": "코스닥", "KOSPI200": "코스피 200", "KOSDAQ150": "코스닥 150"}
FUTURE_CATEGORY = {"코스피200": "파생 선물 코스피200 (주간)", "코스닥150": "파생 선물 코스닥150"}


def market_request(service_key: str):
    """Space starts across all four workers and retry only the interrupted page."""
    lock = Lock()
    next_start = 0.0
    deadline = monotonic() + 95  # leave room for startup and SQLite in the two-minute step

    def fetch_page(endpoint, params):
        nonlocal next_start
        url = endpoint + "?" + urlencode({**params, "serviceKey": unquote(service_key), "resultType": "json"})
        req = Request(url, headers={"Accept": "application/json"})
        for delay, timeout in ((0, 10), (3, 12), (20, 15)):
            if delay:
                if monotonic() + delay >= deadline:
                    raise SourceError("request_budget_exhausted")
                sleep(delay)
            with lock:
                wait = next_start - monotonic()
                if wait > 0:
                    sleep(wait)
                now = monotonic()
                if now >= deadline:
                    raise SourceError("request_budget_exhausted")
                next_start = now + 1.5
            try:
                response = _fetch(req, min(timeout, deadline - now))
            except SourceError as exc:
                if exc.reason != "network_error":
                    raise
            except IncompleteRead:
                pass
            else:
                if response.status not in (408, 429, 500, 502, 503, 504):
                    return _json_response(response, "fsc_openapi")
        raise SourceError("network_error")

    # All four indices come from the same dated table. Share only complete
    # responses within this run, including the empty pre-publication page.
    index_lock = Lock()
    index_pages = {}

    def request(endpoint, params):
        if endpoint != FSC_ENDPOINT:
            return fetch_page(endpoint, params)
        key = tuple(sorted(params.items()))
        with index_lock:
            if key not in index_pages:
                index_pages[key] = fetch_page(endpoint, params)
            return index_pages[key]

    return request


def all_rows(request, endpoint, params, size=1000):
    rows = []
    expected = None
    for page in range(1, 41):
        batch, total = request(endpoint, {**params, "pageNo": page, "numOfRows": size})
        if total < 0 or (expected is not None and total != expected):
            raise SourceError("unstable_page_count")
        expected = total
        rows.extend(batch)
        if len(rows) == total:
            return rows
        if not batch or len(rows) > total:
            break
    raise SourceError("incomplete_pages")


def number(value, *, count=False):
    try:
        n = Decimal(str(value).replace(",", ""))
        if n.is_finite():
            if count and n >= 0 and n == n.to_integral_value():
                return int(n)
            if not count and n > 0:
                return float(n)
    except (TypeError, InvalidOperation):
        pass
    raise SourceError("invalid_numeric_field")


def summarize_options(rows, symbol, day):
    volumes = {}
    identities = set()
    contracts = set()
    for row in rows:
        if row["basDt"] != day:
            raise SourceError("unexpected_session")
        if row["prdCtg"] != f"파생 옵션 {symbol}":
            continue
        match = re.fullmatch(re.escape(symbol) + r" ([CP]) (\d{6})\s+([\d,.]+)", row["itmsNm"].strip())
        if not match:
            raise SourceError("unrecognized_monthly_option")
        kind, month, strike = match.groups()
        identity = row.get("isinCd")
        contract = (kind, month, number(strike))
        if not identity or identity in identities or contract in contracts or month < day[:6]:
            raise SourceError("ambiguous_monthly_option")
        identities.add(identity)
        contracts.add(contract)
        volumes[kind] = volumes.get(kind, 0) + number(row["trqu"], count=True)
    if set(volumes) != {"C", "P"}:
        raise SourceError("missing_option_side")
    return {"call_volume": volumes["C"], "put_volume": volumes["P"],
            "put_call_ratio": volumes["P"] / volumes["C"] if volumes["C"] else None}


def near_future(rows, symbol, day):
    contracts = {}
    for row in rows:
        if row["basDt"] != day:
            raise SourceError("unexpected_session")
        if row["prdCtg"] != FUTURE_CATEGORY[symbol]:
            continue
        match = re.fullmatch(re.escape(symbol) + r" F (\d{6})", row["itmsNm"].strip())
        if match and match[1] >= day[:6]:
            if match[1] in contracts:
                raise SourceError("ambiguous_near_future")
            contracts[match[1]] = row
    if not contracts:
        raise SourceError("missing_near_future")
    month = min(contracts)
    row = contracts[month]
    return {"month": month, "close": number(row["clpr"]), "volume": number(row["trqu"], count=True),
            "open_interest": number(row["opnint"], count=True)}


def record(path, series, day, payload, received):
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, sort_keys=True, allow_nan=False)
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS observation
                     (series TEXT, session_date TEXT, received_at TEXT, payload TEXT)""")
        conn.execute("CREATE INDEX IF NOT EXISTS observation_day ON observation(series,session_date)")
        conn.execute("BEGIN IMMEDIATE")
        params = (series, day.isoformat())
        previous = conn.execute("SELECT payload FROM observation WHERE series=? AND session_date=? ORDER BY rowid DESC LIMIT 1",
                                params).fetchone()
        if previous != (encoded,):
            conn.execute("INSERT INTO observation VALUES (?,?,?,?)", (*params, received, encoded))


def collection_sessions(as_of: datetime) -> tuple[list[date], date]:
    """Find completed KRX closes and the latest scheduled FSC publication window."""
    if as_of.utcoffset() is None:
        raise ValueError("Collection time requires a timezone")
    local = as_of.astimezone(ZoneInfo("Asia/Seoul"))
    calendar, sessions = exchange_schedule("XKRX", local.date() - timedelta(days=35), local.date())
    completed = [s.date() for s in sessions if calendar.session_close(s) <= as_of]
    # FSC documents next-business-day updates after 13:00 KST for both APIs:
    # data.go.kr/data/15094802/openapi.do and data.go.kr/data/15094807/openapi.do.
    published = [earlier.date() for earlier, later in zip(sessions, sessions[1:])
                 if datetime.combine(later.date(), time(13), local.tzinfo) <= local]
    if not completed or not published:
        raise SourceError("missing_session_calendar")
    return list(reversed(completed[-5:])), published[-1]


def collect_series(request, key, name, kind, sessions, history):
    endpoint = {"index": FSC_ENDPOINT, "future": FUTURES, "option": OPTIONS}[kind]
    selection = {}
    if kind != "index":
        product = FUTURE_CATEGORY[name] if kind == "future" else f"파생 옵션 {name}"
        selection = {"prdCtg": product}
    page_size = 5000 if kind == "option" else 1000
    for day in sessions:
        label = day.strftime("%Y%m%d")
        # Exact day requests in descending order do not rely on undocumented source sorting.
        rows = all_rows(request, endpoint, {"basDt": label, **selection}, size=page_size)
        if not rows:
            continue
        if any(row["basDt"] != label for row in rows):
            raise SourceError("unexpected_session")
        if kind != "index":
            summarize = near_future if kind == "future" else summarize_options
            return day, summarize(rows, name, label)

        matches = [r for r in rows if r["idxNm"] == name]
        if not matches:
            continue
        if len(matches) != 1:
            raise SourceError("ambiguous_index")
        close = number(matches[0]["clpr"])
        reference = history.get(key.lower(), {}).get(day.isoformat())
        comparison = "no_same_day_reference" if reference is None else (
            "match" if abs(close - reference) < 0.011 else "discrepancy")
        return day, {"close": close, "independent_reference": comparison}
    raise SourceError("source_unavailable_in_recent_sessions")


def check_series(spec, request, sessions, expected, references, database):
    key, name, kind = spec
    series = f"{kind}_{key}"
    try:
        day, payload = collect_series(request, key, name, kind, sessions, references)
        record(database, series, day, payload, datetime.now(UTC).isoformat())
        if day < expected:
            freshness = "stale"
        elif day < sessions[0]:
            freshness = "publication_lag"
        else:
            freshness = "current"
        return series, day.isoformat(), freshness, payload.get("independent_reference", "")
    except (ValueError, KeyError, OSError, sqlite3.Error, TypeError, AttributeError, OverflowError) as exc:
        # Never log a request URL, an exception message or a remote field.
        return series, "", "unavailable", exc.reason if isinstance(exc, SourceError) else type(exc).__name__


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sqlite", type=Path, default=ROOT / "data/processed/benchmarks/fsc-context.sqlite")
    args = parser.parse_args()
    if args.sqlite.resolve().is_relative_to((ROOT / "docs").resolve()):
        parser.error("private database path required")
    service_key = os.environ.get("DATA_GO_KR_SERVICE_KEY", "").strip()
    if not service_key:
        print("Official market context unavailable: missing credential")
        return 1

    request = market_request(service_key)
    history = json.loads((ROOT / "docs/data/market-chart-history.json").read_bytes())["series"]
    references = {idx.lower(): dict(history.get(idx.lower(), {}).get("points", [])) for idx in INDICES}
    benchmarks = json.loads((ROOT / "docs/data/benchmark_forecasts.json").read_bytes())["markets"]
    for index in ("KOSPI200", "KOSDAQ150"):
        chart = benchmarks.get(index, {}).get("chart") or {}
        references[index.lower()].update({p["date"]: p["close"] for p in chart.get("points", [])})
    sessions, expected = collection_sessions(datetime.now(UTC))
    work = [(key, value, "index") for key, value in INDICES.items()]
    work.extend((key, INDICES[key].replace(" ", ""), kind)
                for key in ("KOSPI200", "KOSDAQ150") for kind in ("future", "option"))

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(check_series, spec, request, sessions, expected, references, args.sqlite)
                   for spec in work]
        results = [future.result() for future in futures]
    print(f"Latest completed KRX session {sessions[0]}, FSC publication window through {expected}")
    for series, day, freshness, detail in results:
        print(f"{series} {day or 'unavailable'} {freshness} {detail}".rstrip())
    return int(any(freshness in {"stale", "unavailable"} or detail == "discrepancy"
                   for _, _, freshness, detail in results))


if __name__ == "__main__":
    raise SystemExit(main())
