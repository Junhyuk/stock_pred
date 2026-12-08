"""Read compact publication receipts without installing the model stack."""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime
from zoneinfo import ZoneInfo

KR_MARKETS = frozenset({'KOSPI', 'KOSDAQ'})
US_MARKETS = frozenset({'US_SPX', 'US_NASDAQ'})
PROTOCOL = 'after_close_daily_v1'
MODEL_A_BASIS = 'calibrated_live_model_a_v1'
MORNING_RECEIPT_FILE = 'stock-radar-morning-v1.json'
MORNING_B_SNAPSHOT_FILE = 'stock-radar-morning-model-b-v1.json'
MORNING_B_FILE = 'model_b_forecast.json'
MORNING_C_FILE = 'model_c_forecast.json'
MORNING_A_FILE = 'reliable_index_forecast.json'
MORNING_A_RECEIPT_FILE = 'reliable_publication.json'
MORNING_PAYLOADS = frozenset({MORNING_B_FILE, MORNING_C_FILE, MORNING_A_FILE, MORNING_A_RECEIPT_FILE})
CLOSE_FILES = ('market_closes.json', 'market_closes_publication.json')


def verified_market_closes(raw, receipt):
    data = json.loads(raw)
    if (not isinstance(data, dict) or not isinstance(receipt, dict)
            or data.get('schema_version') != 'market_closes_v1' or not isinstance(data.get('markets'), dict)
            or receipt.get('schema_version') != 'market_closes_publication_v1'
            or not data.get('run_id') or receipt.get('run_id') != data['run_id']
            or not receipt.get('publication_checked_at')
            or not isinstance(receipt.get('payload_checksums'), dict)
            or receipt['payload_checksums'].get(CLOSE_FILES[0]) != hashlib.sha256(raw).hexdigest()):
        raise ValueError('market close publication verification mismatch')
    return data


def collectors_complete(outcomes):
    names = {'overseas_prices', 'market_indicators', 'fsc_context', 'derivative_statistics',
             'unofficial_numerics', 'market_history', 'cfd', 'sec'}
    return isinstance(outcomes, dict) and outcomes.keys() == names and all(v == 'success' for v in outcomes.values())


def source_checks_complete(checks, *, allow_retained_cfd=False):
    return (isinstance(checks, dict) and checks.keys() == {'overseas_prices', 'market_indicators', 'cfd', 'sec'}
            and all(value == 'verified' or (allow_retained_cfd and source == 'cfd'
                and value in ('partial', 'retained')) for source, value in checks.items()))


def _clock(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError('publication clock requires a timezone')
    return stamp


def verified_documents(read_bytes):
    receipt = json.loads(read_bytes('reliable_publication.json'))
    if (receipt.get('schema_version') != 'reliable_publication_v1' or receipt.get('status') != 'research_only'
            or receipt.get('replay') is not False or not receipt.get('run_id')):
        raise ValueError('invalid live publication receipt')
    issued = _clock(receipt['publication_checked_at'])
    for name in ('reliable_index_forecast.json', 'reliable_validation_report.json', 'reliable_model_card.json'):
        raw = read_bytes(name)
        if receipt['payload_checksums'][name] != hashlib.sha256(raw).hexdigest():
            raise ValueError('publication checksum mismatch')
        document = json.loads(raw)
        if document['run_id'] != receipt['run_id']:
            raise ValueError('publication run ID mismatch')
        if name == 'reliable_index_forecast.json':
            payload = document
    if payload.get('replay') is not False:
        raise ValueError('replay cannot complete a live publication')
    for row in payload['markets']:
        if not row.get('carried_forward'):
            ctx = row['context']
            if not _clock(ctx['prediction_cutoff']) <= issued < _clock(ctx['issuance_deadline']):
                raise ValueError('issuance outside the publication window')
    return payload, receipt


def calibrated(forecast):
    return (isinstance(forecast, dict) and forecast.get('status') in {'rejected', 'research_candidate'}
            and forecast.get('calibration_ready') is True
            and all(type(forecast.get(k)) in (int, float) and math.isfinite(forecast[k])
                    for k in ('expected_return', 'p_up'))
            and 0 <= forecast['p_up'] <= 1)


def live_model_a_records(payload, checked_at, markets):
    """The caller must verify the receipt. Carried rows keep their original issue identity."""
    records = []
    if payload.get('issuance_protocol') != PROTOCOL:
        return records
    for row in payload.get('markets', []):
        primary = row.get('forecast')
        if (row.get('market') not in markets or not calibrated(primary)
                or primary.get('fit_provenance') != 'live_captured' or not primary.get('fit_artifact_hash')):
            continue
        low, high = primary.get('range_low'), primary.get('range_high')
        if (not all(type(v) in (int, float) and math.isfinite(v) for v in (low, high))
                or not low <= primary['expected_return'] <= high):
            continue
        ctx = row['context']
        carried = row.get('carried_forward')
        issued = ctx.get('issued_at') if carried else checked_at
        run_id = row.get('source_run_id') if carried else payload['run_id']
        if (ctx.get('stage') not in {'morning', 'postclose'} or not run_id or not row.get('forecast_id')
                or primary.get('forecast_id') != row['forecast_id'] or primary.get('target_date') != ctx['target_date']):
            continue
        try:
            if not _clock(ctx['prediction_cutoff']) <= _clock(issued) < _clock(ctx['issuance_deadline']):
                continue
        except (KeyError, ValueError, TypeError):
            continue
        record = {'issuance_protocol': PROTOCOL, 'market': row['market'], 'target_date': ctx['target_date'],
                  'run_id': run_id, 'forecast_id': row['forecast_id'], 'publication_checked_at': issued,
                  'completion_basis': MODEL_A_BASIS}
        if ctx['stage'] == 'morning':
            record['operation_mode'] = 'morning'
        records.append(record)
    return records


def korean_model_a_records(payload, checked_at):
    return live_model_a_records(payload, checked_at, KR_MARKETS)


def morning_market_assessments(inputs, records, checked_at, outcomes):
    """Record the result for each eligible market separately from its original publication."""
    checked = _clock(checked_at)
    prepared = _clock(inputs['prepared_at']) if inputs.get('prepared_at') else None
    current = (inputs.get('status') == 'ready' and prepared and prepared <= checked and
               prepared.astimezone(ZoneInfo('Asia/Seoul')).date() == checked.astimezone(ZoneInfo('Asia/Seoul')).date())
    targets = {}
    if current:
        targets.update(inputs.get('us_targets') or {})
        targets.update({s['index_code']: s['target_date'] for s in inputs.get('kr_sessions', [])
                        if s.get('stage') == 'morning' and s.get('status') == 'ready'})
    completed = {(r['market'], r['target_date']): r for r in records
                 if r.get('operation_mode') == 'morning' and r.get('completion_basis') == MODEL_A_BASIS
                 and _clock(r['publication_checked_at']) <= checked}
    assessments = {}
    for market in sorted(KR_MARKETS | US_MARKETS):
        target = targets.get(market)
        outcome = outcomes['us' if market in US_MARKETS else 'kr']
        record = completed.get((market, target))
        entry = {'target_date': target}
        if record:
            issued = _clock(record['publication_checked_at'])
            entry.update(status='issued' if issued >= prepared and outcome == 'success' else 'reused',
                         forecast_id=record['forecast_id'], run_id=record['run_id'], issued_at=record['publication_checked_at'])
        elif outcome == 'failure':
            entry['status'] = 'failed'
        elif target and outcome == 'success':
            entry['status'] = 'evaluated_not_ready'
        else:
            entry['status'] = 'ineligible'
        assessments[market] = entry
    return assessments


def morning_model_a_complete(inputs, records, checked_at):
    if inputs.get('status') != 'ready':
        return False
    try:
        checked = _clock(checked_at)
        prepared = _clock(inputs['prepared_at'])
        local = ZoneInfo('Asia/Seoul')
        if prepared > checked or prepared.astimezone(local).date() != checked.astimezone(local).date():
            return False
    except (KeyError, TypeError, ValueError):
        return False
    sessions = inputs.get('kr_sessions') or []
    targets = {s['index_code']: s.get('target_date') for s in sessions
               if s.get('stage') == 'morning' and s.get('status') == 'ready'}
    if set(targets) != KR_MARKETS or not all(targets.values()) or len(set(targets.values())) != 1:
        return False
    return all(any(record.get('completion_basis') == MODEL_A_BASIS and record.get('operation_mode') == 'morning'
                   and record['market'] == market and record['target_date'] == target
                   and _clock(record['publication_checked_at']) <= _clock(checked_at)
                   for record in records) for market, target in targets.items())
