#!/usr/bin/env python3
"""Check the latest quarterly public 13F for each selected manager (EDGAR fair access)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from roboquant.index_forecast.automation_state import atomic_json

NY = ZoneInfo("America/New_York")
MANAGERS = {
    "1864835": "Metavasi Capital LP",
    "1697233": "GQG Partners LLC",
    "1359262": "Makena Capital Management LLC",
    "1024896": "Cantor Fitzgerald, L. P.",
    "2069260": "Capstone Capital Management Ltd",
    "2097025": "Millennium Capital Advisors, LLC",
}
CUSIPS = {"SKHY": "78392B206", "KORU": "25461A387"}
FORMS = {"13F-HR", "13F-HR/A", "13F-NT", "13F-NT/A"}
OUTPUT = ROOT / "docs/data/overseas-institutional-holdings.json"


class SecClient:
    """Single sequential client, with shared limits across all six filers."""

    def __init__(self, identity):
        self.identity = identity
        self.remaining = 42
        self.next_request = 0.0
        self.deadline = time.monotonic() + 90

    def __call__(self, url):
        if not (
            self.identity.isascii()
            and self.identity.isprintable()
            and re.fullmatch(r".+ +[^\s@]+@[^\s@]+\.[^\s@]+", self.identity)
        ):
            raise OSError("configure SEC_USER_AGENT with a name and contact email")
        delay = max(0.0, self.next_request - time.monotonic())
        if self.remaining <= 0 or time.monotonic() + delay >= self.deadline:
            raise OSError("SEC request budget exhausted or access deferred")
        time.sleep(delay)
        self.remaining -= 1
        self.next_request = time.monotonic() + 0.5
        request = Request(url, headers={"User-Agent": self.identity, "Accept-Encoding": "identity"})
        try:
            with urlopen(request, timeout=8) as response:
                limit = 16 * 1024 * 1024
                body = response.read(limit + 1)
                if len(body) > limit:
                    raise ValueError("SEC response exceeds size limit")
                return body
        except HTTPError as error:
            if error.code in {401, 403, 429, 503}:
                self.remaining = 0
            raise


def _latest_reports(index, cik, now):
    if int(index["cik"]) != int(cik):
        raise ValueError("unexpected filer")
    recent = index["filings"]["recent"]
    fields = ("form", "reportDate", "filingDate", "acceptanceDateTime", "accessionNumber")
    reports = []
    for form, period, filed, timestamp, accession in zip(*(recent[k] for k in fields), strict=True):
        if form not in FORMS:
            continue
        accepted = datetime.fromisoformat(timestamp)
        if accepted.utcoffset() is None:
            raise ValueError("SEC acceptance lacks offset")
        if accepted > now:
            continue
        end = date.fromisoformat(period)
        if (
            not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession)
            or (end.month, end.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}
            or end >= date.fromisoformat(filed)
        ):
            raise ValueError("invalid SEC filing metadata")
        reports.append(
            dict(
                form=form,
                period_end=period,
                filing_date=filed,
                filed_at=accepted.astimezone(NY).isoformat(),
                accession=accession,
            )
        )
    if not reports:
        raise ValueError("no quarterly public reports")
    period = max(r["period_end"] for r in reports)
    latest = sorted(
        (r for r in reports if r["period_end"] == period),
        key=lambda r: (datetime.fromisoformat(r["filed_at"]), r["accession"]),
    )
    if len(latest) > 6 or len({r["accession"] for r in latest}) != len(latest):
        raise ValueError("quarterly filings exceed limits or repeat")
    return latest


def _documents(raw, form):
    docs = {}
    for match in re.finditer(rb"<DOCUMENT>\s*(.*?)</DOCUMENT>", raw, re.S):
        doc = match[1]
        kind = re.search(rb"^<TYPE>([^\r\n]+)", doc, re.M)
        if not kind or kind[1].strip() not in {form.encode(), b"INFORMATION TABLE"}:
            continue
        name = re.search(rb"^<FILENAME>([\w.-]+\.xml)\s*$", doc, re.M | re.I)
        xml = re.search(rb"<XML>\s*(.*?)\s*</XML>", doc, re.S)
        key = kind[1].strip().decode()
        if key in docs or not name or not xml:
            raise ValueError("invalid SEC document")
        root = ET.fromstring(xml[1])
        for element in root.iter():
            element.tag = element.tag.rsplit("}", 1)[-1]
        docs[key] = (name[1].decode(), root)
    return docs


def _positions(cik, report, fetch):
    accession = report["accession"]
    base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}"
    raw = fetch(f"{base}/{accession}.txt")
    if not raw.lstrip().startswith(f"<SEC-DOCUMENT>{accession}.txt".encode()):
        raise ValueError("SEC submission identifier mismatch")
    form = report["form"]
    docs = _documents(raw, form)
    cover = docs[form][1]
    filer = cover.find("headerData/filerInfo")
    if (
        cover.findtext("headerData/submissionType") != form
        or filer is None
        or int(filer.findtext("filer/credentials/cik", "")) != int(cik)
        or datetime.strptime(filer.findtext("periodOfReport", ""), "%m-%d-%Y").date().isoformat()
        != report["period_end"]
    ):
        raise ValueError("cover page identity or quarter mismatch")
    amendment = cover.findtext(".//amendmentType", "").upper()
    if form.endswith("/A") and amendment not in {"RESTATEMENT", "NEW HOLDINGS"}:
        raise ValueError("unrecognized amendment")
    count = int(cover.findtext(".//tableEntryTotal", ""))
    name, table = docs.get("INFORMATION TABLE", ("", None))
    if table is not None and table.tag != "informationTable":
        raise ValueError("unexpected SEC table")
    entries = table.findall("infoTable") if table is not None else []
    if len(entries) != count:
        raise ValueError("incomplete SEC information table")
    positions = {}
    for entry in entries:
        cusip = entry.findtext("cusip", "").strip().upper()
        if not cusip:
            raise ValueError("SEC entry missing CUSIP")
        if (
            cusip not in CUSIPS.values()
            or entry.findtext("putCall")
            or entry.findtext("shrsOrPrnAmt/sshPrnamtType") != "SH"
        ):
            continue
        shares = int(entry.findtext("shrsOrPrnAmt/sshPrnamt", ""))
        value = int(entry.findtext("value", ""))
        if min(shares, value) < 0:
            raise ValueError("negative SEC holding")
        previous = positions.get(cusip, (0, 0))
        positions[cusip] = (previous[0] + shares, previous[1] + value)
    return amendment, positions, f"{base}/xslForm13F_X02/{name}"


def _quarter(cik, reports, fetch):
    if all(r["form"].startswith("13F-NT") for r in reports):
        return {}  # A notice refers readers to another manager's report.
    if any(r["form"].startswith("13F-NT") for r in reports):
        raise ValueError("mixed notice and holdings report")
    holdings = {}
    complete = False
    for report in reports:
        if report["filing_date"] < "2023-01-03":
            raise ValueError("filing predates dollar reporting")
        amendment, positions, url = _positions(cik, report, fetch)
        if report["form"] == "13F-HR" or amendment == "RESTATEMENT":
            holdings.clear()
            complete = True
        elif not complete:
            raise ValueError("additive amendment without full report")
        for symbol, cusip in CUSIPS.items():
            if cusip not in positions:
                continue
            shares, value = positions[cusip]
            prior = holdings.get(symbol, {})
            source = {
                "accession": report["accession"],
                "table_url": url,
                "filing_date": report["filing_date"],
            }
            holdings[symbol] = {
                **report,
                "manager": MANAGERS[cik],
                "table_url": url,
                "shares": shares + prior.get("shares", 0),
                "market_value_usd": value + prior.get("market_value_usd", 0),
            }
            if prior:
                sources = prior.get("source_filings") or [{key: prior[key] for key in source}]
                holdings[symbol]["source_filings"] = [*sources, source]
    return holdings


def export_holdings(output, *, fetch=None, now=None):
    now = now or datetime.now(UTC)
    day = now.astimezone(NY).date().isoformat()
    fetch = fetch or SecClient(os.environ.get("SEC_USER_AGENT", "").strip())
    previous = json.loads(output.read_text()) if output.exists() else {}
    securities = {s: {"cusip": c, "filings": []} for s, c in CUSIPS.items()}
    checks = {}
    for cik, manager in MANAGERS.items():
        saved = {
            s: row
            for s in CUSIPS
            for row in previous.get("securities", {}).get(s, {}).get("filings", [])
            if row["manager"] == manager
        }
        check = dict(previous.get("manager_checks", {}).get(cik, {}))
        try:
            index = json.loads(fetch(f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json"))
            reports = _latest_reports(index, cik, now)
            latest = reports[-1]
            prior_period = max(
                [check.get("period_end", "")] + [r["period_end"] for r in saved.values()]
            )
            if latest["period_end"] < prior_period:
                raise ValueError("SEC index predates stored quarter")
            accessions = [r["accession"] for r in reports]
            # A partial submissions index must not undo a known filing, even when
            # the original v1 snapshot only recorded a position's accession.
            known = {
                r["accession"] for r in saved.values() if r["period_end"] == latest["period_end"]
            }
            if check.get("period_end") == latest["period_end"]:
                known.update(check["accessions"])
            if not known.issubset(accessions):
                raise ValueError("SEC index omits a known filing from the same quarter")
            if accessions != check.get("accessions"):
                saved = _quarter(cik, reports, fetch)
            check = {
                "status": "ready",
                "as_of": day,
                "period_end": latest["period_end"],
                "filing_date": latest["filing_date"],
                "accessions": accessions,
            }
        except (OSError, HTTPException, ValueError, KeyError, TypeError, ET.ParseError) as error:
            print(f"SEC 13F {cik}: {error}", file=sys.stderr)
            if saved and not check.get("as_of"):
                check["as_of"] = previous.get("as_of")
            check["status"] = "stale" if saved or check.get("as_of") else "missing"
        checks[cik] = {**check, "manager": manager}
        for symbol, row in saved.items():
            securities[symbol]["filings"].append(row)
    for security in securities.values():
        security["filings"].sort(key=lambda row: row["filed_at"], reverse=True)
    statuses = {check["status"] for check in checks.values()}
    if statuses == {"ready"}:
        status = "ready"
    elif "ready" in statuses:
        status = "partial"
    else:
        status = "stale" if "stale" in statuses else "missing"
    data = {
        "schema_version": 1,
        "coverage": "selected_filings",
        "status": status,
        "as_of": max((c["as_of"] for c in checks.values() if c.get("as_of")), default=None),
        "manager_checks": checks,
        "securities": securities,
    }
    if previous != data:
        atomic_json(output, data, indent=2)
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    data = export_holdings(parser.parse_args().output)
    print(f"SEC 13F status={data['status']} as_of={data['as_of']}")


if __name__ == "__main__":
    main()
