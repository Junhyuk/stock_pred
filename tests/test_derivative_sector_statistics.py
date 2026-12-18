import json
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts import collect_derivative_sector_statistics as stats
from scripts.export_market_indicator_catalog import build_catalog


def rows(month="202606"):
    common = [
        dict(fncoCd="120000S", fncoNm="공통(파생상품)", basYm=month, crno="", drvpTrDcd=kind,
             drvpTrDcdNm=stats.LABELS[kind], **{col: str((i + 1) * scale * 1_000_000)
                                              for i, col in enumerate(stats.FIELDS.values())})
        for kind, scale in (("A", 5), ("A1", 1), ("A2", 4))
    ]
    # Corporate rows repeat one institution's amount in four unrelated columns.
    company = dict(common[0], fncoCd="0010001", fncoNm="우리은행", crno="123",
                   **{col: "21000000" for col in stats.FIELDS.values()})
    return [company, *common]


def test_publisher_sector_row_prevents_double_count_and_reconciles_venues():
    point = stats.observation("202606", rows())
    assert point["date"] == "2026-06-30" and point["reported_institutions"] == 1
    assert point["amounts_krw"] == {"bank": "5000000", "securities": "10000000",
                                   "insurance": "15000000", "other": "20000000", "total": "50000000"}
    for bad in ([*rows(), rows()[0]], rows()[:-1], [rows()[0], *rows("202603")[1:]]):
        with pytest.raises(ValueError):
            stats.observation("202606", bad)
    broken = rows()
    broken[-1]["isuDrvpTrAmt"] = "9000000"
    with pytest.raises(ValueError):
        stats.observation("202606", broken)


def test_revisions_history_and_catalog(tmp_path):
    out = tmp_path / "derivative-sector-statistics.json"
    with patch.object(stats, "fetch", side_effect=lambda month, _, **kwargs: rows(month)):
        original = stats.refresh(out, "202606", 2, "unused")
        assert stats.refresh(out, "202606", 2, "unused") == original
    assert [p["reference_month"] for p in original["observations"]] == ["202603", "202606"]
    with patch.object(stats, "fetch", return_value=[]):
        assert stats.refresh(out, "202609", 2, "unused", find_latest=True) == original
    corrected = rows()
    corrected[1]["bnkDrvpTrAmt"] = "7000000"
    corrected[2]["bnkDrvpTrAmt"] = "3000000"
    with patch.object(stats, "fetch", return_value=corrected):
        updated = stats.refresh(out, "202606", 1, "unused")
    assert len(updated["observations"]) == 2
    assert updated["observations"][0] == original["observations"][0]
    output = build_catalog(tmp_path)
    bank = next(s for s in output["series"] if s["id"] == "kr_derivatives_ex_trust_bank")
    assert bank["category"] == "파생상품 통계" and bank["unit"] == "조원"
    assert bank["date_basis"] == "reference_month" and bank["points"][-1] == ["2026-06-30", 0.000007]
    assert bank["verified_through"] == "2026-06-30"
    updated["observations"][-1]["amounts_krw"]["total"] = "0"
    out.write_text(json.dumps(updated))
    with pytest.raises(ValueError):
        build_catalog(tmp_path)


def test_table_shape_completeness_and_sanitized_network_error():
    base = {"response": {"header": {"resultCode": "00"}, "body": {"tableList": []}}}
    with patch.object(stats, "urlopen", return_value=BytesIO(json.dumps(base).encode())) as opened:
        assert stats.fetch("202606", "sample+key/") == []
        query = parse_qs(urlsplit(opened.call_args.args[0].full_url).query)
        assert query["serviceKey"] == ["sample+key/"] and query["title"] == [stats.TITLE]
    base["response"]["body"]["tableList"] = [
        {"title": stats.TITLE, "totalCount": 10, "items": {"item": rows()}}
    ]
    with patch.object(stats, "urlopen", return_value=BytesIO(json.dumps(base).encode())):
        with pytest.raises(ValueError, match="Incomplete"):
            stats.fetch("202606", "sample")
    failure = HTTPError("https://example.invalid/?serviceKey=secret-sentinel", 401, "", {}, None)
    with patch.object(stats, "urlopen", side_effect=failure):
        with pytest.raises(ValueError, match="HTTP 401") as caught:
            stats.fetch("202606", "secret-sentinel")
    assert "sentinel" not in str(caught.value)


def test_filtered_publisher_query_recovers_from_timeout_without_revising_existing_history(tmp_path):
    out = tmp_path / "sector.json"
    with patch.object(stats, "fetch", return_value=rows()):
        previous = stats.refresh(out, "202606", 1, "unused")
    base = {"response": {"header": {"resultCode": "00"}, "body": {"tableList": [
        {"title": stats.TITLE, "totalCount": 3, "items": {"item": rows()[1:]}}
    ]}}}
    with patch.object(stats, "urlopen", side_effect=[TimeoutError(), BytesIO(json.dumps(base).encode())]) as opened:
        assert stats.refresh(out, "202606", 1, "unused") == previous
        query = parse_qs(urlsplit(opened.call_args.args[0].full_url).query)
        assert query["fncoCd"] == ["120000S"] and int(query["numOfRows"][0]) < 20
    with patch.object(stats, "fetch", return_value=rows()[1:]):
        fresh = stats.refresh(tmp_path / "new.json", "202606", 1, "unused")
        assert fresh["observations"][0]["amounts_krw"] == previous["observations"][0]["amounts_krw"]
        assert "reported_institutions" not in fresh["observations"][0]


def test_statistics_retry_recovers_after_two_disconnects_and_respects_total_budget(monkeypatch):
    from http.client import IncompleteRead
    raw = json.dumps({"response": {"header": {"resultCode": "00"}, "body": {"tableList": []}}}).encode()
    monkeypatch.setattr(stats.time, "sleep", lambda _: None)
    with patch.object(stats, "urlopen", side_effect=[TimeoutError(), IncompleteRead(b"partial"), BytesIO(raw)]) as opened:
        assert stats.fetch("202609", "unused") == []
        assert opened.call_count == 3
    with patch.object(stats, "urlopen") as opened, pytest.raises(stats.SourceUnavailable):
        stats.fetch("202609", "unused", deadline=stats.time.monotonic() - 1)
    opened.assert_not_called()
