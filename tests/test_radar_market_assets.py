import json
from pathlib import Path

import pytest

from scripts.export_market_indicator_sqlite import DATABASE, MANIFEST, export, read_only
from scripts.stage_market_indicator_pages import stage_radar_markets


DATA = Path(__file__).resolve().parents[1] / "docs/data"


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_stages_web_histories_from_verified_public_database(tmp_path):
    export(DATA, tmp_path)
    stage_radar_markets(tmp_path)

    catalog = load(DATA / "market-indicator-catalog.json")
    target = tmp_path / "radar-markets"
    index = load(target / "index.json")
    assert index["database_sha256"] == load(tmp_path / MANIFEST)["sha256"]
    assert index["as_of_date"] == catalog["as_of_date"]
    assert [item["id"] for item in index["series"]] == [item["id"] for item in catalog["series"]]
    assert all("points" not in item and "release_dates" not in item for item in index["series"])
    assert index["model_links"] == catalog["model_links"]
    assert len(list((target / "series").glob("*.json"))) == len(catalog["series"])

    source_yield = next(item for item in catalog["series"] if item["id"] == "us_10y")
    us_yield = next(item for item in index["series"] if item["id"] == source_yield["id"])
    history = load(target / "series/us_10y.json")
    assert history["database_sha256"] == index["database_sha256"]
    assert history["id"] == us_yield["id"]
    assert us_yield["status"] == source_yield["status"]
    with read_only(tmp_path / DATABASE) as db:
        expected = list(db.execute("SELECT date, value FROM observations WHERE series_id = 'us_10y' ORDER BY date"))
    assert history["points"] == [list(point) for point in expected]
    assert us_yield["point_count"] == sum(value is not None for _, value in expected)
    assert (us_yield["last_date"], us_yield["latest_value"]) == next(
        (day, value) for day, value in reversed(expected) if value is not None
    )

    calendar = load(target / "calendar.json")
    assert calendar["events"] == catalog["events"]
    assert calendar["releases"] == catalog["releases"]


def test_market_assets_reject_tampered_database(tmp_path):
    export(DATA, tmp_path)
    (tmp_path / DATABASE).write_bytes(b"invalid")
    with pytest.raises(ValueError, match="checksum"):
        stage_radar_markets(tmp_path)
    assert not (tmp_path / "radar-markets").exists()
