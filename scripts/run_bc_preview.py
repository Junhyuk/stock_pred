#!/usr/bin/env python3
"""Preview the next KRX close using the morning B/C recipes and inputs already received."""

import argparse
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from roboquant.index_forecast.automation_state import atomic_json
from roboquant.index_forecast.bc_cpu import forecast_market
from roboquant.index_forecast import kospi_e1
from roboquant.index_forecast.bc_morning import forecast_morning_market
from roboquant.index_forecast.bc_publication import MARKETS, THRESHOLD, valid_pair
from roboquant.index_forecast.market_closes import effective_index_eod_frame
from roboquant.index_forecast.postclose import verify_market_closes
from roboquant.index_forecast.reliable_inputs import KST, session_schedule
from scripts.run_bc_cpu_afterclose import C_VARIANTS, HISTORY_START, daily_inputs


def preview_sessions(cutoff):
    local_day = cutoff.tz_convert(KST).date()
    sessions, _ = session_schedule(HISTORY_START, local_day + timedelta(days=30))
    history = sessions.loc[sessions.close_at <= cutoff]
    target = sessions.iloc[len(history)]
    if history.empty or cutoff >= target.open_at:
        raise ValueError("preview must run after the anchor close and before the next KRX open")
    return history, target


def aware_utc(value):
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tzinfo is None:
        raise ValueError("source receipt requires an explicit timezone")
    return stamp.tz_convert("UTC")


def run_preview(sqlite, us_csv, market_closes, receipt_path, output, *, clock=lambda: datetime.now(UTC)):
    if output.name != "bc-preview.json" or output.resolve() in {
        path.resolve() for path in (sqlite, us_csv, market_closes, receipt_path)
    }:
        raise ValueError("preview needs a separate bc-preview.json destination")
    cutoff = aware_utc(clock())
    sessions, target = preview_sessions(cutoff)
    anchor = sessions.iloc[-1]
    public = verify_market_closes(market_closes, receipt_path)
    receipt = json.loads(receipt_path.read_bytes())
    checked = aware_utc(receipt["publication_checked_at"])
    if not anchor.close_at <= checked <= cutoff:
        raise ValueError("market close publication receipt is outside the preview cutoff")
    if not sqlite.is_file():
        raise ValueError("missing KRX price database")
    prices = effective_index_eod_frame(sqlite, cutoff=cutoff)
    received = pd.to_datetime(prices["ingested_at"], utc=True, format="mixed", errors="coerce")
    prices = prices.loc[received.le(cutoff)]
    moves, histories = daily_inputs(prices, public["markets"], sessions, cutoff)
    if set(moves) != set(MARKETS) or set(histories) != set(MARKETS):
        raise ValueError("both KRX markets require usable current and previous closes and history")

    revisions = {(row["index_code"], row["session_date"]): row for row in prices.attrs["live_revisions"]}
    previous_day = sessions.date.iloc[-2]
    observations = pd.read_csv(us_csv)
    triggered = any(abs(value) >= THRESHOLD for value in moves.values())
    b_rows, c_rows, kr_receipts = [], [], {}
    us_bars = {}
    for market in MARKETS:
        levels, receipts = histories[market]
        identity = {"market": market, "asof_date": anchor.date, "target_date": target.date,
                    "trained_through": anchor.date, "prediction_cutoff": cutoff.isoformat()}
        b = forecast_morning_market(market, levels, sessions=sessions, target=target.date,
                                    observations=observations, prediction_cutoff=cutoff,
                                    close_received_at=receipts, preview=True, enable_e1=True)
        us_bars.update(b.pop("us_bars"))
        b_rows.append({**b, **identity, "variant": kospi_e1.variant(b)})
        quote = public["markets"][market]
        if aware_utc(quote["received_at"]) > checked:
            raise ValueError("market close received after its publication receipt")
        kr_receipts[market] = {
            "public": {key: quote[key] for key in ("session_date", "received_at", "source", "status", "close")},
            **{name: {key: revisions[(market, date)][key] for key in
                      ("session_date", "received_at", "source", "status", "close")}
               for name, date in (("latest", anchor.date), ("previous", previous_day))}
        }
        if triggered:
            c = forecast_market(market, levels, sessions=sessions.date.tolist(),
                                close_received_at=receipts, prediction_cutoff=cutoff, run_c=True)["c"]
            if not c or not c.get("interval"):
                raise ValueError(f"{market} Model C has no conditional price range")
            c_rows.append({**c, **identity, "variant": C_VARIANTS[c["method"]]})

    generated = aware_utc(clock())
    if not cutoff <= generated < target.open_at:
        raise ValueError("preview generation must finish before the target opens")
    us_dates = {pair["latest"]["session_date"] for pair in us_bars.values()}
    if len(us_dates) != 1:
        raise ValueError("US inputs must share one latest completed session")
    shared = {"asof_date": anchor.date, "target_date": target.date, "target_close_at": target.close_at.isoformat(),
              "generated_at": generated.isoformat(), "prediction_cutoff": cutoff.isoformat(),
              "publication_id": f"preview-{cutoff.isoformat()}", "issue_stage": "preview",
              "run_date": cutoff.tz_convert(KST).date().isoformat(), "run_id": os.getenv("GITHUB_RUN_ID"),
              "trigger": "github_actions_cpu" if os.getenv("GITHUB_RUN_ID") else "local_cpu",
              "inference_device": "cpu", "fit_device": "cpu", "production_weight": 0.0,
              "historical_input_mode": "reconstructed"}
    model_b = {**shared, "schema_version": "model_b_forecast_v1", "model_name": "모델 B",
               "architecture": kospi_e1.architecture(b_rows), "markets": b_rows}
    model_c = {**shared, "schema_version": "model_c_forecast_v1", "model_name": "모델 C",
               "architecture": "전체 거래일 급변 3분류", "probability_mode": "three_way",
               "status": "ready" if triggered else "not_triggered", "threshold": THRESHOLD,
               "trigger_returns": moves, "markets": c_rows}
    if not valid_pair(model_b, model_c):
        raise ValueError("invalid preview model pair")

    payload = {"schema_version": "bc_preview_v1", "generated_at": generated.isoformat(),
               "prediction_cutoff": cutoff.isoformat(), "asof_date": anchor.date, "target_date": target.date,
               "us_session_date": us_dates.pop(), "model_b": model_b, "model_c": model_c,
               "source_receipts": {"kr_markets": kr_receipts, "us_bars": us_bars,
                                   "market_closes_sha256": receipt["payload_checksums"]["market_closes.json"],
                                   "publication_checked_at": checked.isoformat()}}
    atomic_json(output, payload, indent=2)
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sqlite", type=Path, required=True)
    parser.add_argument("--us-csv", type=Path, required=True)
    parser.add_argument("--market-closes", type=Path, required=True)
    parser.add_argument("--market-closes-receipt", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "docs/data/bc-preview.json")
    args = parser.parse_args()
    result = run_preview(args.sqlite, args.us_csv, args.market_closes, args.market_closes_receipt, args.output)
    print(json.dumps({k: result[k] for k in ("asof_date", "target_date", "us_session_date", "prediction_cutoff")}))


if __name__ == "__main__":
    main()
