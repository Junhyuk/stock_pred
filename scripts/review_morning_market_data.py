#!/usr/bin/env python3
"""Verify and stage the bounded morning market release against its checked-out parent."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from roboquant.research_publication import CLOSE_FILES, KR_MARKETS, verified_market_closes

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


def source_checks(directory, now):
    """Distinguish a provider reply on this check date from a preserved chart."""
    kst = ZoneInfo("Asia/Seoul")
    def read(name):
        return json.loads((directory / name).read_bytes())

    def today(stamp):
        if not stamp:
            return False
        value = datetime.fromisoformat(stamp)
        return value.utcoffset() is not None and value <= now and value.astimezone(kst).date() == now.astimezone(kst).date()

    def coverage(results):
        return "verified" if all(results) else "partial" if any(results) else "retained"

    prices = read(PRICES)
    rates = read("market_indicators_status.json")
    credit = read("margin_credit_chart.json").get("official_last_check") or {}
    cfd = read("cfd_status.json")
    holdings = read("overseas-institutional-holdings.json")
    checks = holdings.get("manager_checks", {})
    filing_day = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    routes = cfd.get("input_sources") or {}
    return {
        "overseas_prices": coverage([today(prices.get("checked_at")) and
            prices["instruments"].get(symbol, {}).get("status") == "ready" for symbol in ("SKHY", "KORU")]),
        "market_indicators": coverage([today(credit.get("checked_at")) and credit.get("source_available") is True
            and credit.get("status") == "success" and credit.get("coverage") == "full",
            *(today(rates.get("checked_at")) and rates["sources"].get(name, {}).get("status") == "ready"
              for name in ("kr_yields", "us_yields"))]),
        "cfd": coverage([today(cfd.get("checked_at")) and (routes.get(name) == "direct" or
            (routes.get(name) == "local_receipt" and today(cfd.get("fallback_checked_at"))))
            for name in ("board", "domestic", "with_margin", "without_margin")]),
        "sec": coverage([r.get("status") == "ready" and r.get("as_of") == filing_day for r in checks.values()]
                        + [False] * max(0, 6 - len(checks))),
    }


def review(phase):
    paths = [str(DATA / name) for name in MARKET_FILES]
    close_paths = [str(DATA / name) for name in CLOSE_FILES]
    if phase == "forecast":
        # The checkout is pinned to the early commit. Only the derived catalog
        # may change here when fresh forecast links or secondary context appear.
        subprocess.run(["git", "diff", "--exit-code", "HEAD", "--", *paths[:-1], *close_paths], check=True)
    for name, path in zip(MARKET_FILES, paths, strict=True):
        original = subprocess.check_output(["git", "show", f"HEAD:{path}"])
        verify(name, json.loads(original), json.loads(Path(path).read_bytes()))
    old_raw, old_receipt = (subprocess.check_output(["git", "show", f"HEAD:{path}"]) for path in close_paths)
    old = verified_market_closes(old_raw, json.loads(old_receipt))
    new = verified_market_closes(Path(close_paths[0]).read_bytes(), json.loads(Path(close_paths[1]).read_bytes()))
    verify(CLOSE_FILES[0], old, new)
    for market in KR_MARKETS:
        before = old["markets"].get(market, {})
        after = new["markets"].get(market, {})
        if (after.get("session_date") or "") < (before.get("session_date") or ""):
            raise ValueError(f"{market} closing date would regress")
    if phase == "market":
        paths.extend(close_paths)
        subprocess.run(["git", "add", "--", *paths], check=True)
        staged = subprocess.check_output(["git", "diff", "--cached", "--name-only", "-z"])
        if set(staged.decode().split("\0")) - {"", *paths}:
            raise ValueError("unexpected path staged for morning market publication")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("market", "forecast", "sources"))
    phase = parser.parse_args().phase
    if phase == "sources":
        print(json.dumps(source_checks(DATA, datetime.now(UTC)), separators=(",", ":")))
    else:
        review(phase)
