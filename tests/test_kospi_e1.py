"""Release boundaries for the KOSPI direction switch, including the legacy B slot."""

from __future__ import annotations

import numpy as np
import pytest
from test_bc_cpu_afterclose import payloads, prepared_inputs, stub_forecast
from test_bc_morning import observations_for

from roboquant.index_forecast import kospi_e1 as e1
from roboquant.index_forecast.bc_publication import morning_cpu_evaluation, valid_pair
from scripts import export_market_chart_model_inputs as charts
from scripts import run_bc_cpu_afterclose as daily


def test_rollout_and_rollback(monkeypatch):
    monkeypatch.delenv("KOSPI_E1_ENABLED", raising=False)
    assert not e1.enabled("KOSPI", "2026-12-28")
    assert not e1.enabled("KOSDAQ", "2026-12-29")
    assert e1.enabled("KOSPI", "2026-12-29")
    monkeypatch.setenv("KOSPI_E1_ENABLED", "false")
    assert not e1.enabled("KOSPI", "2026-12-29")


def test_reference_d2_uses_session_age_not_dense_row_number():
    from sklearn.linear_model import LogisticRegression
    from sklearn.preprocessing import StandardScaler

    rng = np.random.default_rng(22)
    x = rng.normal(size=(640, 7))
    y = rng.normal(size=639)
    eligible = np.arange(639) % 4 != 2
    train = np.flatnonzero(eligible)
    weights = np.exp2((train - 639) / 252)
    weights /= weights.mean()
    scaler = StandardScaler().fit(x[train], sample_weight=weights)
    expected = (
        LogisticRegression(C=0.01, max_iter=300, random_state=42)
        .fit(scaler.transform(x[train]), y[train] > 0, sample_weight=weights)
        .predict_proba(scaler.transform(x[-1:]))[0, 1]
    )
    assert e1.direction(x, y, eligible) == pytest.approx(expected, abs=1e-12)
    y[~eligible] = np.nan
    x[:-1][~eligible] = np.nan
    assert e1.direction(x, y, eligible) == pytest.approx(expected, abs=1e-12)


@pytest.mark.parametrize("value", [np.nan, 1.01, -0.1, RuntimeError("private error text")])
def test_direction_failure_keeps_b(monkeypatch, value):
    def fail(*args):
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(e1, "direction", fail)
    up, meta = e1.apply(0.37, None, None, None)
    assert up == 0.37 and meta["direction_model"] == "B"
    assert meta["direction_fallback"] and "private" not in str(meta)
    assert e1.variant(meta) == daily.MORNING_B_VARIANT
    assert e1.valid_metadata(
        dict(meta, market="KOSPI", variant=e1.variant(meta), target_date="2026-12-29"), "premarket"
    )


def test_bad_b_and_bad_d2_are_not_interchangeable():
    with pytest.raises(ValueError, match="invalid B"):
        e1.apply(float("nan"), None, None, None)
    row = dict(
        direction_model="E1",
        baseline_p_up=0.5,
        market="KOSPI",
        target_date="2026-12-29",
        variant=e1.VARIANT,
    )
    assert e1.valid_metadata(row, "preview")
    assert not e1.valid_metadata(row, "postclose")
    for changes in (
        dict(market="KOSDAQ"),
        dict(variant=e1.B_VARIANT),
        dict(target_date="2026-12-28"),
        dict(baseline_p_up=None),
    ):
        assert not e1.valid_metadata(dict(row, **changes), "premarket")


def test_full_kospi_e1_issue_and_retry(tmp_path, monkeypatch):
    from roboquant.index_forecast.bc_morning import MARKET_SYMBOLS, us_close_schedule

    monkeypatch.setenv("KOSPI_E1_ENABLED", "true")
    timeline = us_close_schedule("2024-10-01", "2026-12-28")
    dates = timeline.loc[timeline.symbol.eq("^GSPC"), "session_date"].tolist()
    stamp = "2026-12-29T07:35:00+09:00"
    manifest = prepared_inputs(
        tmp_path,
        {"KOSPI": 1010, "KOSDAQ": 991},
        asof="2026-12-28",
        received=stamp,
        cutoff=stamp,
        operation_mode="morning",
        observations=observations_for(dates, MARKET_SYMBOLS["KOSPI"]),
    )
    out = tmp_path / "out"
    result = daily.run_prepared(manifest, out, now=stamp, run_id="123", operation_mode="morning")
    assert result["status"] == "published"
    b, c = payloads(out)
    assert valid_pair(b, c)
    assert b["target_date"] == "2026-12-29" and b["schema_version"] == "model_b_forecast_v1"
    rows = {r["market"]: r for r in b["markets"]}
    kospi = rows["KOSPI"]
    assert kospi["direction_model"] == "E1" and kospi["variant"] == e1.VARIANT
    assert kospi["p_up"] + kospi["p_down"] == pytest.approx(1.0)
    assert (
        charts._stage({"issue_stage": "postclose"}, dict(kospi, carried_forward=True))
        == "premarket"
    )
    assert "direction_model" not in rows["KOSDAQ"]
    assert rows["KOSDAQ"]["variant"] == daily.MORNING_B_VARIANT
    inputs = dict(
        status="ready",
        prepared_at=stamp,
        kr_sessions=[
            dict(
                index_code=m,
                stage="morning",
                status="ready",
                asof_date=b["asof_date"],
                target_date=b["target_date"],
            )
            for m in rows
        ],
    )
    audit = morning_cpu_evaluation(out, inputs, stamp, "success", "published")
    assert audit["B"] == "ready" and audit["C"] == "not_triggered"
    assert set(audit["payload_checksums"]) == {daily.B_FILE, daily.C_FILE}
    monkeypatch.setenv("KOSPI_E1_ENABLED", "false")
    retry = daily.run_prepared(manifest, out, now=stamp, run_id="456", operation_mode="morning")
    assert retry["status"] == "already_published"
    assert payloads(out) == (b, c)
    old = tmp_path / "control"
    daily.run_prepared(manifest, old, now=stamp, run_id="123", operation_mode="morning")
    base, control_c = payloads(old)
    control = {r["market"]: r for r in base["markets"]}
    assert control_c == c and rows["KOSDAQ"] == control["KOSDAQ"]
    assert kospi["baseline_p_up"] == control["KOSPI"]["p_up"]
    for key in ("expected_index", "expected_return", "close", "interval"):
        assert kospi[key] == control["KOSPI"][key]
    kospi["baseline_p_up"] = 2.0
    assert not valid_pair(b, c)

    # A new postclose wrapper must retain the paired outcome from the morning.
    stub_forecast(monkeypatch)
    evening = "2026-12-29T18:10:00+09:00"
    next_manifest = prepared_inputs(
        tmp_path / "evening",
        {"KOSPI": 1020, "KOSDAQ": 995},
        asof="2026-12-29",
        received=evening,
        cutoff=evening,
    )
    assert (
        daily.run_prepared(next_manifest, out, now=evening, run_id="789")["status"] == "published"
    )
    next_b, next_c = payloads(out)
    assert valid_pair(next_b, next_c)
    assert all(row["variant"] == daily.B_VARIANT for row in next_b["markets"])
    assert next_b["kospi_direction_review"]["history"] == [
        ["2026-12-29", int(control["KOSPI"]["p_up"] >= 0.5), int(kospi["p_up"] >= 0.5)]
    ]


def test_review_counts_only_matured_e1_pairs_once():
    row = dict(
        market="KOSPI",
        target_date="2026-12-29",
        asof_date="2026-12-28",
        close=100.0,
        direction_model="E1",
        p_up=0.65,
        baseline_p_up=0.48,
    )
    previous = dict(issue_stage="premarket", markets=[row])
    assert not e1.review(previous, "2026-12-28", "2026-12-27", 100.0)
    assert not e1.review(previous, "2026-12-29", "2026-12-28", None)
    record = e1.review(previous, "2026-12-29", "2026-12-28", 101.0)
    assert record["history"] == [["2026-12-29", 0, 1]]
    previous["kospi_direction_review"] = record
    assert e1.review(previous, "2026-12-29", "2026-12-28", 99.0) == record
    assert e1.review(previous, "2026-12-30", "2026-12-29", 99.0) == record
    row["carried_forward"] = True
    assert not e1.review(
        dict(issue_stage="premarket", markets=[row]), "2026-12-29", "2026-12-28", 101.0
    )


def test_review_caps_history_and_reports_actual_window_sizes():
    from datetime import date, timedelta

    days = [(date(2027, 1, 1) + timedelta(days=i)).isoformat() for i in range(125)]
    history = [[day, int(i < 95), int(i >= 95)] for i, day in enumerate(days)]
    record = e1.review({"kospi_direction_review": {"history": history}}, days[-1], days[-2], None)
    assert record["history"] == history[-120:]
    assert record["windows"] == {
        "30": {"n": 30, "b_hit": 0.0, "e1_hit": 1.0},
        "60": {"n": 60, "b_hit": 0.5, "e1_hit": 0.5},
        "120": {"n": 120, "b_hit": 0.75, "e1_hit": 0.25},
    }
