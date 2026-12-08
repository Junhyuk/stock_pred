"""Check CDN verification independently of successful build and deployment steps."""
import hashlib
import json
from unittest.mock import Mock

import pytest

from scripts.verify_live_market_release import verify_live
from roboquant.research_publication import collectors_complete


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
             'data/market-indicator-catalog.json': {'series': []},
             'data/automation_status.json': {'mode': 'postclose'}}
    (tmp_path / 'data').mkdir()
    for name, payload in files.items():
        (tmp_path / name).write_text(json.dumps(payload))
    write_closes(tmp_path / 'data')
    db = 'data/market-indicators-v1.sqlite'
    (tmp_path / db).write_bytes(b'new')
    def read(name, size):
        return (tmp_path / name).read_bytes()
    assert verify_live(tmp_path, read, phase='market')['revision'] == 'f' * 40
    for changed in ('market-release.json', 'data/market-indicator-catalog.json', db,
                    'data/market_closes.json', 'data/market_closes_publication.json'):
        with pytest.raises(ValueError, match=changed):
            verify_live(tmp_path, lambda n, s: b'old' if n == changed else read(n, s), phase='market')
    (tmp_path / 'data/market_closes.json').write_bytes(b'{}')
    with pytest.raises(ValueError, match='market close publication'):
        verify_live(tmp_path, read, phase='market')


def test_missing_sources_keep_the_old_observation_date(tmp_path):
    from datetime import datetime
    from scripts.review_morning_market_data import source_checks
    from roboquant.research_publication import source_checks_complete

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
    import hashlib
    from datetime import datetime
    from scripts.verify_live_market_release import CORE, FORECAST, MORNING_RECEIPT, MORNING_B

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
    def verify():
        (tmp_path / 'data/automation_status.json').write_text(json.dumps(status))
        return verify_live(tmp_path, lambda name, _: (tmp_path / name).read_bytes(), phase='forecast', scheduled=True)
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
    status['kst_date'] = '2000-01-01'
    with pytest.raises(ValueError, match='Incomplete scheduled morning'):
        verify()
