#!/usr/bin/env python3
"""Probe the official credit collector without updating research or public data."""

import argparse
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


def homepage() -> list[dict]:
    content, received = credit._read(credit.FREESIS_URL)
    row = credit._summary(content, as_of=received, received=received)
    return credit.validate_credit_rows([row], as_of=received)


def unit_reference(rows: list[dict]) -> str:
    """Corroborate the table's requested divisor against a dated national balance."""
    totals = {r["observation_date"]: r["value"] for r in rows if r["market"] == "GLOBAL"}
    published = json.loads((ROOT / "docs/data/margin_credit_chart.json").read_bytes())["latest_total"]
    day, amount = published["date"], published["balance_krw"]
    source = "published chart"
    if day not in totals:
        row, = homepage()
        day, amount = row["observation_date"], row["value"]
        source = "official homepage"
    if totals.get(day) != amount:
        raise ValueError(f"Million-KRW scale or same-day total differs from {source} on {day}")
    return f"{source} {day}"


def probe(route: str) -> dict:
    started = monotonic()
    report = {"route": route, "os": os.getenv("RUNNER_OS", sys.platform), "requests": []}

    def traced_open(request, **kwargs):
        # Observe the production transport without repeating its HTTP or parsing logic.
        http = {"url": request.full_url, "method": request.get_method(),
                "started_at": datetime.now(UTC).isoformat(), "timeout_seconds": kwargs["timeout"]}
        report["requests"].append(http)
        before = monotonic()
        try:
            response = urlopen(request, **kwargs)
        except HTTPError as exc:
            http.update(http_status=exc.code, phase="response headers")
            raise
        except (TimeoutError, URLError, OSError):
            http["phase"] = "before response headers"
            raise
        else:
            http.update(http_status=response.status, phase="response headers")
            return response
        finally:
            http["wait_for_headers_seconds"] = round(monotonic() - before, 3)

    try:
        with patch.object(credit, "urlopen", traced_open):
            checked = datetime.now(UTC)
            if route == "table":
                rows = credit.collect_credit_period(as_of=checked)
                report["unit_reference"] = unit_reference(rows)
            elif route == "stock-summary":
                rows = credit._stock_summary(checked)
            else:
                rows = homepage()
            latest = max(r["observation_date"] for r in rows)
            report.update(
                status="verified", dates=len({r["observation_date"] for r in rows}),
                latest_date=latest, receipt_utc=rows[0]["received_at"], unit="KRW",
                latest_amounts={r["market"]: r["value"] for r in rows if r["observation_date"] == latest},
            )
    except (credit.CreditSourceError, OSError, ValueError, TypeError, LookupError) as exc:
        cause = exc
        while cause.__cause__ is not None:
            cause = cause.__cause__
        report.update(status="failed", error=f"{type(cause).__name__}: {cause}")
    report["completed_at"] = datetime.now(UTC).isoformat()
    report["elapsed_seconds"] = round(monotonic() - started, 3)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("route", choices=("table", "stock-summary", "homepage"))
    report = probe(parser.parse_args().route)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as output:
            output.write(f"### FreeSIS {report['route']} on {report['os']}\n\n```json\n{text}\n```\n\n")
    return int(report["status"] != "verified")


if __name__ == "__main__":
    sys.exit(main())
