#!/usr/bin/env python3
"""Calculate the daily CPU B/C forecasts from a verified after-close snapshot."""

import argparse
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pandas as pd

from roboquant.index_forecast import automation_state as state
from roboquant.index_forecast import kospi_e1
from roboquant.index_forecast.bc_cpu import forecast_market
from roboquant.index_forecast.bc_morning import forecast_morning_market
from roboquant.index_forecast.bc_publication import (
    B_FILE,
    C_FILE,
    MARKETS,
    THRESHOLD,
    morning_issue_clocks,
    read_payload,
    valid_pair,
)
from roboquant.index_forecast.market_closes import effective_index_eod_frame
from roboquant.index_forecast.postclose import PROTOCOL, verify_market_closes
from roboquant.index_forecast.reliable_inputs import KST, session_schedule, utc_timestamp

HISTORY_START = "2019-01-01"
B_VARIANT = "장후 검증 기준선 · 종가 유지"
MORNING_B_VARIANT = kospi_e1.B_VARIANT
C_VARIANTS = {"hist_gradient": "히스토그램 그래디언트 부스팅", "regime_prior": "변동성 구간별 과거 빈도"}


def cents(value):
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and amount > 0:
            return int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP))
    except ArithmeticError:
        pass
    return None


def usable_observation(item, *, close_at, cutoff):
    received = utc_timestamp(item.get("received_at"))
    return (item.get("status") in {"verified", "single_source"} and bool(cents(item.get("close")))
            and pd.notna(received) and close_at <= received <= cutoff)


def daily_inputs(frame, quotes, sessions, cutoff):
    day, prior = sessions.iloc[-1], sessions.iloc[-2]
    selected = frame[frame.index_code.isin(MARKETS)]
    revisions = {(row["index_code"], row["session_date"]): row for row in frame.attrs.get("live_revisions", [])}
    moves, histories = {}, {}
    for market in MARKETS:
        latest = revisions.get((market, day.date), {})
        previous = revisions.get((market, prior.date), {})
        public = quotes.get(market, {})
        if (not usable_observation(latest, close_at=day.close_at, cutoff=cutoff)
                or not usable_observation(public, close_at=day.close_at, cutoff=cutoff)
                or public.get("session_date") != day.date
                or cents(latest["close"]) != cents(public["close"])):
            continue
        if usable_observation(previous, close_at=prior.close_at, cutoff=cutoff):
            last_cents, prior_cents = cents(latest["close"]), cents(previous["close"])
            moves[market] = float(Decimal(last_cents - prior_cents) / Decimal(prior_cents))
        rows = selected.loc[selected.index_code.eq(market)].set_index("session_date").reindex(sessions["date"])
        levels = pd.to_numeric(rows["close"], errors="coerce")
        levels = levels.where(levels.gt(0) & levels.lt(float("inf")))
        conflicts = [
            date for (name, date), revision in revisions.items()
            if name == market and date in levels.index and revision["status"] == "conflict"
        ]
        levels.loc[conflicts] = float("nan")
        receipts = pd.to_datetime(rows["ingested_at"], utc=True, errors="coerce", format="mixed")
        levels.loc[day.date] = latest["close"]
        receipts.loc[day.date] = utc_timestamp(latest["received_at"])
        if market in moves:
            levels.loc[prior.date] = previous["close"]
            receipts.loc[prior.date] = utc_timestamp(previous["received_at"])
        # Only the cutoff-eligible close is live. Earlier vendor bars retain their
        # original values and are reconstructed history unless captured that session.
        if levels.tail(21).notna().sum() == 21:
            same_session = receipts.dt.tz_convert(KST).dt.strftime("%Y-%m-%d").eq(rows.index)
            sessions_received = receipts.loc[same_session & receipts.le(cutoff)].to_dict()
            sessions_received[day.date] = receipts.loc[day.date]
            histories[market] = (levels.tolist(), sessions_received)
    return moves, histories


def fresh_rows(payload, anchor, target):
    return [row for row in payload["markets"]
            if (row.get("asof_date"), row.get("target_date")) == (anchor, target) and not row.get("carried_forward")]


def run_prepared(manifest, output_dir, *, now=None, run_id=None, operation_mode="postclose"):
    current = utc_timestamp(now if now is not None else datetime.now(UTC))
    local = current.tz_convert(KST)
    day = local.date()
    morning = operation_mode == "morning"
    window_status = "outside_morning_window" if morning else "outside_postclose_window"
    schedule, _ = session_schedule(day - timedelta(days=15), day + timedelta(days=30))
    dates = schedule["date"].tolist()
    if not morning and day.isoformat() not in dates:
        return {"status": "non_trading_day"}
    if not state.operation_decision(current, operation_mode)["allowed"]:
        return {"status": window_status}
    if morning:
        start = state.morning_anchor(local)
        completed_sessions = schedule.loc[schedule["close_at"] <= start]
        if completed_sessions.empty:
            return {"status": "not_ready", "reason": "no_completed_kr_session"}
        anchor_index = int(completed_sessions.index[-1])
    else:
        anchor_index = dates.index(day.isoformat())
    anchor, target = schedule.iloc[anchor_index:anchor_index + 2].itertuples(index=False)
    if not anchor.close_at <= current < target.open_at:
        return {"status": window_status}

    output_dir = Path(output_dir)
    b_path, c_path = output_dir / B_FILE, output_dir / C_FILE
    old_b, old_c = read_payload(b_path), read_payload(c_path)
    issue_stage = "premarket" if morning else "postclose"
    valid_previous = valid_pair(old_b, old_c)
    same_target_pair = (valid_previous
                        and (old_c["asof_date"], old_c["target_date"]) == (anchor.date, target.date))
    restored = state.restore_inputs(Path(manifest).parent, now=current, code_hash=state.source_fingerprint(),
                                   issuance_protocol=PROTOCOL)
    files = restored["paths"]
    if restored["status"] != "ready" or not {"sqlite", "market_closes", "market_closes_receipt"} <= files.keys():
        return {"status": "not_ready", "reason": restored.get("reason", "incomplete_frozen_prices")}
    prepared = restored["manifest"]
    if (prepared.get("operation_mode") == "morning") != morning:
        return {"status": "not_ready", "reason": "prepared_operation_mode_mismatch"}
    cutoff = utc_timestamp(prepared["prepared_at"])
    if not anchor.close_at <= cutoff <= current:
        return {"status": "not_ready", "reason": "cutoff_outside_completed_session"}
    same_issue = same_target_pair and old_c.get("issue_stage") == issue_stage
    if same_issue and morning:
        same_issue = morning_issue_clocks(old_b, old_c, prepared_at=cutoff, checked_at=current,
                                          close_at=anchor.close_at, open_at=target.open_at, hosted=bool(run_id))
    previous_b = fresh_rows(old_b, anchor.date, target.date) if same_issue else []
    previous_c = fresh_rows(old_c, anchor.date, target.date) if same_issue else []
    duplicate = {"status": "already_published", "redeploy": bool(run_id and old_c.get("run_id") == run_id)}
    if not morning and same_issue and len(previous_b) == len(MARKETS) and (
        old_c["status"] == "not_triggered" or len(previous_c) == len(MARKETS)
    ):
        return duplicate

    data = verify_market_closes(files["market_closes"], files["market_closes_receipt"])
    prices = effective_index_eod_frame(files["sqlite"], cutoff=cutoff)
    sessions, _ = session_schedule(HISTORY_START, anchor.date)
    observations = pd.DataFrame()
    if morning and "us_csv" in files:
        try:
            observations = pd.read_csv(files["us_csv"])
        except (OSError, ValueError):
            pass
    moves, histories = daily_inputs(prices, data["markets"], sessions, cutoff)
    confirmed_today = set(moves)
    observed_trigger = any(abs(value) >= THRESHOLD for value in moves.values())
    trigger_status = "triggered" if observed_trigger else "not_triggered" if len(moves) == len(MARKETS) else "unknown"
    review = {"asof_date": anchor.date, "target_date": target.date, "prediction_cutoff": cutoff.isoformat(),
              "C_trigger": trigger_status, "B": dict.fromkeys(MARKETS, "not_ready"),
              "C": dict.fromkeys(MARKETS, "not_triggered" if trigger_status == "not_triggered" else "not_ready")}
    if morning:
        duplicate["daily_review"] = review
    if same_issue and old_c["status"] != "not_ready":
        moves.update(old_c["trigger_returns"])
    triggered = any(abs(value) >= THRESHOLD for value in moves.values())
    shared = {
        "issue_stage": issue_stage,
        "run_date": day.isoformat(),
        "trigger": "github_actions_cpu" if run_id else "local_cpu",
        "inference_device": "cpu",
        "fit_device": "cpu",
        "production_weight": 0.0,
        "publication_id": prepared["manifest_hash"],
        "run_id": run_id,
        "asof_date": anchor.date,
        "target_date": target.date,
        "target_close_at": target.close_at.isoformat(),
        "prediction_cutoff": cutoff.isoformat(),
        "historical_input_mode": "reconstructed",
    }
    b_rows, c_rows, b_unavailable = previous_b.copy(), previous_c.copy(), {}
    for market in MARKETS:
        needs_b = market not in {row["market"] for row in b_rows}
        needs_c = (triggered and market in confirmed_today
                   and market not in {row["market"] for row in c_rows})
        review_c = morning and observed_trigger and market in confirmed_today
        if market not in histories or not (morning or needs_b or needs_c):
            continue
        levels, receipts = histories[market]
        identity = {"market": market, "asof_date": anchor.date, "target_date": target.date,
                    "trained_through": anchor.date, "prediction_cutoff": cutoff.isoformat()}
        if morning:
            try:
                b_row = forecast_morning_market(market, levels, sessions=sessions, target=target.date,
                                                observations=observations, prediction_cutoff=cutoff,
                                                close_received_at=receipts, enable_e1=True)
            except ValueError as error:
                b_unavailable[market] = str(error)
            else:
                review["B"][market] = "ready"
                if needs_b:
                    b_rows.append({**b_row, **identity, "variant": kospi_e1.variant(b_row)})
        if review_c or needs_c or not morning:
            try:
                forecast = forecast_market(market, levels, sessions=sessions["date"].tolist(),
                                           close_received_at=receipts, prediction_cutoff=cutoff, run_c=needs_c or review_c)
            except ValueError:
                # Bad or too-short history in one market cannot make the other market stale.
                continue
            if needs_b and not morning:
                b_rows.append({**forecast["b"], **identity, "variant": B_VARIANT})
            if review_c and forecast["c"] is not None:
                review["C"][market] = "ready"
            if needs_c and forecast["c"] is not None:
                c_rows.append({**forecast["c"], **identity, "variant": C_VARIANTS[forecast["c"]["method"]]})
    c_status = "ready" if c_rows else "not_triggered" if not triggered and len(moves) == len(MARKETS) else "not_ready"
    if same_issue and len(b_rows) == len(previous_b) and len(c_rows) == len(previous_c) and c_status == old_c["status"]:
        if morning and now is None and utc_timestamp(datetime.now(UTC)) >= target.open_at:
            return {"status": window_status}
        return duplicate
    same_stage = old_b.get("issue_stage") == issue_stage
    same_target_baseline = morning and same_target_pair and old_b.get("issue_stage") == "postclose"
    prior_b = old_b.get("markets", []) if same_stage or same_target_baseline else []
    if not isinstance(prior_b, list):
        prior_b = []
    for row in prior_b:
        if (not isinstance(row, dict) or row.get("market") not in MARKETS or not row.get("interval")
                or row["market"] in {forecast["market"] for forecast in b_rows}):
            continue
        same_target = (row.get("asof_date"), row.get("target_date")) == (anchor.date, target.date)
        if ((same_target and (same_target_baseline or row.get("carried_forward") is True))
                or (same_stage and row.get("asof_date", "") < anchor.date)):
            b_rows.append({**row, "carried_forward": True})
    b = {**shared, "schema_version": "model_b_forecast_v1", "model_name": "모델 B",
         "architecture": kospi_e1.architecture(b_rows) if morning else "장후 종가 유지 · 방향 과거 빈도",
         "markets": b_rows}
    if valid_previous:
        paired = kospi_e1.review(old_b, anchor.date, sessions.iloc[-2].date,
                                 histories["KOSPI"][0][-1] if "KOSPI" in histories else None)
        if paired:
            b["kospi_direction_review"] = paired
    c = {**shared, "schema_version": "model_c_forecast_v1", "model_name": "모델 C",
         "architecture": "전체 거래일 급변 3분류", "probability_mode": "three_way",
         "threshold": THRESHOLD, "status": c_status, "trigger_returns": moves, "markets": c_rows}
    completed = current if now is not None else utc_timestamp(datetime.now(UTC))
    if not completed < target.open_at:
        return {"status": window_status}
    b["generated_at"] = c["generated_at"] = completed.isoformat()
    if morning:
        if same_issue and old_c["status"] in {"ready", "not_triggered"}:
            c["trigger_checked_at"] = old_c.get("trigger_checked_at", old_c["generated_at"])
        elif c_status in {"ready", "not_triggered"}:
            c["trigger_checked_at"] = completed.isoformat()
        for rows, previous in ((b_rows, previous_b), (c_rows, previous_c)):
            for row in rows:
                if row.get("carried_forward"):
                    continue
                if row not in previous:
                    row.update(issued_at=completed.isoformat(), run_id=run_id, publication_id=prepared["manifest_hash"])
                elif row.get("prediction_cutoff") == old_b["prediction_cutoff"]:
                    # A legacy row from the original wrapper predates per-market issue identities.
                    row.setdefault("issued_at", old_b["generated_at"])
                    row.setdefault("run_id", old_b.get("run_id"))
                    row.setdefault("publication_id", old_b["publication_id"])
    if not valid_pair(b, c):
        raise ValueError("invalid CPU forecast publication pair")
    state.atomic_json(b_path, b, indent=2)
    state.atomic_json(c_path, c, indent=2)
    return {"status": "published", "model_c_status": c_status, "model_b_unavailable": b_unavailable,
            **({"daily_review": review} if morning else {}), "trigger_returns": moves, "asof_date": anchor.date, "target_date": target.date}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared-manifest", required=True, type=Path)
    parser.add_argument("--output-dir", default=Path("docs/data"), type=Path)
    parser.add_argument("--operation-mode", choices=("morning", "postclose"), default="postclose")
    args = parser.parse_args()
    result = run_prepared(args.prepared_manifest, args.output_dir, run_id=os.environ.get("GITHUB_RUN_ID"),
                          operation_mode=args.operation_mode)
    print(json.dumps(result, ensure_ascii=False))
    if (args.operation_mode == "morning" and result["status"] in ("published", "already_published")
            and (summary := os.environ.get("GITHUB_STEP_SUMMARY"))):
        published = read_payload(args.output_dir / B_FILE)
        with open(summary, "a", encoding="utf-8") as stream:
            for row in published.get("markets", []):
                if row["market"] != "KOSPI" or row.get("carried_forward"):
                    continue
                if row.get("direction_fallback"):
                    print("::warning::KOSPI D2 unavailable, issued original B probabilities")
                print("KOSPI direction:", row.get("direction_model", "B"), "  ", file=stream)
            for size, metrics in published.get("kospi_direction_review", {}).get("windows", {}).items():
                print(f"{size} paired sessions (n={metrics['n']}) · B {metrics['b_hit']:.2%} · "
                      f"E1 {metrics['e1_hit']:.2%}  ", file=stream)
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as stream:
            print(f"status={result['status']}", file=stream)
            print("review=" + json.dumps(result.get("daily_review", {}), separators=(",", ":")), file=stream)
            print(f"redeploy={'true' if result.get('redeploy') else 'false'}", file=stream)


if __name__ == "__main__":
    main()
