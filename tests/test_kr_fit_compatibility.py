"""Fixed-input comparison against capture release bf81f69 with its four package pins."""
import hashlib
import json
import shutil
from dataclasses import asdict, replace
from pathlib import Path

import pandas as pd
import pytest

from roboquant.index_forecast import fit_protocol, reliable
from roboquant.index_forecast.dataset import PRICE_FEATURES
from roboquant.index_forecast.market_calendar import exchange_schedule
from roboquant.index_forecast.reliable_pipeline import build_reliable_price_frame

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = reliable.ReliableSettings(issuance_protocol='after_close_daily_v1')
CUTOFF = '2026-12-01T22:37:12+00:00'
CAPTURE = '2026-11-17'


@pytest.fixture
def artifacts(tmp_path):
    directory = tmp_path / 'fits'
    shutil.copytree(ROOT / 'docs/data/fit_models_postclose', directory)
    return directory


def load(directory, market):
    return json.loads((directory / market / f'{CAPTURE}.json').read_bytes())


def digest(rows):
    raw = json.dumps(rows, separators=(',', ':'), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def test_live_inference_and_historical_price_oof_match_capture_release(artifacts):
    packages = fit_protocol.runtime_fingerprint()['packages']
    if packages != load(artifacts, 'KOSPI')['snapshot']['runtime']['packages']:
        pytest.skip('run in the four-package forecast workflow environment')
    _, sessions = exchange_schedule('XKRX', '2024-01-02', '2026-12-01')
    dates = sessions.strftime('%Y-%m-%d')
    prices = pd.DataFrame({'session_date': dates, 'close': [
        2700.0 + .23 * i + (i * 71 % 101) + (i * i % 53) for i in range(len(dates))]})
    ctx = {'asof_date': dates[-1], 'prediction_cutoff': CUTOFF}
    morning = build_reliable_price_frame(prices, forecast_context={**ctx, 'stage': 'morning'})
    postclose = build_reliable_price_frame(prices, forecast_context={**ctx, 'stage': 'postclose'})
    pd.testing.assert_frame_equal(morning, postclose)
    history, latest = morning.iloc[:-1], morning.iloc[[-1]]
    features = [[r.asof_date, r.target_date, r.prediction_cutoff,
                 *[round(float(getattr(r, c)), 10) for c in [*PRICE_FEATURES, 'label_return']]]
                for r in history.dropna(subset=PRICE_FEATURES).itertuples()]
    assert len(features) == 689
    assert digest(features) == '330ddf670821b5f6bb6ef671d5526dc8819e677bd19e792f3b4216c75fb02468'
    # Same 504-session minimum, 21-session grid and 252-row calibrator as the capture.
    oof = reliable._walk(reliable._prepare(history), {'price': PRICE_FEATURES},
                         replace(SETTINGS, model_families=('linear',)))['linear:price']
    fields = ('actual_return', 'expected_return', 'raw_p_up', 'p_up', 'range_low', 'range_high')
    oof_rows = [[r['asof_date'], r['fit_asof'], r['fit_cutoff'], r['train_n'],
                 *[round(r[c], 9) if r.get(c) is not None else None for c in fields]] for r in oof]
    assert len(oof_rows) == 178
    assert digest(oof_rows) == '864864cfe30597d3071c86b6f316091c1a25a2357531114b2133f4922a669046'
    selection = {'family': 'linear', 'group': 'price', 'features': PRICE_FEATURES}
    expected = {
        'KOSPI': (.002234542302682863, .5761428903012712, .5714361528283415, -.011056556212610393, .015525640817976121),
        'KOSDAQ': (.0022268142811380856, .5755353532058212, .5707130603093911, -.011064284234155172, .015517912796431343),
    }
    for market, values in expected.items():
        path = artifacts / market / f'{CAPTURE}.json'
        original = path.read_bytes()
        live = reliable.resolve_live_fit(history, latest, selection, settings=SETTINGS, market=market,
                                         state_dir=artifacts, allow_capture=False)
        assert live['status'] == 'ready', live
        result = reliable.forecast_reliable_latest(history, latest, {'selected': selection, 'calibration_observations': oof},
            settings=SETTINGS, market=market, fit_artifact=live['artifact'], require_live_snapshot=True)
        assert result['fit_asof'] == CAPTURE and result['next_refit_asof'] == '2026-12-16'
        assert result['calibration_ready'] and result['calibration_n'] == 178
        assert result['fit_provenance'] == 'live_captured'
        assert [result[k] for k in fields[1:]] == pytest.approx(values, abs=1e-9, rel=0)
        assert path.read_bytes() == original


@pytest.mark.parametrize('case', ['wrong_market', 'us', 'no_market', 'unreviewed_source', 'package_drift',
                                  'wrong_settings', 'before_capture', 'tampered', 'rehashed', 'retrospective', 'calendar'])
def test_capture_exceptions_remain_narrow(artifacts, monkeypatch, case):
    artifact = load(artifacts, 'KOSPI')
    runtime = fit_protocol.runtime_fingerprint()
    # Test fail-closed boundaries even on a developer machine with other packages.
    runtime['packages'] = dict(artifact['snapshot']['runtime']['packages'])
    monkeypatch.setattr(fit_protocol, 'runtime_fingerprint', lambda: runtime)
    market = {'wrong_market': 'KOSDAQ', 'us': 'US_SPX', 'no_market': None}.get(case, 'KOSPI')
    settings = asdict(SETTINGS)
    if case == 'unreviewed_source':
        runtime['source_hash'] = 'unknown'
    if case == 'package_drift':
        runtime['packages']['numpy'] = 'unknown'
    if case == 'wrong_settings':
        settings['purge_days'] += 1
    if case in ('tampered', 'rehashed'):
        artifact['models']['linear']['up_rate'] = -1
        if case == 'rehashed':
            artifact['artifact_hash'] = fit_protocol.content_hash({k: v for k, v in artifact.items() if k != 'artifact_hash'})
    if case == 'calendar':
        monkeypatch.setattr(fit_protocol, 'session_anchor', lambda *args: None)
    with pytest.raises(ValueError):
        fit_protocol.validate_model_artifact(artifact, PRICE_FEATURES, settings, CAPTURE, market=market,
            require_live=case != 'retrospective', prediction_cutoff='2026-11-16T10:00Z' if case == 'before_capture' else CUTOFF)
