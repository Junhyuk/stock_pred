"""Only reviewed CPU forecasts and collection run on the GitHub runner.

The local GPU experiments stay outside the runner. The daily B/C CPU step
uses the same verified price snapshot and schedule as the after-close job.
"""
from __future__ import annotations

import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = {path.name: path.read_text(encoding="utf-8") for path in sorted((ROOT / ".github/workflows").glob("*.yml"))}

# Local GPU / research scripts that must never be executed by a workflow.
LOCAL_ONLY_SCRIPTS = (
    "run_model_b_close_forecast",
    "run_model_c_extreme",
    "run_incremental_index_learner",
    "run_gpu_large_index_model",
    "run_series_token_accuracy",
    "run_finetune_2026_accuracy",
    "run_eight_layer_shadow_search",
    "run_bc_research",
    "run_local_bc_pipeline",
    "compare_20d_timeseries_2026",
    "deep_ml_blend_eval",
    "validate_2026_models",
)
# Model A: the after-close research forecast of the Korea and US indices.
MODEL_A_SCRIPTS = ("run_reliable_index_forecast.py", "run_us_index_forecast.py")
# The manual research shadow has its own forward ledger (configs/probability_shadow.yaml).
MANUAL_SHADOW_SCRIPTS = {"run_probability_research.py": {"premarket-us-shadow.yml"}}


def test_no_workflow_runs_a_local_gpu_model():
    for name, text in WORKFLOWS.items():
        for script in LOCAL_ONLY_SCRIPTS:
            assert script not in text, f"{name} references local-only model script {script}"


def test_model_a_is_forecast_by_the_after_close_workflow_only():
    forecast = WORKFLOWS["premarket-research-forecast.yml"]
    for script in MODEL_A_SCRIPTS:
        assert script in forecast
    for name, text in WORKFLOWS.items():
        if name != "premarket-research-forecast.yml":
            assert not any(script in text for script in MODEL_A_SCRIPTS), name


def test_manual_shadow_runs_only_in_its_own_workflow():
    for script, allowed in MANUAL_SHADOW_SCRIPTS.items():
        assert {name for name, text in WORKFLOWS.items() if script in text} == allowed


def test_cfd_is_collected_before_the_daily_catalog_and_forecast():
    script = "bash scripts/refresh_hosted_cfd.sh docs/data"
    assert {name for name, text in WORKFLOWS.items() if script in text} == {
        "premarket-research-forecast.yml", "margin-credit.yml"}
    jobs = yaml.safe_load(WORKFLOWS["premarket-research-forecast.yml"])["jobs"]
    early = jobs["market_data"]["steps"]
    chart = next(step for step in early if step.get("id") == "cfd")
    catalog = next(step for step in early if "scripts/export_market_indicator_catalog.py" in step.get("run", ""))
    assert early.index(chart) < early.index(catalog)
    assert chart["run"] == script and chart["continue-on-error"] is True
    assert jobs["forecast"]["needs"] == "market_data"
    legacy = next(step for step in jobs["forecast"]["steps"] if step.get("run") == script)
    assert "mode != 'morning'" in legacy["if"]
    assert "--publish-approved-aggregates" in (ROOT / "scripts/refresh_hosted_cfd.sh").read_text()


def test_both_pages_deployments_stage_chart_database_before_artifact_upload():
    forecast = yaml.safe_load(WORKFLOWS["premarket-research-forecast.yml"])["jobs"]
    for name in ("deploy_market", "deploy"):
        assert forecast[name]["uses"] == "./.github/workflows/github-pages.yml"
    workflow = "github-pages.yml"
    steps = yaml.safe_load(WORKFLOWS[workflow])["jobs"]["deploy"]["steps"]
    [stage_index] = [
        i for i, step in enumerate(steps)
        if "scripts/stage_market_indicator_pages.py" in step.get("run", "")
    ]
    [upload_index] = [
        i for i, step in enumerate(steps)
        if step.get("uses", "").startswith("actions/upload-pages-artifact@")
    ]
    assert stage_index < upload_index, workflow
    assert "--output-dir _site" in steps[stage_index]["run"]
    assert steps[upload_index]["with"]["path"] == "_site"

def test_cfd_chart_contracts_run_in_read_only_smoke():
    smoke = yaml.safe_load(WORKFLOWS["premarket-smoke.yml"])
    assert smoke["permissions"] == {"contents": "read"}
    commands = "\n".join(step.get("run", "") for step in smoke["jobs"]["smoke"]["steps"])
    for name in ("test_cfd_research.py", "test_cfd_daily_refresh.py", "test_frees_is_cfd.py"):
        assert f"tests/{name}" in commands


def test_runner_install_excludes_the_gpu_stack():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    extras = pyproject["project"]["optional-dependencies"]
    assert not any("torch" in requirement.lower() for requirement in extras["forecast"])
    assert any("torch" in requirement.lower() for requirement in extras["gpu"])
    for name, text in WORKFLOWS.items():
        assert "[gpu" not in text, f"{name} installs the gpu extra"
        assert "torch" not in text.lower(), f"{name} mentions torch"


def test_cpu_bc_uses_existing_daily_snapshot_and_bounded_step():
    workflow = "premarket-research-forecast.yml"
    name = "scripts/run_bc_cpu_afterclose.py"
    assert {file for file, text in WORKFLOWS.items() if name in text} == {workflow}
    config = yaml.safe_load(WORKFLOWS[workflow])
    steps = config["jobs"]["forecast"]["steps"]
    cpu = next(step for step in steps if step.get("id") == "bc_cpu")
    assert cpu["timeout-minutes"] == 1
    assert cpu["continue-on-error"] is True
    assert "steps.operation.outputs.frozen_forecast == 'true'" in cpu["if"]
    assert "steps.prices.outputs.status == 'ready'" in cpu["if"]
    assert "steps.prices.outputs.prepared_manifest" in cpu["run"]
    assert '--operation-mode "${{ steps.operation.outputs.mode }}"' in cpu["run"]
    assert steps.index(cpu) < next(i for i, step in enumerate(steps) if step.get("id") == "publish")
    assert config[True]["schedule"] == [{"cron": "30 22 * * *"}]
