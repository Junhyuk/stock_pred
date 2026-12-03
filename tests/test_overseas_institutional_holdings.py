import json
from datetime import UTC, datetime
from urllib.error import HTTPError

import pytest

from scripts import export_overseas_institutional_holdings as sec

NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)
CIK = "1864835"
NAME = "Metavasi Capital LP"
ADR = "78392B206"
ETF = "25461A387"
PERIOD = "2026-09-30"


def entry(cusip, shares, value, option=""):
    return (
        f"<infoTable><cusip>{cusip}</cusip><value>{value}</value><shrsOrPrnAmt>"
        f"<sshPrnamt>{shares}</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt>"
        f"{option}</infoTable>"
    )


def accession(number):
    return f"0001892688-26-{number:06d}"


def submission(number, rows, amendment="", total=None):
    form = "13F-HR/A" if amendment else "13F-HR"
    cover = (
        f"<edgarSubmission><headerData><submissionType>{form}</submissionType>"
        f"<filerInfo><filer><credentials><cik>{CIK}</cik></credentials></filer>"
        "<periodOfReport>09-30-2026</periodOfReport></filerInfo></headerData>"
        f"<formData><coverPage><amendmentInfo><amendmentType>{amendment}</amendmentType>"
        "</amendmentInfo></coverPage><summaryPage><tableEntryTotal>"
        f"{len(rows) if total is None else total}</tableEntryTotal></summaryPage></formData></edgarSubmission>"
    )
    table = '<informationTable xmlns="urn:sec-test">' + "".join(rows) + "</informationTable>"

    def doc(kind, name, xml):
        return f"<DOCUMENT>\n<TYPE>{kind}\n<FILENAME>{name}.xml\n<TEXT>\n<XML>\n{xml}\n</XML>\n</TEXT>\n</DOCUMENT>\n"

    return (
        f"<SEC-DOCUMENT>{accession(number)}.txt\n"
        + doc(form, "primary", cover)
        + doc("INFORMATION TABLE", "holdings", table)
    ).encode()


def index(count):
    recent = {
        "form": ["13F-HR"] + ["13F-HR/A"] * (count - 1),
        "reportDate": [PERIOD] * count,
        "filingDate": ["2026-11-17"] * count,
        "acceptanceDateTime": [f"2026-11-16T23:00:0{i}Z" for i in range(count)],
        "accessionNumber": [accession(i + 1) for i in range(count)],
    }
    return json.dumps({"cik": CIK, "filings": {"recent": recent}}).encode()


def run(tmp_path, docs, *, count=None, moment=NOW):
    def fetch(url):
        if url.endswith(f"CIK{int(CIK):010}.json"):
            return index(len(docs) if count is None else count)
        if url.endswith(".txt"):
            raw = docs[url.rsplit("/", 1)[-1].removesuffix(".txt")]
            if isinstance(raw, Exception):
                raise raw
            return raw
        raise OSError("other manager unavailable")

    return sec.export_holdings(tmp_path / "holdings.json", fetch=fetch, now=moment)


def test_latest_period_restates_and_adds_long_shares_with_official_dates(tmp_path):
    docs = {
        accession(1): submission(1, [entry(ADR, 1, 10), entry(ETF, 1, 10)]),
        accession(2): submission(
            2, [entry(ADR, 3, 30), entry(ADR, 12, 9, "<putCall>Call</putCall>")], "RESTATEMENT"
        ),
        accession(3): submission(3, [entry(ADR, 4, 17), entry(ADR, 2, 10)], "NEW HOLDINGS"),
    }
    data = run(tmp_path, docs)
    assert data["status"] == "partial"
    (row,) = data["securities"]["SKHY"]["filings"]
    assert row["manager"] == NAME and row["shares"] == 9 and row["market_value_usd"] == 57
    assert row["period_end"] == PERIOD and row["filed_at"] == "2026-11-16T18:00:02-05:00"
    assert row["filing_date"] == "2026-11-17" and row["accession"] == accession(3)
    assert row["table_url"].endswith("/holdings.xml")
    assert data["securities"]["KORU"]["filings"] == []


def test_changed_or_truncated_report_preserves_verified_holdings_until_recovery(tmp_path):
    prior = run(tmp_path, {accession(1): submission(1, [entry(ADR, 5, 77)])})
    tomorrow = datetime(2026, 12, 4, 12, tzinfo=UTC)
    docs = {
        accession(1): submission(1, [entry(ADR, 5, 77)]),
        accession(2): submission(2, [], "RESTATEMENT", total=1),
    }
    failed = run(tmp_path, docs, moment=tomorrow)
    assert failed["securities"] == prior["securities"]
    assert failed["as_of"] == prior["as_of"] and failed["status"] == "stale"
    docs[accession(2)] = submission(2, [entry("123456789", 8, 8)], "RESTATEMENT")
    new = run(tmp_path, docs, moment=tomorrow)
    assert new["as_of"] == "2026-12-04" and new["securities"]["SKHY"]["filings"] == []
    assert new["manager_checks"][CIK]["status"] == "ready"


def test_unchanged_accessions_only_require_submissions_indexes(tmp_path):
    prior = run(tmp_path, {accession(1): submission(1, [entry(ADR, 5, 25)])})
    new = run(tmp_path, {}, count=1, moment=datetime(2026, 12, 4, 12, tzinfo=UTC))
    assert new["securities"] == prior["securities"] and new["as_of"] == "2026-12-04"


def test_no_sec_contact_emits_missing_without_contacting_sec(tmp_path, monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    monkeypatch.setattr(sec, "urlopen", lambda *a, **kw: pytest.fail("unexpected request"))
    data = sec.export_holdings(tmp_path / "holdings.json", now=NOW)
    assert data["status"] == "missing" and data["as_of"] is None
    assert len(data["manager_checks"]) == 6


def test_rate_limit_stops_all_remaining_requests(monkeypatch, tmp_path):
    calls = []

    def reject(request, timeout):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 429, "limit", {}, None)

    monkeypatch.setenv("SEC_USER_AGENT", "Fixture Admin admin@example.com")
    monkeypatch.setattr(sec, "urlopen", reject)
    data = sec.export_holdings(tmp_path / "holdings.json", now=NOW)
    assert data["status"] == "missing" and len(calls) == 1


def test_additive_amendments_link_each_contributing_table(tmp_path):
    docs = {
        accession(1): submission(1, [entry(ADR, 5, 7)]),
        accession(2): submission(2, [entry(ADR, 3, 5)], "NEW HOLDINGS"),
    }
    data = run(tmp_path, docs)
    (row,) = data["securities"]["SKHY"]["filings"]
    assert [source["accession"] for source in row["source_filings"]] == [accession(1), accession(2)]
    assert all("/xslForm13F_X02/" in source["table_url"] for source in row["source_filings"])


def test_recent_report_excludes_later_amendments_to_an_older_period_and_future_acceptances():
    history = json.loads(index(3))
    recent = history["filings"]["recent"]
    recent["reportDate"] = [PERIOD, "2026-06-30", PERIOD]
    recent["acceptanceDateTime"][2] = "2026-12-04T12:00:00Z"
    reports = sec._latest_reports(history, CIK, NOW)
    assert [report["accession"] for report in reports] == [accession(1)]


def test_prior_v1_snapshot_survives_total_sec_outage(tmp_path):
    file = tmp_path / "holdings.json"
    source = {
        "manager": NAME,
        "period_end": PERIOD,
        "filed_at": "2026-11-16T16:31:06-05:00",
        "accession": accession(1),
        "shares": 23,
        "market_value_usd": 24,
        "table_url": "https://www.sec.gov/Archives/edgar/data/example.xml",
    }
    previous = {
        "schema_version": 1,
        "status": "ready",
        "as_of": "2026-11-25",
        "coverage": "selected_filings",
        "securities": {
            "SKHY": {"cusip": ADR, "filings": [source]},
            "KORU": {"cusip": ETF, "filings": []},
        },
    }
    file.write_text(json.dumps(previous))

    def unavailable(_url):
        raise OSError("offline")

    data = sec.export_holdings(file, fetch=unavailable, now=NOW)
    assert data["status"] == "stale" and data["as_of"] == "2026-11-25"
    assert data["securities"] == previous["securities"]


def test_truncated_same_quarter_index_cannot_undo_a_verified_amendment(tmp_path):
    docs = {
        accession(1): submission(1, [entry(ADR, 10, 17)]),
        accession(2): submission(2, [entry(ADR, 5, 10)], "RESTATEMENT"),
    }
    amended = run(tmp_path, docs)
    truncated = run(
        tmp_path, {accession(1): docs[accession(1)]}, moment=datetime(2026, 12, 4, 12, tzinfo=UTC)
    )
    assert truncated["status"] == "stale"
    assert truncated["securities"] == amended["securities"]
    assert truncated["manager_checks"][CIK]["accessions"] == [accession(1), accession(2)]
    assert truncated["as_of"] == amended["as_of"]


def test_same_quarter_index_cannot_roll_back_a_legacy_filing(tmp_path):
    initial = run(
        tmp_path,
        {
            accession(1): submission(1, [entry(ADR, 1, 1)]),
            accession(2): submission(2, [entry(ADR, 5, 7)], "RESTATEMENT"),
        },
    )
    del initial["manager_checks"]
    (tmp_path / "holdings.json").write_text(json.dumps(initial))
    earlier = run(tmp_path, {accession(1): submission(1, [entry(ADR, 1, 1)])})
    assert earlier["status"] == "stale" and earlier["securities"] == initial["securities"]
