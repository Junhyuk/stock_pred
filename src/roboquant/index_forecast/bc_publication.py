"""Small public CPU B/C forecast pair committed together by the daily job."""

import json
import hashlib
import math
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from roboquant.index_forecast import kospi_e1
from roboquant.index_forecast.bc_close_distribution import RANGE_LEVEL, THRESHOLD

B_FILE = "model_b_forecast.json"
C_FILE = "model_c_forecast.json"
MARKETS = ("KOSPI", "KOSDAQ")
STATUSES = {"ready", "not_triggered", "not_ready"}


def read_payload(path):
    path = Path(path)
    try:
        if path.stat().st_size > 64_000:
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError):
        return {}


def valid_numbers(values):
    return all(type(value) in (int, float) and math.isfinite(value) for value in values)


def valid_probabilities(values):
    return (valid_numbers(values) and all(0 <= value <= 1 for value in values)
            and math.isclose(sum(values), 1.0, abs_tol=1e-12))


def valid_rows(rows, keys):
    return (isinstance(rows, list) and len(rows) <= len(MARKETS)
            and all(isinstance(row, dict) and row.get("market") in MARKETS
                    and valid_numbers([row.get("close")]) and row["close"] > 0
                    and valid_probabilities([row.get(key) for key in keys]) for row in rows)
            and len({row["market"] for row in rows}) == len(rows))


def valid_c_close_estimate(row):
    keys = ("expected_index", "expected_return", "interval")
    if not any(key in row for key in keys):
        return True  # Older publications and histories without all three return classes.
    interval = row.get("interval")
    expected, change = row.get("expected_index"), row.get("expected_return")
    return (isinstance(interval, dict) and interval.get("level") == RANGE_LEVEL
            and valid_numbers([interval.get("low"), interval.get("high"), expected, change])
            and 0 < interval["low"] <= interval["high"] and expected > 0
            and math.isclose(expected, row["close"] * (1 + change)))


def valid_pair(b, c):
    if not all(isinstance(b.get(key), str) and b[key] and b[key] == c.get(key)
               for key in ("publication_id", "asof_date", "target_date", "target_close_at")):
        return False
    if b.get("trigger") != c.get("trigger") or b.get("trigger") not in {"github_actions_cpu", "local_cpu"}:
        return False
    for letter, data in (("b", b), ("c", c)):
        if (data.get("schema_version") != f"model_{letter}_forecast_v1"
                or data.get("inference_device") != "cpu" or data.get("production_weight") != 0):
            return False
    if not (valid_rows(b.get("markets"), ("p_up", "p_down"))
            and valid_rows(c.get("markets"), ("p_down", "p_normal", "p_up"))):
        return False
    for row in b["markets"]:
        if not kospi_e1.valid_metadata(row, b.get("issue_stage")):
            return False
        interval = row.get("interval")
        if (not isinstance(interval, dict) or interval.get("level") != 0.8
                or not valid_numbers([interval.get("low"), interval.get("high"), row.get("expected_index")])
                or not interval["low"] <= row["expected_index"] <= interval["high"]):
            return False
    if c.get("status") not in STATUSES or c.get("threshold") != THRESHOLD or c.get("probability_mode") != "three_way":
        return False
    moves = c.get("trigger_returns")
    if not isinstance(moves, dict) or not moves.keys() <= set(MARKETS) or not valid_numbers(moves.values()):
        return False
    triggered = any(abs(value) >= THRESHOLD for value in moves.values())
    if c["status"] == "ready":
        return triggered and bool(c["markets"]) and all(
            row.get("asof_date") == c["asof_date"] and row.get("target_date") == c["target_date"]
            and valid_c_close_estimate(row)
            for row in c["markets"]
        )
    return not c["markets"] and (c["status"] != "not_triggered" or len(moves) == len(MARKETS) and not triggered)


def morning_issue_clocks(b, c, *, prepared_at, checked_at, close_at, open_at, hosted):
    """Validate an original issue against the target window, including an earlier morning."""
    local = ZoneInfo("Asia/Seoul")
    try:
        prepared, checked, close, opening = (datetime.fromisoformat(str(value))
            for value in (prepared_at, checked_at, close_at, open_at))
        if any(clock.utcoffset() is None for clock in (prepared, checked, close, opening)):
            return False
        if not (prepared <= checked and prepared.astimezone(local).date() == checked.astimezone(local).date()):
            return False
        if any(b.get(key) != c.get(key) for key in ("run_id", "run_date", "prediction_cutoff", "generated_at", "issue_stage")):
            return False
        if b.get("issue_stage") != "premarket" or (hosted and (b.get("trigger") != "github_actions_cpu" or not b.get("run_id"))):
            return False
        cutoff = datetime.fromisoformat(b["prediction_cutoff"])
        generated = datetime.fromisoformat(b["generated_at"])
        if cutoff.utcoffset() is None or generated.utcoffset() is None:
            return False
        day = cutoff.astimezone(local)
        return (close <= cutoff <= generated < opening and generated <= checked
                and (cutoff == prepared or generated <= prepared)
                and day.time() >= time(7, 30)
                and day.date() == generated.astimezone(local).date() and day.date().isoformat() == b["run_date"])
    except (KeyError, ValueError, TypeError):
        return False


def daily_cpu_review_complete(review, inputs):
    if not isinstance(review, dict) or not isinstance(inputs, dict):
        return False
    try:
        prepared = datetime.fromisoformat(inputs["prepared_at"])
        cutoff = datetime.fromisoformat(review["prediction_cutoff"])
        targets = {(s["index_code"], s["asof_date"], s["target_date"]) for s in inputs["kr_sessions"]
                   if s["stage"] == "morning" and s["status"] == "ready"}
        if (prepared.utcoffset() is None or cutoff != prepared
                or targets != {(m, review["asof_date"], review["target_date"]) for m in MARKETS}):
            return False
        c_status = {"triggered": "ready", "not_triggered": "not_triggered"}.get(review["C_trigger"])
        return (c_status is not None and review["B"] == dict.fromkeys(MARKETS, "ready")
                and review["C"] == dict.fromkeys(MARKETS, c_status))
    except (KeyError, ValueError, TypeError):
        return False


def morning_cpu_evaluation(directory, inputs, checked_at, outcome, operation_result=None):
    """Verify both current target slots, retaining original issue clocks across daily reviews."""
    result = {"B": "not_ready", "C": "not_ready", "step": outcome, "payload_checksums": {}}
    if operation_result is not None:
        result["operation"] = operation_result
    if (outcome != "success" or inputs.get("status") != "ready"
            or operation_result not in {None, "published", "already_published"}):
        return result
    paths = [Path(directory) / name for name in (B_FILE, C_FILE)]
    b, c = map(read_payload, paths)
    if not valid_pair(b, c):
        return result
    targets = {row["index_code"]: (row.get("asof_date"), row.get("target_date")) for row in inputs.get("kr_sessions", [])
               if row.get("stage") == "morning" and row.get("status") == "ready"}
    if set(targets) != set(MARKETS) or set(targets.values()) != {(b["asof_date"], b["target_date"])}:
        return result
    from roboquant.index_forecast.reliable_inputs import session_schedule
    schedule, _ = session_schedule(b["asof_date"], b["target_date"])
    if (len(schedule) != 2 or list(schedule["date"]) != [b["asof_date"], b["target_date"]]
            or not morning_issue_clocks(b, c, prepared_at=inputs.get("prepared_at"), checked_at=checked_at,
                        close_at=schedule.iloc[0].close_at, open_at=schedule.iloc[-1].open_at, hosted=True)):
        return result
    for model, payload in (("B", b), ("C", c)):
        live_markets = {row["market"] for row in payload["markets"]
                        if not row.get("carried_forward") and row.get("target_date") == b["target_date"]
                        and row.get("asof_date") == b["asof_date"]}
        if model == "C" and c["status"] == "not_triggered":
            result[model] = "not_triggered"
        elif live_markets == set(MARKETS):
            result[model] = "ready"
        elif live_markets:
            result[model] = "partial"
    result.update(run_id=b["run_id"], run_date=b["run_date"], issued_at=b["generated_at"],
                  prediction_cutoff=b["prediction_cutoff"], target_date=b["target_date"],
                  payload_checksums={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})
    return result
