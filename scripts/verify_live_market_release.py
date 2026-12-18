#!/usr/bin/env python3
"""Compare the public Pages resources used by the website and Android to the staged release."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'src')]
from roboquant.research_publication import (
    CLOSE_FILES,
    collectors_complete,
    source_checks_complete,
    verified_market_closes,
)
from scripts.export_market_indicator_catalog import number, valid_date, validate_output

MORNING_RECEIPT = 'data/stock-radar-morning-v1.json'
MORNING_B = 'data/stock-radar-morning-model-b-v1.json'
CORE = ('market-release.json', 'data/market-indicator-catalog.json',
        'data/market-indicators-v1.manifest.json', 'data/market-indicators-v1.sqlite',
        'data/overseas-market-prices.json', 'data/margin_credit_chart.json')
FORECAST = ('data/reliable_index_forecast.json', 'data/reliable_publication.json',
            'data/us/reliable_index_forecast.json', 'data/us/reliable_publication.json',
            'data/benchmark_forecasts.json', 'data/model_b_forecast.json', 'data/model_c_forecast.json', 'data/stock-radar-forecasts-v1.json')
KST = ZoneInfo('Asia/Seoul')
RAW_REPOSITORY_URL = 'https://raw.githubusercontent.com/Junhyuk/stock_pred'
INDICATOR_FEEDS = {
    'data/market-indicator-catalog.json': ('market_indicator_catalog_v1', 20_000_000),
    'data/overseas-market-prices.json': (1, 512 * 1024),
    'data/margin_credit_chart.json': ('margin_credit_chart_v1', 2_000_000),
}
OVERSEAS_MARKETS = {'KORU': 'NYSE Arca', 'SKHY': 'NASDAQ'}
CREDIT_SOURCES = {
    'kofia_freesis_margin_credit': 'https://freesis.kofia.or.kr/stat/main.do',
    'fsc_kofia_margin_credit': 'https://www.data.go.kr/data/15094809/openapi.do',
}


class IncompleteCollection(ValueError):
    """The staged collector receipts cannot change when the CDN is polled again."""


def aware_timestamp(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError('timestamp has no timezone')
    return timestamp


def validate_catalog(payload: dict) -> None:
    aware_timestamp(payload['generated_at'])
    if not valid_date(payload.get('as_of_date')):
        raise ValueError('invalid catalog date')
    validate_output(payload)
    if not any(series['points'] for series in payload['series']):
        raise ValueError('catalog has no observations')
    for series in payload['series']:
        dates = [point[0] for point in series['points']]
        if dates != sorted(set(dates)) or set(dates).intersection(series['missing_dates']):
            raise ValueError('invalid catalog observation dates')


def validate_overseas_prices(payload: dict) -> None:
    expected = payload['expected_session']
    if (payload.get('timezone') != 'America/New_York'
            or payload.get('price_basis') != 'split_adjusted_close_excluding_dividends'
            or not valid_date(expected)):
        raise ValueError('invalid overseas price metadata')
    aware_timestamp(payload['generated_at'])
    # Retained prices may carry the receipt from an earlier provider check.
    if 'checked_at' in payload:
        aware_timestamp(payload['checked_at'])
    available = False
    for symbol, market in OVERSEAS_MARKETS.items():
        row = payload['instruments'][symbol]
        status = row['status']
        source_label = row['source']['label']
        if (row['symbol'] != symbol or row['market'] != market or row['currency'] != 'USD'
                or status not in ('ready', 'stale', 'unavailable')
                or not isinstance(source_label, str) or not source_label):
            raise ValueError(f'invalid {symbol} price series')
        if status == 'unavailable':
            if row['points'] != [] or row['last_session'] is not None:
                raise ValueError(f'invalid unavailable {symbol} price series')
            continue
        days = []
        for point in row['points']:
            day, close = point['date'], point['close']
            if not valid_date(day) or not number(close) or close <= 0:
                raise ValueError(f'invalid {symbol} price observation')
            days.append(day)
        if (not days or days != sorted(set(days)) or days[-1] != row['last_session']
                or days[-1] > expected or (status == 'ready' and days[-1] != expected)):
            raise ValueError(f'invalid {symbol} price coverage')
        available = True
    if not available:
        raise ValueError('no usable overseas price series')


def validate_margin_credit(payload: dict) -> None:
    if payload.get('unit') != 'KRW' or not (payload.get('latest_total') or payload.get('official_latest_total')):
        raise ValueError('missing credit balance in KRW')
    for prefix in ('', 'official_'):
        total = payload.get(prefix + 'latest_total')
        check = payload.get(prefix + 'last_check')
        if total is not None:
            date, amount = total['date'], total['balance_krw']
            received = aware_timestamp(total['received_at'])
            if (not valid_date(date) or date > received.astimezone(KST).date().isoformat()
                    or type(amount) is not int or not 0 < amount < 2**63
                    or CREDIT_SOURCES[total['source']] != total['source_url']
                    or (prefix and check is None)):
                raise ValueError('invalid credit balance')
        if check is not None:
            checked = aware_timestamp(check['checked_at'])
            if (check['status'] not in ('success', 'failed')
                    or check['slot'] not in ('07:30', '07:45', '18:30', 'manual')
                    or check.get('coverage', 'full') not in ('full', 'total_only')
                    or (check['status'] == 'success' and total is None)
                    or (total is not None and received > checked)):
                raise ValueError('invalid credit check receipt')


def validate_indicator_feed(raw: bytes, ref: str, name: str) -> None:
    schema, limit = INDICATOR_FEEDS[name]
    try:
        if not 0 < len(raw) <= limit:
            raise ValueError('invalid response size')
        payload = json.loads(raw.decode('utf-8'))
        if not isinstance(payload, dict):
            raise ValueError('expected a JSON object')
        version = payload.get('schema_version')
        if type(version) is not type(schema) or version != schema:
            raise ValueError('invalid schema version')
        if schema == 'market_indicator_catalog_v1':
            validate_catalog(payload)
        elif schema == 1:
            validate_overseas_prices(payload)
        else:
            validate_margin_credit(payload)
    except (KeyError, OverflowError, TypeError, ValueError) as error:
        raise ValueError(f'Invalid Raw indicator feed at {ref}: {name} ({error})') from error


def verify_live(site, read, *, read_raw, phase, scheduled=False):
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

    result = json.loads((site / 'market-release.json').read_bytes())
    revision = result.get('revision')
    if not isinstance(revision, str) or not re.fullmatch('[a-f0-9]{40}', revision):
        raise ValueError('Invalid staged market release revision')

    def compare(name):
        expected = (site / name).read_bytes()
        if read(name, len(expected)) != expected:
            raise ValueError(f'Pages does not serve the staged {name}')
        if name in INDICATOR_FEEDS:
            pinned = read_raw(revision, name, len(expected))
            if pinned != expected:
                raise ValueError(f'Raw at {revision} does not serve the staged {name}')
            validate_indicator_feed(pinned, revision, name)
            # The app uses master, which may have advanced during the Pages deployment.
            latest = read_raw('master', name, INDICATOR_FEEDS[name][1])
            validate_indicator_feed(latest, 'master', name)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(compare, names))
    result['sqlite_sha256'] = json.loads((site / CORE[2]).read_bytes())['sha256']
    result['market_closes'] = {
        market: {'session_date': row.get('session_date'), 'status': row.get('status')}
        for market, row in closes['markets'].items()
    }
    if scheduled and phase == 'forecast':
        today = datetime.now(KST).date().isoformat()
        if (status.get('morning_benchmark_check') or {}).get('step') != 'success':
            raise ValueError(f'Benchmark evaluation step did not complete for {today}')
        outcomes = status.get('morning_collectors')
        if not collectors_complete(outcomes):
            failed = sorted(name for name, state in outcomes.items() if state != 'success') if isinstance(outcomes, dict) else []
            detail = ', '.join(failed) or 'missing or invalid collector receipt'
            raise IncompleteCollection(f'Incomplete morning collection steps for {today} ({detail})')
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
    raw_repository_url = os.environ.get('MARKET_RAW_REPOSITORY_URL', RAW_REPOSITORY_URL).rstrip('/')

    def download(url, size):
        request = Request(f'{url}?verify={uuid4().hex}', headers={'Cache-Control': 'no-cache'})
        with urlopen(request, timeout=5) as response:
            if response.status != 200 or response.geturl() != request.full_url:
                raise ValueError(f'Expected a direct HTTP 200 response from {url}')
            return response.read(size + 1)

    def read(name, size):
        return download(f'{args.base_url.rstrip("/")}/{name}', size)

    def read_raw(ref, name, size):
        return download(f'{raw_repository_url}/{ref}/docs/{name}', size)

    for attempt in range(6):
        try:
            result = verify_live(args.site, read, read_raw=read_raw, phase=args.phase, scheduled=args.scheduled)
        except IncompleteCollection:
            raise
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
