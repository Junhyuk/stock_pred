import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from roboquant.index_forecast.automation_state import public_payload_paths
from roboquant.index_forecast.official_credit import CreditSourceError
from scripts import collect_market_indicators as tracker

ROOT = Path(__file__).resolve().parents[1]
RECEIVED = "2026-11-19T12:45:00+00:00"
# Newer than every row of the pinned seed (observed 2026-11-23, received 2026-11-24T09:12Z) and
# already in the past for any real clock, so no wall clock is involved.
NEWER_THAN_SEED = {"day": "2026-11-24", "received": "2026-11-24T10:00:00+00:00"}
SEED_FIXTURE = ROOT / "tests/fixtures/market_indicators_seed"


@pytest.fixture
def seed(tmp_path):
    # Hermetic: a pinned snapshot of the public seed. docs/data advances with every daily run,
    # so reading it live made the expected latest rows depend on the day the test ran.
    shutil.copytree(SEED_FIXTURE, tmp_path / "seed")
    return tmp_path / "seed"


def observation(
    series, value, source, *, market="GLOBAL", day="2026-11-18", unit="percent", received=RECEIVED
):
    return {
        "series": series,
        "market": market,
        "value": value,
        "unit": unit,
        "source": source,
        "observation_date": day,
        "received_at": received,
        "published_at": None,
        "is_final": None,
        "availability_policy": "observed",
    }


@pytest.fixture(autouse=True)
def public_ecos(monkeypatch):
    def collect(*, as_of, api_key):
        assert api_key is None
        return [observation(f"KR_YIELD_{years}Y", 3.67, "bok_ecos_817Y002",
                            **NEWER_THAN_SEED) for years in (1, 3, 10)]
    monkeypatch.setattr(tracker, "collect_kr_yields", collect)


def test_credit_failure_does_not_discard_successful_yield_collection(monkeypatch, tmp_path):
    def unavailable(**_):
        raise CreditSourceError("upstream unavailable")

    monkeypatch.setattr(tracker, "collect_credit_balances", unavailable)
    monkeypatch.setattr(
        tracker,
        "collect_us_yields",
        lambda **_: [observation("US_YIELD_3Y", 4.84, "us_treasury_daily_par_yield_curve")],
    )
    output, db = tmp_path / "public", tmp_path / "private.sqlite"
    report = tracker.collect_indicators(
        sqlite=db, output=output, seed=output, ecos_key="", fsc_key=""
    )
    assert report["sources"]["credit"] == {"status": "unavailable", "reason": "source_error"}
    assert next(row for row in report["observations"] if row["series"] == "US_YIELD_3Y")["value"] == 4.84


def test_partial_run_keeps_market_chart_and_appends_keyless_source(monkeypatch, tmp_path, seed):
    output, db = tmp_path / "public", tmp_path / "private.sqlite"
    monkeypatch.setattr(
        tracker,
        "collect_credit_balances",
        lambda **_: [
            observation(
                "MARGIN_CREDIT_BALANCE",
                26_266_366_000_000,
                "kofia_freesis_margin_credit",
                unit="KRW",
                **NEWER_THAN_SEED,
            )
        ],
    )
    monkeypatch.setattr(
        tracker,
        "collect_us_yields",
        lambda **_: [
            observation("US_YIELD_1Y", 4.62, "us_treasury_daily_par_yield_curve", **NEWER_THAN_SEED)
        ],
    )
    report = tracker.collect_indicators(
        sqlite=db, output=output, seed=seed, ecos_key="", fsc_key=""
    )

    assert report["sources"]["kr_yields"] == {"status": "ready", "reason": None}
    assert report["sources"]["credit"]["status"] == "partial"
    chart = json.loads((output / tracker.CHART_FILE).read_bytes())
    old_chart = json.loads((seed / tracker.CHART_FILE).read_bytes())
    assert chart["markets"] == old_chart["markets"]
    assert chart["snapshot_received_at"] == old_chart["snapshot_received_at"]
    assert chart["latest_total"]["balance_krw"] == 26_266_366_000_000
    assert chart["latest_total"]["date"] == NEWER_THAN_SEED["day"]
    assert chart["last_check"]["status"] == "success"
    latest = {(row["market"], row["series"]): row for row in report["observations"]}
    assert latest["KOSPI", "MARGIN_CREDIT_BALANCE"]["tracking_status"] == "retained"
    assert latest["GLOBAL", "US_YIELD_1Y"]["value"] == 4.62
    assert latest["GLOBAL", "MARGIN_CREDIT_BALANCE"]["value"] == 26_266_366_000_000
    assert {path.name for path in public_payload_paths(output)} == {
        "margin_credit_chart.json",
        "market_indicators_status.json",
    }
    before = db.read_bytes()
    report = tracker.collect_indicators(
        sqlite=db, output=output, seed=output, ecos_key="", fsc_key=""
    )
    assert report["inserted"] == 0
    assert db.read_bytes() == before


def test_validated_market_split_extends_graph_and_source_failure_is_redacted(
    monkeypatch, tmp_path, seed
):
    output, db = tmp_path / "public", tmp_path / "private.sqlite"
    monkeypatch.setattr(
        tracker,
        "collect_credit_balances",
        lambda **_: [
            observation(
                "MARGIN_CREDIT_BALANCE",
                value,
                "fsc_kofia_margin_credit",
                market=market,
                day="2026-11-19",
                unit="KRW",
            )
            for market, value in (("KOSPI", 20_000_000_000_000), ("KOSDAQ", 5_000_000_000_000))
        ],
    )

    def unavailable(**_):
        raise OSError("credential-in-url")

    monkeypatch.setattr(tracker, "collect_us_yields", unavailable)
    report = tracker.collect_indicators(
        sqlite=db, output=output, seed=seed, ecos_key="", fsc_key="configured"
    )
    assert report["sources"]["us_yields"]["status"] == "unavailable"
    assert "credential-in-url" not in (output / "market_indicators_status.json").read_text()
    chart = json.loads((output / "margin_credit_chart.json").read_bytes())
    newest = chart["official_markets"]["KOSPI"][-1]
    assert (newest["date"], newest["balance_krw"], newest["source"]) == (
        "2026-11-19", 20_000_000_000_000, "fsc_kofia_margin_credit",
    )
    assert chart["markets"] == json.loads((seed / tracker.CHART_FILE).read_bytes())["markets"]
    assert all(len(rows) == 90 for rows in chart["markets"].values())
    with sqlite3.connect(db) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)


def test_existing_runner_cache_imports_newer_public_receipt_once_without_replaying_chart(monkeypatch, tmp_path, seed):
    output, db = tmp_path / "public", tmp_path / "private.sqlite"

    def offline(**_):
        raise CreditSourceError("upstream unavailable")

    monkeypatch.setattr(tracker, "collect_credit_balances", offline)
    monkeypatch.setattr(tracker, "collect_us_yields", lambda **_: [])
    monkeypatch.setattr(tracker, "collect_kr_yields", lambda **_: [])
    first = tracker.collect_indicators(sqlite=db, output=output, seed=seed, ecos_key="", fsc_key="")
    public_row = observation("MARGIN_CREDIT_BALANCE", 24_989_131_000_000, "kofia_freesis_margin_credit",
                             unit="KRW", **NEWER_THAN_SEED)
    for row in first["observations"]:
        if row["market"] == "GLOBAL" and row["series"] == "MARGIN_CREDIT_BALANCE":
            row.update(public_row)
    (output / tracker.STATUS_FILE).write_text(json.dumps(first))
    # With a restored private database only the reviewed status rows are needed.
    split_history = json.loads((output / tracker.CHART_FILE).read_bytes())["markets"]
    for inserted in (1, 0):
        report = tracker.collect_indicators(sqlite=db, output=output, seed=output, ecos_key="", fsc_key="")
        actual = next(row for row in report["observations"] if row["market"] == "GLOBAL" and row["series"] == tracker.MARGIN)
        assert actual["value"] == public_row["value"] and actual["tracking_status"] == "retained"
        assert actual["received_at"] == "2026-11-24T10:00:00.000000+00:00"
        assert report["inserted"] == inserted
        assert report["sources"]["credit"]["status"] == "unavailable"
        chart = json.loads((output / tracker.CHART_FILE).read_bytes())
        assert chart["markets"] == split_history
        assert chart["last_check"]["status"] == "failed"
        assert chart["latest_total"]["date"] == NEWER_THAN_SEED["day"]


def test_credit_only_rechecks_same_value_and_preserves_original_observations(monkeypatch, tmp_path, seed):
    before = json.loads((seed / tracker.STATUS_FILE).read_bytes())
    latest = observation(tracker.MARGIN, 26_240_000_000_000, "kofia_freesis_margin_credit",
                         unit="KRW", **NEWER_THAN_SEED)
    source_rows = [latest]
    monkeypatch.setattr(tracker, "collect_credit_balances", lambda **_: source_rows)
    monkeypatch.setattr(tracker, "collect_us_yields", lambda **_: pytest.fail("unrequested US yields"))
    monkeypatch.setattr(tracker, "collect_kr_yields", lambda **_: pytest.fail("unrequested Korean yields"))
    output = tmp_path / "working"
    shutil.copytree(seed, output)
    history_path = output / "market-chart-history.json"
    other_series = {"unit": "index", "points": [["2026-11-23", 100]]}
    history_path.write_text(json.dumps({
        "schema_version": "market_chart_history_v1", "as_of_date": "2026-11-24",
        "series": {"kospi": other_series, "margin_credit_total": {"unit": "KRW",
                   "date_basis": "settlement_date", "points": [["2026-11-23", 101]]}},
    }))

    def run(slot):
        return tracker.collect_indicators(sqlite=tmp_path / "private.sqlite", output=output, seed=output,
                                          ecos_key="", fsc_key="", credit_only=True, credit_slot=slot)

    report = run("07:30")
    primary = json.loads((output / tracker.CHART_FILE).read_bytes())
    assert primary["latest_total"]["balance_krw"] == latest["value"]
    assert primary["last_check"] == primary["last_primary_check"]
    assert primary["last_check"]["slot"] == "07:30"
    assert primary["last_check"]["status"] == "success"
    assert report["checked_at"] == before["checked_at"]
    assert report["sources"]["us_yields"] == before["sources"]["us_yields"]
    assert report["sources"]["credit"]["checked_at"] == primary["last_check"]["checked_at"]
    assert [r for r in report["observations"] if r["series"] != tracker.MARGIN] == [
        r for r in before["observations"] if r["series"] != tracker.MARGIN]
    history = json.loads(history_path.read_bytes())
    assert history["series"]["kospi"] == other_series
    credit = history["series"]["margin_credit_total"]
    assert credit["points"] == [["2026-11-23", 101], [NEWER_THAN_SEED["day"], latest["value"]]]
    assert credit["coverage"]["rows"] == 2

    source_rows.clear()
    previous_history = history_path.read_bytes()
    run("18:30")
    evening = json.loads((output / tracker.CHART_FILE).read_bytes())
    assert evening["last_primary_check"] == primary["last_primary_check"]
    assert evening["last_check"]["status"] == "failed"
    assert evening["latest_total"] == primary["latest_total"]
    assert evening["markets"] == primary["markets"]
    assert history_path.read_bytes() == previous_history


def test_external_fsc_receipt_keeps_precise_history_legacy_attribution_corrections_and_outages(tmp_path, monkeypatch, seed):
    from datetime import UTC, datetime, timedelta
    from roboquant.index_forecast import official_credit as sources
    output = tmp_path / "public"
    shutil.copytree(seed, output)
    history = output / "market-chart-history.json"
    history.write_text(json.dumps({"schema_version": "market_chart_history_v1", "as_of_date": "2026-11-24",
                                  "series": {"margin_credit_total": {"unit": "KRW", "date_basis": "settlement_date",
                                                                    "points": [["2026-11-18", 26000000000000]]}}}))
    receipt = tmp_path / "credit.json"
    now = datetime(2026, 11, 26, 9, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(tracker, "datetime", Clock)
    monkeypatch.setattr(tracker, "collect_credit_balances", lambda **_: pytest.fail("receipt was refetched"))
    def run(records):
        nonlocal now
        received = now.isoformat()
        rows = [observation(tracker.MARGIN, amount, source, unit="KRW", market=market, day=day, received=received)
                for day, source, values in records for market, amount in zip(sources.MARKETS, values)]
        receipt.write_text(json.dumps({"schema_version": "official_credit_receipt_v1", "observations": rows}))
        now += timedelta(seconds=1)
        tracker.collect_indicators(sqlite=tmp_path / "cache.sqlite", output=output, seed=output,
                                   ecos_key="", fsc_key="", credit_only=True, credit_receipt=receipt)
        now += timedelta(seconds=1)
        return json.loads((output / tracker.CHART_FILE).read_bytes())

    free, fsc = sources.SOURCE, sources.FSC_SOURCE
    day = "2026-11-25"
    base = (25000123456789, 19000123456789, 6000000000000)
    rounded = (25000123000000, 19000123000000, 6000000000000)
    first = run([("2026-11-23", fsc, base), (day, fsc, base), (day, free, rounded)])
    assert first["official_latest_total"]["balance_krw"] == base[0]
    assert first["official_latest_total"]["source"] == fsc
    assert first["latest_total"]["balance_krw"] == rounded[0] and first["latest_total"]["source"] == free
    assert first["official_last_check"]["coverage"] == "full"
    assert dict(json.loads(history.read_bytes())["series"]["margin_credit_total"]["points"])["2026-11-23"] == base[0]

    again = run([(day, free, rounded[:1])])
    assert again["official_latest_total"] == first["official_latest_total"]
    assert again["official_last_check"]["coverage"] == "total_only"
    assert dict(json.loads(history.read_bytes())["series"]["margin_credit_total"]["points"])[day] == base[0]

    revised = (base[0]+1, base[1]+1, base[2])
    correction = run([(day, fsc, revised)])
    assert correction["official_latest_total"]["balance_krw"] == revised[0]
    assert correction["last_check"]["status"] == "failed" and correction["latest_total"] == first["latest_total"]
    reversion = run([(day, fsc, base)])
    assert reversion["official_latest_total"]["balance_krw"] == base[0]
    assert reversion["official_latest_total"]["received_at"] > correction["official_latest_total"]["received_at"]
    assert reversion["official_markets"]["KOSPI"][-1]["balance_krw"] == base[1]
    for records in ([("2026-11-24", fsc, base)], []):
        failed = run(records)
        check = failed["official_last_check"]
        assert check["status"] == "failed" and check["source_available"] == bool(records)
        assert check["source_date"] == (records[0][0] if records else None) and check["retained_date"] == day
        assert failed["official_latest_total"] == reversion["official_latest_total"]
    newer = run([("2026-11-26", free, rounded[:1]), (day, fsc, base)])
    assert newer["official_latest_total"]["date"] == "2026-11-26"
    assert newer["official_latest_total"]["source"] == free
    assert newer["official_last_check"]["coverage"] == "total_only"
