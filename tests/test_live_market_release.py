"""Check CDN verification independently of successful build and deployment steps."""
import hashlib
import io
import json
import shutil
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest

from roboquant.research_publication import collectors_complete, source_checks_complete
from scripts.review_morning_market_data import source_checks
from scripts.verify_live_market_release import (
    CORE,
    FORECAST,
    IncompleteCollection,
    MORNING_B,
    MORNING_RECEIPT,
    main,
    verify_live,
)

INDICATORS = ('market-indicator-catalog.json', 'overseas-market-prices.json', 'margin_credit_chart.json')


def write_indicators(directory):
    for name in INDICATORS:
        shutil.copyfile(Path(__file__).resolve().parents[1] / 'docs/data' / name, directory / name)


def write_closes(directory):
    payload = b'{"schema_version":"market_closes_v1","run_id":"close","markets":{}}'
    (directory / 'market_closes.json').write_bytes(payload)
    (directory / 'market_closes_publication.json').write_text(json.dumps({
        'schema_version': 'market_closes_publication_v1', 'run_id': 'close',
        'publication_checked_at': '2026-12-08T02:00:00Z',
        'payload_checksums': {'market_closes.json': hashlib.sha256(payload).hexdigest()},
    }))


def test_receipt_requires_every_collector_even_if_forecasts_are_ready():
    names = 'overseas_prices market_indicators fsc_context derivative_statistics unofficial_numerics market_history cfd sec'
    ok = dict.fromkeys(names.split(), 'success')
    assert collectors_complete(ok)
    assert not collectors_complete({**ok, 'cfd': 'failure'})
    assert not collectors_complete({k: v for k, v in ok.items() if k != 'sec'})


def test_live_verification_proves_staged_files_are_served(tmp_path):
    files = {'data/stock-radar-morning-v1.json': {'schema_version': 1, 'complete': False},
             'market-release.json': {'revision': 'f' * 40},
             'data/market-indicators-v1.manifest.json': {'size_bytes': 3, 'sha256': 'dummy'},
             'data/automation_status.json': {'mode': 'postclose'}}
    (tmp_path / 'data').mkdir()
    for name, payload in files.items():
        (tmp_path / name).write_text(json.dumps(payload))
    write_closes(tmp_path / 'data')
    write_indicators(tmp_path / 'data')
    db = 'data/market-indicators-v1.sqlite'
    (tmp_path / db).write_bytes(b'new')
    def read(name, size):
        return (tmp_path / name).read_bytes()
    def verify(read_pages=read):
        return verify_live(tmp_path, read_pages, read_raw=lambda _, name, size: read(name, size), phase='market')
    assert verify()['revision'] == 'f' * 40
    for changed in ('market-release.json', 'data/market-indicator-catalog.json', db,
                    'data/market_closes.json', 'data/market_closes_publication.json'):
        with pytest.raises(ValueError, match=changed):
            verify(lambda n, s, changed=changed: b'old' if n == changed else read(n, s))
    (tmp_path / 'data/market_closes.json').write_bytes(b'{}')
    with pytest.raises(ValueError, match='market close publication'):
        verify()


@pytest.fixture
def published_indicators(tmp_path, monkeypatch):
    data = tmp_path / 'data'
    data.mkdir()
    write_indicators(data)
    write_closes(data)
    (tmp_path / 'market-release.json').write_text(json.dumps({'revision': 'a' * 40}))
    (data / 'automation_status.json').write_text('{"mode":"postclose"}')
    (data / 'stock-radar-morning-v1.json').write_text('{"schema_version":1,"complete":false}')
    (data / 'market-indicators-v1.manifest.json').write_text('{"sha256":"tested-at-staging"}')
    (data / 'market-indicators-v1.sqlite').write_bytes(b'database')

    pages = {str(path.relative_to(tmp_path)): path.read_bytes()
             for path in tmp_path.rglob('*') if path.is_file()}
    pinned = {f'data/{name}': pages[f'data/{name}'] for name in INDICATORS}
    master = pinned.copy()

    def open_public(request, timeout):
        url = urlsplit(request.full_url)
        if url.hostname == 'pages.example':
            payload = pages.get(url.path.lstrip('/'))
        else:
            owner, repo, ref, source, path = url.path.lstrip('/').split('/', 4)
            assert (url.hostname, owner, repo, source) == ('raw.githubusercontent.com', 'Junhyuk', 'stock_pred', 'docs')
            payload = {'a' * 40: pinned, 'master': master}[ref].get(path)
        if payload is None:
            raise HTTPError(request.full_url, 404, 'Not found', {}, None)
        response = io.BytesIO(payload)
        response.status = 200
        response.geturl = lambda: request.full_url
        return response

    monkeypatch.setattr('scripts.verify_live_market_release.urlopen', open_public)
    monkeypatch.setattr('scripts.verify_live_market_release.time.sleep', lambda _: None)
    monkeypatch.delenv('MARKET_RAW_REPOSITORY_URL', raising=False)
    monkeypatch.setattr('sys.argv', ['verify', '--site', str(tmp_path), '--base-url', 'https://pages.example', '--phase', 'market'])
    return tmp_path, pages, pinned, master


@pytest.mark.parametrize('name', ['data/overseas-market-prices.json', 'data/margin_credit_chart.json'])
def test_verifier_rejects_stale_pages_indicator(published_indicators, name):
    _, pages, _, _ = published_indicators
    pages[name] += b'\n'  # Same JSON, different bytes from the staged release.
    with pytest.raises(ValueError, match=rf'Pages.*{name}'):
        main()


def test_verifier_rejects_pinned_raw_bytes_from_another_release(published_indicators):
    _, _, pinned, _ = published_indicators
    pinned['data/overseas-market-prices.json'] += b'\n'
    with pytest.raises(ValueError, match=r'Raw.*overseas-market-prices\.json'):
        main()


def test_verifier_accepts_master_advance_with_usable_data(published_indicators, capsys):
    _, _, _, master = published_indicators
    name = 'data/overseas-market-prices.json'
    newer = json.loads(master[name])
    newer['expected_session'] = (date.fromisoformat(newer['expected_session']) + timedelta(days=1)).isoformat()
    newer['generated_at'] = (datetime.fromisoformat(newer['generated_at']) + timedelta(days=1)).isoformat()
    newer['status'] = 'partial'
    for instrument in newer['instruments'].values():
        instrument['status'] = 'stale'
    master[name] = json.dumps(newer).encode()
    main()
    assert json.loads(capsys.readouterr().out)['revision'] == 'a' * 40


def test_published_collector_failure_does_not_poll_the_same_release_six_times(published_indicators, monkeypatch):
    check = Mock(side_effect=IncompleteCollection("fsc_context"))
    monkeypatch.setattr("scripts.verify_live_market_release.verify_live", check)
    with pytest.raises(IncompleteCollection, match="fsc_context"):
        main()
    check.assert_called_once()


def test_verifier_accepts_one_explicitly_unavailable_instrument(published_indicators, capsys):
    _, _, _, master = published_indicators
    name = 'data/overseas-market-prices.json'
    partial = json.loads(master[name])
    partial['status'] = 'partial'
    partial['instruments']['SKHY'].update(status='unavailable', points=[], last_session=None, previous_close=None)
    master[name] = json.dumps(partial).encode()
    main()
    assert json.loads(capsys.readouterr().out)['revision'] == 'a' * 40


def test_verifier_rejects_no_available_instruments(published_indicators):
    _, _, _, master = published_indicators
    name = 'data/overseas-market-prices.json'
    empty = json.loads(master[name])
    empty['status'] = 'unavailable'
    for instrument in empty['instruments'].values():
        instrument.update(status='unavailable', points=[], last_session=None, previous_close=None)
    master[name] = json.dumps(empty).encode()
    with pytest.raises(ValueError, match=rf'Raw.*master.*{name}'):
        main()


@pytest.mark.parametrize(('name', 'replacement'), [
    ('data/market-indicator-catalog.json', {'series': []}),
    ('data/overseas-market-prices.json', {'instruments': {}}),
    ('data/margin_credit_chart.json', {'official_latest_total': None, 'latest_total': None}),
])
def test_verifier_rejects_master_without_indicator_coverage(published_indicators, name, replacement):
    _, _, _, master = published_indicators
    master[name] = json.dumps({**json.loads(master[name]), **replacement}).encode()
    with pytest.raises(ValueError, match=rf'Raw.*master.*{name}'):
        main()


def test_verifier_checks_schema_even_when_the_release_bytes_match(published_indicators):
    site, pages, pinned, _ = published_indicators
    name = 'data/margin_credit_chart.json'
    pages[name] = pinned[name] = b'{"schema_version":"margin_credit_chart_v2"}'
    (site / name).write_bytes(pages[name])
    with pytest.raises(ValueError, match=rf'Raw.*{"a" * 40}.*{name}'):
        main()


def test_verifier_requires_the_public_master_raw_url(published_indicators):
    _, _, _, master = published_indicators
    del master['data/market-indicator-catalog.json']
    with pytest.raises(HTTPError, match='404'):
        main()


def test_missing_sources_keep_the_old_observation_date(tmp_path):
    stamp = "2026-12-06T07:31:00+09:00"
    inputs = {
        "overseas-market-prices.json": {"checked_at": stamp, "instruments": {
            k: {"status": "ready", "last_session": "2026-12-04"} for k in ("SKHY", "KORU")}},
        "market_indicators_status.json": {"checked_at": stamp, "sources": {
            k: {"status": "ready"} for k in ("us_yields", "kr_yields")}},
        "margin_credit_chart.json": {"official_last_check": {"checked_at": stamp, "source_available": True,
                                                          "status": "success", "coverage": "full"}},
        "cfd_status.json": {"checked_at": stamp, "fallback_checked_at": stamp, "input_sources": {
            k: "local_receipt" for k in ("board", "domestic", "with_margin", "without_margin")}},
        "overseas-institutional-holdings.json": {"manager_checks": {
            str(i): {"as_of": "2026-12-05", "status": "ready"} for i in range(6)}},
    }
    def result():
        for name, data in inputs.items():
            (tmp_path / name).write_text(json.dumps(data))
        return source_checks(tmp_path, datetime.fromisoformat(stamp))
    assert source_checks_complete(result())
    inputs["margin_credit_chart.json"]["official_last_check"]["status"] = "failed"
    assert result()["market_indicators"] == "partial"
    inputs["cfd_status.json"]["fallback_checked_at"] = "2026-12-04T07:20:00+09:00"
    inputs["overseas-institutional-holdings.json"]["manager_checks"]["5"]["status"] = "stale"
    checks = result()
    assert checks["cfd"] == "retained" and checks["sec"] == "partial"
    assert not source_checks_complete(checks)


def test_scheduled_verifier_rejects_an_old_date_and_incomplete_steps(tmp_path, monkeypatch):
    instant = datetime.fromisoformat('2026-12-05T22:50:00+00:00')
    clock = Mock(wraps=datetime)
    clock.now.side_effect = instant.astimezone
    monkeypatch.setattr('scripts.verify_live_market_release.datetime', clock)
    day = '2026-12-06'
    for name in (*CORE, *FORECAST):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{}')
    write_closes(tmp_path / 'data')
    write_indicators(tmp_path / 'data')
    (tmp_path / CORE[0]).write_text(json.dumps({'revision': 'f' * 40}))
    (tmp_path / CORE[2]).write_text(json.dumps({'sha256': 'tested-at-staging'}))
    source_names = ('overseas_prices', 'market_indicators', 'fsc_context', 'derivative_statistics',
                    'unofficial_numerics', 'market_history', 'cfd', 'sec')
    archive = b'verified B snapshot'
    (tmp_path / MORNING_B).write_bytes(archive)
    (tmp_path / MORNING_RECEIPT).write_text(json.dumps({'schema_version': 1, 'complete': True, 'kst_date': day,
        'payload_checksums': {'model_b_forecast.json': hashlib.sha256(archive).hexdigest()}}))
    status = {'mode': 'morning', 'kst_date': day, 'morning_models_complete': True,
              'morning_model_a_complete': True, 'morning_cpu_models': {'B': 'ready', 'C': 'not_triggered'},
              'morning_collectors': dict.fromkeys(source_names, 'success'),
              'morning_benchmark_check': {'step': 'success'},
              'morning_source_checks': dict.fromkeys(('overseas_prices','market_indicators','cfd','sec'), 'verified')}
    def read(name, _):
        return (tmp_path / name).read_bytes()
    def verify():
        (tmp_path / 'data/automation_status.json').write_text(json.dumps(status))
        return verify_live(tmp_path, read, read_raw=lambda _, name, size: read(name, size), phase='forecast', scheduled=True)
    assert verify()['C'] == 'not_triggered'
    (tmp_path / MORNING_B).write_bytes(b'changed B')
    with pytest.raises(ValueError, match='Android morning B checksum mismatch'):
        verify()
    (tmp_path / MORNING_B).write_bytes(archive)
    status['morning_source_checks']['cfd'] = 'retained'
    assert verify()['reported_sources_verified'] is False
    status['morning_collectors']['cfd'] = 'failure'
    with pytest.raises(ValueError, match='collection steps'):
        verify()
    status['morning_collectors']['cfd'] = 'success'
    for name in ('fsc_context', 'derivative_statistics'):
        status['morning_collectors'][name] = 'failure'
    with pytest.raises(ValueError, match='collection steps.*derivative_statistics.*fsc_context'):
        verify()
    status['morning_collectors'] = dict.fromkeys(source_names, 'success')
    status['kst_date'] = '2000-01-01'
    with pytest.raises(ValueError, match='Incomplete scheduled morning'):
        verify()
