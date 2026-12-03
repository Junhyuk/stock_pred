#!/usr/bin/env python3
"""Read-only probe of FreeSIS 신용거래융자 balances from a hosted runner."""

import argparse
import json
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
URL = "https://freesis.kofia.or.kr/meta/getMetaDataList.do"
MILLION = 1_000_000


def read_table(first: date, last: date, divisor: int) -> dict[date, tuple[int, int, int]]:
    query = {"dmSearch": {
        "OBJ_NM": "STATSCU0100000070BO", "tmpV1": "D", "tmpV40": str(divisor),
        "tmpV41": "1", "tmpV45": first.strftime("%Y%m%d"), "tmpV46": last.strftime("%Y%m%d"),
    }}
    request = Request(URL, data=json.dumps(query).encode(), headers={
        "Accept": "application/json", "Content-Type": "application/json",
        "Referer": "https://freesis.kofia.or.kr/", "User-Agent": "roboquant-credit-research/1.0",
    })
    with urlopen(request, timeout=15) as response:
        if response.geturl() != URL or response.headers.get_content_type() != "application/json":
            raise ValueError("Unexpected FreeSIS response URL or content type")
        raw = response.read(512_001)
    if len(raw) > 512_000:
        raise ValueError("FreeSIS response exceeds size limit")
    rows = json.loads(raw)["ds1"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("Missing recent FreeSIS ds1 rows")
    observations = {}
    for row in rows:
        if not isinstance(row, dict) or not re.fullmatch(r"[0-9]{8}", str(row.get("TMPV1", ""))):
            raise ValueError("Malformed FreeSIS date")
        day = date.fromisoformat(row["TMPV1"])
        if day in observations or not first <= day <= last:
            raise ValueError("Duplicate or out-of-range observation")
        amounts = tuple(row[f"TMPV{i}"] for i in (2, 3, 4))
        if any(type(v) is not int or v <= 0 for v in amounts):
            raise ValueError("Expected positive integer total and market balances")
        if abs(amounts[0] - amounts[1] - amounts[2]) > 1:
            raise ValueError("Market split does not reconcile with total")
        observations[day] = amounts
    return observations


def table_probe(today: date) -> None:
    observations = read_table(today - timedelta(days=10), today, MILLION)
    latest = max(observations)
    # The API returns an empty unit label. Cross-check the requested divisor
    # against the published same-date total, or against an explicit whole-KRW query.
    published = json.loads((ROOT / "docs/data/margin_credit_chart.json").read_bytes())["latest_total"]
    known_day = date.fromisoformat(published["date"])
    if known_day in observations and observations[known_day][0] * MILLION == published["balance_krw"]:
        basis = f"published total for {known_day}"
    else:
        whole = read_table(latest, latest, 1)[latest]
        if any(abs(millions * MILLION - won) >= MILLION for millions, won in zip(observations[latest], whole)):
            raise ValueError("Official whole-KRW query does not confirm the million-KRW unit")
        basis = f"whole-KRW comparison for {latest}"
    print(f"FreeSIS table verified: rows={len(observations)} latest={latest} unit=million_KRW "
          f"fields=TMPV1..TMPV4 sum_tolerance=1 unit_check={basis}")


def summary_probe() -> None:
    # Load the project's stdlib collector directly to avoid the research package's ML imports.
    sys.path.insert(0, str(ROOT / "src/roboquant/index_forecast"))
    import official_credit

    content, received = official_credit._read(official_credit.FREESIS_URL)
    row = official_credit._summary(content, as_of=received, received=received)
    print(f"FreeSIS summary verified: date={row['observation_date']} unit={row['unit']} scope=national")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary-only", action="store_true", help="Probe the official national summary")
    args = parser.parse_args()
    if args.summary_only:
        summary_probe()
    else:
        table_probe(datetime.now(ZoneInfo("Asia/Seoul")).date())
