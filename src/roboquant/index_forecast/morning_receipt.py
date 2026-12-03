"""Durable receipt for the Korean morning evaluation and its exact reviewed Model B bytes."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from roboquant.research_publication import (
    korean_model_a_records,
    morning_model_a_complete,
    verified_documents,
)

RECEIPT_FILE = 'stock-radar-morning-v1.json'
SNAPSHOT_FILE = 'stock-radar-morning-model-b-v1.json'
B_FILE = 'model_b_forecast.json'
C_FILE = 'model_c_forecast.json'
A_FILE = 'reliable_index_forecast.json'
A_RECEIPT = 'reliable_publication.json'
NAMES = {B_FILE, C_FILE, A_FILE, A_RECEIPT}
KST = ZoneInfo('Asia/Seoul')
RUN_URL = re.compile(r'https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[1-9][0-9]*')
EMPTY = dict(schema_version=1, kst_date=None, checked_at=None, run_url=None, complete=False, payload_checksums={})


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _dated(day, checked, run_url):
    try:
        clock = datetime.fromisoformat(checked)
        return (clock.utcoffset() is not None and clock.astimezone(KST).date() == date.fromisoformat(day)
                and day == date.fromisoformat(day).isoformat() and bool(RUN_URL.fullmatch(run_url)))
    except (TypeError, ValueError):
        return False


def _read_receipt(root):
    path = root / RECEIPT_FILE
    if path.is_file() and not path.is_symlink() and path.stat().st_size <= 4096:
        try:
            receipt = json.loads(path.read_bytes())
            if (isinstance(receipt, dict) and set(receipt) == EMPTY.keys()
                    and type(receipt['schema_version']) is int and receipt['schema_version'] == 1
                    and type(receipt['complete']) is bool and (receipt == EMPTY or
                        _dated(receipt['kst_date'], receipt['checked_at'], receipt['run_url']))):
                hashes = receipt['payload_checksums']
                if isinstance(hashes, dict) and (hashes == {} if not receipt['complete'] else
                        set(hashes) == NAMES and all(re.fullmatch(r'[0-9a-f]{64}', h) for h in hashes.values())):
                    return receipt
        except (ValueError, TypeError):
            pass
    return None


def _snapshot_matches(root, receipt):
    snapshot = root / SNAPSHOT_FILE
    return (snapshot.is_file() and not snapshot.is_symlink() and snapshot.stat().st_size <= 64000 and
            _digest(snapshot.read_bytes()) == receipt['payload_checksums'][B_FILE])


def morning_receipt_paths(directory):
    """The postclose source slots can rotate without invalidating the archived morning B."""
    root = Path(directory)
    receipt = _read_receipt(root)
    if not receipt:
        return []
    if not receipt['complete']:
        return [root / RECEIPT_FILE]
    if _snapshot_matches(root, receipt):
        return [root / RECEIPT_FILE, root / SNAPSHOT_FILE]
    return []


def _reviewed_bytes(directory, status):
    from roboquant.index_forecast.automation_state import _contains_rows
    from roboquant.index_forecast.bc_publication import (
        daily_cpu_review_complete,
        morning_cpu_evaluation,
    )
    from roboquant.index_forecast.reliable_inputs import resolve_forecast_context

    inputs, cpu = status['inputs'], status['morning_cpu_models']
    checked = status['checked_at']
    kr = inputs['kr']
    if (status.get('morning_models_complete') is not True or status.get('morning_model_a_complete') is not True
            or type(kr) is not bool or status['forecast_step_outcomes']['kr'] != ('success' if kr else 'skipped')
            or cpu.get('daily_review_complete') is not True or cpu.get('operation') not in {'published', 'already_published'}
            or not daily_cpu_review_complete(cpu['daily_review'], inputs)):
        return None
    review = cpu['daily_review']
    context = resolve_forecast_context(review['asof_date'], now=inputs['prepared_at'], target_date=review['target_date'],
                                       issuance_protocol='after_close_daily_v1', operation_mode='morning')
    if context['status'] != 'ready':
        return None
    actual = morning_cpu_evaluation(directory, inputs, checked, cpu['step'], cpu['operation'])
    if (actual['B'] != 'ready' or actual['C'] not in {'ready', 'not_triggered'}
            or any(actual[key] != cpu[key] for key in ('B', 'C', 'payload_checksums'))):
        return None

    # Hash the same bytes passed to A's receipt verifier and archived for B.
    files = {}
    def read(name):
        if name not in files:
            files[name] = (directory / name).read_bytes()
        return files[name]
    payload, publication = verified_documents(read)
    records = korean_model_a_records(payload, publication['publication_checked_at'])
    if (datetime.fromisoformat(publication['publication_checked_at']) > datetime.fromisoformat(checked)
            or not morning_model_a_complete(inputs, records, checked)):
        return None
    for record in records:
        reviewed = status['morning_model_a_markets'][record['market']]
        if (reviewed.get('status') not in {'issued', 'reused'} or reviewed.get('forecast_id') != record['forecast_id']
                or reviewed.get('run_id') != record['run_id'] or reviewed.get('target_date') != record['target_date']
                or reviewed.get('issued_at') != record['publication_checked_at']):
            return None
    if any(row['context'].get('asof_date') != review['asof_date'] for row in payload['markets']
           if row.get('market') in {'KOSPI', 'KOSDAQ'}):
        return None
    for name in (B_FILE, C_FILE):
        raw = read(name)
        if _digest(raw) != actual['payload_checksums'][name] or _contains_rows(json.loads(raw)):
            return None
    return {name: files[name] for name in NAMES}


@contextmanager
def _writer_lock(root):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _replace(path, raw):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_morning_receipt(directory, status):
    """Return the published/preserved receipt, or None for a non-morning or unattributed run."""
    if (status.get('mode') != 'morning' or status.get('allowed') is not True
            or not _dated(status.get('kst_date'), status.get('checked_at'), status.get('run_url'))):
        return None
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    with _writer_lock(root):
        previous = _read_receipt(root)
        day = status['kst_date']
        if previous and previous['kst_date']:
            if previous['kst_date'] > day:
                return previous
            if previous['kst_date'] == day and previous['complete'] and _snapshot_matches(root, previous):
                return previous
        try:
            files = _reviewed_bytes(root, status)
        except (ValueError, OSError, TypeError, KeyError, AttributeError):
            files = None
        receipt = {**EMPTY, **{key: status[key] for key in ('kst_date', 'checked_at', 'run_url')},
                   'complete': files is not None, 'payload_checksums': {k: _digest(v) for k, v in (files or {}).items()}}
        if files:
            _replace(root / SNAPSHOT_FILE, files[B_FILE])
        # The receipt is the final marker. The workflow stages both reviewed files in one Git commit.
        _replace(root / RECEIPT_FILE, (json.dumps(receipt, sort_keys=True, indent=2) + '\n').encode())
        return receipt
