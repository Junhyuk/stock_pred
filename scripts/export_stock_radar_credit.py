"""Stage the native app's credit observation using only FSC dataset 15094809."""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from datetime import date, datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import unquote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

FILENAME = "stock-radar-credit-v1.json"
API = "https://apis.data.go.kr/1160100/service/GetKofiaStatisticsInfoService/getGrantingOfCreditBalanceInfo"
AMOUNTS = ("total_krw", "kospi_krw", "kosdaq_krw")
API_AMOUNTS = ("crdTrFingWhl", "crdTrFingScrs", "crdTrFingKosdaq")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_json(url, limit):
    request = Request(url, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
    with build_opener(NoRedirect()).open(request, timeout=12) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("excessive response size")
    return json.loads(data)


def integer(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        return int(value)
    raise ValueError("invalid integer")


def validate(row, today):
    if set(row) != {"as_of_date", *AMOUNTS}:
        raise ValueError("unexpected fields")
    day = date.fromisoformat(row["as_of_date"])
    if day.isoformat() != row["as_of_date"] or day > today:
        raise ValueError("invalid reference date")
    values = [row[k] for k in AMOUNTS]
    if any(type(v) is not int or v < 0 or v > 2**63 - 1 for v in values):
        raise ValueError("invalid KRW amount")
    total, kospi, kosdaq = values
    if total == 0 or abs(total - kospi - kosdaq) > 1_000_000:
        raise ValueError("market totals do not reconcile")
    return row


def confirm_amount_unit(key, fetch):
    # The official guide's three amounts for this date agree, in KRW, with the
    # same-day market breakdown published to million-won precision. Do not use
    # these reference values as observations or infer the unit from magnitude.
    query = urlencode({"serviceKey": unquote(key), "resultType": "json", "numOfRows": 2,
                       "pageNo": 1, "basDt": "20260828"})
    response = fetch(API + "?" + query, 64 * 1024)["response"]
    body = response["body"]
    if response["header"]["resultCode"] not in ("00", "0000") or integer(body["totalCount"]) != 1:
        raise ValueError("missing official reference row")
    item = body["items"]["item"]
    if isinstance(item, list) and len(item) == 1:
        item = item[0]
    if not isinstance(item, dict) or str(item["basDt"]) != "20260828":
        raise ValueError("unexpected reference date")
    guide_amounts = (33_337_971_124_201, 26_386_088_993_063, 6_951_882_131_138)
    if any(abs(integer(item[name]) - reference) > 1_000_000
           for name, reference in zip(API_AMOUNTS, guide_amounts, strict=True)):
        raise ValueError("API does not match the documented denomination")


def latest_from_api(key, today, fetch):
    first = today - timedelta(days=30)
    query = urlencode({"serviceKey": unquote(key), "resultType": "json", "numOfRows": 64,
                       "pageNo": 1, "beginBasDt": first.strftime("%Y%m%d"), "endBasDt": today.strftime("%Y%m%d")})
    response = fetch(API + "?" + query, 256 * 1024)["response"]
    if response["header"]["resultCode"] not in ("00", "0000"):
        raise ValueError("upstream reported failure")
    body = response["body"]
    count = integer(body["totalCount"])
    if count == 0:
        return None
    rows = body["items"]["item"]
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list) or not 1 <= len(rows) == count <= 64:
        raise ValueError("incomplete date range")
    observations = {}
    for item in rows:
        raw_day = str(item["basDt"])
        if not re.fullmatch(r"[0-9]{8}", raw_day):
            raise ValueError("invalid basis date")
        day = datetime.strptime(raw_day, "%Y%m%d").date()
        if day < first or day in observations:
            raise ValueError("invalid or duplicate reference date")
        row = {"as_of_date": day.isoformat()}
        row.update((name, integer(item[source])) for name, source in zip(AMOUNTS, API_AMOUNTS, strict=True))
        observations[day] = validate(row, today)
    return observations[max(observations)]


def previous_observation(base_url, today, fetch):
    all_missing = True
    for attempt in range(3):
        try:
            prior = fetch(f"{base_url.rstrip('/')}/{FILENAME}?check={time.time_ns()}", 2048)
            if set(prior) != {"schema_version", "observation"} or type(prior["schema_version"]) is not int or prior["schema_version"] != 1:
                raise ValueError("invalid previous feed")
            return None if prior["observation"] is None else validate(prior["observation"], today)
        except HTTPError as exc:
            if exc.code != 404:
                all_missing = False
        except (OSError, HTTPException, ValueError, KeyError, TypeError):
            all_missing = False
        if attempt < 2:
            time.sleep(attempt + 1)
    if all_missing:
        return None
    raise RuntimeError("Unable to validate the previous public credit feed")


def stage_credit(directory, base_url, key, today, *, fetch=read_json):
    prior = previous_observation(base_url, today, fetch)
    latest = None
    if key:
        step = "reference date and denomination check"
        try:
            confirm_amount_unit(key, fetch)
            step = "recent official observations"
            latest = latest_from_api(key, today, fetch)
            if latest is None:
                print("::warning::No recent official credit observations are available.")
        except HTTPError as error:
            print(f"::warning::Official credit API HTTP {error.code} during {step}.")
        except (OSError, HTTPException, ValueError, TypeError, KeyError):
            # Network exceptions, field values and the request URL can contain the key.
            print(f"::warning::Official credit API request or validation failed during {step}.")
    else:
        print("::warning::Official credit API credential is unavailable.")
    row = prior
    if latest and (not prior or latest["as_of_date"] >= prior["as_of_date"]):
        row = latest
        print("Validated official API observation for", row["as_of_date"], *(row[k] for k in AMOUNTS))
    dest = directory / FILENAME
    temp = dest.with_suffix(".tmp")
    temp.write_text(json.dumps({"schema_version": 1, "observation": row}, separators=(",", ":")) + "\n")
    temp.replace(dest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--previous-base-url", required=True)
    args = parser.parse_args()
    stage_credit(args.output_dir, args.previous_base_url, os.getenv("DATA_GO_KR_SERVICE_KEY", "").strip(),
                 datetime.now(ZoneInfo("Asia/Seoul")).date())
