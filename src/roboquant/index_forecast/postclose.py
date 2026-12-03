"""Separate after-close research issuance clocks and completion identities."""
from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd

from roboquant.index_forecast.automation_state import morning_anchor
from roboquant.research_publication import (
    KR_MARKETS, US_MARKETS, MODEL_A_BASIS, calibrated, live_model_a_records, verified_documents,
)

PROTOCOL = 'after_close_daily_v1'
LEGACY_PROTOCOL = 'premarket_v1'


def historical_cutoff(close, calendar_name='XKRX') -> pd.Timestamp:
    """First scheduled KST weekday18:00 after this verified exchange close."""
    stamp = pd.Timestamp(close).tz_convert('Asia/Seoul')
    from datetime import timedelta
    candidate = stamp.to_pydatetime().replace(hour=18, minute=0, second=0, microsecond=0)
    if candidate < stamp:
        candidate += timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return pd.Timestamp(candidate).tz_convert('UTC')


def morning_cutoff(close) -> pd.Timestamp:
    """First scheduled daily 07:30 KST after the completed market close."""
    from datetime import timedelta
    stamp = pd.Timestamp(close)
    if pd.isna(stamp) or stamp.tzinfo is None:
        raise ValueError('completed close must have an explicit timezone')
    local = stamp.tz_convert('Asia/Seoul')
    candidate = morning_anchor(local.to_pydatetime())
    if candidate < local:
        candidate += timedelta(days=1)
    return pd.Timestamp(candidate).tz_convert('UTC')


def morning_window_allowed(close, cutoff) -> bool:
    stamp = pd.Timestamp(cutoff)
    if pd.isna(stamp) or stamp.tzinfo is None:
        return False
    local = stamp.tz_convert('Asia/Seoul')
    return local >= morning_anchor(local) and stamp >= morning_cutoff(close)


def morning_fit_capture_allowed(close, cutoff, deadline) -> bool:
    """Capture on the scheduled refit anchor while its next exchange session is still unopened."""
    return morning_window_allowed(close, cutoff) and pd.Timestamp(cutoff) < pd.Timestamp(deadline)


def pending_markets(targets, completed, *, operation_mode=None):
    keys = {(row.get('issuance_protocol'), row.get('market'), row.get('target_date')) for row in completed
            if (operation_mode is None or row.get('operation_mode') == operation_mode)
            and (row.get('completion_basis') == MODEL_A_BASIS
                 or operation_mode is None and row.get('market') not in KR_MARKETS)}
    return [market for market, target in targets.items() if (PROTOCOL, market, target) not in keys]


def pending_morning_contexts(contexts, previous, markets):
    """Guard direct live runners as well as the workflow's market selection."""
    targets = {market: ctx['target_date'] for market, ctx in contexts.items() if ctx.get('status') == 'ready'}
    records = live_model_a_records(previous, previous.get('issued_at'), markets)
    pending = pending_markets(targets, records, operation_mode='morning')
    return {market: ctx for market, ctx in contexts.items() if market not in targets or market in pending}


def model_directory(output, protocol):
    from pathlib import Path
    return Path(output) / ('fit_models_postclose' if protocol == PROTOCOL else 'fit_models')


def reference_context(reference, context, close):
    """Recomputed retrospective output remains visibly distinct from a live fit."""
    expected = reference.get('expected_return')
    return {**reference, 'role': 'retrospective_reference_not_live_model', 'production_weight': 0.,
            'asof_date': context['asof_date'], 'target_date': context['target_date'],
            'prediction_cutoff': context['prediction_cutoff'], 'latest_close': close,
            'expected_index': close * (1 + expected) if expected is not None else None}


def verified_completion_records(directory):
    """Only verified live receipts complete a market+target; research gates stay distinct."""
    from pathlib import Path
    records = []
    for root in (Path(directory), Path(directory) / 'us'):
        payload = verified_latest(root)
        if payload.get('issuance_protocol') != PROTOCOL:
            continue
        if root == Path(directory):
            records.extend(live_model_a_records(payload, payload['issued_at'], KR_MARKETS))
            continue
        records.extend(live_model_a_records(payload, payload['issued_at'], US_MARKETS))
        for row in payload.get('markets', []):
            if row.get('context', {}).get('stage') == 'morning':
                continue
            if row.get('carried_forward') or row.get('market') not in {'US_SPX', 'US_NASDAQ'}:
                continue
            if not any(calibrated(row.get(key)) for key in ('forecast', 'incumbent_reference')):
                continue
            record = {'issuance_protocol': PROTOCOL, 'market': row['market'],
                'target_date': row['context']['target_date'], 'run_id': payload['run_id'],
                'forecast_id': row['forecast_id'], 'publication_checked_at': payload['issued_at']}
            if not any(item['market'] == row['market'] for item in records):
                records.append(record)
    return records


def prepared_config(args, config):
    """Revalidate immutable source/bytes before accepting a supplied CLI manifest."""
    import json
    from pathlib import Path
    from roboquant.index_forecast.automation_state import restore_inputs, source_fingerprint
    protocol = getattr(args, 'issuance_protocol', None) or config.get('issuance_protocol', LEGACY_PROTOCOL)
    config['issuance_protocol'] = protocol
    if getattr(args, 'markets', None):
        config['markets'] = args.markets.split(',')
    if args.prepared_manifest:
        directory = Path(args.prepared_manifest).parent
        restored = restore_inputs(directory, now=datetime.now(UTC), code_hash=source_fingerprint(), issuance_protocol=protocol)
        if restored['status'] != 'ready':
            raise ValueError('prepared input verification failed: ' + restored.get('reason', 'unknown'))
        for argument, name in (('sqlite', 'sqlite'), ('us_observations', 'us_csv')):
            supplied = getattr(args, argument, None)
            if supplied and Path(supplied).resolve() != restored['paths'][name].resolve():
                raise ValueError('CLI input differs from frozen preparation: ' + name)
        import hashlib
        economic = getattr(args, 'economic_sqlite', None)
        if economic and hashlib.sha256(Path(economic).read_bytes()).hexdigest() != restored['manifest']['files']['economic_sqlite']['sha256']:
            raise ValueError('prepared economic runtime hash mismatch')
        models = getattr(args, 'fit_state_dir', None)
        if models:
            name = 'fit_models_us' if not hasattr(args, 'sqlite') else 'fit_models_kr'
            expected = json.loads(restored['paths'][name].read_text())['files']
            actual = {p.relative_to(models).as_posix(): json.loads(p.read_text()) for p in Path(models).glob('*/*.json')}
            if actual != expected:
                raise ValueError('prepared model runtime differs from frozen bundle')
        manifest = restored['manifest']
        config['prepared_inputs'] = {key: manifest[key] for key in ('manifest_hash', 'prepared_at', 'kst_date', 'code_hash')}
        config.pop('operation_mode', None)
        if 'operation_mode' in manifest:
            config['operation_mode'] = manifest['operation_mode']
            config['prepared_inputs']['operation_mode'] = manifest['operation_mode']
        if protocol == PROTOCOL:
            # Unpinned local files cannot enrich an immutable prepared snapshot.
            for option in ('news_context', 'participant_sqlite', 'participant_bridge', 'position_evidence'):
                if getattr(args, option, None):
                    raise ValueError('postclose prepared run cannot use unfrozen external source: ' + option)
            config.update(event_context={}, international_news={}, participant_impact={})
            config['market_closes'] = verify_market_closes(restored['paths']['market_closes'], restored['paths']['market_closes_receipt'])
    return config


def carry_verified_markets(run, previous):
    """Retain already published cards without issuing them again on a partial retry."""
    from copy import deepcopy
    if previous.get('status') != 'research_only' or previous.get('issuance_protocol') != PROTOCOL:
        return run
    present = {row['market'] for row in run['markets']}
    for row in previous.get('markets', []):
        if row['market'] not in present:
            carried = deepcopy(row)
            carried.update(carried_forward=True, source_run_id=row.get('source_run_id', previous['run_id']))
            run['markets'].append(carried)
    return run


def verified_latest(directory):
    from pathlib import Path
    from roboquant.index_forecast.reliable_pipeline import _resolved_run
    try:
        payload, receipt = verified_documents(lambda name: (Path(directory) / name).read_bytes())
        return _resolved_run(payload, receipt)
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        return {}


def verify_market_closes(payload_path, receipt_path=None):
    import hashlib
    import json
    from pathlib import Path
    path = Path(payload_path)
    try:
        raw = path.read_bytes()
        data = json.loads(raw)
        receipt = json.loads(Path(receipt_path or path.with_name('market_closes_publication.json')).read_text())
        if (data.get('schema_version') != 'market_closes_v1' or not isinstance(data.get('markets'), dict)
            or receipt.get('schema_version') != 'market_closes_publication_v1'
            or receipt.get('run_id') != data.get('run_id') or not receipt.get('publication_checked_at')
            or receipt.get('payload_checksums', {}).get('market_closes.json') != hashlib.sha256(raw).hexdigest()):
            raise ValueError('market close publication verification mismatch')
        return data
    except (OSError, ValueError, TypeError) as error:
        raise ValueError('market close publication verification failed') from error
