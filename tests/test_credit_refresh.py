from datetime import datetime
from pathlib import Path

import pytest
import yaml

from scripts.credit_refresh_gate import SLOTS, decide


@pytest.mark.parametrize(
    ("slot", "now", "receipt", "due"),
    [
        ("07:45", "2026-12-03T07:48:00+09:00", None, True),
        ("07:45", "2026-12-03T07:48:00+09:00", ("2026-12-02T22:39:00Z", "success"), False),
        ("07:45", "2026-12-03T08:20:00+09:00", ("2026-12-03T08:01:00+09:00", "failed"), True),
        ("07:45", "2026-12-03T08:20:00+09:00", ("2026-12-02T07:30:00+09:00", "success"), True),
        ("07:45", "2026-12-03T07:48:00+09:00", ("unknown", "success"), True),
        ("07:45", "2026-12-03T06:00:00+09:00", None, False),
        ("07:30", "2026-12-06T08:20:00+09:00", None, True),
        ("07:30", "2026-12-07T08:20:00+09:00", None, False),
        ("18:30", "2026-12-03T18:31:00+09:00", None, True),
    ],
)
def test_kst_receipt_after_publication_lock(slot, now, receipt, due):
    chart = {"last_check": {"slot": "manual", "status": "success", "checked_at": now}}
    if receipt:
        chart["last_primary_check"] = {"slot": "07:30", "checked_at": receipt[0],
                                       "status": receipt[1], "coverage": "full"}
    assert decide(slot, datetime.fromisoformat(now), chart)[0] is due


@pytest.mark.parametrize("coverage", [None, "total_only"])
def test_missing_market_splits_remain_due_at_0745(coverage):
    chart = {"last_primary_check": {"slot": "07:30", "status": "success", "coverage": coverage,
                                     "checked_at": "2026-12-04T07:32:00+09:00"}}
    assert decide("07:45", datetime.fromisoformat("2026-12-04T07:46:00+09:00"), chart)[0]


def test_credit_only_workflow_shares_queued_publication_and_pages_validation():
    workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
    def read(name):
        return yaml.load((workflows / name).read_bytes(), Loader=yaml.BaseLoader)

    credit, morning = read("margin-credit.yml"), read("premarket-research-forecast.yml")
    assert {s["cron"] for s in credit["on"]["schedule"]} == set(SLOTS)
    assert credit["concurrency"]["group"] in morning["concurrency"]["group"]
    assert credit["concurrency"]["queue"] == morning["concurrency"]["queue"] == "max"
    steps = credit["jobs"]["credit"]["steps"]
    assert steps[0]["with"]["ref"] == "master"
    assert steps[1]["id"] == "gate"
    calendar = next(s for s in steps if s.get("id") == "calendar")
    assert "premarket_trading_day_gate.py" in calendar["run"] and "'18:30'" in calendar["if"]
    collect = next(s for s in steps if s.get("id") == "collect")
    assert "--credit-only" in collect["run"] and "steps.calendar.outputs.run" in collect["if"]
    cfd = next(s for s in steps if s.get("name") == "Refresh CFD charts for Pages")
    assert "refresh_hosted_cfd.sh" in cfd["run"] and "!= '07:45'" in cfd["if"]
    sec = next(s for s in steps if s.get("name") == "Check latest SEC institutional filings")
    assert "'07:30'" in sec["if"] and sec["env"]["SEC_USER_AGENT"] == "${{ secrets.SEC_USER_AGENT }}"
    assert credit["jobs"]["deploy"]["uses"] == "./.github/workflows/github-pages.yml"
    assert credit["jobs"]["deploy"]["with"]["phase"] == "credit"
    commands = "\n".join(s.get("run", "") for s in steps)
    assert all(s not in commands for s in ("accuracy_operation.py", "run_bc_", "run_reliable_", "run_us_"))
    assert "export_market_indicator_catalog.py" in commands and "export_market_indicator_sqlite.py" in commands


def test_union_receipts_decide_retry_independent_of_legacy_freesis():
    timestamp = datetime.fromisoformat("2026-12-04T07:46:00+09:00")
    receipt = {"slot": "07:30", "status": "success", "coverage": "full",
               "checked_at": "2026-12-04T07:32:00+09:00"}
    assert not decide("07:45", timestamp, {"official_last_check": receipt})[0]
    assert decide("07:45", timestamp, {"last_primary_check": receipt,
                                        "official_last_check": {**receipt, "status": "failed"}})[0]
