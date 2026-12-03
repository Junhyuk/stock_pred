import hashlib
import json
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.export_stock_radar_forecasts import build_bulletin, stage_forecasts

ISSUED = "2026-12-03T01:00:00+00:00"
NOW = datetime.fromisoformat(ISSUED) + timedelta(minutes=1)


class StockRadarPublicationTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.payload = {
            "run_id": "test", "publication_id": "test", "schema_version": "model_b_forecast_v1",
            "generated_at": ISSUED, "target_close_at": "2026-12-03T06:30:00Z",
            "target_date": "2026-12-03",
            "markets": [{"market": "KOSPI", "target_date": "2026-12-03", "asof_date": "2026-12-02",
                         "p_up": 0.6, "p_down": 0.4, "close": 2000, "expected_index": 2020,
                         "expected_return": 0.01, "interval": {"low": 1900, "high": 2100, "level": 0.8},
                         "upstream": {"quote": 123, "url": "example.invalid"}}],
        }

    def reviewed(self):
        raw = json.dumps(self.payload).encode()
        (self.root / "model_b_forecast.json").write_bytes(raw)
        return {"B": {"sha256": hashlib.sha256(raw).hexdigest(), "commercial_use_basis": "test synthetic"}}

    def test_only_reviewed_projections(self):
        permissions = self.reviewed()
        row, = build_bulletin(self.root, permissions, NOW)["signals"]
        self.assertEqual(set(row), {
            "market", "model", "target_date", "status", "issued_at", "p_up", "p_down",
            "expected_return", "interval_low", "interval_high", "target_close_at",
        })
        self.assertAlmostEqual(row["interval_high"], 0.05)
        self.assertAlmostEqual(row["interval_low"], -0.05)
        self.assertEqual(row["expected_return"], 0.01)

    def test_replaced_or_expired_publication_is_withdrawn(self):
        permissions = self.reviewed()
        self.assertEqual(build_bulletin(self.root, permissions, NOW + timedelta(days=1))["signals"], [])
        self.payload["markets"][0]["expected_return"] = 0.6
        self.reviewed()
        self.assertEqual(build_bulletin(self.root, permissions, NOW)["signals"], [])

    def test_duplicate_or_invalid_probabilities_block_publication(self):
        self.payload["markets"] *= 2
        with self.assertRaises(ValueError):
            build_bulletin(self.root, self.reviewed(), NOW)
        self.payload["markets"] = self.payload["markets"][:1]
        self.payload["markets"][0]["p_up"] = True
        with self.assertRaises(ValueError):
            build_bulletin(self.root, self.reviewed(), NOW)

    def test_model_c_only_discloses_three_way_probs_and_no_trigger_moves(self):
        payload = dict(self.payload, schema_version="model_c_forecast_v1", status="ready",
                       threshold=0.03, probability_mode="three_way")
        payload["markets"] = [dict(payload["markets"][0], p_up=0.2, p_down=0.3, p_normal=0.5)]
        payload["trigger_returns"] = {"KOSPI": 0.034}
        raw = json.dumps(payload).encode()
        (self.root / "model_c_forecast.json").write_bytes(raw)
        permission = {"C": {"sha256": hashlib.sha256(raw).hexdigest(), "commercial_use_basis": "synthetic"}}
        row, = build_bulletin(self.root, permission, NOW)["signals"]
        self.assertEqual([row[k] for k in ("p_jump", "p_flat", "p_crash")], [0.2, 0.5, 0.3])
        self.assertNotIn("trigger_returns", row)
        self.assertNotIn("p_up", row)

    def test_model_a_requires_matching_publication_and_candidate(self):
        name = "reliable_index_forecast.json"
        entry = self.payload["markets"][0]
        forecast = dict(entry, target_close_at=self.payload["target_close_at"], status="research_candidate")
        payload = {"run_id": "test", "markets": [{"market": "KOSPI", "forecast": forecast,
                                                  "context": {"asof_date": entry["asof_date"]}}]}
        raw = json.dumps(payload).encode()
        (self.root / name).write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
        receipt = {"schema_version": "reliable_publication_v1", "status": "research_only", "run_id": "test",
                   "publication_checked_at": ISSUED, "payload_checksums": {name: digest}}
        file = self.root / "reliable_publication.json"
        file.write_text(json.dumps(receipt))
        approvals = {"A": {"sha256": digest, "commercial_use_basis": "synthetic"}}
        row, = build_bulletin(self.root, approvals, NOW)["signals"]
        self.assertEqual(row["model"], "A")
        receipt["run_id"] = "obsolete"
        file.write_text(json.dumps(receipt))
        self.assertEqual(build_bulletin(self.root, approvals, NOW)["signals"], [])

    def test_no_permissions_replaces_previous_publication(self):
        config = self.root / "grants.json"
        config.write_text(json.dumps(self.reviewed()))
        stage_forecasts(self.root, config, NOW)
        config.write_text("{}")
        stage_forecasts(self.root, config, NOW + timedelta(seconds=5))
        clean = json.loads((self.root / "stock-radar-forecasts-v1.json").read_bytes())
        self.assertEqual(clean["signals"], [])
        self.assertEqual(datetime.fromisoformat(clean["published_at"]).tzinfo, UTC)
