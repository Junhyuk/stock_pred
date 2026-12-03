import hashlib
import json
from contextlib import closing

import numpy as np
import pandas as pd
import pytest

from roboquant.index_forecast.bc_morning import MARKET_SYMBOLS, forecast_morning_market
from roboquant.index_forecast.bc_publication import valid_pair
from roboquant.index_forecast.market_closes import record_observation, write_market_closes
from roboquant.index_forecast.reliable_inputs import session_schedule
from roboquant.index_forecast.sqlite_store import connect_index_forecast
from roboquant.index_forecast.us_market_inputs import SCHEMA_VERSION, us_close_schedule
from scripts import run_bc_preview as preview

NOW = pd.Timestamp("2026-12-03T08:35:00Z")
RECEIVED = "2026-12-03T08:30:00+00:00"
ASOF = "2026-12-03"
TARGET = "2026-12-04"


def test_kr_window_uses_exchange_open_and_weekend():
    history, target = preview.preview_sessions(NOW)
    assert (history.date.iloc[-1], target.date) == (ASOF, TARGET)
    with pytest.raises(ValueError, match="next KRX open"):
        preview.preview_sessions(target.open_at)
    history, target = preview.preview_sessions(pd.Timestamp("2026-12-05T10:00Z"))
    assert (history.date.iloc[-1], target.date) == (TARGET, "2026-12-07")


@pytest.fixture(scope="module")
def us_observations():
    timeline = us_close_schedule("2024-01-01", ASOF)
    reference = timeline.loc[timeline.symbol.eq("^GSPC")].reset_index(drop=True)
    bars = []
    for symbol in MARKET_SYMBOLS["KOSPI"]:
        for i, row in enumerate(reference.itertuples()):
            close = pd.Timestamp(row.session_close_at)
            available = close + np.timedelta64(15, "m")
            bars.append(dict(schema_version=SCHEMA_VERSION, symbol=symbol, session_date=row.session_date,
                             session_close_at=close.isoformat(), available_at=available.isoformat(),
                             first_seen_at=available.isoformat(), close=200 + np.sin(i / 3) + i * .1,
                             revision=0, is_final=True))
    return pd.DataFrame(bars)


def input_files(directory, us, last_move):
    sqlite = directory / "prices.sqlite"
    sessions, _ = session_schedule("2024-01-01", ASOF)
    quotes = {}
    with closing(connect_index_forecast(sqlite)) as db:
        for market in MARKET_SYMBOLS:
            prices = 1000 + 85 * np.sin(np.arange(len(sessions)) * .6)
            prices[-2:] = (1000, 1000 + (last_move if market == "KOSPI" else 1))
            db.executemany(
                "INSERT INTO index_eod(index_code,session_date,close,source,ingested_at) VALUES(?,?,?,?,?)",
                [(market, day, value, "test history", RECEIVED)
                 for day, value in zip(sessions.date, prices, strict=True)],
            )
            db.commit()
            for day, price in zip(sessions.date.iloc[-2:], prices[-2:], strict=True):
                quote = dict(index_code=market, session_date=day, close=price, source="test source",
                             received_at=RECEIVED, status="verified")
                record_observation(db, quote)
            quotes[market] = quote
    public = directory / "market_closes.json"
    write_market_closes({"schema_version": "market_closes_v1", "run_id": "test", "markets": quotes},
                        public, published_at=RECEIVED)
    panel = directory / "us.csv"
    us.to_csv(panel, index=False)
    return sqlite, panel, public, directory / "market_closes_publication.json"


@pytest.mark.parametrize(("move", "c_status"), [(30, "ready"), (29, "not_triggered")])
def test_afterclose_real_model_pair_and_receipts(tmp_path, us_observations, move, c_status):
    inputs = input_files(tmp_path, us_observations, move)
    output = tmp_path / "bc-preview.json"
    for filename in ("model_b_forecast.json", "model_c_forecast.json", "ledger.jsonl"):
        (tmp_path / filename).write_text("existing official bytes")
    before = {p: hashlib.sha256(p.read_bytes()).digest() for p in tmp_path.iterdir()}
    result = preview.run_preview(*inputs, output, clock=lambda: NOW)
    assert all(hashlib.sha256(p.read_bytes()).digest() == digest for p, digest in before.items())
    assert json.loads(output.read_bytes()) == result
    assert (result["asof_date"], result["target_date"], result["us_session_date"]) == (ASOF, TARGET, "2026-12-02")
    assert result["prediction_cutoff"] == NOW.isoformat()
    b, c = result["model_b"], result["model_c"]
    assert valid_pair(b, c) and len(b["markets"]) == 2 and c["status"] == c_status
    assert len(c["markets"]) == (2 if c_status == "ready" else 0)
    assert all(row["interval"]["low"] > 0 for row in b["markets"] + c["markets"])
    bars = result["source_receipts"]["us_bars"]
    assert set(bars) == set(MARKET_SYMBOLS["KOSPI"])
    for pair in bars.values():
        assert pair["latest"]["session_date"] == "2026-12-02"
        assert pair["previous"]["session_date"] == "2026-12-01"
        assert pd.Timestamp(pair["latest"]["first_seen_at"]) <= NOW


def test_rejects_unreceived_us_input_and_preserves_output(tmp_path, us_observations):
    late = us_observations.copy()
    late.loc[late.symbol.eq("KORU") & late.session_date.eq("2026-12-02"), "first_seen_at"] = "2026-12-03T08:36Z"
    inputs = input_files(tmp_path, late, 30)
    output = tmp_path / "bc-preview.json"
    with pytest.raises(ValueError, match="KORU"):
        preview.run_preview(*inputs, output, clock=lambda: NOW)
    assert not output.exists()
    with pytest.raises(ValueError, match="separate"):
        preview.run_preview(*inputs, tmp_path / "model_b_forecast.json", clock=lambda: NOW)


def test_regular_morning_recipe_still_rejects_afternoon():
    history, target = preview.preview_sessions(NOW)
    with pytest.raises(ValueError, match="scheduled morning"):
        forecast_morning_market("KOSPI", np.ones(len(history)), sessions=history, target=target.date,
                                observations=pd.DataFrame(), prediction_cutoff=NOW,
                                close_received_at={ASOF: RECEIVED})
