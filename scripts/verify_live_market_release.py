#!/usr/bin/env python3
"""Compare the public Pages resources used by the website and Android to the staged release."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from roboquant.research_publication import CLOSE_FILES, collectors_complete, source_checks_complete, verified_market_closes

MORNING_RECEIPT = 'data/stock-radar-morning-v1.json'
MORNING_B = 'data/stock-radar-morning-model-b-v1.json'
CORE = ('market-release.json', 'data/market-indicator-catalog.json',
        'data/market-indicators-v1.manifest.json', 'data/market-indicators-v1.sqlite')
FORECAST = ('data/reliable_index_forecast.json', 'data/reliable_publication.json',
            'data/us/reliable_index_forecast.json', 'data/us/reliable_publication.json',
            'data/benchmark_forecasts.json', 'data/model_b_forecast.json', 'data/model_c_forecast.json', 'data/stock-radar-forecasts-v1.json')
KST = ZoneInfo('Asia/Seoul')


def verify_live(site, read, *, phase, scheduled=False):
    close_paths = [f'data/{name}' for name in CLOSE_FILES]
    closes = verified_market_closes((site / close_paths[0]).read_bytes(), json.loads((site / close_paths[1]).read_bytes()))
    names = [*CORE, *close_paths, MORNING_RECEIPT]
    receipt = json.loads((site / MORNING_RECEIPT).read_bytes())
    if receipt.get('schema_version') != 1 or type(receipt.get('complete')) is not bool:
        raise ValueError('Invalid Android morning receipt')
    if receipt['complete']:
        archived = (site / MORNING_B).read_bytes()
        if hashlib.sha256(archived).hexdigest() != receipt['payload_checksums'].get('model_b_forecast.json'):
            raise ValueError('Android morning B checksum mismatch')
        names.append(MORNING_B)
    status = json.loads((site / 'data/automation_status.json').read_bytes())
    morning = phase == 'forecast' and status.get('mode') == 'morning'
    if phase == 'forecast':
        names.append('data/automation_status.json')
        if morning:
            names.extend(FORECAST)

    def compare(name):
        expected = (site / name).read_bytes()
        if read(name, len(expected)) != expected:
            raise ValueError(f'Pages does not serve the staged {name}')

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(compare, names))
    result = json.loads((site / 'market-release.json').read_bytes())
    result['sqlite_sha256'] = json.loads((site / CORE[2]).read_bytes())['sha256']
    result['market_closes'] = {
        market: {'session_date': row.get('session_date'), 'status': row.get('status')}
        for market, row in closes['markets'].items()
    }
    if scheduled and phase == 'forecast':
        today = datetime.now(KST).date().isoformat()
        if (status.get('morning_benchmark_check') or {}).get('step') != 'success':
            raise ValueError(f'Benchmark evaluation step did not complete for {today}')
        if not collectors_complete(status.get('morning_collectors')):
            raise ValueError(f'Incomplete morning collection steps for {today}')
        if (not morning or status.get('kst_date') != today or status.get('morning_models_complete') is not True
                or receipt['complete'] is not True or receipt.get('kst_date') != today):
            raise ValueError(f'Incomplete scheduled morning evaluation for {today}')
    if morning:
        result.update(kst_date=status['kst_date'], A=status.get('morning_model_a_complete'),
                      B=status['morning_cpu_models']['B'], C=status['morning_cpu_models']['C'],
                      market_A=status.get('morning_model_a_markets'), benchmarks=status.get('morning_benchmark_check'),
                      collectors=status.get('morning_collectors'), source_checks=status.get('morning_source_checks'),
                      reported_sources_verified=source_checks_complete(status.get('morning_source_checks')),
                      run_url=status.get('run_url'))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', type=Path, default=Path('_site'))
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--phase', required=True)
    parser.add_argument('--scheduled', action='store_true')
    args = parser.parse_args()

    def read(name, size):
        request = Request(f'{args.base_url.rstrip("/")}/{name}?verify={uuid4().hex}',
                          headers={'Cache-Control': 'no-cache'})
        with urlopen(request, timeout=5) as response:
            return response.read(size + 1)

    for attempt in range(6):
        try:
            result = verify_live(args.site, read, phase=args.phase, scheduled=args.scheduled)
        except (OSError, HTTPException, ValueError) as error:
            if attempt == 5:
                raise
            print(f'Waiting for published release ({attempt + 1}/6): {error}', flush=True)
            time.sleep(3)
        else:
            if result.get('reported_sources_verified') is False:
                print('::warning::Some providers returned partial or retained observations. Check the source receipts.')
            print(json.dumps({**result, 'verified_at': datetime.now(KST).isoformat()}, ensure_ascii=False))
            return


if __name__ == '__main__':
    main()
