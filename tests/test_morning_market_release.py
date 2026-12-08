"""The early Pages release survives delayed, failed and partial forecasts."""
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import review_morning_market_data as review
from scripts.collect_unofficial_numerics import retain_last_observations
from scripts.run_bc_cpu_afterclose import run_prepared
from scripts.run_benchmark_forecasts import publish
from roboquant.index_forecast.market_closes import write_market_closes

ROOT = Path(__file__).resolve().parents[1]


def test_early_and_final_revisions_and_encrypted_state_flow():
    jobs = yaml.safe_load((ROOT / ".github/workflows/premarket-research-forecast.yml").read_text())["jobs"]
    early, forecast = jobs["market_data"], jobs["forecast"]
    assert "needs" not in early
    assert jobs["deploy_market"]["needs"] == forecast["needs"] == "market_data"
    assert set(jobs["deploy"]["needs"]) == {"forecast", "deploy_market", "market_data"}
    assert jobs["deploy_market"]["with"]["revision"] == "${{ needs.market_data.outputs.revision }}"
    assert jobs["deploy"]["with"]["revision"] == "${{ needs.forecast.outputs.revision || needs.market_data.outputs.recovery_revision }}"
    early_steps = {step["name"]: step for step in early["steps"]}
    order = list(early_steps)
    for collector in ("Collect SKHY and KORU closing prices", "Collect bounded market indicators",
                      "Collect unofficial market numerics", "Refresh public market chart history", "Refresh CFD charts for Pages"):
        assert order.index(collector) < order.index("Export reviewed morning catalog and verify native database")
        legacy = next(step for step in forecast["steps"] if step["name"] == collector)
        assert "mode != 'morning'" in legacy["if"]
    assert order.index("Collect bounded market indicators") < order.index("Refresh public market chart history")
    assert early_steps["Collect completed Korean index closes"]["if"] == "steps.operation.outputs.collect == 'true'"
    assert order.index("Collect completed Korean index closes") < order.index("Publish reviewed morning market files")
    assert order.index("Export reviewed morning catalog and verify native database") < order.index("Publish reviewed morning market files")
    assert early_steps["Save encrypted market handoff"]["with"]["path"] == ".forecast-cache/state.enc"
    steps = {step["name"]: step for step in forecast["steps"]}
    assert "needs.market_data.outputs.revision" in steps["Checkout"]["with"]["ref"]
    assert "needs.market_data.outputs.cache_key" in steps["Restore authenticated private cache"]["with"]["key"]
    handoff = steps["Require the current Korean close handoff"]
    assert handoff["env"]["EXACT_CACHE_HIT"] == "${{ steps.private_cache.outputs.cache-hit }}"
    assert handoff["env"]["CLOSE_COLLECTION"] == "${{ needs.market_data.outputs.close_collection }}"
    assert list(steps).index(handoff["name"]) < list(steps).index("Refresh prices")
    assert "forecast" in steps["Verify forecast uses the early market release"]["run"]
    assert "--reuse-market-closes" in steps["Refresh prices"]["run"]
    assert set(review.MARKET_FILES) == {
        "unofficial_numerics.json", "market_indicators_status.json", "margin_credit_chart.json",
        "overseas-market-prices.json", "market-chart-history.json", "market-indicator-catalog.json", "derivative-sector-statistics.json",
        "cfd_market_history.json", "cfd_frees_is_history.json", "cfd_status.json", "overseas-institutional-holdings.json",
    }


def test_before_0730_no_b_c_or_benchmark_publication_even_without_previous(tmp_path):
    stamp = "2026-11-28T07:29:59+09:00"
    directory = tmp_path / "public"
    result = run_prepared(tmp_path / "missing", directory, now=stamp, operation_mode="morning")
    assert result["status"] == "outside_morning_window"
    status = publish(tmp_path / "private", directory / "benchmarks.json", now=stamp)
    assert status["status"] == "outside_premarket_window"
    assert not directory.exists()


def test_forecast_checkout_refuses_regression_and_unrelated_staged_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    review.DATA.mkdir(parents=True)
    instruments = {symbol: {"last_session": "2026-11-27"} for symbol in ("SKHY", "KORU")}
    baseline = {"schema_version": 1, "as_of_date": "2026-11-28", "expected_session": "2026-11-27",
                "generated_at": "2026-11-27T22:34:01Z", "instruments": instruments}
    for name in review.MARKET_FILES:
        (review.DATA / name).write_text(json.dumps(baseline))
    close_path = review.DATA / "market_closes.json"
    closes = {"schema_version": "market_closes_v1", "run_id": "latest",
              "checked_at": baseline["generated_at"],
              "markets": {"KOSPI": {"session_date": "2026-11-27"}}}
    write_market_closes(closes, close_path, published_at=baseline["generated_at"])
    subprocess.run(["git", "add", "docs"], check=True)
    subprocess.run(["git", "-c", "user.name=Unit Test", "-c", "user.email=unit@example.invalid",
                    "commit", "-qm", "early data"], check=True)
    review.review("forecast")
    quote = review.DATA / review.PRICES
    quote.write_text(json.dumps({**baseline, "expected_session": "2026-11-26"}))
    with pytest.raises(ValueError, match="would regress"):
        review.review("market")
    with pytest.raises(subprocess.CalledProcessError):
        review.review("forecast")
    quote.write_text(json.dumps(baseline))
    write_market_closes({**closes, "markets": {"KOSPI": {"session_date": "2026-11-26"}}},
                        close_path, published_at=baseline["generated_at"])
    with pytest.raises(ValueError, match="closing date would regress"):
        review.review("market")
    write_market_closes(closes, close_path, published_at=baseline["generated_at"])
    private = tmp_path / "private.sqlite"
    private.touch()
    subprocess.run(["git", "add", private.name], check=True)
    with pytest.raises(ValueError, match="unexpected path"):
        review.review("market")


def test_partial_snapshot_keeps_source_days_and_original_receipts():
    old = {"received_at": "2026-11-26T22:30Z", "series": [
        {"id": "usdkrw", "date": "2026-11-26", "received_at": "2026-11-26T12:00Z"},
        {"id": "vix", "date": "2026-11-25"},
    ]}
    new = {"received_at": "2026-11-27T22:30Z", "series": [{"id": "usdkrw", "date": "2026-11-25"}]}
    retain_last_observations(new, old)
    assert new["series"] == [old["series"][0], {**old["series"][1], "received_at": old["received_at"]}]
