"""Check artifact readiness, deployment retry, and live verification wiring."""
import shutil
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / '.github/actions/wait-for-pages-artifact'


def test_pages_artifact_wait_behavior():
    assert (ACTION / 'index.cjs').is_file(), 'Pages artifact visibility gate is missing'
    node = shutil.which('node')
    assert node is not None, 'Node is required to verify the Pages deployment gate'
    completed = subprocess.run([node, '--test', 'tests/pages_artifact_wait.test.cjs'],
                               cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_pages_workflow_gates_then_retries_the_same_artifact_once():
    forecast = yaml.safe_load((ROOT / '.github/workflows/premarket-research-forecast.yml').read_text())['jobs']
    assert {forecast[name]['with']['phase'] for name in ('deploy_market', 'deploy')} == {'market', 'forecast'}
    workflow = 'github-pages.yml'
    config = yaml.safe_load((ROOT / '.github/workflows' / workflow).read_text())
    steps = config['jobs']['deploy']['steps']
    upload = next(i for i, step in enumerate(steps) if step.get('uses', '').startswith('actions/upload-pages-artifact@'))
    waits = [i for i, step in enumerate(steps) if step.get('uses') == './.github/actions/wait-for-pages-artifact']
    assert len(waits) == 1, f'{workflow} must wait for artifact visibility'
    deploy, retry = [i for i, step in enumerate(steps) if step.get('uses', '').startswith('actions/deploy-pages@')]
    verify = next(i for i, step in enumerate(steps) if step.get('name') == 'Verify public market feeds and Android SQLite')
    assert upload < waits[0] < deploy < retry < verify
    assert steps[waits[0]]['with']['artifact_id'] == '${{ steps.' + steps[upload]['id'] + '.outputs.artifact_id }}'
    name = "github-pages-${{ inputs.phase || 'push' }}-${{ github.run_attempt }}"
    assert steps[upload].get('with', {}).get('name') == name
    assert steps[waits[0]]['with'].get('artifact_name') == name
    assert steps[deploy].get('with', {}).get('artifact_name') == name
    assert steps[retry].get('with', {}).get('artifact_name') == name
    assert steps[deploy]['with']['timeout'] == steps[retry]['with']['timeout'] == 70000
    assert not steps[waits[0]].get('continue-on-error', False)
    assert not steps[deploy].get('if')  # default success(): failed wait blocks deploy
    assert steps[deploy]['continue-on-error'] is True
    assert steps[retry]['if'] == "steps.deployment.outcome == 'failure'"
    assert not steps[retry].get('continue-on-error', False)
    assert not steps[verify].get('if')  # another failure blocks live verification
