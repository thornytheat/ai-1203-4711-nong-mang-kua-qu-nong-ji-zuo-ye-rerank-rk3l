from __future__ import annotations

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from farm_machinery_rerank import FarmMachineryDispatchPipeline, load_runtime_settings


class TestEndToEndWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp_dir.name)
        self.project_root = Path(__file__).resolve().parents[1]
        self.settings = load_runtime_settings(
            policy_path=self.project_root / "configs" / "dispatch_policy.json",
            catalog_path=self.project_root / "configs" / "machinery_catalog.json",
            db_path=self.tmp_path / "e2e_ledger.sqlite3",
            history_csv_path=self.project_root / "sample_data" / "machinery_crews_history.csv",
            export_dir=self.tmp_path / "exports",
        )
        self.pipeline = FarmMachineryDispatchPipeline(settings=self.settings)

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def test_e2e_normal_dispatch_persists_wal_and_conserves_quotas(self) -> None:
        result = self.pipeline.run_dispatch_file(
            input_path=self.project_root / "sample_data" / "wheat_harvest_requests.json",
            quota_path=self.project_root / "sample_data" / "county_township_quotas.json",
        )
        self.assertEqual(result["status_code"], "OK")
        self.assertEqual(result["intake"]["accepted_count"], 9)
        self.assertEqual(result["intake"]["quarantined_count"], 0)
        self.assertTrue(result["fleet_mix"]["floor_constraints_met"])
        self.assertTrue(result["county_balance"]["conservation_verified"])
        self.assertEqual(result["county_balance"]["allocated_slots_sum"], 14)
        self.assertEqual(
            Decimal(result["county_balance"]["allocated_subsidy_mu_sum"]),
            Decimal("1200.00"),
        )
        self.assertIn("ledger_entry", result)
        self.assertEqual(result["ledger_entry"]["run_id"], 1)

    def test_e2e_dirty_batch_quarantines_bad_rows_and_rejects_ood_candidate(self) -> None:
        result = self.pipeline.run_dispatch_file(
            input_path=self.project_root / "sample_data" / "dirty_dispatch_batch.json",
        )
        # 唯一合法单为收割机，烘干车/运粮车配比无法满足，回执裁定为不齐套
        self.assertEqual(result["status_code"], "INCOMPLETE_FLEET")
        self.assertEqual(result["intake"]["quarantined_count"], 3)
        self.assertEqual(result["intake"]["accepted_count"], 2)
        self.assertEqual(result["ood_rejected_order_ids"], ["DIRTY-004-OOD"])
        self.assertEqual(len(result["fleet_mix"]["items"]), 1)
        self.assertEqual(result["fleet_mix"]["items"][0]["order_id"], "DIRTY-005-VALID")
        self.assertEqual(result["ranking_metrics"]["status_code"], "NO_POSITIVE_LABELS")
        receipt = result["dispatch_receipt"]
        self.assertFalse(receipt["fleet_complete"])
        self.assertEqual(receipt["fleet_type_gap"]["grain_dryer"], 1)
        self.assertEqual(receipt["fleet_type_gap"]["grain_hauler"], 1)
        self.assertEqual(
            result["ledger_entry"]["dispatch_decision"], "incomplete_fleet"
        )

    def test_e2e_policy_version_propagation_invalidates_cache_and_survives_restart(self) -> None:
        normal_file = self.project_root / "sample_data" / "wheat_harvest_requests.json"
        run_1 = self.pipeline.run_dispatch_file(normal_file)
        run_2 = self.pipeline.run_dispatch_file(normal_file)
        self.assertFalse(run_1["fleet_mix"]["cache_hit"])
        self.assertTrue(run_2["fleet_mix"]["cache_hit"])

        self.pipeline.update_policy_state(
            window_version="wheat-maturation-2026-w24",
            calibration_version="cal-20260606-v2",
            temperature_override=2.45,
        )
        run_3 = self.pipeline.run_dispatch_file(normal_file)
        self.assertFalse(run_3["fleet_mix"]["cache_hit"])
        self.assertEqual(run_3["version_lineage"]["window_version"], "wheat-maturation-2026-w24")
        self.assertIn("window_version_changed", run_3["fleet_mix"]["cache_invalidation_reason"])
        self.assertIn("calibration_hash_changed", run_3["fleet_mix"]["cache_invalidation_reason"])

        restarted_settings = load_runtime_settings(
            policy_path=self.project_root / "configs" / "dispatch_policy.json",
            catalog_path=self.project_root / "configs" / "machinery_catalog.json",
            db_path=self.tmp_path / "e2e_ledger.sqlite3",
            history_csv_path=self.project_root / "sample_data" / "machinery_crews_history.csv",
            export_dir=self.tmp_path / "exports",
        )
        restarted = FarmMachineryDispatchPipeline(settings=restarted_settings)
        self.assertEqual(restarted.settings.window_version, "wheat-maturation-2026-w24")
        self.assertAlmostEqual(restarted.calibration_artifacts.temperature, 2.45, places=3)

    def test_e2e_atomic_export_matches_persisted_snapshot(self) -> None:
        result = self.pipeline.run_dispatch_file(
            self.project_root / "sample_data" / "wheat_harvest_requests.json"
        )
        run_id = int(result["ledger_entry"]["run_id"])
        export_file = self.tmp_path / "exports" / "snapshot_run1.json"
        receipt = self.pipeline.ledger.export_run_atomic_json(run_id, export_file)
        exported_data = json.loads(export_file.read_text(encoding="utf-8"))
        self.assertEqual(exported_data["batch_id"], result["batch_id"])
        self.assertEqual(receipt.run_id, run_id)
        self.assertGreater(receipt.byte_size, 100)

    def test_e2e_empty_candidate_batch_returns_safe_status(self) -> None:
        result = self.pipeline.run_dispatch(
            payload={
                "batch_id": "empty-batch-01",
                "dispatch_time": "2026-06-05T07:30:00+08:00",
                "candidates": [],
            }
        )
        self.assertEqual(result["status_code"], "EMPTY_CANDIDATES")
        self.assertEqual(result["ranking_metrics"]["status_code"], "EMPTY_CANDIDATES")
        self.assertEqual(result["fleet_mix"]["items"], [])
        self.assertTrue(result["county_balance"]["conservation_verified"])


if __name__ == "__main__":
    unittest.main()
