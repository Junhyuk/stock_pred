"""Use actual commits and the public revision receipt to decide scheduled recovery."""
import io
import json
import subprocess
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError

import pytest

from scripts import morning_recovery as recovery

REPO = 'example/forecast'
DAY = '2026-12-03'
NOW = datetime.fromisoformat('2026-12-02T23:10:00+00:00')
CHECKED = '2026-12-02T22:55:00+00:00'
PREPARED = '2026-12-02T22:39:00+00:00'
BOT = '41898282+github-actions[bot]@users.noreply.github.com'
SUBJECT = 'Publish verified forecast context and economic calendar observations.'
STATUS = Path('docs/data/automation_status.json')


@pytest.fixture
def commit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('GIT_COMMITTER_DATE', CHECKED)
    monkeypatch.setenv('GIT_AUTHOR_DATE', CHECKED)

    def git(*args):
        return subprocess.check_output(['git', *args], text=True).strip()

    git('init', '-q')
    STATUS.parent.mkdir(parents=True)
    git('config', 'user.name', 'github-actions[bot]')
    git('config', 'user.email', BOT)

    def add(subject, status=None, *, marker=None, author=BOT):
        if status is not None:
            STATUS.write_text(json.dumps(status))
        else:
            Path('other').write_text(subject)
        git('add', '.')
        message = ['-m', subject]
        if marker:
            message.extend(['-m', f'Morning-Forecast-Date: {marker}'])
        git('commit', '-q', '--author', f'Author <{author}>', *message)
        return git('rev-parse', 'HEAD')

    add('early market release')
    return add


def status(**changes):
    return {
        'mode': 'morning', 'allowed': True, 'kst_date': DAY, 'checked_at': CHECKED,
        'inputs': {'status': 'ready', 'kr': True, 'us': True, 'prepared_at': PREPARED},
        'forecast_step_outcomes': {'kr': 'success', 'us': 'success'},
        'run_url': f'https://github.com/{REPO}/actions/runs/123', **changes,
    }


def undecided(*args):
    pytest.fail('Pages should only be queried for a completed morning publication')


@pytest.mark.parametrize('changes', [
    {'mode': 'validate'}, {'mode': 'postclose'}, {'allowed': False}, {'kst_date': '2026-12-02'},
    {'checked_at': '2026-12-02T08:00:00+09:00'}, {'checked_at': '2026-12-03T08:00:00'},
    {'inputs': None}, {'inputs': {'status': 'not_ready'}},
    {'inputs': {'status': 'ready', 'kr': True, 'us': True, 'prepared_at': '2026-12-01T22:40:00Z'}},
    {'forecast_step_outcomes': {'kr': 'failure', 'us': 'success'}},
    {'forecast_step_outcomes': {'kr': 'skipped', 'us': 'skipped'}},
    {'run_url': 'https://github.com/example/other/actions/runs/123'},
])
def test_unfinished_or_unrelated_operation_retries(commit, changes):
    commit(SUBJECT, status(**changes))
    assert recovery.decide(NOW, REPO, undecided)['action'] == 'run'


@pytest.mark.parametrize(('subject', 'marker', 'author'), [
    ('Publish morning market data before forecast calculations.', None, BOT),
    (SUBJECT, None, 'human@example.com'),
    (SUBJECT, '2026-12-01', BOT),
])
def test_untrusted_commit_metadata_retries(commit, subject, marker, author):
    commit(subject, status(), marker=marker, author=author)
    assert recovery.decide(NOW, REPO, undecided)['action'] == 'run'


@pytest.mark.parametrize('marker', [None, DAY])
def test_live_publication_skips_on_exact_or_descendant_revision(commit, marker):
    forecast = commit(SUBJECT, status(), marker=marker)
    tip = commit('Later site release')
    for live in (forecast, tip):
        assert recovery.decide(NOW, REPO, lambda live=live: live) == {
            'action': 'skip', 'revision': '', 'kst_date': DAY, 'verified_revision': live,
        }


def test_legitimate_abstention_counts_and_deploys_a_pinned_tip(commit):
    early = commit('reviewed early market data')
    inputs = {'status': 'ready', 'kr': False, 'us': False, 'prepared_at': PREPARED}
    outcomes = {'kr': 'skipped', 'us': 'skipped'}
    commit(SUBJECT, status(inputs=inputs, forecast_step_outcomes=outcomes), marker=DAY)
    tip = commit('Later reviewed site changes')
    for live in (None, early):
        decision = recovery.decide(NOW, REPO, lambda live=live: live)
        assert decision == {'action': 'deploy', 'revision': tip, 'kst_date': DAY}


def test_early_only_or_copied_marker_never_hides_missed_forecast(commit):
    commit('Edit status', status())
    commit(SUBJECT, marker=DAY)
    assert recovery.decide(NOW, REPO, undecided)['action'] == 'run'


def test_unknown_receipt_is_never_assumed_deployed(commit):
    commit(SUBJECT, status(), marker=DAY)
    with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
        recovery.decide(NOW, REPO, lambda: 'e' * 40)


def test_transient_page_error_retries_but_only_404_means_missing(monkeypatch):
    url = 'https://pages.example/market-release.json'
    live = 'd' * 40
    attempts = iter([503, 200, 404, 401])

    def fetch(request, timeout):
        code = next(attempts)
        if code != 200:
            raise HTTPError(url, code, 'unavailable', {}, None)
        return io.BytesIO(json.dumps({'revision': live}).encode())

    monkeypatch.setattr(recovery, 'urlopen', fetch)
    monkeypatch.setattr(recovery.time, 'sleep', lambda seconds: None)
    assert recovery.live_revision('https://pages.example') == live
    assert recovery.live_revision('https://pages.example') is None
    with pytest.raises(HTTPError):
        recovery.live_revision('https://pages.example')


def test_cli_records_trigger_decision_date_and_evidence(commit, monkeypatch):
    output = Path('outputs')
    summary = Path('summary')
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    monkeypatch.setenv('GITHUB_REPOSITORY', REPO)
    monkeypatch.setenv('MORNING_TRIGGER', 'backup')
    monkeypatch.setattr('sys.argv', ['morning_recovery.py'])
    recovery.main()
    assert 'action=run' in output.read_text()
    assert 'revision=\n' in output.read_text()
    assert all(word in summary.read_text() for word in ['backup', 'run', 'KST', 'publication'])
