#!/usr/bin/env python3
"""Capture official rates and credit balances and export compact tracking status."""

from __future__ import annotations

import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time, timedelta
from functools import partial
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from roboquant.index_forecast.automation_state import atomic_json
from roboquant.index_forecast.official_credit import FREESIS_URL, KST, CreditSourceError, collect_credit_balances
from roboquant.index_forecast.market_calendar import exchange_schedule
from roboquant.index_forecast.official_yields import collect_kr_yields, collect_us_yields
from roboquant.index_forecast.session_input_store import (
    COLUMNS,
    KOFIA_CREDIT_SOURCE,
    MARGIN,
    append_inputs,
    read_inputs,
)
from scripts.export_margin_credit_chart import MARKETS, POINTS_PER_MARKET, SOURCE, SOURCE_URL, build_chart
from scripts.market_chart_credit import update_credit_history

STATUS_FILE = "market_indicators_status.json"
CHART_FILE = "margin_credit_chart.json"
SCHEMA = "market_indicators_status_v1"
CREDIT_MARKETS = ("GLOBAL", "KOSPI", "KOSDAQ")
WATCH = {
    "credit": tuple((market, MARGIN) for market in CREDIT_MARKETS),
    **{
        f"{country.lower()}_yields": tuple(
            ("GLOBAL", f"{country}_YIELD_{tenor}") for tenor in ("1Y", "3Y", "10Y")
        )
        for country in ("KR", "US")
    },
}
OFFICIAL = {
    "credit": {KOFIA_CREDIT_SOURCE, "fsc_kofia_margin_credit"},
    "kr_yields": {"bok_ecos_817Y002", "kofia_freesis_bond_yield"},
    "us_yields": {"us_treasury_daily_par_yield_curve"},
}
GROUP = {key: group for group, keys in WATCH.items() for key in keys}


def _key(row: dict) -> tuple[str, str]:
    return row["market"], row["series"]


def _official(row: dict) -> bool:
    return row["source"] in OFFICIAL.get(GROUP.get(_key(row)), ()) and row["is_final"] is not False


def _read_seed(seed: Path, *, include_chart: bool) -> list[dict]:
    rows = []
    status = seed / STATUS_FILE
    if status.is_file():
        saved = json.loads(status.read_bytes())
        if saved.get("schema_version") == SCHEMA:
            rows.extend(row for row in saved["observations"] if _official(row))
    chart = seed / CHART_FILE
    if include_chart and chart.is_file():
        saved = json.loads(chart.read_bytes())
        if (
            saved.get("schema_version") == "margin_credit_chart_v1"
            and saved.get("unit") == "KRW"
            and saved.get("source_url") == SOURCE_URL
        ):
            # The public chart supplies a conservative receipt for older
            # points when a runner starts without its private cache.
            known = {(row["market"], row["observation_date"]) for row in rows if row["series"] == MARGIN}
            for market in MARKETS:
                rows.extend(
                    {
                        "market": market,
                        "series": MARGIN,
                        "observation_date": item["date"],
                        "value": item["balance_krw"],
                        "unit": "KRW",
                        "source": KOFIA_CREDIT_SOURCE,
                        "received_at": saved["snapshot_received_at"],
                        "published_at": None,
                        "is_final": None,
                        "availability_policy": "observed",
                    }
                    for item in saved["markets"][market][-POINTS_PER_MARKET:]
                    if (market, item["date"]) not in known
                )
    return rows


def _source_results(as_of: datetime, ecos_key: str, fsc_key: str, *, credit_only: bool) -> tuple[dict, list[dict]]:
    operations = {
        "credit": partial(collect_credit_balances, as_of=as_of, api_key=fsc_key or None),
        "us_yields": partial(collect_us_yields, as_of=as_of),
        "kr_yields": partial(collect_kr_yields, as_of=as_of, api_key=ecos_key or None),
    }
    if credit_only:
        operations = {"credit": operations["credit"]}
    status = {}
    rows = []

    with ThreadPoolExecutor(max_workers=len(operations)) as pool:
        futures = {group: pool.submit(operation) for group, operation in operations.items()}
        for group, future in futures.items():
            try:
                observed = [
                    row for row in future.result() if _official(row) and GROUP[_key(row)] == group
                ]
            except (CreditSourceError, OSError, ValueError):
                status[group] = {"status": "unavailable", "reason": "source_error"}
                continue
            coverage = {_key(row) for row in observed}
            if coverage == set(WATCH[group]):
                status[group] = {"status": "ready", "reason": None}
            elif observed:
                reason = (
                    "missing_market_split_credentials"
                    if group == "credit" and not fsc_key
                    else "incomplete_scope"
                )
                status[group] = {"status": "partial", "reason": reason}
            else:
                status[group] = {"status": "unavailable", "reason": "no_valid_observation"}
            rows.extend(observed)
    return status, rows


def _latest_observations(sqlite: Path, *, as_of: datetime, obtained: list[dict]) -> list[dict]:
    latest = {}
    for row in read_inputs(sqlite, as_of=as_of).to_dict("records"):
        if not _official(row) or not pd.notna(row["value"]):
            continue
        key = _key(row)
        if key not in latest or (row["observation_date"], row["received_at"]) > (
            latest[key]["observation_date"],
            latest[key]["received_at"],
        ):
            latest[key] = row
    observed = {(_key(row), row["observation_date"], row["value"]) for row in obtained}
    return [
        {
            **row,
            "tracking_status": "seen"
            if (key, row["observation_date"], row["value"]) in observed
            else "retained",
        }
        for key, row in sorted(latest.items())
    ]


def _public_chart(
    *, sqlite: Path, previous: dict, observations: list[dict], obtained: list[dict],
    checked: datetime, slot: str,
) -> dict:
    chart = dict(previous)
    if not chart:
        chart = {
            "schema_version": "margin_credit_chart_v1", "unit": "KRW", "source": SOURCE,
            "source_url": SOURCE_URL, "snapshot_received_at": None,
            "markets": {market: [] for market in MARKETS},
        }
    elif chart.get("schema_version") != "margin_credit_chart_v1" or chart.get("unit") != "KRW":
        raise ValueError("Unrecognized public margin credit chart")
    splits = {r["market"] for r in observations if r["series"] == MARGIN}
    if set(MARKETS) <= splits and (
        not previous or any(r["series"] == MARGIN and r["market"] in MARKETS for r in obtained)
    ):
        snapshot = build_chart(sqlite, as_of=checked)
        for market in MARKETS:
            # A restored runner may only have a subset of the reviewed public history.
            points = {row["date"]: row for row in chart["markets"][market]}
            points.update({row["date"]: row for row in snapshot["markets"][market]})
            chart["markets"][market] = [points[day] for day in sorted(points)[-POINTS_PER_MARKET:]]
        chart["snapshot_received_at"] = max(
            filter(None, (chart.get("snapshot_received_at"), snapshot["snapshot_received_at"])),
            key=datetime.fromisoformat,
        )

    total = next((r for r in observations if r["market"] == "GLOBAL" and r["series"] == MARGIN
                  and r["source"] == KOFIA_CREDIT_SOURCE and r["value"] > 0), None)
    prior = chart.get("latest_total", {})
    success = False
    if total and total["observation_date"] >= prior.get("date", ""):
        chart["latest_total"] = {
            "date": total["observation_date"], "balance_krw": int(total["value"]),
            "received_at": total["received_at"], "source": total["source"], "source_url": FREESIS_URL,
        }
        success = total["tracking_status"] == "seen"
    chart["last_check"] = {
        "slot": slot, "checked_at": checked.isoformat(), "status": "success" if success else "failed",
    }
    if slot == "07:30":
        chart["last_primary_check"] = chart["last_check"]
    local = checked.astimezone(KST)
    first = local.date() + timedelta(days=local.time() >= time(18, 30))
    _, sessions = exchange_schedule("XKRX", first, first + timedelta(days=31))
    chart["next_evening_session"] = sessions[0].date().isoformat()
    return chart


def collect_indicators(
    *, sqlite: Path, output: Path, seed: Path, ecos_key: str, fsc_key: str,
    credit_only: bool = False, credit_slot: str = "manual",
) -> dict:
    if sqlite.resolve().is_relative_to(output.resolve()) or sqlite.resolve().is_relative_to(
        seed.resolve()
    ):
        raise ValueError("The private SQLite path must be outside the public directories")
    started = datetime.now(UTC)
    source_status, obtained = _source_results(started, ecos_key, fsc_key, credit_only=credit_only)
    # A reviewed public observation can be newer than an encrypted runner
    # cache. Preserve its original receipt even during a provider outage.
    seed_rows = _read_seed(seed, include_chart=not sqlite.is_file())
    inserted = append_inputs(sqlite, pd.DataFrame(seed_rows + obtained, columns=COLUMNS))
    finished = datetime.now(UTC)
    observations = _latest_observations(sqlite, as_of=finished, obtained=obtained)
    report = {
        "schema_version": SCHEMA,
        "checked_at": finished.isoformat(),
        "elapsed_seconds": round((finished - started).total_seconds(), 3),
        "sources": source_status,
        "observations": observations,
        "inserted": inserted,
        "production_weight": 0.0,
    }
    if credit_only:
        # The top-level check time describes the last all-indicator collection.
        # An independent credit check must preserve the dates and state of yields.
        previous = json.loads((seed / STATUS_FILE).read_bytes())
        if previous.get("schema_version") != SCHEMA:
            raise ValueError("Missing reviewed market indicator status")
        report = {
            **previous,
            "sources": {**previous["sources"], "credit": {**source_status["credit"], "checked_at": finished.isoformat()}},
            "observations": sorted(
                [r for r in previous["observations"] if r["series"] != MARGIN]
                + [r for r in observations if r["series"] == MARGIN], key=_key,
            ),
        }
    chart_path = seed / CHART_FILE
    chart = _public_chart(
        sqlite=sqlite, previous=json.loads(chart_path.read_bytes()) if chart_path.is_file() else {},
        observations=observations, obtained=obtained, checked=finished, slot=credit_slot,
    )
    atomic_json(output / CHART_FILE, chart)
    if chart.get("latest_total"):
        update_credit_history(seed / "market-chart-history.json", output / "market-chart-history.json",
                              chart["latest_total"])
    atomic_json(output / STATUS_FILE, report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--sqlite", type=Path, required=True)
    parser.add_argument("--seed-dir", type=Path)
    parser.add_argument("--credit-only", action="store_true", help="Collect only FreeSIS and optional official market splits")
    parser.add_argument("--credit-slot", default="manual", choices=("07:30", "07:45", "18:30", "manual"))
    args = parser.parse_args()
    report = collect_indicators(
        sqlite=args.sqlite,
        credit_only=args.credit_only,
        credit_slot=args.credit_slot,
        output=args.output_dir,
        seed=args.seed_dir or args.output_dir,
        ecos_key=os.environ.get("BOK_ECOS_API_KEY", "").strip(),
        fsc_key=os.environ.get("DATA_GO_KR_SERVICE_KEY", "").strip(),
    )
    if args.credit_only:
        print(json.dumps(report["sources"]["credit"]))
    else:
        print(json.dumps({k: report[k] for k in ("checked_at", "sources", "inserted", "elapsed_seconds")}))


if __name__ == "__main__":
    main()
