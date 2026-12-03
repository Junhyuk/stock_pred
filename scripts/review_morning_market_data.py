#!/usr/bin/env python3
"""Verify and stage the bounded morning market release against its checked-out parent."""
from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime
from pathlib import Path

DATA = Path("docs/data")
PRICES = "overseas-market-prices.json"
HISTORY = "market-chart-history.json"
CATALOG = "market-indicator-catalog.json"
MARKET_FILES = (PRICES, HISTORY, "unofficial_numerics.json", "margin_credit_chart.json",
                "market_indicators_status.json", "derivative-sector-statistics.json",
                "cfd_market_history.json", "cfd_frees_is_history.json", "cfd_status.json",
                "overseas-institutional-holdings.json", CATALOG)


def verify(name, old, new):
    if old["schema_version"] != new["schema_version"]:
        raise ValueError(f"{name} schema mismatch")
    if name == PRICES:
        for symbol in ("SKHY", "KORU"):
            before = old["instruments"][symbol]
            after = new["instruments"][symbol]
            if (after.get("last_session") or "") < (before.get("last_session") or ""):
                raise ValueError(f"{symbol} would regress to an older session")
        if new["expected_session"] < old["expected_session"]:
            raise ValueError("overseas price check would regress")
    if name in (HISTORY, CATALOG) and new["as_of_date"] < old["as_of_date"]:
        raise ValueError(f"{name} as-of date would regress")
    for field in ("generated_at", "checked_at", "received_at", "snapshot_received_at"):
        if old.get(field) and (not new.get(field) or
                datetime.fromisoformat(new[field]) < datetime.fromisoformat(old[field])):
            raise ValueError(f"{name} {field} would regress")


def review(phase):
    paths = [str(DATA / name) for name in MARKET_FILES]
    if phase == "forecast":
        # The checkout is pinned to the early commit. Only the derived catalog
        # may change here when fresh forecast links or secondary context appear.
        subprocess.run(["git", "diff", "--exit-code", "HEAD", "--", *paths[:-1]], check=True)
    for name, path in zip(MARKET_FILES, paths, strict=True):
        original = subprocess.check_output(["git", "show", f"HEAD:{path}"])
        verify(name, json.loads(original), json.loads(Path(path).read_bytes()))
    if phase == "market":
        subprocess.run(["git", "add", "--", *paths], check=True)
        staged = subprocess.check_output(["git", "diff", "--cached", "--name-only", "-z"])
        if set(staged.decode().split("\0")) - {"", *paths}:
            raise ValueError("unexpected path staged for morning market publication")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("market", "forecast"))
    review(parser.parse_args().phase)
