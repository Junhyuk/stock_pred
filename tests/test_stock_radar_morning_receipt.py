import hashlib
import json

import pytest

from roboquant.index_forecast.automation_state import public_payload_paths
from roboquant.index_forecast.bc_publication import morning_cpu_evaluation
from roboquant.index_forecast.morning_receipt import (
    A_FILE,
    A_RECEIPT,
    B_FILE,
    C_FILE,
    EMPTY,
    RECEIPT_FILE,
    SNAPSHOT_FILE,
    morning_receipt_paths,
    write_morning_receipt,
)


@pytest.fixture
def morning(tmp_path):
    """Saturday's Monday forecasts, rechecked with Sunday's actual frozen snapshot."""
    anchor, target = '2026-11-27', '2026-11-30'
    cutoff, issued = '2026-11-27T22:33:00Z', '2026-11-27T22:41:00Z'
    prepared, checked = '2026-11-28T22:34:00Z', '2026-11-28T22:47:00Z'
    names = ('KOSPI', 'KOSDAQ')
    rows = []
    for name in names:
        forecast = dict(status='rejected', calibration_ready=True, fit_provenance='live_captured', fit_artifact_hash='fit',
                        p_up=.53, expected_return=.01, range_low=-.02, range_high=.03, forecast_id=name, target_date=target)
        ctx = dict(stage='morning', target_date=target, prediction_cutoff=cutoff, asof_date=anchor,
                   issuance_deadline=target + 'T09:00:00+09:00')
        rows.append(dict(market=name, forecast=forecast, forecast_id=name, context=ctx))
    payload = dict(replay=False, run_id='saturday-A', issuance_protocol='after_close_daily_v1', markets=rows)
    receipt = dict(replay=False, run_id=payload['run_id'], schema_version='reliable_publication_v1',
                   status='research_only', publication_checked_at=issued, payload_checksums={})
    for name in (A_FILE, 'reliable_validation_report.json', 'reliable_model_card.json'):
        raw = json.dumps(payload if name == A_FILE else {'run_id': payload['run_id']}).encode()
        (tmp_path / name).write_bytes(raw)
        receipt['payload_checksums'][name] = hashlib.sha256(raw).hexdigest()
    (tmp_path / A_RECEIPT).write_text(json.dumps(receipt))
    shared = dict(publication_id='first', target_date=target, asof_date=anchor, target_close_at=target+'T15:30:00+09:00',
                  trigger='github_actions_cpu', inference_device='cpu', production_weight=0, issue_stage='premarket',
                  run_id='200', prediction_cutoff=cutoff, generated_at=issued, run_date='2026-11-28')
    b = dict(shared, schema_version='model_b_forecast_v1', markets=[
        dict(market=m, asof_date=anchor, target_date=target, close=100, expected_index=101, p_up=.53, p_down=.47,
             interval=dict(level=.8, low=95, high=105)) for m in names])
    c = dict(shared, schema_version='model_c_forecast_v1', markets=[], threshold=.03, probability_mode='three_way',
             status='not_triggered', trigger_returns=dict.fromkeys(names, 0.0))
    for name, doc in ((B_FILE, b), (C_FILE, c)):
        (tmp_path / name).write_bytes((json.dumps(doc, indent=3) + '\n').encode())
    inputs = dict(kr=False, status='ready', prepared_at=prepared, kr_sessions=[
        dict(index_code=m, stage='morning', status='ready', asof_date=anchor, target_date=target) for m in names])
    review = dict(asof_date=anchor, target_date=target, prediction_cutoff=prepared, C_trigger='not_triggered',
                  B=dict.fromkeys(names, 'ready'), C=dict.fromkeys(names, 'not_triggered'))
    cpu = morning_cpu_evaluation(tmp_path, inputs, checked, 'success', 'already_published')
    cpu.update(daily_review=review, daily_review_complete=True)
    return dict(mode='morning', allowed=True, kst_date='2026-11-29', checked_at=checked,
                run_url='https://github.com/example/stock/actions/runs/321', morning_model_a_complete=True,
                inputs=inputs, morning_models_complete=True, morning_cpu_models=cpu, forecast_step_outcomes={'kr': 'skipped'},
                morning_model_a_markets={m: dict(status='reused', forecast_id=m, run_id=payload['run_id'],
                    target_date=target, issued_at=issued) for m in names})


def test_complete_keeps_exact_original_bytes_and_survives_postclose(tmp_path, morning):
    (tmp_path / RECEIPT_FILE).write_text(json.dumps(EMPTY))
    result = write_morning_receipt(tmp_path, morning)
    assert result['complete'] is True and result['kst_date'] == '2026-11-29'
    assert result['payload_checksums'] == {name: hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
                                          for name in (B_FILE, C_FILE, A_FILE, A_RECEIPT)}
    snapshot = tmp_path / SNAPSHOT_FILE
    assert snapshot.read_bytes() == (tmp_path / B_FILE).read_bytes()
    original = (tmp_path / RECEIPT_FILE).read_bytes()
    for source in (B_FILE, C_FILE, A_FILE, A_RECEIPT):
        (tmp_path / source).write_text('{}')
    assert write_morning_receipt(tmp_path, {**morning, 'mode': 'postclose'}) is None
    assert write_morning_receipt(tmp_path, {**morning, 'morning_models_complete': False}) == result
    assert (tmp_path / RECEIPT_FILE).read_bytes() == original
    assert {p.name for p in morning_receipt_paths(tmp_path)} == {SNAPSHOT_FILE, RECEIPT_FILE}
    assert snapshot not in public_payload_paths(tmp_path, include_morning_receipt=False)
    earlier = dict(morning, kst_date='2026-11-28', checked_at='2026-11-27T22:47:00Z')
    assert write_morning_receipt(tmp_path, earlier) == result
    later = dict(morning, kst_date='2026-11-30', checked_at='2026-11-29T22:47:00Z')
    incomplete = write_morning_receipt(tmp_path, later)
    assert incomplete['complete'] is False and incomplete['payload_checksums'] == {}
    assert morning_receipt_paths(tmp_path) == [tmp_path / RECEIPT_FILE]


@pytest.mark.parametrize('problem', ['reference_only', 'changed_a_receipt', 'changed_a_card', 'changed_b', 'changed_c',
    'stale_daily_review', 'stale_prepared_day', 'wrong_daily_target', 'legacy_green', 'different_a_issue'])
def test_incomplete_proof_cannot_bless_predicted_bytes(tmp_path, morning, problem):
    cpu = morning['morning_cpu_models']
    if problem == 'reference_only':
        path = tmp_path / A_FILE
        payload = json.loads(path.read_bytes())
        for row in payload['markets']:
            row['incumbent_reference'] = row['forecast']
            row['forecast'] = {'status': 'not_ready'}
        path.write_text(json.dumps(payload))
        receipt_path = tmp_path / A_RECEIPT
        receipt = json.loads(receipt_path.read_bytes())
        receipt['payload_checksums'][A_FILE] = hashlib.sha256(path.read_bytes()).hexdigest()
        receipt_path.write_text(json.dumps(receipt))
    elif problem == 'changed_a_receipt':
        (tmp_path / A_RECEIPT).write_text('{}')
    elif problem == 'changed_a_card':
        (tmp_path / 'reliable_model_card.json').write_text('{}')
    elif problem in ('changed_b', 'changed_c'):
        path = tmp_path / (B_FILE if problem == 'changed_b' else C_FILE)
        path.write_bytes(path.read_bytes() + b'\n')
    elif problem == 'stale_daily_review':
        cpu['daily_review']['prediction_cutoff'] = '2026-11-27T22:34:00Z'
    elif problem == 'stale_prepared_day':
        cpu['daily_review']['prediction_cutoff'] = morning['inputs']['prepared_at'] = '2026-11-27T22:34:00Z'
    elif problem == 'wrong_daily_target':
        morning['checked_at'] = '2026-11-30T22:47:00Z'
        morning['kst_date'] = '2026-12-01'
        cpu['daily_review']['prediction_cutoff'] = morning['inputs']['prepared_at'] = '2026-11-30T22:34:00Z'
    elif problem == 'legacy_green':
        del cpu['daily_review']
    elif problem == 'different_a_issue':
        morning['morning_model_a_markets']['KOSPI']['forecast_id'] = 'a different publication'
    receipt = write_morning_receipt(tmp_path, morning)
    assert receipt['complete'] is False and receipt['payload_checksums'] == {}
    assert not (tmp_path / SNAPSHOT_FILE).exists()


def test_corrupt_archive_does_not_count_as_previously_verified(tmp_path, morning):
    complete = write_morning_receipt(tmp_path, morning)
    (tmp_path / SNAPSHOT_FILE).write_text('{}')
    assert not morning_receipt_paths(tmp_path)
    assert write_morning_receipt(tmp_path, morning) == complete
    assert (tmp_path / SNAPSHOT_FILE).read_bytes() == (tmp_path / B_FILE).read_bytes()


def test_real_status_and_public_path_commands_preserve_morning_through_postclose(tmp_path, morning, monkeypatch, capsys):
    import shutil
    import sys
    from datetime import datetime

    from scripts import accuracy_operation as operation

    root = tmp_path / 'checkout'
    data = root / 'docs/data'
    private = root / 'data/processed'
    data.mkdir(parents=True)
    private.mkdir(parents=True)
    for source in tmp_path.glob('*.json'):
        shutil.copyfile(source, data / source.name)
    (private / 'accuracy-input-status.json').write_text(json.dumps(morning['inputs']))
    monkeypatch.syspath_prepend(str(operation.ROOT / 'scripts'))
    monkeypatch.setattr(operation, 'ROOT', root)
    monkeypatch.setenv('GITHUB_RUN_ID', '321')
    monkeypatch.setenv('GITHUB_REPOSITORY', 'example/stock')
    monkeypatch.setenv('BC_REVIEW', json.dumps(morning['morning_cpu_models']['daily_review']))
    stamp = morning['checked_at']

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(stamp).astimezone(tz)
    monkeypatch.setattr(operation, 'datetime', Clock)

    def phase(name, mode, *flags):
        monkeypatch.setattr(sys, 'argv', ['accuracy_operation.py', '--phase', name, '--mode', mode, *flags])
        operation.main()
        return capsys.readouterr().out

    phase('status', 'morning', '--bc-outcome', 'success', '--bc-result', 'already_published')
    receipt = (data / RECEIPT_FILE).read_bytes()
    assert json.loads(receipt)['complete'] is True
    assert (data / SNAPSHOT_FILE).read_bytes() == (tmp_path / B_FILE).read_bytes()
    morning_paths = set(phase('public-paths', 'morning').splitlines())
    assert {f'docs/data/{RECEIPT_FILE}', f'docs/data/{SNAPSHOT_FILE}'} <= morning_paths

    stamp = '2026-11-30T09:05:00Z'
    phase('status', 'postclose')
    assert json.loads((data / 'automation_status.json').read_bytes())['mode'] == 'postclose'
    assert (data / RECEIPT_FILE).read_bytes() == receipt
    assert RECEIPT_FILE not in phase('public-paths', 'postclose')
