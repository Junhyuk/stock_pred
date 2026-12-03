#!/usr/bin/env python3
"""Refresh official CFD posting status and optionally reviewed public balance aggregates."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from functools import cache, wraps
from http.client import HTTPException
from pathlib import Path
from shutil import which
from time import sleep
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

if __package__:
    from .collect_cfd_research import (
        KOFIA_INDEX_URL,
        _official_ref,
        discover_disclosures,
        parse_pdf,
    )
    from .collect_frees_is_cfd import fetch_total as fetch_frees_is_total
else:
    from collect_cfd_research import KOFIA_INDEX_URL, _official_ref, discover_disclosures, parse_pdf
    from collect_frees_is_cfd import fetch_total as fetch_frees_is_total

from roboquant.index_forecast.automation_state import atomic_json
from roboquant.index_forecast.market_calendar import exchange_schedule

KST = ZoneInfo("Asia/Seoul")
HISTORY = "cfd_market_history.json"
STATUS = "cfd_status.json"
FREESIS_HISTORY = "cfd_frees_is_history.json"
FREESIS_DEFINITIONS = ("with_margin", "without_margin")
FREESIS_SCOPE_FIELDS = (
    ("buy_krw", "sell_krw", "total_krw"),
    ("kospi_buy_krw", "kospi_sell_krw", "kospi_krw"),
    ("kosdaq_buy_krw", "kosdaq_sell_krw", "kosdaq_krw"),
)
FREESIS_FIELDS = tuple(field for scope in FREESIS_SCOPE_FIELDS for field in scope)
FREESIS_TOTAL_FIELDS = tuple(scope[2] for scope in FREESIS_SCOPE_FIELDS)
FREESIS_SIDE_FIELDS = tuple(field for scope in FREESIS_SCOPE_FIELDS for field in scope[:2])
MARKETS = ("KOSPI", "KOSDAQ")
DOCUMENT_FIELDS = ("posted_date", "received_at", "source_url", "document_sha256")
MARKET_FIELDS = ("date", *DOCUMENT_FIELDS, "value_krw", "valid_count")
MAX_POINTS = 756
MAX_AMOUNT = 2**53 - 1  # Public values are read by JavaScript as numbers.
DISCLOSURE_UNIT_KRW = 10_000
FREESIS_BASE = "https://freesis.kofia.or.kr/stat/FreeSIS.do?parentDivId=MSIS30060000000000"
OFFICIAL_LINKS = {
    "domestic_names": KOFIA_INDEX_URL,
    "total_with_margin": FREESIS_BASE
    + "&serviceId=STATDRV0100000320&divisionId=MSIS30060010000000",
    "total_without_margin": FREESIS_BASE
    + "&serviceId=STATDRV0100000310&divisionId=MSIS30060020000000",
}


RECEIPT_SCHEMA = "cfd_official_receipt_v1"
SOURCE_ERRORS = (OSError, ValueError, HTTPException)


def _retry_transport(fetch):
    @wraps(fetch)
    def retry(*args):
        try:
            return fetch(*args)
        except HTTPError as exc:
            if exc.code not in (408, 429, 500, 502, 503, 504):
                raise
        except (OSError, HTTPException):
            pass
        sleep(1)
        return fetch(*args)
    return retry


@_retry_transport
def fetch_official(url):
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=6) as response:
        if response.geturl() != url:
            raise ValueError("unexpected KOFIA response origin")
        payload = response.read((10 << 20) + 1)
    if len(payload) > 10 << 20:
        raise ValueError("official response exceeds allowed size")
    return payload


def _read(path):
    try:
        payload = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _iso_day(value):
    try:
        return date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False


def _receipt(value):
    try:
        received = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return received if received.utcoffset() is not None else None


def _valid_amount(value):
    return type(value) is int and 0 <= value <= MAX_AMOUNT


def _valid_detail_url(value):
    try:
        return isinstance(value, str) and _official_ref(value, "view") is not None
    except ValueError:
        return False


def _valid_market_point(row):
    if not isinstance(row, dict):
        return False
    day, posted = row.get("date"), row.get("posted_date")
    received = _receipt(row.get("received_at"))
    source = row.get("source_url")
    amount, count = row.get("value_krw"), row.get("valid_count")
    digest = row.get("document_sha256")
    return (
        _iso_day(day) and _iso_day(posted) and received is not None
        and day <= posted <= received.astimezone(KST).date().isoformat()
        and _valid_detail_url(source)
        and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None
        and _valid_amount(amount) and amount % DISCLOSURE_UNIT_KRW == 0
        and _valid_amount(count) and count > 0
    )


def _market_history(path):
    stored = _read(path)
    snapshots = stored.get("markets")
    history = {market: {} for market in MARKETS}
    if (stored.get("schema_version") != "cfd_market_history_v1" or stored.get("unit") != "KRW"
            or not isinstance(snapshots, dict)):
        return history
    for market, points in history.items():
        rows = snapshots.get(market)
        if isinstance(rows, list):
            for row in rows:
                if _valid_market_point(row):
                    points[row["date"]] = {key: row[key] for key in MARKET_FIELDS}
    first, second = (history[market] for market in MARKETS)
    paired = {
        day for day in first.keys() & second.keys()
        if all(first[day][key] == second[day][key] for key in DOCUMENT_FIELDS)
    }
    return {market: {day: points[day] for day in sorted(paired)} for market, points in history.items()}


def _previous_krx(today):
    _, sessions = exchange_schedule("XKRX", today - timedelta(days=14), today - timedelta(days=1))
    return sessions[-1].date().isoformat()


def _canonical_url(url):
    return f"https://www.kofia.or.kr/brd/m_198/view.do?seq={_official_ref(url, 'view')}"


def _public_entry(item):
    return {
        "observation_date": item.observation_date,
        "posted_date": item.posted_date,
        "source_url": _canonical_url(item.source_url),
    }


def _prior_declaration(value, today):
    if not isinstance(value, dict):
        return None
    day, posted, source = (value.get(key) for key in ("observation_date", "posted_date", "source_url"))
    if (_iso_day(day) and _iso_day(posted) and day <= posted <= today.isoformat()
            and _valid_detail_url(source)):
        return {"observation_date": day, "posted_date": posted, "source_url": source}
    return None


def _merge_aggregate(history, item, raw, received_at):
    rows = parse_pdf(raw, item.observation_date)
    if any(row.market not in MARKETS or not _valid_amount(row.value_krw)
           or row.value_krw % DISCLOSURE_UNIT_KRW for row in rows):
        raise ValueError("Invalid domestic CFD amount or market")
    blocks = {market: [row for row in rows if row.market == market] for market in MARKETS}
    if not all(blocks.values()):
        raise ValueError("CFD disclosure did not contain both domestic markets")
    digest = hashlib.sha256(raw).hexdigest()
    points = {
        market: {
            "date": item.observation_date,
            "posted_date": item.posted_date,
            "received_at": received_at.isoformat(timespec="seconds"),
            "source_url": _canonical_url(item.source_url),
            "document_sha256": digest,
            "value_krw": sum(row.value_krw for row in block),
            "valid_count": len(block),
        }
        for market, block in blocks.items()
    }
    if not all(_valid_market_point(point) for point in points.values()):
        raise ValueError("Invalid domestic CFD document provenance or aggregate")
    return _merge_market_pair(history, points)


def _merge_market_pair(history, points):
    day = points[MARKETS[0]]["date"]
    existing = history[MARKETS[0]].get(day)
    if existing:
        incoming = points[MARKETS[0]]
        def revision(row):
            return (row["posted_date"], int(_official_ref(row["source_url"], "view")), _receipt(row["received_at"]))
        if revision(incoming) < revision(existing):
            return False
        if (_canonical_url(existing["source_url"]) == _canonical_url(incoming["source_url"])
                and existing["posted_date"] == incoming["posted_date"]
                and existing["document_sha256"] == incoming["document_sha256"]
                and all(history[m][day][k] == points[m][k] for m in MARKETS for k in ("value_krw", "valid_count"))):
            return False
    for market in MARKETS:
        history[market][day] = points[market]
    return True


def _valid_sides(row):
    for buy, sell, total in FREESIS_SCOPE_FIELDS:
        values = (row.get(buy), row.get(sell), row.get(total))
        if not all(_valid_amount(value) for value in values):
            return False
        if values[0] + values[1] != values[2]:
            return False
    return (row["kospi_buy_krw"] + row["kosdaq_buy_krw"] <= row["buy_krw"]
            and row["kospi_sell_krw"] + row["kosdaq_sell_krw"] <= row["sell_krw"])


def _frees_is_point(row, *, allow_legacy=False):
    if not isinstance(row, dict) or not _iso_day(row.get("date")):
        raise ValueError("Invalid FreeSIS observation date")
    if _valid_sides(row):
        fields = FREESIS_FIELDS
    elif (allow_legacy and all(_valid_amount(row.get(field)) for field in FREESIS_TOTAL_FIELDS)
          and not any(field in row for field in FREESIS_SIDE_FIELDS)
          and row["kospi_krw"] + row["kosdaq_krw"] <= row["total_krw"]):
        fields = FREESIS_TOTAL_FIELDS
    else:
        raise ValueError("Invalid or unreconciled FreeSIS KRW balances")
    return {"date": row["date"], **{field: row[field] for field in fields}}


def _frees_is_start(previous, today, expected):
    latest = date.fromisoformat(expected)
    year = latest.year - 2
    anniversary = latest.replace(year=year, day=min(latest.day, monthrange(year, latest.month)[1]))
    baseline = date.fromisoformat(_previous_krx(anniversary + timedelta(days=1)))
    overlap = today - timedelta(days=21)
    _, sessions = exchange_schedule("XKRX", baseline, overlap - timedelta(days=1))
    required = {session.date().isoformat() for session in sessions}
    if required.issubset({day for day, row in previous.items() if _valid_sides(row)}):
        return overlap.isoformat()
    return baseline.isoformat()


def _frees_is_history(stored):
    snapshots = stored.get("series")
    history = {definition: {} for definition in FREESIS_DEFINITIONS}
    if (stored.get("schema_version") != "cfd_frees_is_history_v1" or stored.get("unit") != "KRW"
            or not isinstance(snapshots, dict)):
        return history
    for definition, points in history.items():
        rows = snapshots.get(definition)
        if isinstance(rows, list):
            for row in rows:
                try:
                    point = _frees_is_point(row, allow_legacy=True)
                except ValueError:
                    continue
                points[point["date"]] = point
    return history


def _session_dates(first, last):
    _, sessions = exchange_schedule("XKRX", first, last)
    return {session.date().isoformat() for session in sessions}


def _session_gaps(points, last):
    if not points or not last or min(points) >= last:
        return []
    return sorted(_session_dates(min(points), last).difference(points))


def _board_disclosures(fetch, today, points, expected, backfill):
    # Revisit the recent listings for corrections and walk back to any older hole.
    first = (today - timedelta(days=7)).isoformat()
    gaps = _session_gaps(points, expected)
    if gaps:
        first = min(first, gaps[0])
    by_day = {}
    seen = set()
    incomplete = False
    for page in range(1, MAX_POINTS + 1):
        try:
            raw = fetch(KOFIA_INDEX_URL if page == 1 else f"{KOFIA_INDEX_URL}?page={page}")
            listed = discover_disclosures(raw.decode("utf-8"), limit=100)
        except SOURCE_ERRORS:
            incomplete = True
            break
        fresh = [item for item in listed if item.document_ref not in seen]
        if not fresh:
            break
        for item in fresh:
            seen.add(item.document_ref)
            if item.posted_date > today.isoformat():
                continue
            old = by_day.get(item.observation_date)
            if old is None or (item.posted_date, int(item.document_ref)) > (old.posted_date, int(old.document_ref)):
                by_day[item.observation_date] = item
        if (not backfill or len(listed) < 10
                or min(item.observation_date for item in fresh) <= first):
            break
    return [by_day[day] for day in sorted(by_day, reverse=True)], incomplete


def _load_local_receipt(path, clock):
    if path is None or not Path(path).exists():
        return {}, "missing" if path else "not_configured"
    try:
        if Path(path).stat().st_size > 2 << 20:
            raise ValueError("oversize CFD receipt")
        data = _read(Path(path))
        checked = _receipt(data.get("checked_at"))
        if (set(data) != {"schema_version", "unit", "sources", "checked_at", "latest", "markets", "series"}
                or data.get("schema_version") != RECEIPT_SCHEMA or data.get("unit") != "KRW"
                or data.get("sources") != OFFICIAL_LINKS or checked is None or checked > clock):
            raise ValueError("invalid CFD receipt origin, unit or clock")
        today = checked.astimezone(KST).date()
        latest = _prior_declaration(data.get("latest"), today)
        if (not latest or data["latest"] != latest or latest["source_url"] != _canonical_url(latest["source_url"])
                or set(data["markets"]) != set(MARKETS) or set(data["series"]) != set(FREESIS_DEFINITIONS)):
            raise ValueError("invalid CFD receipt declaration")
        markets = {}
        for market in MARKETS:
            rows = data["markets"][market]
            if not isinstance(rows, list) or not 0 < len(rows) <= MAX_POINTS:
                raise ValueError("invalid domestic series")
            by_day = {}
            for row in rows:
                if (not _valid_market_point(row) or set(row) != set(MARKET_FIELDS)
                        or _receipt(row["received_at"]) > checked
                        or row["source_url"] != _canonical_url(row["source_url"])
                        or row["date"] > latest["observation_date"] or row["date"] in by_day):
                    raise ValueError("invalid domestic receipt row")
                by_day[row["date"]] = row
            markets[market] = by_day
        first, second = (markets[market] for market in MARKETS)
        if first.keys() != second.keys() or any(first[d][k] != second[d][k] for d in first for k in DOCUMENT_FIELDS):
            raise ValueError("unpaired domestic receipt rows")
        if not first.keys() <= _session_dates(min(first), max(first)):
            raise ValueError("invalid KRX observation date in domestic receipt")
        head = first[latest["observation_date"]]
        if any(head[k] != latest[k] for k in ("source_url", "posted_date")):
            raise ValueError("receipt declaration differs from latest PDF")
        series = {}
        expected = _previous_krx(today)
        for definition in FREESIS_DEFINITIONS:
            rows = data["series"][definition]
            if not isinstance(rows, list) or not 0 < len(rows) <= MAX_POINTS:
                raise ValueError("invalid FreeSIS receipt series")
            points = {}
            for row in rows:
                point = _frees_is_point(row)
                stamp = _receipt(row.get("received_at"))
                day = point["date"]
                if (set(row) != {"received_at", *point} or stamp is None or stamp > checked
                        or day > expected or day > stamp.astimezone(KST).date().isoformat() or day in points):
                    raise ValueError("invalid FreeSIS receipt row")
                points[day] = (point, row["received_at"])
            if not points.keys() <= _session_dates(min(points), max(points)):
                raise ValueError("invalid KRX observation date in FreeSIS receipt")
            series[definition] = points
        return {"checked_at": data["checked_at"], "latest": latest, "markets": markets, "series": series}, "valid"
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        return {}, "invalid"


def _fetch_frees_is_rows(fetch_total, definition, first, expected):
    raw = fetch_total(definition, first, expected) if fetch_total else []
    if not isinstance(raw, list) or len(raw) > MAX_POINTS:
        raise ValueError("invalid FreeSIS series")
    rows = [_frees_is_point(row) for row in raw]
    dates = [row["date"] for row in rows]
    if dates != sorted(set(dates)) or any(not first <= day <= expected for day in dates):
        raise ValueError("unordered or out-of-range FreeSIS dates")
    if dates and not set(dates) <= _session_dates(dates[0], dates[-1]):
        raise ValueError("invalid KRX FreeSIS observation date")
    return {row["date"]: row for row in rows}


def _refresh_frees_is(output_dir, today, expected, fetch_total, now, fallback):
    target = output_dir / FREESIS_HISTORY
    stored = _read(target)
    previous = _frees_is_history(stored)
    state = {"series_status": {}, "latest": {}, "inputs": {}, "direct_latest": {}, "gaps": {}, "export": {}, "local_updates": {}}
    merged, latest_receipts, row_receipts = {}, {}, {}
    changed = False
    for definition, points in previous.items():
        first = _frees_is_start(points, today, expected)
        try:
            direct = _fetch_frees_is_rows(fetch_total, definition, first, expected)
        except (*SOURCE_ERRORS, KeyError, TypeError):
            direct = {}
        received = now().isoformat(timespec="seconds")
        stamps = dict(stored.get("row_received_at", {}).get(definition, {}))
        prior_latest = max(points, default=None)
        previous_stamp = stored.get("series_received_at", {}).get(definition)
        if prior_latest and _receipt(previous_stamp):
            stamps.setdefault(prior_latest, previous_stamp)
        local = fallback.get("series", {}).get(definition, {})
        used_local = set()
        local_updates = []
        for day, (row, stamp) in local.items():
            if day in direct and direct[day] != row:
                continue
            old_stamp = _receipt(stamps.get(day) or previous_stamp)
            if day in points and old_stamp and _receipt(stamp) < old_stamp and points[day] != row:
                continue
            if day not in points or points[day] != row or day not in stamps:
                if day not in direct:
                    local_updates.append(day)
                points[day], stamps[day] = row, stamp
                changed = True
            used_local.add(day)
        for day, row in direct.items():
            if points.get(day) != row or day not in stamps:
                points[day], stamps[day] = row, received
                changed = True
        days = sorted(points)[-MAX_POINTS:]
        last = max(days, default=None)
        state["latest"][definition] = last
        state["direct_latest"][definition] = max(direct, default=None)
        state["local_updates"][definition] = sorted(local_updates)
        state["inputs"][definition] = (
            "direct" if last in direct else "local_receipt" if last in used_local else "retained" if last else "unavailable"
        )
        state["gaps"][definition] = _session_gaps(points, last)
        verified = last in direct or last in used_local
        state["series_status"][definition] = (
            "ready" if last == expected and verified and not state["gaps"][definition]
            else "stale" if last else "unavailable"
        )
        state["export"][definition] = [dict(row, received_at=stamps[day]) for day, row in direct.items()]
        merged[definition] = [points[day] for day in days]
        row_receipts[definition] = {day: stamps[day] for day in days if day in stamps}
        if last in stamps:
            latest_receipts[definition] = stamps[last]
    if changed:
        atomic_json(target, {
            "schema_version": "cfd_frees_is_history_v1", "source": "금융투자협회 FreeSIS",
            "unit": "KRW", "coverage": "all_reported_including_overseas", "series": merged,
            "series_received_at": latest_receipts, "row_received_at": row_receipts,
        })
    return state


def _declaration_order(entry):
    return entry["observation_date"], entry["posted_date"], int(_official_ref(entry["source_url"], "view"))


def refresh(
    output_dir, *, as_of=None, fetch=fetch_official, permit_aggregates=False,
    fetch_total=None, fetch_totals=None, fallback_receipt=None, export_receipt=None,
):
    def now():
        return as_of or datetime.now(UTC)

    clock = now()
    if clock.utcoffset() is None:
        raise ValueError("a timezone-aware status clock is required")
    if export_receipt and (not permit_aggregates or fallback_receipt):
        raise ValueError("receipt export requires an approved direct collection")
    today = clock.astimezone(KST).date()
    expected = _previous_krx(today)
    output_dir = Path(output_dir)
    prior = _prior_declaration(_read(output_dir / STATUS).get("latest"), today)
    fallback, receipt_status = _load_local_receipt(fallback_receipt if permit_aggregates else None, clock)
    history = _market_history(output_dir / HISTORY) if permit_aggregates else {m: {} for m in MARKETS}
    declared, board_incomplete = _board_disclosures(fetch, today, history[MARKETS[0]], expected, permit_aggregates)
    direct_board = _public_entry(declared[0]) if declared else None
    choices = [(entry, origin) for entry, origin in (
        (direct_board, "direct"), (fallback.get("latest"), "local_receipt"), (prior, "retained")
    ) if entry]
    latest, board_input = max(choices, key=lambda pair: _declaration_order(pair[0]), default=(None, "unavailable"))
    board_status = (
        "source_unavailable" if board_input in ("unavailable", "retained")
        else "source_current" if latest["observation_date"] >= expected else "source_delayed"
    )
    failures = 0
    domestic_latest, gaps = None, []
    domestic_input = "unavailable"
    direct_days, local_updates = set(), set()
    data_status = frees_is_status = "source_permission_unconfirmed"
    free = {"series_status": dict.fromkeys(FREESIS_DEFINITIONS, frees_is_status),
            "latest": dict.fromkeys(FREESIS_DEFINITIONS), "inputs": dict.fromkeys(FREESIS_DEFINITIONS, "unavailable"),
            "direct_latest": dict.fromkeys(FREESIS_DEFINITIONS), "gaps": {}, "local_updates": {}}
    if permit_aggregates:
        local_days = set()
        changed = False
        for day in fallback.get("markets", {}).get(MARKETS[0], {}):
            points = {m: fallback["markets"][m][day] for m in MARKETS}
            if _merge_market_pair(history, points):
                changed = True
                local_updates.add(day)
            if history[MARKETS[0]][day]["document_sha256"] == points[MARKETS[0]]["document_sha256"]:
                local_days.add(day)
        if declared and which("pdftotext"):
            for item in declared:
                previous = history[MARKETS[0]].get(item.observation_date)
                # Also re-read the most recent three PDFs for same-reference amendments.
                if (previous and item not in declared[:3]
                        and _official_ref(previous["source_url"], "view") == item.document_ref):
                    continue
                try:
                    pdf = fetch(item.attachment_url)
                    changed |= _merge_aggregate(history, item, pdf, now())
                    if history[MARKETS[0]][item.observation_date]["document_sha256"] == hashlib.sha256(pdf).hexdigest():
                        direct_days.add(item.observation_date)
                except (*SOURCE_ERRORS, RuntimeError, subprocess.SubprocessError):
                    failures += 1
        if changed:
            atomic_json(output_dir / HISTORY, {
                "schema_version": "cfd_market_history_v1",
                "source": {"label": "금융투자협회 종목별 CFD 잔고동향", "url": KOFIA_INDEX_URL},
                "metric": "domestic_disclosed_cfd_balance", "coverage": "disclosed_only", "unit": "KRW",
                "markets": {m: [rows[d] for d in sorted(rows)[-MAX_POINTS:]] for m, rows in history.items()},
            })
        domestic_latest = max(history[MARKETS[0]], default=None)
        gaps = _session_gaps(history[MARKETS[0]], domestic_latest)
        domestic_input = (
            "direct" if domestic_latest in direct_days else "local_receipt" if domestic_latest in local_days
            else "retained" if domestic_latest else "unavailable"
        )
        current_pdf = history[MARKETS[0]].get(domestic_latest)
        matches = (current_pdf and latest and latest["observation_date"] == domestic_latest
                   and _canonical_url(current_pdf["source_url"]) == _canonical_url(latest["source_url"]))
        data_status = (
            "ready" if matches and domestic_input in ("direct", "local_receipt") and board_status == "source_current" and not gaps
            else "stale" if domestic_latest else "unavailable"
        )
        if fetch_total is None and fetch_totals is not None:
            paired = cache(fetch_totals)

            def fetch_total(definition, first, last):
                return paired(first, last)[definition]
        free = _refresh_frees_is(output_dir, today, expected, fetch_total, now, fallback)
        frees_is_status = ("ready" if all(v == "ready" for v in free["series_status"].values())
                           else "stale" if any(free["latest"].values()) else "unavailable")
    checked_at = now().astimezone(UTC).isoformat(timespec="seconds")
    status = {
        "schema_version": "cfd_status_v1", "checked_at": checked_at, "expected_observation_date": expected,
        "status": board_status, "data_status": data_status, "frees_is_status": frees_is_status,
        "frees_is_series_status": free["series_status"], "frees_is_latest_observation_dates": free["latest"],
        "domestic_latest_observation_date": domestic_latest, "latest": latest, "sources": OFFICIAL_LINKS,
        "pdf_failures": failures, "board_scan_incomplete": board_incomplete,
        "input_sources": {"board": board_input, "domestic": domestic_input, **free["inputs"]},
        "direct_observation_dates": {"board": direct_board and direct_board["observation_date"],
                                     "domestic": max(direct_days, default=None), **free["direct_latest"]},
        "receipt_backfill_dates": {"domestic": sorted(local_updates - direct_days), **free["local_updates"]},
        "fallback_receipt_status": receipt_status, "fallback_checked_at": fallback.get("checked_at"),
        "missing_observation_dates": {"domestic": gaps, **free["gaps"]},
    }
    atomic_json(output_dir / STATUS, status)
    if export_receipt:
        if (domestic_input != "direct" or board_input != "direct" or not matches or gaps or failures or board_incomplete
                or any(free["inputs"][d] != "direct" or free["gaps"][d] for d in FREESIS_DEFINITIONS)):
            raise ValueError("incomplete direct CFD collection; previous receipt retained")
        # Include existing verified PDF pairs so a checkout that missed several runs can catch up.
        export_markets = {m: [dict(rows[d], source_url=_canonical_url(rows[d]["source_url"]))
                              for d in sorted(rows)[-MAX_POINTS:]] for m, rows in history.items()}
        atomic_json(export_receipt, {
            "schema_version": RECEIPT_SCHEMA, "unit": "KRW", "sources": OFFICIAL_LINKS,
            "checked_at": checked_at, "latest": direct_board, "markets": export_markets, "series": free["export"],
        })
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "docs/data")
    parser.add_argument("--publish-approved-aggregates", action="store_true",
                        help="Use for source-reviewed recurring access and noncommercial aggregate publication.")
    parser.add_argument("--export-receipt", type=Path, help="Write verified official aggregates for a hosted checkout.")
    parser.add_argument("--fallback-receipt", type=Path, help="Merge available local official aggregates.")
    args = parser.parse_args()
    try:
        status = refresh(args.output_dir, permit_aggregates=args.publish_approved_aggregates,
                         fetch_total=_retry_transport(fetch_frees_is_total) if args.publish_approved_aggregates else None,
                         export_receipt=args.export_receipt, fallback_receipt=args.fallback_receipt)
    except ValueError as exc:
        parser.exit(1, f"CFD refresh: {exc}\n")
    print(json.dumps(status, ensure_ascii=False))


if __name__ == "__main__":
    main()
