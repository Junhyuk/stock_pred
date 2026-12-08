"""Use actual commits and the public revision receipt to decide scheduled recovery."""
import hashlib
import io
import json
import subprocess
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock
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
STATUS = Path(recovery.STATUS)  # relative to the disposable Git checkout in the commit fixture


def rows():
    return [{'market': market, 'forecast_id': market + '-id',
             'context': {'stage': 'morning', 'target_date': DAY, 'prediction_cutoff': PREPARED,
                         'issuance_deadline': DAY + 'T09:00:00+09:00'},
             'forecast': {'status': 'rejected', 'calibration_ready': True, 'fit_provenance': 'live_captured',
                          'fit_artifact_hash': market + '-hash', 'p_up': .51, 'expected_return': -.001, 'range_low': -.01, 'range_high': .03,
                          'forecast_id': market + '-id', 'target_date': DAY}} for market in ('KOSPI', 'KOSDAQ')]


def publish(markets):
    root = STATUS.parent
    receipt = {'schema_version': 'reliable_publication_v1', 'run_id': 'issued', 'publication_checked_at': CHECKED,
               'replay': False, 'status': 'research_only', 'payload_checksums': {}}
    for name in ('reliable_index_forecast.json', 'reliable_validation_report.json', 'reliable_model_card.json'):
        payload = {'run_id': 'issued'}
        if name == 'reliable_index_forecast.json':
            payload.update(replay=False, issuance_protocol='after_close_daily_v1', markets=markets)
        raw = json.dumps(payload).encode()
        (root / name).write_bytes(raw)
        receipt['payload_checksums'][name] = hashlib.sha256(raw).hexdigest()
    (root / 'reliable_publication.json').write_text(json.dumps(receipt))


def cpu_pair():
    shared = dict(publication_id='prepared', run_id='123', run_date=DAY, target_date=DAY, asof_date='2026-12-02',
                  target_close_at=DAY + 'T15:30:00+09:00', trigger='github_actions_cpu', inference_device='cpu',
                  production_weight=0, issue_stage='premarket', prediction_cutoff=PREPARED, generated_at=CHECKED)
    b = dict(shared, schema_version='model_b_forecast_v1', markets=[
        dict(market=market, asof_date=shared['asof_date'], target_date=DAY, close=100, expected_index=101,
             interval=dict(level=.8, low=95, high=105), p_up=.51, p_down=.49)
        for market in ('KOSPI', 'KOSDAQ')])
    c = dict(shared, schema_version='model_c_forecast_v1', markets=[], threshold=.03, probability_mode='three_way',
             status='not_triggered', trigger_returns={'KOSPI': .01, 'KOSDAQ': -.02})
    return {'model_b_forecast.json': b, 'model_c_forecast.json': c}


@pytest.fixture(autouse=True)
def actions_files(tmp_path, monkeypatch):
    # The hosted runner also sets these variables; fixture runs must only write locally.
    summary, output = tmp_path / 'summary', tmp_path / 'outputs'
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    return summary, output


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
    publish(rows())
    for name, document in cpu_pair().items():
        (STATUS.parent / name).write_text(json.dumps(document))
    return add


def status(**changes):
    return {
        'mode': 'morning', 'allowed': True, 'kst_date': DAY, 'checked_at': CHECKED,
        'inputs': {'status': 'ready', 'kr': True, 'us': True, 'prepared_at': PREPARED,
                   'kr_sessions': [{'index_code': market, 'asof_date': '2026-12-02', 'target_date': DAY, 'stage': 'morning', 'status': 'ready'}
                                   for market in ('KOSPI', 'KOSDAQ')]},
        'forecast_step_outcomes': {'kr': 'success', 'us': 'success'},
        'morning_cpu_models': {'B': 'ready', 'C': 'not_triggered', 'step': 'success',
                               'payload_checksums': {name: hashlib.sha256(json.dumps(doc).encode()).hexdigest()
                                                     for name, doc in cpu_pair().items()}},
        'run_url': f'https://github.com/{REPO}/actions/runs/123', **changes,
    }


@pytest.mark.parametrize('problem', ['missing_pair', 'failed_cpu_step', 'changed_bytes', 'partial_b', 'c_not_ready'])
def test_a_success_alone_does_not_complete_morning(commit, problem):
    report = status()
    if problem == 'missing_pair':
        (STATUS.parent / 'model_c_forecast.json').unlink()
    elif problem == 'changed_bytes':
        (STATUS.parent / 'model_b_forecast.json').write_text('{}')
    else:
        key, value = {'failed_cpu_step': ('step', 'failure'), 'partial_b': ('B', 'partial'),
                      'c_not_ready': ('C', 'not_ready')}[problem]
        report['morning_cpu_models'][key] = value
    commit(SUBJECT, report, marker=DAY)
    assert recovery.decide(NOW, REPO, undecided)['action'] == 'run'


@pytest.mark.parametrize(('scenario', 'expected'), [('complete', ('ready', 'not_triggered')),
    ('prior_day', ('not_ready', 'not_ready')), ('postclose', ('not_ready', 'not_ready')),
    ('earlier_snapshot', ('not_ready', 'not_ready')), ('other_asof', ('not_ready', 'not_ready')),
    ('carried', ('partial', 'not_triggered')), ('other_target', ('not_ready', 'not_ready'))])
def test_cpu_status_uses_morning_target_and_fresh_rows(tmp_path, scenario, expected):
    from roboquant.index_forecast.bc_publication import morning_cpu_evaluation

    for name, document in cpu_pair().items():
        if scenario == 'prior_day':
            document['run_date'] = '2026-12-02'
        elif scenario == 'postclose':
            document['issue_stage'] = 'postclose'
        elif scenario == 'earlier_snapshot':
            document['prediction_cutoff'] = '2026-12-02T22:37:00Z'
        elif scenario == 'other_asof':
            document['asof_date'] = '2026-12-01'
            for row in document['markets']:
                row['asof_date'] = document['asof_date']
        elif scenario == 'other_target':
            document['target_date'] = '2026-12-04'
        elif scenario == 'carried' and name.startswith('model_b'):
            document['markets'][0]['carried_forward'] = True
        (tmp_path / name).write_text(json.dumps(document))
    result = morning_cpu_evaluation(tmp_path, status()['inputs'], CHECKED, 'success')
    assert (result['B'], result['C']) == expected


def undecided(*args):
    pytest.fail('Pages should only be queried for a completed morning publication')


@pytest.mark.parametrize('changes', [
    {'mode': 'validate'}, {'mode': 'postclose'}, {'allowed': False}, {'kst_date': '2026-12-02'},
    {'morning_models_complete': False},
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


def test_verified_completion_deploys_a_pinned_tip(commit):
    early = commit('reviewed early market data')
    inputs = {**status()['inputs'], 'kr': False, 'us': False}
    outcomes = {'kr': 'skipped', 'us': 'skipped'}
    commit(SUBJECT, status(inputs=inputs, forecast_step_outcomes=outcomes), marker=DAY)
    tip = commit('Later reviewed site changes')
    for live in (None, early):
        decision = recovery.decide(NOW, REPO, lambda live=live: live)
        assert decision == {'action': 'deploy', 'revision': tip, 'kst_date': DAY}


def test_external_recovers_corrupt_public_morning_receipt_at_the_live_revision(commit):
    forecast = commit(SUBJECT, status(), marker=DAY)
    live = commit('Later reviewed market updates')
    assert recovery.decide(NOW, REPO, lambda: live, morning_is_public=lambda day: False) == {
        'action': 'deploy', 'revision': live, 'kst_date': DAY, 'reason': 'live_morning_receipt_invalid',
    }
    assert recovery.decide(NOW, REPO, lambda: forecast, morning_is_public=lambda day: True)['action'] == 'skip'


def test_public_receipt_requires_the_archived_b_bytes():
    from roboquant.index_forecast.morning_receipt import NAMES

    snapshot = b'{"markets":[]}'
    receipt = {'schema_version': 1, 'kst_date': DAY, 'complete': True, 'checked_at': CHECKED,
               'run_url': f'https://github.com/{REPO}/actions/runs/123',
               'payload_checksums': dict.fromkeys(NAMES, hashlib.sha256(snapshot).hexdigest())}
    for payload, expected in ((snapshot, receipt), (b'{}', {}), (b'', {})):
        def read(name):
            return json.dumps(receipt).encode() if name == 'stock-radar-morning-v1.json' else payload

        assert recovery.verified_public_morning(DAY, REPO, read) == expected


@pytest.mark.parametrize('problem', ['missing', 'tampered', 'reference_only', 'stale', 'partial', 'us_only', 'late'])
def test_old_completion_marker_requires_both_current_verified_korean_primaries(commit, problem):
    markets = rows()
    if problem == 'reference_only':
        for row in markets:
            row['incumbent_reference'] = row['forecast']
            row['forecast'] = {'status': 'not_ready'}
    if problem == 'stale':
        markets[0]['context']['target_date'] = markets[0]['forecast']['target_date'] = '2026-12-02'
    if problem == 'partial':
        markets = markets[:1]
    if problem == 'us_only':
        markets[0]['market'] = 'US_SPX'
    if problem == 'late':
        markets[0]['context']['issuance_deadline'] = CHECKED
    publish(markets)
    if problem == 'missing':
        (STATUS.parent / 'reliable_publication.json').unlink()
    if problem == 'tampered':
        (STATUS.parent / 'reliable_validation_report.json').write_text('{}')
    commit(SUBJECT, status(), marker=DAY)
    assert recovery.decide(NOW, REPO, undecided)['action'] == 'run'


def test_partial_retry_keeps_only_verified_primary_and_checks_carried_original_clock(commit):
    from roboquant.index_forecast.postclose import pending_markets, verified_completion_records
    from roboquant.research_publication import morning_model_a_complete

    markets = rows()
    markets[1]['incumbent_reference'] = markets[1]['forecast']
    markets[1]['forecast'] = {'status': 'not_ready'}
    publish(markets)
    verified = verified_completion_records(STATUS.parent)
    targets = dict.fromkeys(('KOSPI', 'KOSDAQ'), DAY)
    assert pending_markets(targets, verified, operation_mode='morning') == ['KOSDAQ']
    assert not morning_model_a_complete(status()['inputs'], verified, CHECKED)

    markets = rows()
    first = markets[0]
    first.update(carried_forward=True, source_run_id='original')
    first['context']['issued_at'] = PREPARED
    publish(markets)
    verified = verified_completion_records(STATUS.parent)
    assert verified[0]['run_id'] == 'original'
    assert verified[0]['publication_checked_at'] == PREPARED
    assert pending_markets(targets, verified, operation_mode='morning') == []
    assert morning_model_a_complete(status()['inputs'], verified, CHECKED)

    first['context']['issued_at'] = first['context']['issuance_deadline']
    publish(markets)
    verified = verified_completion_records(STATUS.parent)
    assert pending_markets(targets, verified, operation_mode='morning') == ['KOSPI']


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


def test_cli_records_trigger_decision_date_and_evidence(commit, monkeypatch, actions_files):
    summary, output = actions_files
    monkeypatch.setenv('GITHUB_REPOSITORY', REPO)
    monkeypatch.setenv('MORNING_TRIGGER', 'backup')
    monkeypatch.setattr('sys.argv', ['morning_recovery.py'])
    monkeypatch.setenv('GITHUB_RUN_ID', '123')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '1')
    monkeypatch.setenv('GH_TOKEN', 'unit-test')
    clock = Mock(wraps=datetime)
    clock.now.side_effect = NOW.astimezone
    monkeypatch.setattr(recovery, 'datetime', clock)

    def run_metadata(url, **kwargs):
        assert url.endswith('/actions/runs/123')
        return {'created_at': PREPARED}
    monkeypatch.setattr(recovery, 'read_json', run_metadata)
    recovery.main()
    assert 'action=run' in output.read_text()
    assert 'revision=\n' in output.read_text()
    assert all(word in summary.read_text() for word in [DAY, 'backup', 'run', 'KST', 'publication'])


@pytest.mark.parametrize(('when', 'window'), [('08:59:59', 'open'), ('09:00:00', 'closed'), ('20:20:54', 'closed')])
def test_late_schedule_keeps_market_collection_without_forecast(commit, monkeypatch, actions_files, when, window):
    instant = datetime.fromisoformat(f'{DAY}T{when}+09:00')
    clock = Mock(wraps=datetime)
    clock.now.side_effect = instant.astimezone
    monkeypatch.setattr(recovery, 'datetime', clock)
    monkeypatch.setenv('GITHUB_REPOSITORY', REPO)
    monkeypatch.setenv('GITHUB_RUN_ID', '123')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '1')
    monkeypatch.setenv('MORNING_TRIGGER', 'primary')
    monkeypatch.setenv('GH_TOKEN', 'unit-test')
    monkeypatch.setattr(recovery, 'read_json', lambda url, **kwargs: {'created_at': instant.isoformat()})
    monkeypatch.setattr('sys.argv', ['morning_recovery.py'])

    summary, output = actions_files
    recovery.main()
    assert 'action=run' in output.read_text()
    assert f'forecast_window={window}\n' in output.read_text()
    assert ('시장 지표만 갱신' in summary.read_text()) is (window == 'closed')


def test_deploy_recovery_pins_forecast_after_an_unrelated_status_overwrite(commit):
    early = commit('publish market data')
    forecast = commit(SUBJECT, status(), marker=DAY)
    evening = commit('Evening status', status(mode='postclose'))
    assert recovery.decide(NOW, REPO, lambda: early)['revision'] == forecast
    superseded = recovery.decide(NOW, REPO, lambda: evening)
    assert (superseded['action'], superseded['reason'], superseded['forecast_revision'],
            superseded['verified_revision']) == ('skip', 'newer_live_release_replaced_morning_files', forecast, evening)


def test_incomplete_collector_receipt_retries_even_when_models_succeeded(commit):
    commit(SUBJECT, status(morning_collectors={'market_indicators': 'failure'}), marker=DAY)
    assert recovery.decide(NOW, REPO, undecided)['action'] == 'run'


def actions_fixture(primary_jobs=(), backup_jobs=(), created_at=PREPARED):
    calls = []
    def api(path):
        calls.append(path)
        if path == 'actions/runs/42':
            return {'created_at': created_at}
        if path.startswith('actions/workflows/'):
            jobs = backup_jobs if 'margin-credit.yml' in path else primary_jobs
            return {'workflow_runs': [run for run, _ in jobs]}
        for run, jobs in (*primary_jobs, *backup_jobs):
            if path.startswith(f"actions/runs/{run['id']}/attempts/"):
                return {'jobs': jobs}
        pytest.fail(path)
    return api, calls


def runner(run_id, *, event='schedule', status='completed', name='market_data', conclusion='success',
           assigned=True, branch='master', created_at=PREPARED, started_at=CHECKED, attempt=1):
    steps = [{'name': 'Install market collectors', 'conclusion': conclusion}]
    return ({'id': run_id, 'event': event, 'head_branch': branch, 'status': status, 'conclusion': conclusion,
             'created_at': created_at, 'run_attempt': attempt},
            [{'name': name, 'runner_id': 123 if assigned else None, 'started_at': started_at,
              'status': 'completed' if conclusion else 'in_progress', 'conclusion': conclusion, 'steps': steps}])


@pytest.mark.parametrize(('slot', 'checked', 'action'), [
    ('07:38', '07:37:59', 'skip'),
    ('07:38', '07:38:00', 'run'),
    ('08:07', '08:06:59', 'skip'),
    ('08:07', '08:07:00', 'run'),
    ('08:07', '08:34:59', 'run'),
    ('07:38', '08:35:00', 'skip'),
    ('08:07', '12:00:00', 'skip'),
])
def test_github_only_backup_slots_limit_new_collection(commit, slot, checked, action):
    api, _ = actions_fixture()
    instant = datetime.fromisoformat(f'{DAY}T{checked}+09:00')
    assert recovery.backup_decision(instant, REPO, undecided, api, '42', '1', slot=slot)['action'] == action


def test_redeploy_only_job_does_not_consume_market_recovery(commit):
    run, jobs = runner(41, name='recover_morning / market_data')
    jobs[0]['steps'][0]['conclusion'] = 'skipped'
    api, _ = actions_fixture(backup_jobs=[(run, jobs)])
    assert recovery.backup_decision(NOW, REPO, undecided, api, '42', '1')['action'] == 'run'


def test_supplemental_collection_checks_the_clock_again_on_its_runner(commit, monkeypatch, actions_files):
    before = datetime.fromisoformat(f'{DAY}T08:34:59+09:00')
    deadline = datetime.fromisoformat(f'{DAY}T08:35:00+09:00')
    clock = Mock(wraps=datetime)
    clock.now.side_effect = [before, deadline, deadline]
    monkeypatch.setattr(recovery, 'datetime', clock)
    monkeypatch.setenv('MORNING_TRIGGER', 'backup')
    monkeypatch.setenv('RECOVERY_SCHEDULE', '7 23 * * *')
    monkeypatch.setenv('GITHUB_REPOSITORY', REPO)
    monkeypatch.setenv('GITHUB_RUN_ID', '123')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '1')
    monkeypatch.setenv('GH_TOKEN', 'unit-test')
    monkeypatch.setattr(recovery, 'read_json', lambda url, **kwargs: {'created_at': before.isoformat()})
    monkeypatch.setattr('sys.argv', ['morning_recovery.py'])
    summary, output = actions_files
    recovery.main()
    assert 'action=skip' in output.read_text()
    assert 'reason=supplemental_collection_window_closed' in output.read_text()
    assert '08:07 KST' in summary.read_text()


def test_probe_accepts_only_actual_market_jobs_for_this_kst_day():
    probes = [runner(1, conclusion='skipped', assigned=False, event='workflow_dispatch'),
              runner(2, status='in_progress', name='forecast'), runner(3, branch='feature'),
              runner(4, created_at='2026-12-01T23:00:00Z'), runner(5, assigned=False, conclusion='cancelled'),
              runner(6, started_at='2026-12-01T23:00:00Z'), runner(7, event='workflow_dispatch')]
    api, _ = actions_fixture(primary_jobs=probes)
    hits = list(recovery.daily_market_jobs(api, 'premarket-research-forecast.yml', NOW))
    assert [run['id'] for run, _ in hits] == [7]


@pytest.mark.parametrize(('when', 'existing', 'should_dispatch'), [
    ('07:34:59', None, False), ('07:35:00', None, True), ('07:40:00', 'running', False),
    ('07:40:00', 'successful', False), ('07:40:00', 'failed', True),
    ('07:40:00', 'validate', True), ('07:45:00', None, False), ('20:10:00', None, False),
])
def test_local_dispatch_only_covers_a_missing_morning(when, existing, should_dispatch):
    from scripts.dispatch_morning_if_missing import dispatch_due

    instant = datetime.fromisoformat(f'{DAY}T{when}+09:00')
    options = {
        'running': {'status': 'in_progress', 'conclusion': None},
        'successful': {}, 'failed': {'conclusion': 'failure'},
        'validate': {'event': 'workflow_dispatch', 'assigned': False, 'conclusion': 'skipped'},
    }
    jobs = []
    if existing:
        run, market = runner(10, started_at=f'{DAY}T07:31:00+09:00', **options[existing])
        run['conclusion'] = market[0]['conclusion']
        jobs.append((run, market))
    api, calls = actions_fixture(primary_jobs=jobs)
    assert dispatch_due(instant, api) is should_dispatch
    if when in ('07:34:59', '07:45:00', '20:10:00'):
        assert not calls


def test_backup_skips_a_running_primary_after_its_market_job_finished(commit, actions_files):
    api, _ = actions_fixture(primary_jobs=[runner(10, status='in_progress')])
    result = recovery.backup_decision(NOW, REPO, undecided, api, '42', '1')
    assert (result['action'], result['reason'], result['related_run_id']) == ('skip', 'morning_run_active', '10')
    summary, _ = actions_files
    assert 'Morning run 10 · schedule · market_data' in summary.read_text()


@pytest.mark.parametrize('prior', ['failed_primary', 'skipped_preview', 'queued_unassigned', 'evening_credit'])
def test_backup_recovers_missing_publication_even_with_irrelevant_runs(commit, prior):
    primary_jobs = {'failed_primary': [runner(10, conclusion='failure')],
                    'skipped_preview': [runner(10, event='workflow_dispatch', conclusion='skipped', assigned=False)],
                    'queued_unassigned': [runner(10, status='queued', conclusion=None, assigned=False)],
                    'evening_credit': []}
    api, _ = actions_fixture(primary_jobs=primary_jobs[prior], backup_jobs=[runner(30, name='credit')])
    assert recovery.backup_decision(NOW, REPO, undecided, api, '42', '1')['action'] == 'run'


@pytest.mark.parametrize(('time', 'verification', 'expected'), [
    ('08:34:59', 'success', 'run'),
    ('08:35:00', 'success', 'skip'),
    ('09:00:00', 'success', 'skip'),
    ('12:32:10', 'success', 'skip'),
    ('12:32:10', 'failure', 'run'),
    ('12:32:10', 'skipped', 'run'),
])
def test_late_backup_uses_verified_market_publication(commit, time, verification, expected):
    run, jobs = runner(10)
    jobs.append({'name': 'deploy_market / deploy', 'conclusion': 'success', 'completed_at': CHECKED,
                 'steps': [{'name': 'Verify public market feeds and Android SQLite', 'conclusion': verification}]})
    api, _ = actions_fixture(primary_jobs=[(run, jobs)])
    instant = datetime.fromisoformat(f'{DAY}T{time}+09:00')
    result = recovery.backup_decision(instant, REPO, undecided, api, '42', '1')
    assert result['action'] == expected
    if expected == 'skip' and time != '08:35:00':
        assert result['reason'] == 'market_already_verified_after_forecast_deadline'
        assert result['related_run_id'] == '10'


@pytest.mark.parametrize('deployed, expected', [(True, 'skip'), (False, 'deploy')])
@pytest.mark.parametrize(('time', 'slot'), [('08:10:00', '07:45'), ('12:32:10', '07:45'),
                                          ('08:35:00', '08:07')])
def test_backup_uses_completed_publication_to_skip_or_redeploy(commit, deployed, expected, time, slot):
    collectors = dict.fromkeys(('overseas_prices', 'market_indicators', 'fsc_context', 'derivative_statistics',
                                'unofficial_numerics', 'market_history', 'cfd', 'sec'), 'success')
    sources = dict.fromkeys(('overseas_prices', 'market_indicators', 'cfd', 'sec'), 'verified')
    forecast = commit(SUBJECT, status(morning_collectors=collectors, morning_source_checks=sources), marker=DAY)
    run, jobs = runner(10)
    jobs.append({'name': 'deploy_market / deploy', 'conclusion': 'success', 'completed_at': CHECKED,
                 'steps': [{'name': 'Verify public market feeds and Android SQLite', 'conclusion': 'success'}]})
    api, _ = actions_fixture(primary_jobs=[(run, jobs)],
                             backup_jobs=[runner(41, name='recover_morning / market_data')])
    instant = datetime.fromisoformat(f'{DAY}T{time}+09:00')
    result = recovery.backup_decision(instant, REPO, lambda: forecast if deployed else None, api, '42', '1', slot=slot)
    assert result['action'] == expected


def test_failed_backup_can_retry_once_and_later_scheduled_reruns_are_bounded(commit):
    first = runner(41, name='recover_morning / market_data', conclusion='failure', attempt=3)
    api, calls = actions_fixture(backup_jobs=[first])
    assert recovery.backup_decision(NOW, REPO, undecided, api, '42', '1')['action'] == 'run'
    assert 'actions/runs/41/attempts/1/jobs?per_page=100' in calls
    second = runner(43, name='recover_morning / market_data', event='workflow_dispatch', conclusion='failure')
    api, _ = actions_fixture(backup_jobs=[first, second])
    result = recovery.backup_decision(NOW, REPO, undecided, api, '42', '1')
    assert (result['action'], result['reason']) == ('skip', 'automatic_recovery_limit')
    assert recovery.backup_decision(NOW, REPO, undecided, undecided, '42', '2')['action'] == 'skip'
    api, _ = actions_fixture(created_at='2026-12-01T22:45:00Z')
    assert recovery.backup_decision(NOW, REPO, undecided, api, '42', '1')['reason'] == 'original_schedule_is_from_another_kst_date'
    api, _ = actions_fixture()
    before = datetime.fromisoformat(DAY + 'T07:44:59+09:00')
    assert recovery.backup_decision(before, REPO, undecided, api, '42', '1')['reason'] == 'before_0745_kst'



@pytest.mark.parametrize(('source', 'coverage', 'action'), [
    (None, None, 'run'), ('market_indicators', 'retained', 'run'),
    ('cfd', 'retained', 'skip'), ('cfd', 'partial', 'skip'),
])
def test_retained_cfd_alone_does_not_repeat_verified_forecasts(commit, source, coverage, action):
    collectors = dict.fromkeys(('overseas_prices', 'market_indicators', 'fsc_context', 'derivative_statistics',
                                'unofficial_numerics', 'market_history', 'cfd', 'sec'), 'success')
    report = status(morning_collectors=collectors)
    if source is not None:
        report['morning_source_checks'] = dict.fromkeys(('overseas_prices', 'market_indicators', 'cfd', 'sec'), 'verified')
        report['morning_source_checks'][source] = coverage
    forecast = commit(SUBJECT, report, marker=DAY)
    assert recovery.decide(NOW, REPO, lambda: forecast)['action'] == action


@pytest.mark.parametrize(('slot', 'checked', 'prior', 'action'), [
    ('07:30', '07:29:59', False, 'skip'),
    ('07:30', '07:30:01', False, 'run'),
    ('07:36', '07:36:01', False, 'run'),
    ('07:57', '07:57:01', True, 'run'),
    ('08:17', '08:35:00', False, 'skip'),
    ('09:07', '09:07:01', True, 'skip'),
    ('09:07', '09:07:01', False, 'run'),
])
def test_external_recovers_a_missing_schedule_or_skips_verified_market(commit, slot, checked, prior, action):
    instant = datetime.fromisoformat(f'{DAY}T{checked}+09:00')
    run, jobs = runner(41, name='recover_morning / market_data', event='workflow_dispatch')
    jobs.append({'name': 'recover_morning / deploy_market / deploy', 'conclusion': 'success',
                 'completed_at': CHECKED, 'steps': [
                     {'name': 'Verify public market feeds and Android SQLite', 'conclusion': 'success'},
                 ]})
    api, _ = actions_fixture(backup_jobs=[(run, jobs)] if prior else [])
    assert recovery.backup_decision(instant, REPO, undecided, api, '42', '1', slot=slot)['action'] == action


@pytest.mark.parametrize(('day', 'slot', 'valid'), [
    (DAY, '07:30', True), (DAY, '07:36', True), (DAY, '09:07', True),
    ('2026-12-02', '07:36', False), (DAY, '07:45', False), ('', '07:36', False),
])
def test_external_only_accepts_a_current_dated_slot(day, slot, valid):
    assert recovery.valid_external_request(day, slot, DAY) is valid


@pytest.mark.parametrize(('receipt', 'action', 'operational', 'runs', 'expected'), [
    ({'schema_version': 1, 'complete': True, 'kst_date': DAY}, 'skip', {}, [], 'published'),
    ({'complete': True, 'kst_date': '2026-12-02'}, 'deploy', {}, [], 'pages_not_verified'),
    ({}, 'run', {'kst_date': DAY, 'mode': 'morning', 'reason': 'korean_model_a_incomplete'}, [], 'models_not_ready'),
    ({}, 'run', {}, [runner(11, conclusion='failure')[0]], 'runner_failed'),
    ({}, 'run', {}, [], 'primary_schedule_missing'),
    ({}, 'skip', {}, [runner(11)[0]], 'forecast_deadline_passed'),
])
def test_final_audit_does_not_equate_workflow_success_with_forecast(receipt, action, operational, runs, expected):
    assert recovery.audit_reason(DAY, receipt, action, operational, runs) == expected


def test_final_audit_distinguishes_missing_primary_and_failed_recovery():
    assert recovery.audit_reason(DAY, {}, 'run', {}, [], failed_recovery=True) == 'runner_failed'


def test_native_audit_reports_missing_forecast_after_the_cutoff(monkeypatch, capsys, actions_files, tmp_path):
    monkeypatch.chdir(tmp_path)
    STATUS.parent.mkdir(parents=True)
    STATUS.write_text('{}')
    checked = datetime.fromisoformat(f'{DAY}T09:07:01+09:00')
    clock = Mock(wraps=datetime)
    clock.now.return_value = checked
    monkeypatch.setattr(recovery, 'datetime', clock)
    monkeypatch.setattr('sys.argv', ['morning_recovery.py', '--audit', '--pages-url', 'https://example.com'])
    monkeypatch.setenv('GITHUB_REPOSITORY', REPO)
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'schedule')
    monkeypatch.setenv('GITHUB_RUN_ID', '42')
    monkeypatch.setenv('RECOVERY_SCHEDULE', '7 0 * * *')
    monkeypatch.setenv('RECOVERY_DATE', '')
    monkeypatch.setenv('RECOVERY_SLOT', '')
    monkeypatch.setenv('GH_TOKEN', 'unit-test')
    monkeypatch.setattr(recovery, 'verified_public_morning', lambda *_: {})
    api, _ = actions_fixture(created_at=checked.isoformat())
    monkeypatch.setattr(recovery, 'read_json', lambda url, **kwargs: api(url.split(f'{REPO}/', 1)[1]))

    with pytest.raises(SystemExit) as result:
        recovery.main()
    assert result.value.code == 1
    assert 'primary_schedule_missing' in capsys.readouterr().out
    assert 'primary_schedule_missing' in actions_files[0].read_text()
