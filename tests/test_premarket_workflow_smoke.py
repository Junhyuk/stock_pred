"""The scheduled morning run owns preparation, issuance, and publication."""
from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "premarket-research-forecast.yml"
PUSH_FORECAST = ROOT / "scripts" / "push_forecast_commit.sh"


def test_only_scheduled_forecast_runs_at_0730_kst_every_day():
    text = WORKFLOW.read_text(encoding="utf-8")
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    schedules = [entry["cron"] for entry in workflow["on"]["schedule"]]
    assert schedules == ["30 22 * * *"]
    for path in WORKFLOW.parent.iterdir():
        if path not in (WORKFLOW, WORKFLOW.with_name("margin-credit.yml")) and path.suffix in {".yml", ".yaml"}:
            assert "schedule" not in yaml.load(path.read_text(), Loader=yaml.BaseLoader)["on"], path.name
    minute, hour = map(int, schedules[0].split()[:2])
    sunday = datetime(2026, 11, 22, hour, minute, tzinfo=UTC)
    local = [(sunday + timedelta(days=day)).astimezone(ZoneInfo("Asia/Seoul")) for day in range(7)]
    assert [stamp.weekday() for stamp in local] == list(range(7))
    assert {(stamp.hour, stamp.minute) for stamp in local} == {(7, 30)}
    assert text.index('--phase freeze') < text.index('--phase wait') < text.index('--phase inputs')
    assert "steps.operation.outputs.mode == 'daily'\n        run: python scripts/accuracy_operation.py --phase wait --mode daily" in text
    assert 'test_premarket_trading_day_gate.py tests/test_premarket_workflow_smoke.py' in text
    assert "workflow_dispatch:" in text
    assert text.index("Resolve actual-clock operation") < text.index("Install forecast and verification stack")
    assert "--phase freeze" in text and "--phase inputs" in text
    assert "scripts/collect_market_indicators.py" in text
    assert "scripts/run_reliable_index_forecast.py" in text
    assert "scripts/run_us_index_forecast.py" in text
    assert "docs/reliable-index-forecast.html" not in text.split("git add", 1)[-1]


def test_morning_duplicate_stops_before_setup_and_committed_forecasts_can_redeploy():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    jobs = workflow["jobs"]
    early, forecast, deploy = (jobs[name] for name in ("market_data", "forecast", "deploy"))
    steps = {step["name"]: step for step in early["steps"]}
    assert list(steps)[:4] == ["Checkout current market data", "Check morning publication",
                              "Setup Python", "Resolve morning collection window"]
    assert steps["Checkout current market data"]["with"]["fetch-depth"] == "0"
    decision = steps["Check morning publication"]
    assert "if" not in decision
    assert early["if"] == ("github.ref == 'refs/heads/master' && "
                           "(github.event_name == 'schedule' || inputs.mode == 'morning')")
    for label in ("manual", "primary"):
        assert label in decision["env"]["MORNING_TRIGGER"]
    assert "scripts/morning_recovery.py" in decision["run"]
    assert early["permissions"]["pages"] == "read"
    assert steps["Setup Python"]["if"] == steps["Resolve morning collection window"]["if"] == (
        "steps.recovery.outputs.action == 'run'"
    )
    assert steps["Install market collectors"]["if"] == "steps.operation.outputs.collect == 'true'"
    assert early["outputs"]["forecast_window"] == "${{ steps.recovery.outputs.forecast_window }}"
    assert "needs.market_data.outputs.forecast_window != 'closed'" in forecast["if"]
    assert "needs.market_data.outputs.revision != ''" in forecast["if"]
    assert early["outputs"]["recovery_revision"] == (
        "${{ steps.recovery.outputs.action == 'deploy' && steps.recovery.outputs.revision || '' }}"
    )
    assert "needs.market_data.outputs.recovery_revision != ''" in deploy["if"]
    assert deploy["with"]["revision"] == "${{ needs.forecast.outputs.revision || needs.market_data.outputs.recovery_revision }}"
    final = next(step for step in forecast["steps"] if step.get("id") == "publish")
    assert "Morning-Forecast-Date:" in final["run"]
    assert final["env"]["MARK_MORNING_COMPLETE"] == (
        "${{ steps.operation.outputs.mode == 'morning' && steps.operational_status.outputs.morning_models_complete == 'true' && "
        "steps.kr_forecast.outcome != 'failure' && steps.us_forecast.outcome != 'failure' }}"
    )


def test_preview_dispatch_runs_in_isolation_and_deploys_only_its_commit():
    config = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    jobs = config["jobs"]
    assert "preview" in config["on"]["workflow_dispatch"]["inputs"]["mode"]["options"]
    assert "inputs.mode != 'preview'" in jobs["forecast"]["if"]
    assert jobs["preview"]["if"] == (
        "github.event_name == 'workflow_dispatch' && inputs.mode == 'preview' && github.ref == 'refs/heads/master'"
    )
    assert "inputs.mode == 'preview'" in config["concurrency"]["group"]
    job = jobs["preview"]
    assert job["runs-on"] == "ubuntu-latest"
    steps = job["steps"]
    assert [s["uses"] for s in steps if s.get("uses", "").startswith("actions/cache/")] == [
        "actions/cache/restore@v5"
    ]
    commands = "\n".join(s.get("run", "") for s in steps)
    for name in ("refresh_premarket_prices.py", "collect_market_closes.py", "run_bc_preview.py"):
        assert name in commands
    assert "--include-morning-etfs" in commands
    assert "scripts/accuracy_operation.py" not in commands
    assert "--market-closes-receipt" in commands
    publish = next(s for s in steps if s.get("id") == "publish")["run"]
    assert 'git add -- docs/data/bc-preview.json' in publish
    assert 'git diff --cached --name-only' in publish
    assert publish.index("push_forecast_commit.sh") < publish.index("git rev-parse HEAD")
    deploy = jobs["deploy_preview"]
    assert deploy["needs"] == "preview" and deploy["uses"] == "./.github/workflows/github-pages.yml"
    assert deploy["with"] == {"revision": "${{ needs.preview.outputs.revision }}", "phase": "preview"}


def test_frozen_forecast_modes_share_the_safe_snapshot_and_cpu_path():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert "morning" in workflow[True]["workflow_dispatch"]["inputs"]["mode"]["options"]
    steps = workflow["jobs"]["forecast"]["steps"]
    by_name = {step["name"]: step for step in steps}
    refresh = by_name["Refresh prices"]["run"]
    assert "steps.operation.outputs.frozen_forecast" in refresh
    assert "scripts/run_postclose_prices.py --morning" in refresh
    for name in ("Freeze actual preparation inputs", "Seal preparation checkpoint before waiting",
                 "Resolve immutable forecast inputs", "Persist derived model state from prepared inputs",
                 "Seal private cache", "Forecast Model B and conditionally Model C on CPU"):
        assert "steps.operation.outputs.frozen_forecast" in by_name[name]["if"], name
    for name in ("Korea research forecast", "US research forecast"):
        assert "steps.operation.outputs.frozen_forecast" in by_name[name]["continue-on-error"]
        assert steps.index(by_name["Forecast Model B and conditionally Model C on CPU"]) < steps.index(by_name[name])
    assert steps.index(by_name["Resolve immutable forecast inputs"]) < steps.index(
        by_name["Forecast Model B and conditionally Model C on CPU"]
    )


def test_pages_deploy_follows_successful_default_branch_push():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "github.ref == 'refs/heads/master'" in text
    assert "          ref: master" in text
    assert text.index("bash scripts/push_forecast_commit.sh") < text.rindex("echo 'published=true'")
    assert "steps.bc_cpu.outputs.redeploy" in text
    assert "needs.forecast.outputs.published == 'true'" in text
    deployment = (ROOT / ".github/workflows/github-pages.yml").read_text()
    assert "actions/deploy-pages@v5" in deployment
    assert "--phase status" in text
    assert "Stage only tracked reviewed Pages files" in deployment
    assert "--news-context" not in text


@pytest.mark.parametrize("overlap", [False, True])
def test_publish_retries_a_moved_master_without_overwriting_a_conflict(tmp_path, overlap):
    remote, writer, runner = (tmp_path / name for name in ("origin", "writer", "runner"))

    def git(directory, *args):
        return subprocess.check_output(["git", "-C", str(directory), *args], text=True).strip()

    def configure(directory):
        git(directory, "config", "user.name", "Forecast Test")
        git(directory, "config", "user.email", "forecast@example.invalid")
        git(directory, "config", "commit.gpgSign", "false")

    git(tmp_path, "init", "--bare", "--initial-branch=master", str(remote))
    git(tmp_path, "clone", remote.as_uri(), str(writer))
    configure(writer)
    for name in ("forecast.json", "ledger.json", "unreviewed.json"):
        (writer / name).write_text("base\n")
    git(writer, "add", ".")
    git(writer, "commit", "-m", "initial")
    git(writer, "push", "origin", "master")
    git(tmp_path, "clone", "--depth=1", remote.as_uri(), str(runner))
    configure(runner)

    (runner / "forecast.json").write_text("morning forecast\n")
    git(runner, "commit", "-am", "publish forecast")
    (runner / "unreviewed.json").write_text("local only\n")
    changed = "forecast.json" if overlap else "ledger.json"
    (writer / changed).write_text("other publisher\n")
    git(writer, "commit", "-am", "advance remote master")
    git(writer, "push", "origin", "master")

    published = subprocess.run(["bash", PUSH_FORECAST], cwd=runner, capture_output=True, text=True)

    assert (runner / "unreviewed.json").read_text() == "local only\n"
    assert git(remote, "show", "master:unreviewed.json") == "base"
    assert git(remote, "show", f"master:{changed}") == "other publisher"
    if overlap:
        assert published.returncode != 0
        assert "CONFLICT" in published.stdout
    else:
        assert published.returncode == 0, published.stderr
        assert git(remote, "show", "master:forecast.json") == "morning forecast"
