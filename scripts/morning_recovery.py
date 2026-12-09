#!/usr/bin/env python3
"""Choose the scheduled morning action from the committed operation and live Pages receipt."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import time
from datetime import UTC, datetime, time as clock_time
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from roboquant.research_publication import (
    MORNING_B_FILE, MORNING_B_SNAPSHOT_FILE, MORNING_PAYLOADS, MORNING_RECEIPT_FILE,
    collectors_complete, korean_model_a_records, morning_model_a_complete, source_checks_complete, verified_documents,
)

KST = ZoneInfo('Asia/Seoul')
MORNING_DEADLINE = clock_time(9)
STANDARD_BACKUP_SLOT = '07:45'
AUDIT_SLOT = '09:07'
AUDIT_SCHEDULE = '7 0 * * *'
BACKUP_SLOTS = {'38 22 * * *': '07:38', '45 22 * * *': STANDARD_BACKUP_SLOT, '7 23 * * *': '08:07',
                AUDIT_SCHEDULE: AUDIT_SLOT}
EXTERNAL_SLOTS = {'07:30', '07:36', '07:57', '08:17', AUDIT_SLOT}
SUPPLEMENTAL_COLLECTION_DEADLINE = clock_time(8, 35)
MAX_RECOVERY_ATTEMPTS = 2
STATUS = 'docs/data/automation_status.json'
BOT_EMAIL = '41898282+github-actions[bot]@users.noreply.github.com'
FINAL_SUBJECT = 'Publish verified forecast context and economic calendar observations.'


def git(*args):
    return subprocess.check_output(['git', *args], text=True).rstrip('\n')


def complete(status, day, repository):
    if not isinstance(status, dict) or (
        status.get('mode') != 'morning' or status.get('allowed') is not True
        or status.get('kst_date') != day
        or ('morning_models_complete' in status and status['morning_models_complete'] is not True)
    ):
        return False
    if 'morning_collectors' in status and (
        not collectors_complete(status['morning_collectors'])
        or ('morning_benchmark_check' in status and (status['morning_benchmark_check'] or {}).get('step') != 'success')
        or not source_checks_complete(status.get('morning_source_checks'), allow_retained_cfd=True)
    ):
        return False
    inputs = status.get('inputs') or {}
    outcomes = status.get('forecast_step_outcomes') or {}
    if not isinstance(inputs, dict) or inputs.get('status') != 'ready' or not isinstance(outcomes, dict):
        return False
    if not re.fullmatch(
        rf'https://github\.com/{re.escape(repository)}/actions/runs/[1-9][0-9]*',
        str(status.get('run_url', '')), re.IGNORECASE,
    ):
        return False
    try:
        checked = datetime.fromisoformat(status['checked_at'])
        prepared = datetime.fromisoformat(inputs['prepared_at'])
        if checked.utcoffset() is None or prepared.utcoffset() is None or prepared > checked:
            return False
        if any(stamp.astimezone(KST).date().isoformat() != day for stamp in (prepared, checked)):
            return False
    except (KeyError, TypeError, ValueError):
        return False
    return all(
        isinstance(inputs.get(market), bool)
        and outcomes.get(market) == ('success' if inputs[market] else 'skipped')
        for market in ('kr', 'us')
    )


def completed_revision(day, repository):
    # Restrict blob reads to today's actual status changes, including pre-trailer publications.
    fields = '%H%x09%ae%x09%s%x09%(trailers:key=Morning-Forecast-Date,valueonly,separator=%x2C)'
    changes = git('log', '--first-parent', f'--since={day}T00:00:00+09:00', f'--format={fields}',
                  'HEAD', '--', STATUS)
    for line in changes.splitlines():
        revision, author, subject, marker = line.split('\t', 3)
        if author == BOT_EMAIL and subject == FINAL_SUBJECT and marker in ('', day):
            try:
                status = json.loads(git('show', f'{revision}:{STATUS}'))
                if not complete(status, day, repository):
                    continue
                # Read exact bytes (including trailing newline) from the same committed tree.
                def read(name):
                    return subprocess.check_output(['git', 'show', f'{revision}:docs/data/{name}'], stderr=subprocess.DEVNULL)
                payload, receipt = verified_documents(read)
                records = korean_model_a_records(payload, receipt['publication_checked_at'])
                cpu = status.get('morning_cpu_models') or {}
                if (morning_model_a_complete(status['inputs'], records, status['checked_at'])
                        and cpu.get('B') == 'ready' and cpu.get('C') in ('ready', 'not_triggered')
                        and cpu.get('step') == 'success'
                        and all(cpu['payload_checksums'][name] == hashlib.sha256(read(name)).hexdigest()
                                for name in ('model_b_forecast.json', 'model_c_forecast.json'))):
                    return revision
            except (subprocess.CalledProcessError, KeyError, TypeError, ValueError, AttributeError):
                continue
    return None


def read_json(url, *, headers=None, missing_ok=False):
    request = Request(url, headers=headers or {})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=8) as response:
                payload = json.load(response)
            if not isinstance(payload, dict):
                raise ValueError('Expected a JSON object')
            return payload
        except HTTPError as exc:
            if missing_ok and exc.code == 404:
                return None
            if (exc.code not in (408, 429) and exc.code < 500) or attempt == 2:
                raise
        except (URLError, TimeoutError, ConnectionError, IncompleteRead):
            if attempt == 2:
                raise
        time.sleep(2 ** attempt)


def live_revision(pages_url):
    # Caches can retain the early release. Always request a fresh receipt.
    url = f'{pages_url.rstrip("/")}/market-release.json?check={time.time_ns()}'
    receipt = read_json(url, missing_ok=True)
    if receipt is None:
        return None
    revision = receipt.get('revision')
    if not isinstance(revision, str) or not re.fullmatch(r'[a-f0-9]{40}', revision):
        raise ValueError('Invalid live Pages revision')
    return revision


def verified_public_morning(day, repository, read, *, allow_previous=False):
    try:
        receipt = json.loads(read(MORNING_RECEIPT_FILE))
        receipt_day = local_clock(receipt['checked_at']).date().isoformat()
        if (type(receipt.get('schema_version')) is not int or receipt['schema_version'] != 1
                or receipt.get('complete') is not True or receipt.get('kst_date') != receipt_day
                or not (receipt_day == day or (allow_previous and receipt_day < day))
                or not re.fullmatch(rf'https://github\.com/{re.escape(repository)}/actions/runs/[1-9][0-9]*',
                                    receipt['run_url'], re.IGNORECASE)):
            return {}
        checksums = receipt['payload_checksums']
        if (set(checksums) != MORNING_PAYLOADS
                or any(not re.fullmatch(r'[a-f0-9]{64}', h) for h in checksums.values())):
            return {}
        snapshot = read(MORNING_B_SNAPSHOT_FILE)
        if 0 < len(snapshot) <= 64000 and checksums[MORNING_B_FILE] == hashlib.sha256(snapshot).hexdigest():
            return receipt
    except (ValueError, AttributeError, KeyError, TypeError):
        pass
    return {}


def ancestor(older, newer):
    result = subprocess.run(['git', 'merge-base', '--is-ancestor', older, newer], check=False)
    if result.returncode not in (0, 1):
        result.check_returncode()
    return result.returncode == 0


def decide(now, repository, get_live, *, morning_is_public=None):
    day = now.astimezone(KST).date().isoformat()
    forecast = completed_revision(day, repository)
    if not forecast:
        return {'action': 'run', 'revision': '', 'kst_date': day}
    tip = git('rev-parse', 'HEAD')
    live = get_live()
    reviewed = (STATUS, 'docs/data/reliable_publication.json', 'docs/data/reliable_index_forecast.json',
                'docs/data/reliable_validation_report.json', 'docs/data/reliable_model_card.json',
                'docs/data/model_b_forecast.json', 'docs/data/model_c_forecast.json')
    if live is not None and ancestor(forecast, live):
        result = {'action': 'skip', 'revision': '', 'kst_date': day, 'verified_revision': live}
        if git('diff', '--name-only', forecast, live, '--', *reviewed):
            result.update(reason='newer_live_release_replaced_morning_files', forecast_revision=forecast)
        elif morning_is_public is not None and not morning_is_public(day):
            return {'action': 'deploy', 'revision': live, 'kst_date': day, 'reason': 'live_morning_receipt_invalid'}
        return result
    # Later app or credit updates can be included. A replaced morning report cannot.
    changed = git('diff', '--name-only', forecast, tip, '--', *reviewed)
    candidate = forecast if changed else tip
    if live is None or ancestor(live, candidate):
        return {'action': 'deploy', 'revision': candidate, 'kst_date': day}
    raise RuntimeError('Live Pages revision diverges from the reviewed recovery revision')


def local_clock(stamp):
    parsed = datetime.fromisoformat(stamp)
    if parsed.utcoffset() is None:
        raise ValueError('Actions timestamps require a timezone')
    return parsed.astimezone(KST)


def attempt_jobs(api, run, attempt):
    return api(f"actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100")['jobs']


def daily_runs(api, workflow, now, *, event=None):
    local = now.astimezone(KST)
    start = datetime.combine(local.date(), clock_time.min, KST)
    params = {'branch': 'master', 'created': f'{start.isoformat()}..{local.isoformat(timespec="seconds")}',
              'per_page': 100}
    if event:
        params['event'] = event
    page = 1
    while True:
        query = urlencode({**params, 'page': page})
        runs = api(f'actions/workflows/{workflow}/runs?{query}')['workflow_runs']
        for run in runs:
            if (run['head_branch'] != 'master' or run['event'] not in ('schedule', 'workflow_dispatch')
                    or local_clock(run['created_at']).date() != local.date()
                    or (event and run['event'] != event)):
                continue
            yield run
        if len(runs) < params['per_page']:
            break
        page += 1


def assigned_market_job(jobs, name, day):
    """Skipped jobs can have a start timestamp without ever receiving a runner."""
    return next((job for job in jobs if job['name'] == name and job.get('runner_id')
                 and job.get('started_at') and job.get('conclusion') != 'skipped'
                 and local_clock(job['started_at']).date() == day), None)


def daily_market_attempts(api, workflow, now, *, backup=False, original=False):
    day = now.astimezone(KST).date()
    for run in daily_runs(api, workflow, now):
        # Credit reruns do not execute recovery again. Audits retain original primary start times.
        attempt = 1 if backup or original else run['run_attempt']
        jobs = attempt_jobs(api, run, attempt)
        name = 'recover_morning / market_data' if backup else 'market_data'
        yield run, attempt, jobs, assigned_market_job(jobs, name, day)


def collection_attempted(job):
    return any(step['name'] == 'Install market collectors' and step.get('conclusion') not in (None, 'skipped')
               for step in job.get('steps', ()))


def daily_market_jobs(api, workflow, now, *, backup=False, require_collection=True):
    for run, _, _, job in daily_market_attempts(api, workflow, now, backup=backup):
        if job and (not backup or not require_collection or collection_attempted(job)):
            yield run, job


def verified_market_release(jobs, local_day, *, morning_forecast=False):
    deployments = {'deploy_market / deploy', 'recover_morning / deploy_market / deploy', 'recover_morning / deploy / deploy'}
    if morning_forecast:
        deployments.add('deploy / deploy')
    return any(job['name'] in deployments
               and job.get('conclusion') == 'success'
               and job.get('completed_at') and local_clock(job['completed_at']).date() == local_day
               and any(step['name'] == 'Verify public market feeds and Android SQLite'
                       and step.get('conclusion') == 'success' for step in job.get('steps', ()))
               for job in jobs)


def primary_market_verified(api, run, attempt, jobs, day):
    # A rerun of failed jobs may omit a successful market job or retry just the deploy.
    if verified_market_release(jobs, day):
        return True
    original = jobs if attempt == 1 else None
    morning = run['event'] == 'schedule'
    if not morning:
        # Only morning dispatches run market_data; other manual modes reuse the final deploy job.
        if original is None:
            original = attempt_jobs(api, run, 1)
        morning = assigned_market_job(original, 'market_data', day) is not None
    if morning and verified_market_release(jobs, day, morning_forecast=True):
        return True
    for other in range(run['run_attempt'], 0, -1):
        if other != attempt:
            prior = original if other == 1 and original is not None else attempt_jobs(api, run, other)
            if verified_market_release(prior, day, morning_forecast=morning):
                return True
    return False


def supplemental_window_closed(now, slot):
    local = now.astimezone(KST).time()
    if slot in (STANDARD_BACKUP_SLOT, AUDIT_SLOT) and local >= MORNING_DEADLINE:
        return False  # These slots can still recover today's market data.
    return local >= SUPPLEMENTAL_COLLECTION_DEADLINE


def valid_external_request(expected_day, slot, today):
    return expected_day == today and slot in EXTERNAL_SLOTS


def backup_decision(now, repository, get_live, api, run_id, attempt, *, slot=STANDARD_BACKUP_SLOT,
                    morning_is_public=None):
    local = now.astimezone(KST)
    day = local.date().isoformat()
    result = {'action': 'skip', 'revision': '', 'kst_date': day}
    if attempt != '1':
        return {**result, 'reason': 'backup_attempt_already_consumed'}
    if local_clock(api(f'actions/runs/{run_id}')['created_at']).date().isoformat() != day:
        return {**result, 'reason': 'original_schedule_is_from_another_kst_date'}
    scheduled_time = clock_time.fromisoformat(slot)
    if local.time() < scheduled_time:
        return {**result, 'reason': f'before_{scheduled_time:%H%M}_kst'}
    published_run = None
    for run, number, jobs, job in daily_market_attempts(api, 'premarket-research-forecast.yml', now):
        if job:
            line = (f"Morning run {run['id']} · {run['event']} · market_data "
                    f"{local_clock(job['started_at']):%F %T} KST · {job['conclusion'] or job['status']} · "
                    f"workflow {run.get('conclusion') or run['status']}")
            print(line)
            if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
                with Path(summary).open('a') as stream:
                    stream.write(line + '\n\n')
            if run['status'] != 'completed':
                return {**result, 'reason': 'morning_run_active', 'related_run_id': str(run['id'])}
        if (published_run is None and local.time() >= MORNING_DEADLINE
                and primary_market_verified(api, run, number, jobs, local.date())):
            published_run = str(run['id'])
    decision = decide(now, repository, get_live, morning_is_public=morning_is_public)
    audit_market = slot == AUDIT_SLOT and local.time() >= scheduled_time
    if decision['action'] == 'deploy' or (decision['action'] == 'skip' and not audit_market):
        return decision
    if supplemental_window_closed(now, slot):
        return {**result, 'reason': 'supplemental_collection_window_closed'}
    recoveries = 0
    for run, _, jobs, job in daily_market_attempts(api, 'margin-credit.yml', now, backup=True):
        related = str(run['id'])
        if related == run_id:
            continue
        if published_run is None and local.time() >= MORNING_DEADLINE and verified_market_release(jobs, local.date()):
            published_run = related
        if not job or not collection_attempted(job):
            continue
        if run['status'] != 'completed':
            return {**result, 'reason': 'morning_run_active', 'related_run_id': related}
        if local_clock(job['started_at']).time() < MORNING_DEADLINE:
            recoveries += 1
    if published_run is not None:
        return {**result, 'reason': 'market_already_verified_after_forecast_deadline',
                'related_run_id': published_run}
    if audit_market and decision['action'] == 'skip':
        return {**result, 'action': 'run', 'reason': 'audit_market_verification_missing'}
    if local.time() < MORNING_DEADLINE and recoveries >= MAX_RECOVERY_ATTEMPTS:
        return {**result, 'reason': 'automatic_recovery_limit'}
    return decision


def audit_evidence(api, now, run_id):
    """Read original runner starts and same-day market verification independently of the forecast."""
    day = now.astimezone(KST).date()
    primary = []
    preopen_recoveries = 0
    failed_recovery = False
    verified = False
    failed = {'failure', 'timed_out', 'cancelled', 'startup_failure'}
    for run, number, jobs, market in daily_market_attempts(api, 'premarket-research-forecast.yml', now, original=True):
        if run['event'] == 'schedule':
            primary.append({**run, 'market_started_at': market['started_at'] if market else None})
        verified = verified or primary_market_verified(api, run, number, jobs, day)
    for run, _, jobs, market in daily_market_attempts(api, 'margin-credit.yml', now, backup=True):
        verified = verified or verified_market_release(jobs, day)
        if not market or str(run['id']) == run_id:
            continue
        if local_clock(market['started_at']).time() < MORNING_DEADLINE:
            preopen_recoveries += 1
            failed_recovery |= any(job['name'].startswith('recover_morning / ')
                                   and job.get('conclusion') in failed for job in jobs)
    return primary, preopen_recoveries, failed_recovery, verified


def audit_reason(day, receipt, action, operational, scheduled_runs, failed_recovery=False):
    if receipt.get('schema_version') == 1 and receipt.get('complete') is True and receipt.get('kst_date') == day:
        return 'published'
    if action == 'deploy':
        return 'pages_not_verified'
    if operational.get('mode') == 'morning' and operational.get('kst_date') == day:
        if operational.get('morning_models_complete') is True:
            return 'pages_not_verified'
        reason = operational.get('reason') or ''
        if reason.startswith('partial_forecast_failure:'):
            return 'runner_failed'
        if reason in ('korean_model_a_incomplete', 'korean_cpu_forecasts_incomplete'):
            return 'models_not_ready'
    if failed_recovery:
        return 'runner_failed'
    if not scheduled_runs:
        return 'primary_schedule_missing'
    early_triggers = [run for run in scheduled_runs if local_clock(run['created_at']).time() < MORNING_DEADLINE]
    if not early_triggers:
        return 'primary_trigger_after_forecast_deadline'
    if all(run.get('market_started_at') and local_clock(run['market_started_at']).time() >= MORNING_DEADLINE
           for run in early_triggers):
        return 'primary_runner_after_forecast_deadline'
    if any(run.get('conclusion') in ('failure', 'timed_out', 'cancelled', 'startup_failure') for run in early_triggers):
        return 'runner_failed'
    return 'forecast_deadline_passed'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pages-url', help='Override the Pages site URL from the repository API')
    parser.add_argument('--backup-check', action='store_true', help='Check the scheduled recovery slot and prior runner jobs')
    parser.add_argument('--audit', action='store_true', help='Report whether today’s forecast is publicly available')
    args = parser.parse_args()
    repository = os.environ['GITHUB_REPOSITORY']

    def pages_url():
        pages_url = args.pages_url
        if not pages_url:
            site = read_json(
                f'https://api.github.com/repos/{repository}/pages',
                headers={'Authorization': f'Bearer {os.environ["GH_TOKEN"]}'},
            )
            pages_url = site['html_url']
        return pages_url.rstrip('/')

    def get_live():
        return live_revision(pages_url())

    def public_morning(day, *, allow_previous=False):
        base = pages_url()

        def read(name):
            request = Request(f'{base}/data/{name}?check={time.time_ns()}', headers={'Cache-Control': 'no-cache'})
            try:
                with urlopen(request, timeout=8) as response:
                    return response.read(64001)
            except HTTPError as error:
                if error.code == 404:
                    return b''
                raise

        return verified_public_morning(day, repository, read, allow_previous=allow_previous)

    def api(path):
        return read_json(f'https://api.github.com/repos/{repository}/{path}',
                         headers={'Authorization': f'Bearer {os.environ["GH_TOKEN"]}'})

    now = datetime.now(UTC)
    trigger = os.environ.get('MORNING_TRIGGER', 'manual')
    schedule = os.environ.get('RECOVERY_SCHEDULE')
    external_date = os.environ.get('RECOVERY_DATE', '')
    external_slot = os.environ.get('RECOVERY_SLOT', '')
    external = bool(external_date or external_slot)
    slot = external_slot or BACKUP_SLOTS.get(schedule, STANDARD_BACKUP_SLOT)
    verify_live = public_morning if external or slot == AUDIT_SLOT else None
    run_id = os.environ.get('GITHUB_RUN_ID', '')
    attempt = os.environ.get('GITHUB_RUN_ATTEMPT', '1')
    day = now.astimezone(KST).date().isoformat()
    if args.audit:
        scheduled_audit = (
            not external and os.environ.get('GITHUB_EVENT_NAME') == 'schedule'
            and schedule == AUDIT_SCHEDULE
        )
        external_audit = valid_external_request(external_date, external_slot, day) and slot == AUDIT_SLOT
        if (not (scheduled_audit or external_audit) or not run_id
                or now.astimezone(KST).time() < clock_time.fromisoformat(AUDIT_SLOT)
                or local_clock(api(f'actions/runs/{run_id}')['created_at']).date().isoformat() != day):
            raise SystemExit('Invalid or stale morning recovery audit')
        receipt = public_morning(day, allow_previous=True)
        operational = json.loads(Path(STATUS).read_text())
        primary, preopen_recoveries, failed_recovery, verified = audit_evidence(api, now, run_id)
        market = os.environ.get('MARKET_RECOVERY_RESULT') or 'skipped'
        reason = audit_reason(day, receipt, os.environ.get('RECOVERY_ACTION'), operational, primary, failed_recovery)
        verified |= os.environ.get('RECOVERY_REASON') == 'market_already_verified_after_forecast_deadline'
        lines = [f'{day} KST · morning forecast {reason} · last verified public forecast '
                 f"{receipt.get('kst_date') or 'unavailable'}",
                 f"Market data · market deployment {'verified' if verified else 'unverified'} · recovery job {market}",
                 f'Primary schedule {day} 07:30 KST · {len(primary)} schedule record(s) · '
                 f'pre-open recovery runner starts {preopen_recoveries}']
        for run in sorted(primary, key=lambda item: item['created_at']):
            started = run['market_started_at']
            runner_clock = local_clock(started).strftime('%F %T KST') if started else 'no assigned runner recorded'
            lines.append(f"Run {run['id']} · created {local_clock(run['created_at']):%F %T} KST · "
                         f"market_data started {runner_clock}")
        report = '\n\n'.join(lines)
        if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
            with Path(summary).open('a') as stream:
                stream.write(report + '\n')
        print(report)
        if reason != 'published' or not verified:
            raise SystemExit(1)
        return
    if external and not valid_external_request(external_date, external_slot, day):
        result = {'action': 'skip', 'revision': '', 'kst_date': day, 'reason': 'invalid_or_stale_external_request'}
    elif args.backup_check:
        result = backup_decision(now, repository, get_live, api, run_id, attempt, slot=slot, morning_is_public=verify_live)
    elif run_id and (
            (trigger == 'backup' and attempt != '1')
            or local_clock(api(f'actions/runs/{run_id}')['created_at']).date().isoformat() != day):
        result = {'action': 'skip', 'revision': '', 'kst_date': day, 'reason': 'stale_schedule_or_backup_rerun'}
    elif trigger == 'backup' and os.environ.get('AUDIT_MARKET_ONLY') == 'true':
        # The caller retains the publication lock while this job collects the missing market data.
        due = slot == AUDIT_SLOT and now.astimezone(KST).time() >= clock_time.fromisoformat(AUDIT_SLOT)
        result = {'action': 'run' if due else 'skip', 'revision': '', 'kst_date': day,
                  'reason': 'audit_market_verification_missing' if due else 'outside_audit_slot'}
    else:
        result = decide(now, repository, get_live, morning_is_public=verify_live)
    if trigger == 'backup' and result['action'] == 'run' and supplemental_window_closed(datetime.now(UTC), slot):
        result.update(action='skip', reason='supplemental_collection_window_closed')
    window_closed = now.astimezone(KST).time() >= MORNING_DEADLINE
    result['forecast_window'] = 'closed' if window_closed else 'open'
    market_only = window_closed and result['action'] == 'run'
    if market_only and not args.backup_check:
        print('::warning::The 09:00 KST morning forecast deadline has passed. Updating market data only.')
    print(json.dumps(result))
    if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
        reasons = {
            'run': 'No completed morning publication was found for this KST date.',
            'skip': f"The live Pages revision `{result.get('verified_revision', '')}` includes the completed morning publication.",
            'deploy': f"Publish the reviewed master revision `{result['revision']}` to Pages.",
        }
        with Path(summary).open('a') as stream:
            stream.write(f"Morning recovery · {result['kst_date']} KST · {trigger} · **{result['action']}**\n\n")
            reason = result.get('reason')
            if reason == 'market_already_verified_after_forecast_deadline':
                reason = '장전 마감이 지났고 본 실행에서 공개 시장 지표와 SQLite를 이미 검증했습니다.'
            stream.write((reason or reasons[result['action']]) + '\n\n')
            if market_only:
                stream.write('09:00 KST 장전 마감 이후 시작되어 시장 지표만 갱신합니다.\n\n')
            if result.get('forecast_revision'):
                stream.write(f"Morning revision `{result['forecast_revision']}`, current live revision "
                             f"`{result['verified_revision']}`\n\n")
            if related := result.get('related_run_id'):
                stream.write(f"Actions run {related}\n\n")
            scheduled_slot = slot if trigger.startswith('backup') else '07:30'
            stream.write(f"예약 시각 {result['kst_date']} {scheduled_slot} KST · 트리거 {trigger} · "
                         f"러너 확인 {datetime.now(KST):%Y-%m-%d %H:%M:%S} KST\n")
            if started := os.environ.get('JOB_STARTED_AT'):
                stamp = datetime.fromisoformat(started).astimezone(KST)
                stream.write(f"시장 지표 작업 시작 {stamp:%Y-%m-%d %H:%M:%S} KST\n")
    if output := os.environ.get('GITHUB_OUTPUT'):
        with Path(output).open('a') as stream:
            for key, value in result.items():
                stream.write(f'{key}={value}\n')


if __name__ == '__main__':
    main()
