from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from farm_machinery_rerank.harvest_task_intake import HarvestTaskIntakeService
from farm_machinery_rerank.route_cost_estimator import (
    HistoricalRouteSample,
    RouteCostEstimatorService,
    RouteEstimatorConfig,
    haversine_distance_km,
    load_historical_route_samples,
)

TZ_CN = timezone(timedelta(hours=8))


class TestRouteCostEstimator(unittest.TestCase):
    def setUp(self) -> None:
        self.config = RouteEstimatorConfig(
            road_detour_factor=1.28,
            diesel_price_cny_per_l=Decimal("7.45"),
            toll_cny_per_km_cross_county=Decimal("0.55"),
            avg_speed_kmh=38.0,
            delay_prior_weight=0.35,
            machine_fuel_l_per_km={
                "combine_harvester": 0.42,
                "grain_dryer": 0.36,
                "grain_hauler": 0.29,
            },
            machine_work_mu_per_hour={
                "combine_harvester": 14.5,
                "grain_dryer": 22.0,
                "grain_hauler": 26.0,
            },
        )
        self.service = RouteCostEstimatorService(self.config)
        self.cutoff = datetime(2026, 6, 5, 0, 0, tzinfo=TZ_CN)
        sample_csv = Path(__file__).resolve().parents[1] / "sample_data" / "machinery_crews_history.csv"
        self.samples = load_historical_route_samples(sample_csv)

    def test_trap_42_future_mutation_never_alters_historical_priors(self) -> None:
        """TRAP-42: 篡改未来时刻（>= cutoff）样本耗时与距离，不得改变历史拟合先验统计量。"""
        baseline_profile = self.service.fit_historical_priors(self.samples, self.cutoff)
        mutated_samples = []
        for item in self.samples:
            if item.record_time >= self.cutoff:
                mutated_samples.append(
                    HistoricalRouteSample(
                        record_id=item.record_id,
                        record_time=item.record_time,
                        township_id=item.township_id,
                        machine_type=item.machine_type,
                        distance_km=9999.0,
                        cross_county=item.cross_county,
                        rain_probability=item.rain_probability,
                        prior_cancel_rate=item.prior_cancel_rate,
                        planned_daily_hours=item.planned_daily_hours,
                        actual_delay_min=99999.0,
                        noshow_label=1,
                    )
                )
            else:
                mutated_samples.append(item)

        mutated_profile = self.service.fit_historical_priors(mutated_samples, self.cutoff)
        self.assertGreater(baseline_profile.excluded_future_count, 0)
        self.assertEqual(baseline_profile.fitted_sample_count, mutated_profile.fitted_sample_count)
        self.assertEqual(baseline_profile.global_mean_delay_min, mutated_profile.global_mean_delay_min)
        self.assertEqual(baseline_profile.global_std_delay_min, mutated_profile.global_std_delay_min)
        self.assertEqual(baseline_profile.bucket_mean_delay_min, mutated_profile.bucket_mean_delay_min)

    def test_trap_42_oof_delay_features_ignore_own_fold_and_future_samples(self) -> None:
        """TRAP-42: Out-of-Fold 编码只用历史折且排除未来样本，篡改未来数据不影响 OOF 特征。"""
        oof_base = self.service.compute_oof_delay_features(self.samples, self.cutoff, num_folds=3)
        future_sample = HistoricalRouteSample(
            record_id="HIS-FUTURE-999",
            record_time=datetime(2026, 6, 8, 10, 0, tzinfo=TZ_CN),
            township_id="dongguan",
            machine_type="combine_harvester",
            distance_km=120.0,
            cross_county=True,
            rain_probability=0.9,
            prior_cancel_rate=0.8,
            planned_daily_hours=16.0,
            actual_delay_min=5000.0,
            noshow_label=1,
        )
        oof_with_future = self.service.compute_oof_delay_features(
            [*self.samples, future_sample], self.cutoff, num_folds=3
        )
        self.assertEqual(oof_base, oof_with_future)
        self.assertEqual(len(oof_base), sum(1 for s in self.samples if s.record_time < self.cutoff))

    def test_haversine_distance_monotonic_and_zero_at_origin(self) -> None:
        self.assertAlmostEqual(haversine_distance_km(34.81, 115.62, 34.81, 115.62), 0.0, places=6)
        near_km = haversine_distance_km(34.81, 115.62, 34.85, 115.65)
        far_km = haversine_distance_km(34.81, 115.62, 35.20, 116.10)
        self.assertGreater(near_km, 0.0)
        self.assertGreater(far_km, near_km)

    def test_cross_county_incurs_toll_while_local_has_zero_toll(self) -> None:
        intake = HarvestTaskIntakeService(
            allowed_machine_types=("combine_harvester",),
            allowed_townships=("dongguan",),
            window_version="w23",
        )
        base_payload = {
            "batch_id": "route-test",
            "dispatch_time": "2026-06-05T07:30:00+08:00",
            "candidates": [
                {
                    "order_id": "CROSS-1",
                    "crew_id": "C1",
                    "crew_name": "跨县组",
                    "machine_type": "combine_harvester",
                    "township_id": "dongguan",
                    "origin_lat": 34.95,
                    "origin_lon": 115.72,
                    "target_lat": 34.8125,
                    "target_lon": 115.621,
                    "cross_county": True,
                    "area_mu": "80.00",
                    "yield_kg_per_mu": "550.00",
                    "unit_fee_cny": "68.50",
                    "window_start": "2026-06-05T08:00:00+08:00",
                    "window_end": "2026-06-05T14:00:00+08:00",
                },
                {
                    "order_id": "LOCAL-1",
                    "crew_id": "C2",
                    "crew_name": "本县组",
                    "machine_type": "combine_harvester",
                    "township_id": "dongguan",
                    "origin_lat": 34.95,
                    "origin_lon": 115.72,
                    "target_lat": 34.8125,
                    "target_lon": 115.621,
                    "cross_county": False,
                    "area_mu": "80.00",
                    "yield_kg_per_mu": "550.00",
                    "unit_fee_cny": "68.50",
                    "window_start": "2026-06-05T08:00:00+08:00",
                    "window_end": "2026-06-05T14:00:00+08:00",
                },
            ],
        }
        orders = intake.ingest_payload(base_payload).valid_orders
        batch = self.service.estimate_batch(orders, self.samples, self.cutoff)
        est_map = {item.order_id: item for item in batch.estimates}
        self.assertGreater(est_map["CROSS-1"].toll_cost_cny, Decimal("0.00"))
        self.assertEqual(est_map["LOCAL-1"].toll_cost_cny, Decimal("0.00"))
        self.assertGreater(
            est_map["CROSS-1"].total_transfer_cost_cny,
            est_map["LOCAL-1"].total_transfer_cost_cny,
        )

    def test_empty_history_falls_back_to_safe_default_priors(self) -> None:
        profile = self.service.fit_historical_priors([], self.cutoff)
        self.assertEqual(profile.fitted_sample_count, 0)
        self.assertEqual(profile.global_mean_delay_min, 15.0)

    def test_rejects_invalid_speed_configuration(self) -> None:
        bad_cfg = RouteEstimatorConfig(
            road_detour_factor=1.2,
            diesel_price_cny_per_l=Decimal("7.45"),
            toll_cny_per_km_cross_county=Decimal("0.55"),
            avg_speed_kmh=0.0,
            delay_prior_weight=0.35,
            machine_fuel_l_per_km={},
            machine_work_mu_per_hour={},
        )
        with self.assertRaises(ValueError):
            RouteCostEstimatorService(bad_cfg)


if __name__ == "__main__":
    unittest.main()
