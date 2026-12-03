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
        chart["last_primary_check"] = {"slot": "07:30", "checked_at": receipt[0], "status": receipt[1]}
    assert decide(slot, datetime.fromisoformat(now), chart)[0] is due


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
    assert credit["jobs"]["deploy"]["uses"] == "./.github/workflows/github-pages.yml"
    assert credit["jobs"]["deploy"]["with"]["phase"] == "credit"
    commands = "\n".join(s.get("run", "") for s in steps)
    assert all(s not in commands for s in ("accuracy_operation.py", "run_bc_", "run_reliable_", "run_us_"))
    assert "export_market_indicator_catalog.py" in commands and "export_market_indicator_sqlite.py" in commands
