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
from datetime import UTC, datetime
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from roboquant.research_publication import korean_model_a_records, morning_model_a_complete, verified_documents

KST = ZoneInfo('Asia/Seoul')
STATUS = 'docs/data/automation_status.json'
BOT_EMAIL = '41898282+github-actions[bot]@users.noreply.github.com'
FINAL_SUBJECT = 'Publish verified forecast context and economic calendar observations.'


def git(*args):
    return subprocess.check_output(['git', *args], text=True).rstrip('\n')


def complete(status, day, repository):
    if not isinstance(status, dict) or (
        status.get('mode') != 'morning' or status.get('allowed') is not True
        or status.get('kst_date') != day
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
            status = json.loads(git('show', f'{revision}:{STATUS}'))
            if not complete(status, day, repository):
                continue
            try:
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


def ancestor(older, newer):
    result = subprocess.run(['git', 'merge-base', '--is-ancestor', older, newer], check=False)
    if result.returncode not in (0, 1):
        result.check_returncode()
    return result.returncode == 0


def decide(now, repository, get_live):
    day = now.astimezone(KST).date().isoformat()
    forecast = completed_revision(day, repository)
    if not forecast:
        return {'action': 'run', 'revision': '', 'kst_date': day}
    tip = git('rev-parse', 'HEAD')
    live = get_live()
    if live is not None and ancestor(forecast, live):
        return {'action': 'skip', 'revision': '', 'kst_date': day, 'verified_revision': live}
    if live is None or ancestor(live, tip):
        return {'action': 'deploy', 'revision': tip, 'kst_date': day}
    raise RuntimeError('Live Pages revision diverges from the checked-out master')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pages-url', help='Override the Pages site URL from the repository API')
    args = parser.parse_args()
    repository = os.environ['GITHUB_REPOSITORY']

    def get_live():
        pages_url = args.pages_url
        if not pages_url:
            site = read_json(
                f'https://api.github.com/repos/{repository}/pages',
                headers={'Authorization': f'Bearer {os.environ["GH_TOKEN"]}'},
            )
            pages_url = site['html_url']
        return live_revision(pages_url)

    result = decide(datetime.now(UTC), repository, get_live)
    print(json.dumps(result))
    if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
        trigger = os.environ.get('MORNING_TRIGGER', 'manual')
        reasons = {
            'run': 'No completed morning publication was found for this KST date.',
            'skip': f"The live Pages revision `{result.get('verified_revision', '')}` includes the completed morning publication.",
            'deploy': f"Publish the reviewed master revision `{result['revision']}` to Pages.",
        }
        with Path(summary).open('a') as stream:
            stream.write(f"Morning recovery · {result['kst_date']} KST · {trigger} · **{result['action']}**\n\n")
            stream.write(reasons[result['action']] + '\n\n')
            stream.write(f"예약 시각 {result['kst_date']} 07:30 KST · 트리거 {trigger} · "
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
