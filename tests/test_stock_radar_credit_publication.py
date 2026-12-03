import io
import json
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from scripts.export_stock_radar_credit import FILENAME, previous_observation, stage_credit

BASE = "https://example.invalid/data"
TODAY = date(2026, 12, 3)


def entry(day, a, b, total=None):
    return {"basDt": day, "crdTrFingWhl": str(a + b if total is None else total),
            "crdTrFingScrs": str(a), "crdTrFingKosdaq": str(b), "ignored": "not public"}


class CreditPublicationTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        sleep = patch("scripts.export_stock_radar_credit.time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        self.rows = [entry("20261202", 20_000_123_456_789, 4_999_432_100_000), entry("20261201", 10, 12)]
        self.reference = entry("20260828", 26_386_088_993_063, 6_951_882_131_138)
        self.prior = None

    def fetch(self, url, limit):
        if url.startswith(BASE):
            if self.prior is None:
                raise HTTPError(url, 404, "missing", {}, None)
            return self.prior
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["serviceKey"], ["test-only"])
        rows = [self.reference] if "basDt" in query else self.rows
        return {"response": {"header": {"resultCode": "00"},
                             "body": {"totalCount": len(rows), "items": {"item": rows}}}}

    def stage(self, key="test-only"):
        with redirect_stdout(io.StringIO()) as log:
            stage_credit(self.root, BASE, key, TODAY, fetch=self.fetch)
        self.assertNotIn("test-only", log.getvalue())
        content = (self.root / FILENAME).read_text()
        self.assertNotIn("test-only", content)
        self.prior = json.loads(content)
        return self.prior["observation"]

    def test_latest_only_exact_amounts_and_no_other_columns(self):
        self.assertEqual(self.stage(), {"as_of_date": "2026-12-02", "total_krw": 24_999_555_556_789,
                         "kospi_krw": 20_000_123_456_789, "kosdaq_krw": 4_999_432_100_000})

    def test_update_on_same_date_and_never_regress(self):
        self.stage()
        self.rows = [entry("20261202", 2007, 4321)]
        revised = self.stage()
        self.assertEqual(revised["total_krw"], 6328)
        self.rows = [entry("20261201", 12, 21)]
        self.assertEqual(self.stage(), revised)

    def test_invalid_or_incomplete_rows_preserve_prior(self):
        prior = self.stage()
        for rows in [[], [self.rows[0]] * 2, [entry("20261204", 100, 100)],
                     [entry("20261202", 0, 0)], [entry("20261202", 1, 2, 2_000_000)]]:
            self.rows = rows
            self.assertEqual(self.stage(), prior)
        self.assertEqual(self.stage(key=""), prior)

    def test_missing_credentials_and_unknown_units_fail_closed(self):
        self.assertIsNone(self.stage(key=""))
        self.reference = entry("20260828", 26_386_089, 6_951_882)
        self.assertIsNone(self.stage())

    def test_malformed_previous_feed_cannot_replace_good_deployment(self):
        self.prior = {"schema_version": 2, "observation": None}
        with self.assertRaises(RuntimeError):
            self.stage()

    def test_transient_cdn_404_does_not_erase_a_published_value(self):
        known = self.stage()
        with patch.object(self, "fetch", side_effect=[HTTPError(BASE, 404, "missing", {}, None), self.prior]):
            self.assertEqual(previous_observation(BASE, TODAY, self.fetch), known)

    def test_site_stager_preserves_the_feed_when_called_by_an_older_workflow(self):
        from scripts.stage_market_indicator_pages import stage_pages

        previous = self.stage()
        site = self.root / "site"
        with patch("scripts.stage_market_indicator_pages.subprocess.check_output", return_value=b""), \
             patch("scripts.stage_market_indicator_pages.stage_forecasts", side_effect=lambda path, *_: path.mkdir()), \
             patch("scripts.stage_market_indicator_pages.stage_database"), \
             patch("scripts.export_stock_radar_credit.previous_observation", return_value=previous), \
             redirect_stdout(io.StringIO()):
            stage_pages(site, BASE)
        self.assertEqual(json.loads((site / "data" / FILENAME).read_text())["observation"], previous)
