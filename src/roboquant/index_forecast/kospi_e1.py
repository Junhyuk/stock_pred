"""KOSPI premarket E1: keep B prices, replace only the direction head."""

from __future__ import annotations

import math
import os
import warnings
from datetime import date

LAST_B_TARGET = "2026-12-28"  # Already issued. Never retrofit a historical forecast.
B_VARIANT = "국내 종가와 미국 시장 수익률 · Ridge"
VARIANT = "E1 앙상블 · B 종가 + D2 방향 예측"
WINDOWS = (30, 60, 120)


def enabled(market: str, target: str) -> bool:
    return (
        market == "KOSPI"
        and target > LAST_B_TARGET
        and os.getenv("KOSPI_E1_ENABLED", "true").strip().lower() == "true"
    )


def direction(features, returns, eligible) -> float:
    """Fit D2 on the exact cutoff-eligible B direction inputs, excluding KORU."""
    import numpy as np
    from sklearn.exceptions import ConvergenceWarning
    from sklearn.linear_model import LogisticRegression
    from sklearn.preprocessing import StandardScaler

    train = np.flatnonzero(eligible)
    if len(train) < 252 or len(features) != len(returns) + 1 or len(eligible) != len(returns):
        raise ValueError("invalid D2 training window")
    if not np.isfinite(returns[train]).all() or not np.isfinite(features[-1]).all():
        raise ValueError("invalid D2 input")
    # Preserve gaps in the KRX calendar when computing ages.
    weights = np.exp2((train - len(returns)) / 252)
    weights /= weights.mean()
    scaler = StandardScaler().fit(features[train], sample_weight=weights)
    up = returns[train] > 0
    if up.all() or not up.any():
        return float((up.sum() + 1) / (len(up) + 2))
    model = LogisticRegression(C=0.01, max_iter=300, random_state=42)
    with warnings.catch_warnings():
        warnings.simplefilter("error", ConvergenceWarning)
        model.fit(scaler.transform(features[train]), up, sample_weight=weights)
    return float(model.predict_proba(scaler.transform(features[-1:]))[0, 1])


def _probability(value) -> bool:
    return type(value) in (float, int) and 0 <= value <= 1


def apply(baseline: float, features, returns, eligible) -> tuple[float, dict]:
    if not _probability(baseline):
        raise ValueError("invalid B reference probability")
    try:
        up = direction(features, returns, eligible)
        if not _probability(up):
            raise ValueError("invalid D2 probability")
    except Exception:
        # Isolate the optional head. Do not expose input values or exception text.
        return baseline, {"direction_model": "B", "direction_fallback": "d2_unavailable"}
    return up, {"direction_model": "E1", "baseline_p_up": baseline}


def variant(row: dict) -> str:
    return VARIANT if row.get("direction_model") == "E1" else B_VARIANT


def architecture(rows: list[dict]) -> str:
    if any(not r.get("carried_forward") and r.get("direction_model") == "E1" for r in rows):
        return "코스피 E1 앙상블 · 코스닥 B"
    return B_VARIANT


def valid_metadata(row: dict, stage: str) -> bool:
    if not {"direction_model", "baseline_p_up", "direction_fallback"}.intersection(row):
        return row.get("variant") != VARIANT
    if (
        row.get("market") != "KOSPI"
        or not isinstance(row.get("target_date"), str)
        or row["target_date"] <= LAST_B_TARGET
        or row.get("variant") != variant(row)
        or (stage not in ("premarket", "preview") and not row.get("carried_forward"))
    ):
        return False
    if row.get("direction_model") == "E1":
        return _probability(row.get("baseline_p_up")) and "direction_fallback" not in row
    return (
        row.get("direction_model") == "B"
        and row.get("direction_fallback") == "d2_unavailable"
        and "baseline_p_up" not in row
    )


def _history(previous: dict) -> list:
    record = previous.get("kospi_direction_review")
    rows = record.get("history") if isinstance(record, dict) else None
    if not isinstance(rows, list):
        return []
    history = []
    last = LAST_B_TARGET
    for row in rows[-max(WINDOWS) :]:
        if not isinstance(row, list) or len(row) != 3:
            continue
        day, b, e1 = row
        try:
            if date.fromisoformat(day).isoformat() != day or day <= last:
                continue
        except (TypeError, ValueError):
            continue
        if type(b) is int and type(e1) is int and b in (0, 1) and e1 in (0, 1):
            history.append(row)
            last = day
    return history


def review(previous: dict, anchor: str, prior: str, close: float | None) -> dict:
    """Score paired forecasts once, when a verified target close becomes available."""
    history = _history(previous)
    if (
        previous.get("issue_stage") == "premarket"
        and close is not None
        and math.isfinite(close)
        and close > 0
        and anchor > LAST_B_TARGET
        and (not history or history[-1][0] < anchor)
    ):
        for row in previous.get("markets", []):
            if (
                row.get("market") == "KOSPI"
                and not row.get("carried_forward")
                and row.get("direction_model") == "E1"
                and (row.get("asof_date"), row.get("target_date")) == (prior, anchor)
            ):
                up = close > row["close"]
                history.append(
                    [
                        anchor,
                        int((row["baseline_p_up"] >= 0.5) == up),
                        int((row["p_up"] >= 0.5) == up),
                    ]
                )
                break
    if not history:
        return {}
    history = history[-max(WINDOWS) :]
    windows = {}
    for size in WINDOWS:
        sample = history[-size:]
        windows[str(size)] = {
            "n": len(sample),
            "b_hit": sum(r[1] for r in sample) / len(sample),
            "e1_hit": sum(r[2] for r in sample) / len(sample),
        }
    return {"history": history, "windows": windows}
