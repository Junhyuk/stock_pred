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
from roboquant.index_forecast.official_credit import (
    FREESIS_URL, FSC_INFO_URL, FSC_SOURCE, KST, MAX_BYTES, MILLION, CreditSourceError,
    collect_credit_balances, reconcile_credit_sources, select_credit_rows, validate_credit_rows,
)
from roboquant.index_forecast.market_calendar import exchange_schedule
from roboquant.index_forecast.official_yields import collect_kr_yields, collect_us_yields
from roboquant.index_forecast.session_input_store import (
    COLUMNS,
    KOFIA_CREDIT_SOURCE,
    MARGIN,
    append_inputs,
    read_inputs,
)
from scripts.export_margin_credit_chart import LEGACY_SOURCE_URL, MARKETS, POINTS_PER_MARKET, SOURCE, SOURCE_URL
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
            and saved.get("source_url") in (SOURCE_URL, LEGACY_SOURCE_URL)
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


def read_credit_receipt(path: Path, *, as_of: datetime) -> list[dict]:
    if path.stat().st_size > MAX_BYTES:
        raise CreditSourceError("Oversized credit receipt")
    receipt = json.loads(path.read_bytes())
    if not isinstance(receipt, dict) or receipt.get("schema_version") != "official_credit_receipt_v1":
        raise CreditSourceError("Unknown credit receipt format")
    rows = validate_credit_rows(receipt.get("observations"), as_of=as_of)
    return reconcile_credit_sources([r for r in rows if r["source"] == FSC_SOURCE],
                                    [r for r in rows if r["source"] == KOFIA_CREDIT_SOURCE])


def _source_results(as_of: datetime, ecos_key: str, fsc_key: str, *, credit_only: bool,
                    credit_receipt: Path | None) -> tuple[dict, list[dict]]:
    operations = {
        "credit": (partial(read_credit_receipt, credit_receipt, as_of=as_of) if credit_receipt is not None
                   else partial(collect_credit_balances, as_of=as_of, api_key=fsc_key)),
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
            current = observed
            if group == "credit" and observed:
                day = max(r["observation_date"] for r in observed)
                current = [r for r in observed if r["observation_date"] == day]
            coverage = {_key(row) for row in current}
            if coverage == set(WATCH[group]):
                status[group] = {"status": "ready", "reason": None}
            elif observed:
                reason = "market_split_unavailable" if group == "credit" else "incomplete_scope"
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
        if key not in latest or (row["observation_date"], row["source"] == FSC_SOURCE, row["received_at"]) > (
            latest[key]["observation_date"], latest[key]["source"] == FSC_SOURCE, latest[key]["received_at"],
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


def _point(row):
    source = row["source"]
    return {"date": row["observation_date"], "balance_krw": int(row["value"]),
            "received_at": row["received_at"], "source": source,
            "source_url": FSC_INFO_URL if source == FSC_SOURCE else FREESIS_URL}


def _merge_point(prior, current):
    """Preserve the first receipt of a value and exact-won precision on same-date repeats."""
    if not prior or current["date"] > prior["date"]:
        return current
    if current["date"] < prior["date"]:
        return prior
    if prior["source"] != current["source"]:
        return current if current["source"] == FSC_SOURCE else prior
    if prior["balance_krw"] == current["balance_krw"]:
        return min((prior, current), key=lambda p: datetime.fromisoformat(p["received_at"]))
    return max((prior, current), key=lambda p: datetime.fromisoformat(p["received_at"]))


def _check_total(chart, prefix, candidates, obtained, checked, slot):
    total_key, check_key = prefix + "latest_total", prefix + "last_check"
    prior = chart.get(total_key) or chart.get("latest_total")
    total = prior
    for row in candidates:
        if row["market"] == "GLOBAL":
            total = _merge_point(total, _point(row))
    check = {"slot": slot, "checked_at": checked.isoformat(), "status": "failed"}
    if total:
        chart[total_key] = total
        confirmed = set()
        for row in obtained:
            if row["observation_date"] != total["date"] or row["market"] != "GLOBAL":
                continue
            tolerance = MILLION // 2 if row["source"] != total["source"] else 0
            if abs(row["value"] - total["balance_krw"]) <= tolerance:
                confirmed.add(row["source"])
        if confirmed:
            scopes = {row["market"] for row in obtained
                      if row["source"] in confirmed and row["observation_date"] == total["date"]}
            check.update(status="success", coverage="full" if set(MARKETS) <= scopes else "total_only")
    if prefix:
        source_day = max((r["observation_date"] for r in obtained if r["market"] == "GLOBAL"), default=None)
        check.update(source_available=source_day is not None, source_date=source_day,
                     retained_date=total["date"] if total else None)
    chart[check_key] = check
    if slot == "07:30":
        chart[prefix + "last_primary_check"] = check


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
    if chart.get("source_url") == LEGACY_SOURCE_URL:
        chart["source_url"] = SOURCE_URL

    current = [r for r in obtained if r["series"] == MARGIN]
    stored = [r for r in observations if r["series"] == MARGIN]
    if not previous:
        stored = [r for r in read_inputs(sqlite, as_of=checked).to_dict("records")
                  if r["series"] == MARGIN and _official(r)]
    # Configure each feed from its own previous receipt before updating either one.
    if "official_latest_total" not in chart and previous.get("latest_total"):
        chart["official_latest_total"] = previous["latest_total"]
    for prefix in ("official_", ""):
        candidates = [r for r in stored + current if prefix or r["source"] == KOFIA_CREDIT_SOURCE]
        seen = [r for r in current if prefix or r["source"] == KOFIA_CREDIT_SOURCE]
        _check_total(chart, prefix, candidates, seen, checked, slot)
        markets = {}
        for market in MARKETS:
            prior = chart.get(prefix + "markets", chart["markets"])[market]
            points = {p["date"]: {"source": KOFIA_CREDIT_SOURCE, "source_url": FREESIS_URL,
                                  "received_at": chart.get("snapshot_received_at"), **p} for p in prior}
            for row in candidates:
                if row["market"] == market:
                    point = _point(row)
                    points[point["date"]] = _merge_point(points.get(point["date"]), point)
            markets[market] = [points[day] for day in sorted(points)[-POINTS_PER_MARKET:]]
        receipts = [p["received_at"] for values in markets.values() for p in values if p["received_at"]]
        if receipts:
            chart[prefix + "snapshot_received_at"] = max(receipts, key=datetime.fromisoformat)
        if not prefix:
            markets = {m: [{"date": p["date"], "balance_krw": p["balance_krw"]} for p in values]
                       for m, values in markets.items()}
        chart[prefix + "markets"] = markets
    local = checked.astimezone(KST)
    first = local.date() + timedelta(days=local.time() >= time(18, 30))
    _, sessions = exchange_schedule("XKRX", first, first + timedelta(days=31))
    chart["next_evening_session"] = sessions[0].date().isoformat()
    return chart


def collect_indicators(
    *, sqlite: Path, output: Path, seed: Path, ecos_key: str, fsc_key: str,
    credit_only: bool = False, credit_slot: str = "manual", credit_receipt: Path | None = None,
) -> dict:
    if sqlite.resolve().is_relative_to(output.resolve()) or sqlite.resolve().is_relative_to(
        seed.resolve()
    ):
        raise ValueError("The private SQLite path must be outside the public directories")
    started = datetime.now(UTC)
    chart_path = seed / CHART_FILE
    previous_chart = json.loads(chart_path.read_bytes()) if chart_path.is_file() else {}
    source_status, obtained = _source_results(started, ecos_key, fsc_key, credit_only=credit_only, credit_receipt=credit_receipt)
    current_totals = [r for r in obtained if r["series"] == MARGIN and r["market"] == "GLOBAL"]
    if current_totals:
        previous_total = previous_chart.get("official_latest_total") or previous_chart.get("latest_total") or {}
        if max(r["observation_date"] for r in current_totals) < previous_total.get("date", ""):
            # These dates are usable for filling a gap, but cannot confirm a newer published date.
            source_status["credit"] = {"status": "partial", "reason": "source_date_regressed"}
        if credit_receipt is not None:
            previous_check = previous_chart.get("official_last_check") or previous_chart.get("last_check") or {}
            confirmed = [previous_total.get("received_at"), previous_chart.get("snapshot_received_at")]
            if previous_check.get("status") == "success":
                confirmed.append(previous_check.get("checked_at"))
            if any(max(datetime.fromisoformat(r["received_at"]) for r in current_totals) < datetime.fromisoformat(stamp)
                   for stamp in confirmed if stamp):
                obtained = [r for r in obtained if r["series"] != MARGIN]
                source_status["credit"] = {"status": "unavailable", "reason": "source_receipt_regressed"}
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
    chart = _public_chart(
        sqlite=sqlite, previous=previous_chart,
        observations=observations, obtained=obtained, checked=finished, slot=credit_slot,
    )
    atomic_json(output / CHART_FILE, chart)
    totals = [_point(r) for r in select_credit_rows([r for r in obtained if r["series"] == MARGIN and r["market"] == "GLOBAL"])]
    if chart.get("official_latest_total"):
        totals.append(chart["official_latest_total"])
    update_credit_history(seed / "market-chart-history.json", output / "market-chart-history.json", totals)
    atomic_json(output / STATUS_FILE, report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--sqlite", type=Path, required=True)
    parser.add_argument("--seed-dir", type=Path)
    parser.add_argument("--credit-only", action="store_true", help="Collect only the public FreeSIS margin lending balances")
    parser.add_argument("--credit-receipt", type=Path, help="Read this run’s official observations without fetching credit again")
    parser.add_argument("--credit-slot", default="manual", choices=("07:30", "07:45", "18:30", "manual"))
    args = parser.parse_args()
    report = collect_indicators(
        sqlite=args.sqlite,
        credit_only=args.credit_only,
        credit_slot=args.credit_slot,
        credit_receipt=args.credit_receipt,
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
