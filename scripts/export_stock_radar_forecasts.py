"""Publish only approved final model outputs for the native Stock Radar feed."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

APP_FEED = "stock-radar-forecasts-v1.json"
MODEL_FILES = {
    "A": "reliable_index_forecast.json",
    "B": "model_b_forecast.json",
    "C": "model_c_forecast.json",
}
SEOUL = ZoneInfo("Asia/Seoul")


def timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("forecast time must include UTC offset")
    return parsed


def number(value) -> bool:
    return type(value) in (float, int) and math.isfinite(value)


def signal(model, market_row, payload, issued_at, publication_time):
    market = market_row["market"]
    if market not in {"KOSPI", "KOSDAQ"} or market_row.get("carried_forward"):
        return None
    values = market_row["forecast"] if model == "A" else market_row
    if model == "A" and values.get("status") != "research_candidate":
        return None
    target = date.fromisoformat(values["target_date"])
    issued = timestamp(issued_at)
    close_at = timestamp(values.get("target_close_at") or payload["target_close_at"])
    if issued > publication_time or target != close_at.astimezone(SEOUL).date():
        return None
    asof = market_row.get("context", {}).get("asof_date") if model == "A" else market_row.get("asof_date")
    if not asof or date.fromisoformat(asof) >= target:
        return None
    # Never backdate an app signal or revive a forecast for a completed session.
    if publication_time >= close_at or issued.astimezone(SEOUL).date() > target:
        return None
    output = {"market": market, "model": model, "status": "ready",
              "issued_at": issued_at, "target_date": target.isoformat(), "target_close_at": close_at.isoformat()}
    if model == "C":
        probabilities = {"p_jump": values["p_up"], "p_flat": values["p_normal"],
                         "p_crash": values["p_down"]}
    else:
        probabilities = {key: values[key] for key in ("p_up", "p_down")}
    if not all(number(p) and 0 <= p <= 1 for p in probabilities.values()):
        raise ValueError("invalid forecast probability")
    if abs(sum(probabilities.values()) - 1) > 0.001:
        raise ValueError("forecast probabilities must sum to one")
    output.update(probabilities)
    expected = values.get("expected_return")
    if expected is not None:
        if not number(expected) or expected < -1:
            raise ValueError("invalid forecast return")
        output["expected_return"] = expected
    interval = values.get("interval")
    if model == "A":
        low, high = values.get("range_low"), values.get("range_high")
    elif interval and interval.get("level") == 0.8:
        close = values.get("close")
        if not number(close) or close <= 0 or not all(number(interval.get(k)) for k in ("low", "high")):
            raise ValueError("invalid interval conversion")
        low, high = interval["low"] / close - 1, interval["high"] / close - 1
    else:
        low, high = None, None
    if low is not None or high is not None:
        if not number(low) or not number(high) or not -1 <= low <= high:
            raise ValueError("invalid return interval")
        output.update(interval_low=low, interval_high=high)
    return output


def build_bulletin(data_dir: Path, approvals: dict, now: datetime) -> dict:
    if now.tzinfo is None or set(approvals) - MODEL_FILES.keys():
        raise ValueError("invalid forecast publication configuration")
    rows = []
    for model, receipt in approvals.items():
        if (not isinstance(receipt, dict) or not isinstance(receipt.get("sha256"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", receipt["sha256"])
                or not isinstance(receipt.get("commercial_use_basis"), str)
                or not receipt["commercial_use_basis"].strip()):
            raise ValueError(f"missing commercial release basis for model {model}")
        name = MODEL_FILES[model]
        path = data_dir / name
        if not path.exists():
            continue
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != receipt["sha256"]:
            continue
        payload = json.loads(raw)
        if not payload.get("run_id") or payload.get("replay") or str(payload.get("status", "")).startswith("blocked"):
            continue
        if model == "A":
            manifest = json.loads((data_dir / "reliable_publication.json").read_bytes())
            if (manifest.get("schema_version") != "reliable_publication_v1" or manifest.get("replay")
                    or manifest.get("status") != "research_only" or manifest.get("run_id") != payload["run_id"]
                    or manifest.get("payload_checksums", {}).get(name) != digest):
                continue
            issued_at = manifest["publication_checked_at"]
        else:
            if payload.get("schema_version") != f"model_{model.lower()}_forecast_v1" or not payload.get("publication_id"):
                continue
            if model == "C" and (payload.get("status") != "ready" or payload.get("threshold") != 0.03
                                 or payload.get("probability_mode") != "three_way"):
                continue
            issued_at = payload["generated_at"]
        for market_row in payload["markets"]:
            row = signal(model, market_row, payload, issued_at, now)
            if row is not None:
                rows.append(row)
    if len({(r["model"], r["market"]) for r in rows}) != len(rows):
        raise ValueError("duplicate market/model forecast")
    return {"schema_version": 1, "published_at": now.astimezone(UTC).isoformat(timespec="seconds"),
            "signals": rows}


def stage_forecasts(data_dir: Path, approvals_path: Path, now: datetime) -> None:
    bulletin = build_bulletin(data_dir, json.loads(approvals_path.read_bytes()), now)
    target = data_dir / APP_FEED
    pending = target.with_suffix(".tmp")
    pending.write_text(json.dumps(bulletin, allow_nan=False, separators=(",", ":")) + "\n")
    pending.replace(target)
