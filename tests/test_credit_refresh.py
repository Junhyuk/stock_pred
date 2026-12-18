import sys
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from scripts import credit_refresh_gate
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
        ("07:45", "2026-12-06T08:20:00+09:00", None, True),
        ("07:30", "2026-12-06T08:20:00+09:00", None, False),
        ("18:30", "2026-12-03T18:31:00+09:00", None, True),
        ("18:30", "2026-12-17T15:59:14Z", None, True),
        ("18:30", "2026-12-19T05:59:59+09:00", None, True),
        ("18:30", "2026-12-19T06:00:00+09:00", None, False),
        ("18:30", "2026-12-18T07:30:00+09:00", None, False),
        ("18:30", "2026-12-18T18:29:59+09:00", None, False),
    ],
)
def test_kst_receipt_after_publication_lock(slot, now, receipt, due):
    chart = {"last_check": {"slot": "manual", "status": "success", "checked_at": now}}
    if receipt:
        chart["last_primary_check"] = {"slot": "07:30", "checked_at": receipt[0],
                                       "status": receipt[1], "coverage": "full"}
    assert decide(slot, datetime.fromisoformat(now), chart)[0] is due


@pytest.mark.parametrize(("checked", "coverage", "due"), [
    ("2026-12-17T18:31:00+09:00", "full", False),
    ("2026-12-18T00:30:00+09:00", "full", False),
    ("2026-12-18T00:30:00+09:00", "total_only", True),
    ("2026-12-16T18:31:00+09:00", "full", True),
    ("2026-12-18T01:00:00+09:00", "full", True),
    ("bad timestamp", "full", True),
])
def test_evening_retry_checks_only_the_requested_slot(checked, coverage, due):
    chart = {"official_last_check": {"slot": "18:30", "checked_at": checked,
                                     "coverage": coverage, "status": "success"}}
    assert decide("18:30", datetime.fromisoformat("2026-12-17T15:59:14Z"), chart)[0] is due


def test_friday_evening_delayed_until_saturday_uses_friday_calendar(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls.fromisoformat("2026-12-19T00:59:14+09:00").astimezone(tz)

    chart = tmp_path / "chart.json"
    chart.write_text("{}")
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(credit_refresh_gate, "datetime", Clock)
    monkeypatch.setattr(sys, "argv", ["gate", "--schedule", "30 9 * * 1-5", "--chart", str(chart)])
    credit_refresh_gate.main()
    assert set(output.read_text().splitlines()) >= {"run=true", "slot=18:30", "session_date=2026-12-18"}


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
    extra_crons = {"38 22 * * *", "7 23 * * *", "7 0 * * *"}
    assert {s["cron"] for s in credit["on"]["schedule"]} == set(SLOTS) | extra_crons
    assert credit["concurrency"]["group"] in morning["concurrency"]["group"]
    assert credit["concurrency"]["queue"] == morning["concurrency"]["queue"] == "max"
    steps = credit["jobs"]["credit"]["steps"]
    assert steps[0]["with"]["ref"] == "master"
    assert steps[1]["id"] == "gate"
    calendar = next(s for s in steps if s.get("id") == "calendar")
    assert "premarket_trading_day_gate.py" in calendar["run"] and "'18:30'" in calendar["if"]
    assert '--session-date "$SESSION_DATE"' in calendar["run"]
    assert calendar["env"]["SESSION_DATE"] == "${{ steps.gate.outputs.session_date }}"
    collect = next(s for s in steps if s.get("id") == "collect")
    assert "--credit-only" in collect["run"] and "steps.calendar.outputs.run" in collect["if"]
    cfd = next(s for s in steps if s.get("name") == "Refresh CFD charts for Pages")
    assert "refresh_hosted_cfd.sh" in cfd["run"] and "!= '07:45'" in cfd["if"]
    sec = next(s for s in steps if s.get("name") == "Check latest SEC institutional filings")
    assert "'manual'" in sec["if"] and sec["env"]["SEC_USER_AGENT"] == "${{ secrets.SEC_USER_AGENT }}"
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


def test_recovery_runs_under_one_lock_then_rechecks_credit_even_after_failure():
    workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
    def load(name):
        return yaml.load((workflows / name).read_bytes(), Loader=yaml.BaseLoader)

    credit, morning = load("margin-credit.yml"), load("premarket-research-forecast.yml")
    jobs = credit["jobs"]
    check, recover = jobs["check_recovery"], jobs["recover_morning"]
    assert check["permissions"] == {"actions": "read", "contents": "read", "pages": "read"}
    assert "45 22 * * *" in check["if"] and "check_morning_recovery" in check["if"]
    for cron in ("38 22 * * *", "7 23 * * *", "7 0 * * *"):
        assert cron in check["if"] and cron not in jobs["credit"]["if"]
    assert check["steps"][1]["env"]["RECOVERY_SCHEDULE"] == "${{ github.event.schedule }}"
    assert check["steps"][0]["with"]["fetch-depth"] == "0"
    assert check["steps"][1]["run"].endswith("scripts/morning_recovery.py --backup-check")
    assert recover["uses"] == "./.github/workflows/premarket-research-forecast.yml"
    assert recover["with"] == {"mode": "morning", "recovery": "true",
                               "market_only": "${{ needs.check_recovery.outputs.reason == 'audit_market_verification_missing' }}",
                               "recovery_date": "${{ inputs.recovery_date || '' }}",
                               "recovery_slot": "${{ inputs.recovery_slot || '' }}"}
    assert recover["needs"] == "check_recovery"
    assert "github.event_name == 'schedule'" in recover["if"] and "github.run_attempt == '1'" in recover["if"]
    assert all(f"outputs.action == '{action}'" in recover["if"] for action in ("run", "deploy"))
    assert "inputs.recovery && format(" in morning["concurrency"]["group"]
    market_recovery = next(step for step in morning["jobs"]["market_data"]["steps"] if step.get("id") == "recovery")
    assert market_recovery["env"]["AUDIT_MARKET_ONLY"] == "${{ inputs.market_only }}"
    assert market_recovery["env"]["RECOVERY_SCHEDULE"] == "${{ inputs.recovery && github.event.schedule || '' }}"
    assert jobs["credit"]["needs"] == "recover_morning" and "!cancelled()" in jobs["credit"]["if"]
    assert "!inputs.check_morning_recovery" in jobs["credit"]["if"]
    assert all(cron in jobs["credit"]["if"] for cron in SLOTS)
    assert "inputs.recovery_date == '' && inputs.recovery_slot == ''" in jobs["credit"]["if"]
    assert "&& !inputs.check_morning_recovery" in recover["if"]
    assert check["steps"][1]["env"]["RECOVERY_DATE"] == "${{ inputs.recovery_date }}"
    audit = jobs["audit_morning"]
    assert audit["needs"] == ["check_recovery", "recover_morning"]
    assert "inputs.recovery_slot == '09:07'" in audit["if"]
    assert {"cron": "7 0 * * *"} in credit["on"]["schedule"]
    assert "github.event.schedule == '7 0 * * *'" in audit["if"]
    assert audit["steps"][-1]["env"]["RECOVERY_SCHEDULE"] == "${{ github.event.schedule }}"
    assert audit["steps"][-1]["run"].endswith("morning_recovery.py --audit")
    assert morning["jobs"]["deploy"]["with"]["require_morning_complete"] == "${{ inputs.recovery == true }}"
