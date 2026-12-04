from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from farm_machinery_rerank.county_balance_guard import (
    QuotaBalanceReport,
    TownshipQuotaAllocation,
)
from farm_machinery_rerank.fleet_mix_reranker import (
    FleetMixResult,
    RerankedDispatchItem,
)
from farm_machinery_rerank.harvest_task_intake import IntakeSummary
from farm_machinery_rerank.noshow_calibrator import CalibrationArtifacts
from farm_machinery_rerank.tractor_dispatch_log import TractorDispatchLogService


class TestTractorDispatchLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp_dir.name)
        self.db_path = self.tmp_path / "ledger.sqlite3"
        self.service = TractorDispatchLogService(self.db_path)
        self.artifacts = CalibrationArtifacts(
            calibration_version="cal-v1",
            temperature=1.85,
            ece_before=0.22,
            ece_after=0.06,
            nll_before=0.71,
            nll_after=0.45,
            fitted_samples=14,
            feature_means=(25.0, 0.5, 0.25, 0.1, 12.0),
            feature_stds=(12.0, 0.5, 0.15, 0.08, 2.0),
            ood_distance_threshold=3.4,
            ood_energy_threshold=1.25,
            parameter_hash="abcdef1234567890",
        )
        self.intake_summary = IntakeSummary(
            batch_id="batch-ledger-01",
            window_version="wheat-maturation-2026-w23",
            total_received=3,
            accepted_count=2,
            quarantined_count=1,
            total_area_mu=Decimal("150.50"),
            total_estimated_yield_kg=Decimal("84280.00"),
            total_estimated_fee_cny=Decimal("9120.50"),
            machine_type_counts={"combine_harvester": 1, "grain_dryer": 1},
            township_area_mu={"dongguan": Decimal("150.50")},
        )
        self.fleet_result = FleetMixResult(
            cache_key="cache-key-001",
            cache_hit=False,
            cache_invalidation_reason="cold_cache",
            topological_order=("harvest_task_intake", "fleet_mix_reranker"),
            items=(
                RerankedDispatchItem(
                    1, "ORD-1", "CREW-1", "东关一队", "combine_harvester", "dongguan",
                    "80.50", 0.91, 0.88, False, 0.08, "112.40",
                ),
            ),
            machine_type_distribution={"combine_harvester": 1},
            max_consecutive_same_type=1,
            floor_constraints_met=True,
        )
        self.quota_report = QuotaBalanceReport(
            total_slots_budget=4,
            allocated_slots_sum=4,
            total_subsidy_mu_budget=Decimal("400.00"),
            allocated_subsidy_mu_sum=Decimal("400.00"),
            conservation_verified=True,
            allocations=(
                TownshipQuotaAllocation(
                    "dongguan", "东关镇", Decimal("1.0000"), 4, Decimal("400.00"),
                    1, Decimal("80.50"), 3, "supplement_3_slots",
                ),
            ),
            rebalance_suggestions=("东关镇尚缺 3 台次",),
        )

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def test_sqlite_wal_mode_enabled_on_initialization(self) -> None:
        self.assertEqual(self.service.journal_mode, "wal")

    def test_register_active_policy_deactivates_previous_version(self) -> None:
        rec1 = self.service.register_active_policy("w23", self.artifacts, "polhash-1")
        rec2 = self.service.register_active_policy("w24", self.artifacts, "polhash-2")
        active = self.service.get_active_policy()
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual(active.version_id, rec2.version_id)
        self.assertNotEqual(rec1.version_id, rec2.version_id)
        self.assertEqual(active.window_version, "w24")

    def test_record_dispatch_run_and_list_runs_roundtrip(self) -> None:
        entry = self.service.record_dispatch_run(
            intake_summary=self.intake_summary,
            calibration_artifacts=self.artifacts,
            fleet_result=self.fleet_result,
            quota_report=self.quota_report,
            policy_hash="polhash-1",
            status_code="OK",
            ood_rejected_count=0,
            full_snapshot={"batch_id": "batch-ledger-01", "status": "OK"},
        )
        self.assertEqual(entry.run_id, 1)
        summary = self.service.list_runs(limit=10)
        self.assertEqual(summary.total_runs, 1)
        self.assertEqual(summary.recent_runs[0].calibration_hash, "abcdef1234567890")

    def test_atomic_json_export_writes_valid_file_with_matching_sha256(self) -> None:
        entry = self.service.record_dispatch_run(
            intake_summary=self.intake_summary,
            calibration_artifacts=self.artifacts,
            fleet_result=self.fleet_result,
            quota_report=self.quota_report,
            policy_hash="polhash-1",
            status_code="OK",
            ood_rejected_count=0,
            full_snapshot={"batch_id": "batch-ledger-01", "items": [1, 2, 3]},
        )
        out_path = self.tmp_path / "exports" / "run_1.json"
        receipt = self.service.export_run_atomic_json(entry.run_id, out_path)
        self.assertTrue(out_path.is_file())
        raw_bytes = out_path.read_bytes()
        self.assertEqual(hashlib.sha256(raw_bytes).hexdigest(), receipt.sha256)
        self.assertEqual(len(raw_bytes), receipt.byte_size)
        loaded = json.loads(raw_bytes.decode("utf-8"))
        self.assertEqual(loaded["batch_id"], "batch-ledger-01")
        leftover_tmps = list(out_path.parent.glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])

    def test_export_unknown_run_id_raises_key_error(self) -> None:
        with self.assertRaises(KeyError):
            self.service.export_run_atomic_json(999, self.tmp_path / "missing.json")

    def test_get_run_snapshot_returns_none_for_unknown_id(self) -> None:
        self.assertIsNone(self.service.get_run_snapshot(404))


if __name__ == "__main__":
    unittest.main()
