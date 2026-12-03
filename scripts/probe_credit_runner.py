#!/usr/bin/env python3
"""Probe the official FSC and FreeSIS routes on this runner without publishing data."""

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
# This collector is stdlib-only. The package initializer imports the ML pipeline.
sys.path.insert(0, str(ROOT / "src/roboquant/index_forecast"))
import official_credit as credit


def latest_by_market(rows: list[dict]) -> dict:
    latest = {}
    for row in sorted(rows, key=lambda r: r["observation_date"]):
        latest[row["market"]] = {
            "date": row["observation_date"], "amount_krw": row["value"],
            "received_at": row["received_at"], "source": row["source"],
        }
    return latest


def published_histories(chart: dict) -> dict:
    total = chart.get("official_latest_total") or chart.get("latest_total")
    markets = chart.get("official_markets") or chart.get("markets") or {}
    return {"GLOBAL": [total] if total else [], **markets}


def chart_comparison(rows: list[dict], chart: dict) -> dict:
    by_market_day = {(r["market"], r["observation_date"]): r["value"] for r in rows}
    points = published_histories(chart)
    result = {}
    for market, history in points.items():
        for point in sorted(history, key=lambda p: p["date"], reverse=True):
            key = market, point["date"]
            if key in by_market_day:
                diff = by_market_day[key] - point["balance_krw"]
                result[market] = {"date": point["date"], "difference_krw": diff,
                                  "within_display_precision": abs(diff) <= credit.MILLION // 2}
                break
    return result


def homepage(as_of: datetime) -> list[dict]:
    content, received = credit._read(credit.FREESIS_URL)
    row = credit._summary(content, as_of=as_of, received=received)
    return credit.validate_credit_rows([row], as_of=received)


def probe(route, collect, chart, reports):
    started = monotonic()
    report = {"route": route, "started_at": datetime.now(UTC).isoformat(), "requests": []}
    reports.append(report)

    def traced_open(request, **kwargs):
        # A keyed URL or an exception message can contain the API credential.
        http = {"method": request.get_method(), "timeout_seconds": kwargs["timeout"]}
        report["requests"].append(http)
        before = monotonic()
        try:
            response = urlopen(request, **kwargs)
        except HTTPError as exc:
            http.update(http_status=exc.code, phase="response headers")
            raise
        except OSError:
            http["phase"] = "before response headers"
            raise
        else:
            http.update(http_status=response.status, phase="response headers")
            return response
        finally:
            http["wait_for_headers_seconds"] = round(monotonic() - before, 3)

    try:
        with patch.object(credit, "urlopen", traced_open):
            rows = collect(datetime.now(UTC))
            credit.validate_credit_rows(rows, as_of=datetime.now(UTC))
        report.update(status="verified", dates=len({r["observation_date"] for r in rows}),
                      latest_by_market=latest_by_market(rows), chart_comparison=chart_comparison(rows, chart))
        return rows
    except Exception as exc:
        # Never print/re-raise raw transport exceptions or remote response text.
        cause = exc
        while cause.__cause__ is not None:
            cause = cause.__cause__
        if isinstance(cause, URLError) and isinstance(cause.reason, BaseException):
            cause = cause.reason
        report.update(status="failed", error_type=type(cause).__name__)
        return []
    finally:
        report["elapsed_seconds"] = round(monotonic() - started, 3)


def main() -> int:
    chart = json.loads((ROOT / "docs/data/margin_credit_chart.json").read_bytes())
    reports = []
    key = os.getenv("DATA_GO_KR_SERVICE_KEY", "").strip()
    fsc = []
    if key:
        fsc = probe("FSC", lambda stamp: credit.collect_fsc_credit(as_of=stamp, api_key=key), chart, reports)
    else:
        reports.append({"route": "FSC", "status": "credential unavailable"})
    freesis = probe("FreeSIS period", lambda stamp: credit.collect_credit_period(as_of=stamp), chart, reports)
    if not freesis and not fsc:
        freesis = probe("FreeSIS dated summary", credit._stock_summary, chart, reports)
        if not freesis:
            freesis = probe("FreeSIS homepage", homepage, chart, reports)

    selected = credit.select_credit_rows(credit.reconcile_credit_sources(fsc, freesis)) if (fsc or freesis) else []
    latest = latest_by_market(selected)
    held = {}
    published = published_histories(chart)
    for market, points in published.items():
        prior = max(points, key=lambda point: point["date"], default=None)
        observed = latest.get(market)
        if prior and (not observed or observed["date"] < prior["date"]):
            held[market] = {"date": prior["date"], "amount_krw": prior["balance_krw"]}

    effective = {**latest, **held}
    status = "unavailable"
    if "GLOBAL" in latest:
        status = "nationwide_only"
        if all(market in latest for market in ("KOSPI", "KOSDAQ")):
            status = "complete"
            if any(effective[market]["date"] < effective["GLOBAL"]["date"] for market in ("KOSPI", "KOSDAQ")):
                status = "older_market_split"

    result = {"os": os.getenv("RUNNER_OS", sys.platform), "status": status,
              "latest_by_market": latest, "held_published_markets": held,
              "routes": reports, "completed_at": datetime.now(UTC).isoformat()}
    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as output:
            output.write(f"### Official credit on {result['os']} — {status}\n\n```json\n{text}\n```\n\n")
    if not fsc or not freesis:
        print("::warning::One or more official credit routes were unavailable. See the route results.")
    return int(status == "unavailable")


if __name__ == "__main__":
    sys.exit(main())
