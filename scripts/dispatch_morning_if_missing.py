#!/usr/bin/env python3
"""Dispatch the existing hosted workflow if the morning market job has not started."""
from __future__ import annotations

import argparse
import json
import subprocess
from datetime import UTC, datetime, time

from scripts.morning_recovery import KST, daily_market_jobs, local_clock

WORKFLOW = 'premarket-research-forecast.yml'


def dispatch_due(now, api):
    if not time(7, 35) <= now.astimezone(KST).time() < time(7, 45):
        return False
    for run, job in daily_market_jobs(api, WORKFLOW, now):
        if time(7, 30) <= local_clock(job['started_at']).time() and (
            run['status'] != 'completed' or run.get('conclusion') == 'success'
        ):
            return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True)
    args = parser.parse_args()

    def api(path):
        return json.loads(subprocess.check_output(['gh', 'api', f'repos/{args.repo}/{path}'], timeout=20))

    if not dispatch_due(datetime.now(UTC), api):
        print('Morning dispatch not due.')
        return
    subprocess.run(['gh', 'workflow', 'run', WORKFLOW, '--repo', args.repo, '--ref', 'master',
                    '-f', 'mode=morning'], check=True, timeout=20)
    print('Dispatched the morning forecast on GitHub Actions.')


if __name__ == '__main__':
    main()
