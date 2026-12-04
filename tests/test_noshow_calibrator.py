from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from farm_machinery_rerank.harvest_task_intake import HarvestTaskIntakeService
from farm_machinery_rerank.noshow_calibrator import (
    CalibrationConfig,
    NoShowCalibratorService,
    compute_expected_calibration_error,
    sigmoid,
)
from farm_machinery_rerank.route_cost_estimator import (
    HistoricalRouteSample,
    RouteCostEstimatorService,
    RouteEstimatorConfig,
    load_historical_route_samples,
)

TZ_CN = timezone(timedelta(hours=8))


class TestNoShowCalibrator(unittest.TestCase):
    def setUp(self) -> None:
        self.cal_config = CalibrationConfig(
            calibration_version="cal-20260605-v1",
            default_temperature=1.85,
            ood_distance_threshold=3.4,
            ood_energy_threshold=1.25,
            accept_risk_threshold=0.42,
            ece_bins=8,
        )
        self.calibrator = NoShowCalibratorService(self.cal_config)
        self.cutoff = datetime(2026, 6, 5, 0, 0, tzinfo=TZ_CN)
        sample_csv = Path(__file__).resolve().parents[1] / "sample_data" / "machinery_crews_history.csv"
        self.samples = load_historical_route_samples(sample_csv)

    def test_trap_44_temperature_scaling_reduces_ece_on_overconfident_logits(self) -> None:
        """TRAP-44: 温度缩放校准必须显著降低过自信 Logits 的 ECE 与 NLL。"""
        synthetic_samples = [
            HistoricalRouteSample(
                record_id=f"CAL-{idx:02d}",
                record_time=datetime(2026, 6, 2, 8, 0, tzinfo=TZ_CN) + timedelta(hours=idx),
                township_id="dongguan",
                machine_type="combine_harvester",
                distance_km=20.0 + idx * 3.5,
                cross_county=idx >= 4,
                rain_probability=min(0.85, 0.10 + idx * 0.05),
                prior_cancel_rate=min(0.45, 0.03 + idx * 0.03),
                planned_daily_hours=10.5 + idx * 0.4,
                actual_delay_min=15.0 + idx * 5.0,
                noshow_label=1 if idx in {5, 7, 9, 10, 12, 13, 14, 15} else 0,
            )
            for idx in range(16)
        ]
        artifacts = self.calibrator.fit_calibration(synthetic_samples, self.cutoff)
        self.assertGreater(artifacts.temperature, 1.0)
        self.assertLess(artifacts.ece_after, artifacts.ece_before)
        self.assertLess(artifacts.nll_after, artifacts.nll_before)

    def test_trap_44_synthetic_ood_sample_triggers_explicit_rejection(self) -> None:
        """TRAP-44: 分布外极端跨省与超工时农机手单必须触发显式 ood_rejected=True 拒识。"""
        artifacts = self.calibrator.fit_calibration(self.samples, self.cutoff)
        intake = HarvestTaskIntakeService(
            allowed_machine_types=("combine_harvester",),
            allowed_townships=("dongguan",),
            window_version="w23",
        )
        payload = {
            "batch_id": "ood-check",
            "dispatch_time": "2026-06-05T07:30:00+08:00",
            "candidates": [
                {
                    "order_id": "NORMAL-01",
                    "crew_id": "CREW-N",
                    "crew_name": "本地常规收割队",
                    "machine_type": "combine_harvester",
                    "township_id": "dongguan",
                    "origin_lat": 34.86,
                    "origin_lon": 115.65,
                    "target_lat": 34.8125,
                    "target_lon": 115.621,
                    "cross_county": False,
                    "area_mu": "65.00",
                    "yield_kg_per_mu": "560.00",
                    "unit_fee_cny": "68.50",
                    "window_start": "2026-06-05T08:00:00+08:00",
                    "window_end": "2026-06-05T14:00:00+08:00",
                    "rain_probability": 0.16,
                    "prior_cancel_rate": 0.04,
                    "planned_daily_hours": 11.0,
                },
                {
                    "order_id": "OOD-EXTREME",
                    "crew_id": "CREW-OOD",
                    "crew_name": "极远省外离群单",
                    "machine_type": "combine_harvester",
                    "township_id": "dongguan",
                    "origin_lat": 45.75,
                    "origin_lon": 126.63,
                    "target_lat": 34.8125,
                    "target_lon": 115.621,
                    "cross_county": True,
                    "area_mu": "85.00",
                    "yield_kg_per_mu": "560.00",
                    "unit_fee_cny": "68.50",
                    "window_start": "2026-06-05T08:00:00+08:00",
                    "window_end": "2026-06-05T14:00:00+08:00",
                    "rain_probability": 0.98,
                    "prior_cancel_rate": 0.95,
                    "planned_daily_hours": 36.0,
                },
            ],
        }
        orders = intake.ingest_payload(payload).valid_orders
        route_service = RouteCostEstimatorService(
            RouteEstimatorConfig(
                road_detour_factor=1.28,
                diesel_price_cny_per_l=Decimal("7.45"),
                toll_cny_per_km_cross_county=Decimal("0.55"),
                avg_speed_kmh=38.0,
                delay_prior_weight=0.35,
                machine_fuel_l_per_km={"combine_harvester": 0.42},
                machine_work_mu_per_hour={"combine_harvester": 14.5},
            )
        )
        route_batch = route_service.estimate_batch(orders, self.samples, self.cutoff)
        eval_batch = self.calibrator.evaluate_batch(orders, route_batch.estimates, artifacts)
        pred_map = {item.order_id: item for item in eval_batch.predictions}

        self.assertFalse(pred_map["NORMAL-01"].ood_rejected)
        self.assertTrue(pred_map["OOD-EXTREME"].ood_rejected)
        self.assertEqual(pred_map["OOD-EXTREME"].reliability_score, 0.0)
        self.assertIn("road_distance_km", pred_map["OOD-EXTREME"].rejection_reason)
        self.assertEqual(eval_batch.ood_rejected_count, 1)

    def test_parameter_hash_changes_when_temperature_or_version_changes(self) -> None:
        art_v1 = self.calibrator.fit_calibration(
            self.samples, self.cutoff, calibration_version="cal-v1", temperature_override=1.5
        )
        art_v2 = self.calibrator.fit_calibration(
            self.samples, self.cutoff, calibration_version="cal-v2", temperature_override=1.5
        )
        art_temp = self.calibrator.fit_calibration(
            self.samples, self.cutoff, calibration_version="cal-v1", temperature_override=2.8
        )
        self.assertNotEqual(art_v1.parameter_hash, art_v2.parameter_hash)
        self.assertNotEqual(art_v1.parameter_hash, art_temp.parameter_hash)

    def test_ece_zero_for_perfectly_calibrated_predictions(self) -> None:
        ece = compute_expected_calibration_error([0.0, 0.0, 1.0, 1.0], [0, 0, 1, 1], num_bins=4)
        self.assertEqual(ece, 0.0)

    def test_sigmoid_handles_extreme_logits_without_overflow(self) -> None:
        self.assertAlmostEqual(sigmoid(1000.0), 1.0, places=6)
        self.assertAlmostEqual(sigmoid(-1000.0), 0.0, places=6)
        self.assertAlmostEqual(sigmoid(0.0), 0.5, places=6)

    def test_empty_history_uses_default_temperature(self) -> None:
        artifacts = self.calibrator.fit_calibration([], self.cutoff)
        self.assertEqual(artifacts.fitted_samples, 0)
        self.assertEqual(artifacts.temperature, 1.85)


if __name__ == "__main__":
    unittest.main()
