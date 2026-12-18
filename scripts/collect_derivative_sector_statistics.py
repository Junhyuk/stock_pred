#!/usr/bin/env python3
"""Collect the FSC's published, non-trust derivatives transaction amounts by sector."""

import argparse
import calendar
import json
import os
import re
import sys
import time
from datetime import UTC, date, datetime
from http.client import IncompleteRead
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import unquote, urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

SCHEMA = "derivative_sector_statistics_v1"
SOURCE_URL = "https://www.data.go.kr/data/15061288/openapi.do"
ENDPOINT = "https://apis.data.go.kr/1160100/service/GetDeriBusiInfoService/getDeriBusiTrusExclTota"
TITLE = "파생상품_총괄(신탁제외)_파생상품거래규모"
PUBLISHER_CODE = "120000S"
FIELDS = {"bank": "bnkDrvpTrAmt", "securities": "scrtDrvpTrAmt",
          "insurance": "isuDrvpTrAmt", "other": "etcDrvpTrAmt"}
LABELS = {"A": "전체", "A1": "장내", "A2": "장외(신용 제외)"}
ROOT = Path(__file__).resolve().parents[1]


def quarter_end(month: str) -> date:
    if not re.fullmatch(r"[0-9]{4}(03|06|09|12)", month):
        raise ValueError("Expected a quarter-end month YYYYMM")
    year, mm = int(month[:4]), int(month[4:])
    return date(year, mm, calendar.monthrange(year, mm)[1])


def prior_quarter(month: str) -> str:
    day = quarter_end(month)
    return f"{day.year - (day.month == 3):04}{(day.month - 4) % 12 + 1:02}"


def integer(raw) -> int:
    if isinstance(raw, bool) or not re.fullmatch(r"[0-9]+", str(raw)):
        raise ValueError("Invalid unsigned integer in FSC derivatives table")
    return int(raw)


class SourceUnavailable(ValueError):
    """Safe reason for a failing transport request, with no query string or service key."""


def fetch(month: str, key: str, *, deadline: float | None = None) -> list[dict]:
    query = urlencode({"serviceKey": unquote(key), "basYm": month, "title": TITLE,
                       "fncoCd": PUBLISHER_CODE, "resultType": "json", "pageNo": 1, "numOfRows": 10})
    request = Request(ENDPOINT + "?" + query, headers={"Accept": "application/json"})
    if deadline is None:
        deadline = time.monotonic() + 90
    failure = "request budget exhausted"
    for delay, timeout in ((0, 10), (2, 15), (6, 20)):
        if deadline - time.monotonic() <= delay:
            break
        if delay:
            time.sleep(delay)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            with urlopen(request, timeout=min(timeout, remaining)) as response:
                raw = response.read(6_000_001)
        except HTTPError as exc:
            if exc.code not in (408, 429, 500, 502, 503, 504):
                raise SourceUnavailable(f"FSC {month} HTTP {exc.code}") from None
            failure = f"HTTP {exc.code}"
        except (OSError, IncompleteRead):
            failure = "transport timeout or disconnect"
        else:
            return parse_table(raw)
    raise SourceUnavailable(f"FSC {month} {failure}")


def parse_table(raw: bytes) -> list[dict]:
    if len(raw) > 6_000_000:
        raise ValueError("Oversized FSC derivatives receipt")
    result = json.loads(raw)["response"]
    if result["header"]["resultCode"] not in ("00", "0000"):
        raise ValueError("FSC derivatives service returned an error")
    tables = result["body"]["tableList"]
    if not isinstance(tables, list):
        raise ValueError("Invalid FSC derivatives table collection")
    if not tables:
        return []
    table, = tables
    if table["title"] != TITLE:
        raise ValueError("Unexpected FSC derivatives table title")
    count = integer(table["totalCount"])
    if count == 0:
        return []
    rows = table["items"]["item"]
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError("Incomplete FSC derivative period table")
    return rows


def observation(month: str, rows: list[dict]) -> dict:
    """Use the labeled aggregate; individual institutions repeat their amount in all columns."""
    common = {}
    seen = set()
    firms = set()
    for row in rows:
        code, kind = row["fncoCd"], row["drvpTrDcd"]
        if row["basYm"] != month or not code or (code, kind) in seen:
            raise ValueError("Invalid period, missing institution, or duplicate FSC row")
        seen.add((code, kind))
        if code != PUBLISHER_CODE:
            if kind == "A":
                firms.add(code)
            continue
        if (row["fncoNm"] != "공통(파생상품)" or row.get("crno")
                or kind not in LABELS or row["drvpTrDcdNm"] != LABELS[kind]):
            raise ValueError("Unexpected FSC sector aggregate identity or definition")
        common[kind] = {k: integer(row[col]) for k, col in FIELDS.items()}
    if set(common) != set(LABELS):
        raise ValueError("Incomplete FSC sector aggregate")
    for sector, total in common["A"].items():
        # Source figures can round each venue to the nearest million won.
        if abs(total - common["A1"][sector] - common["A2"][sector]) > 1_000_000:
            raise ValueError("FSC aggregate does not reconcile across venues")
    values = common["A"]
    point = {"reference_month": month, "date": quarter_end(month).isoformat(),
             "amounts_krw": {k: str(v) for k, v in {"total": sum(values.values()), **values}.items()}}
    if firms:
        point["reported_institutions"] = len(firms)
    return point


def refresh(output: Path, month: str, quarters: int, key: str, *, find_latest=False) -> dict:
    quarter_end(month)
    old = json.loads(output.read_bytes()) if output.is_file() else {
        "schema_version": SCHEMA, "source": "금융위원회·금융감독원", "source_url": SOURCE_URL,
        "table_title": TITLE, "aggregate_fnco_cd": PUBLISHER_CODE,
        "date_basis": "reference_month", "unit": "KRW", "observations": [],
    }
    if (old["schema_version"] != SCHEMA or old["aggregate_fnco_cd"] != PUBLISHER_CODE
            or old["table_title"] != TITLE or old["unit"] != "KRW"):
        raise ValueError("Cannot extend an incompatible derivatives artifact")
    observations = {r["reference_month"]: r for r in old["observations"]}
    if len(observations) != len(old["observations"]):
        raise ValueError("Duplicate reference month in derivatives artifact")
    found = 0
    deadline = time.monotonic() + 90
    # Quarterly source can lag the most recently ended quarter.
    for _ in range(quarters + (3 if find_latest else 0)):
        rows = fetch(month, key, deadline=deadline)
        if rows:
            point = observation(month, rows)
            previous = observations.get(month, {})
            if any(previous.get(k) != v for k, v in point.items()):
                observations[month] = {**point, "received_at": datetime.now(UTC).isoformat()}
            found += 1
        elif not find_latest or found:
            # A missing source period never erases a reviewed observation.
            if not find_latest or month in observations:
                break
        if found == quarters:
            break
        month = prior_quarter(month)
    if not found and not observations:
        raise ValueError("No verified quarterly derivatives observations")
    updated = {**old, "observations": [observations[k] for k in sorted(observations)]}
    if updated != old:
        output.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile("w", dir=output.parent, encoding="utf-8", delete=False) as file:
            json.dump(updated, file, ensure_ascii=False, separators=(",", ":"))
            file.write("\n")
        os.replace(file.name, output)
    return updated


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "docs/data/derivative-sector-statistics.json")
    parser.add_argument("--month", help="An explicit quarter-end YYYYMM")
    parser.add_argument("--quarters", type=int, default=2, choices=range(1, 21), metavar="1..20")
    args = parser.parse_args()
    today = datetime.now(ZoneInfo("Asia/Seoul")).date()
    quarter = f"{today.year}{((today.month - 1) // 3 + 1) * 3:02}"
    latest = quarter if quarter_end(quarter) < today else prior_quarter(quarter)
    try:
        key = os.environ.get("DATA_GO_KR_SERVICE_KEY", "").strip()
        if not key:
            raise ValueError("DATA_GO_KR_SERVICE_KEY is unavailable")
        data = refresh(args.output, args.month or latest, args.quarters, key, find_latest=not args.month)
        print(f"Derivatives: {len(data['observations'])} verified reference months, "
              f"latest {data['observations'][-1]['reference_month']}")
    except SourceUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # Only locally generated errors are displayed. HTTP errors above are sanitized.
        print(f"Derivatives collection failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
