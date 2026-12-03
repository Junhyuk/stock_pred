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
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import unquote, urlencode
from urllib.request import Request
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from roboquant.index_forecast.benchmark_sources import FSC_ENDPOINT, SourceError, _fetch, _json_response

DERIVATIVES = "https://apis.data.go.kr/1160100/GetDerivativeProductInfoService_V2/"
FUTURES = DERIVATIVES + "getStockFuturesPriceInfo_V2"
OPTIONS = DERIVATIVES + "getOptionsPriceInfo_V2"
INDICES = {"KOSPI": "코스피", "KOSDAQ": "코스닥", "KOSPI200": "코스피 200", "KOSDAQ150": "코스닥 150"}
FUTURE_CATEGORY = {"코스피200": "파생 선물 코스피200 (주간)", "코스닥150": "파생 선물 코스닥150"}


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


def collect_series(request, key, name, kind, today, history):
    start = today - timedelta(days=14)
    days = {"beginBasDt": start.strftime("%Y%m%d"), "endBasDt": (today + timedelta(days=1)).strftime("%Y%m%d")}
    if kind == "index":
        rows = all_rows(request, FSC_ENDPOINT, {**days, "idxNm": name})
        matches = [r for r in rows if r["idxNm"] == name and start <= date.fromisoformat(r["basDt"]) <= today]
        if not matches:
            raise SourceError("index_unavailable")
        latest = max(r["basDt"] for r in matches)
        selected = [r for r in matches if r["basDt"] == latest]
        if len(selected) != 1:
            raise SourceError("ambiguous_index")
        day = date.fromisoformat(latest)
        close = number(selected[0]["clpr"])
        reference = history.get(key.lower(), {}).get(day.isoformat())
        comparison = "no_same_day_reference" if reference is None else (
            "match" if abs(close - reference) < 0.011 else "discrepancy")
        return day, {"close": close, "independent_reference": comparison}
    endpoint = FUTURES if kind == "future" else OPTIONS
    product = FUTURE_CATEGORY[name] if kind == "future" else f"파생 옵션 {name}"
    # The range feed returns sessions newest first. Restrict the full snapshot to its dated session.
    recent, _ = request(endpoint, {**days, "prdCtg": product, "numOfRows": 1, "pageNo": 1})
    if not recent:
        raise SourceError("product_unavailable")
    day = date.fromisoformat(recent[0]["basDt"])
    if not start <= day <= today:
        raise SourceError("unexpected_session")
    label = day.strftime("%Y%m%d")
    rows = all_rows(request, endpoint, {"basDt": label, "prdCtg": product})
    summarize = near_future if kind == "future" else summarize_options
    return day, summarize(rows, name, label)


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

    def request(endpoint, params):
        url = endpoint + "?" + urlencode({**params, "serviceKey": unquote(service_key), "resultType": "json"})
        return _json_response(_fetch(Request(url, headers={"Accept": "application/json"}), 8), "fsc_openapi")

    history = json.loads((ROOT / "docs/data/market-chart-history.json").read_bytes())["series"]
    references = {idx.lower(): dict(history.get(idx.lower(), {}).get("points", [])) for idx in INDICES}
    benchmarks = json.loads((ROOT / "docs/data/benchmark_forecasts.json").read_bytes())["markets"]
    for index in ("KOSPI200", "KOSDAQ150"):
        chart = benchmarks.get(index, {}).get("chart") or {}
        references[index.lower()].update({p["date"]: p["close"] for p in chart.get("points", [])})
    today = datetime.now(ZoneInfo("Asia/Seoul")).date()
    work = [(key, value, "index") for key, value in INDICES.items()]
    work.extend((key, INDICES[key].replace(" ", ""), kind)
                for key in ("KOSPI200", "KOSDAQ150") for kind in ("future", "option"))

    def collect(spec):
        key, name, kind = spec
        series = f"{kind}_{key}"
        try:
            day, payload = collect_series(request, key, name, kind, today, references)
            record(args.sqlite, series, day, payload, datetime.now(UTC).isoformat())
            return series, day.isoformat(), payload.get("independent_reference", "received")
        except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
            # URLs and remote bodies may contain a credential. Log only known reason codes.
            return series, "", exc.reason if isinstance(exc, SourceError) else type(exc).__name__

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(collect, work))
    for series, day, status in results:
        print(f"{series} {day or 'unavailable'} {status}")
    return int(any(not day or status == "discrepancy" for _, day, status in results))


if __name__ == "__main__":
    raise SystemExit(main())
