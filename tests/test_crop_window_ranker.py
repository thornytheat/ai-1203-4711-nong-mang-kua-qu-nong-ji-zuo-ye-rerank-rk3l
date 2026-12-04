from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from farm_machinery_rerank.crop_window_ranker import (
    CropWindowRankerService,
    RankerConfig,
    compute_channel_percentiles,
    compute_ips_weight,
)
from farm_machinery_rerank.harvest_task_intake import HarvestTaskIntakeService
from farm_machinery_rerank.noshow_calibrator import (
    CalibrationConfig,
    NoShowCalibratorService,
)
from farm_machinery_rerank.route_cost_estimator import (
    RouteCostEstimatorService,
    RouteEstimatorConfig,
    load_historical_route_samples,
)

TZ_CN = timezone(timedelta(hours=8))


class TestCropWindowRanker(unittest.TestCase):
    def setUp(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        sample_payload = json.loads(
            (project_root / "sample_data" / "wheat_harvest_requests.json").read_text(encoding="utf-8")
        )
        history_samples = load_historical_route_samples(
            project_root / "sample_data" / "machinery_crews_history.csv"
        )
        self.cutoff = datetime(2026, 6, 5, 0, 0, tzinfo=TZ_CN)
        self.intake = HarvestTaskIntakeService(
            allowed_machine_types=("combine_harvester", "grain_dryer", "grain_hauler"),
            allowed_townships=("dongguan", "liulin", "datun", "wali"),
            window_version="wheat-maturation-2026-w23",
        )
        self.intake_batch = self.intake.ingest_payload(sample_payload)
        route_service = RouteCostEstimatorService(
            RouteEstimatorConfig(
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
        )
        self.route_batch = route_service.estimate_batch(
            self.intake_batch.valid_orders, history_samples, self.cutoff
        )
        calibrator = NoShowCalibratorService(
            CalibrationConfig(
                calibration_version="cal-20260605-v1",
                default_temperature=1.85,
                ood_distance_threshold=3.4,
                ood_energy_threshold=1.25,
                accept_risk_threshold=0.42,
            )
        )
        self.artifacts = calibrator.fit_calibration(history_samples, self.cutoff)
        self.noshow_batch = calibrator.evaluate_batch(
            self.intake_batch.valid_orders, self.route_batch.estimates, self.artifacts
        )
        self.ranker = CropWindowRankerService(
            RankerConfig(
                rrf_k=30,
                urgency_weight=0.42,
                economy_weight=0.28,
                reliability_weight=0.30,
                ips_decay_exponent=0.72,
                ips_min_propensity=0.12,
            )
        )

    def test_trap_50_channel_scaling_invariance_preserves_fused_ranking(self) -> None:
        """TRAP-50: 将任一异构通道原始分放大 1000 倍，不得改变 RRF/分位数融合排序结果。"""
        baseline = self.ranker.rank_candidates(
            orders=self.intake_batch.valid_orders,
            route_estimates=self.route_batch.estimates,
            noshow_predictions=self.noshow_batch.predictions,
            dispatch_time=self.intake_batch.dispatch_time,
            window_version="w23",
            calibration_hash=self.artifacts.parameter_hash,
            channel_scale_multipliers=(1.0, 1.0, 1.0),
        )
        scaled_urgency = self.ranker.rank_candidates(
            orders=self.intake_batch.valid_orders,
            route_estimates=self.route_batch.estimates,
            noshow_predictions=self.noshow_batch.predictions,
            dispatch_time=self.intake_batch.dispatch_time,
            window_version="w23",
            calibration_hash=self.artifacts.parameter_hash,
            channel_scale_multipliers=(1000.0, 1.0, 1.0),
        )
        scaled_reliability = self.ranker.rank_candidates(
            orders=self.intake_batch.valid_orders,
            route_estimates=self.route_batch.estimates,
            noshow_predictions=self.noshow_batch.predictions,
            dispatch_time=self.intake_batch.dispatch_time,
            window_version="w23",
            calibration_hash=self.artifacts.parameter_hash,
            channel_scale_multipliers=(1.0, 1.0, 5000.0),
        )
        base_ids = [item.order_id for item in baseline.ranked_candidates]
        self.assertEqual(base_ids, [item.order_id for item in scaled_urgency.ranked_candidates])
        self.assertEqual(base_ids, [item.order_id for item in scaled_reliability.ranked_candidates])

    def test_trap_50_ips_debiasing_lifts_low_exposure_high_quality_tail_candidate(self) -> None:
        """TRAP-50: IPS 逆倾向加权纠偏应提升尾部高质低曝光候选的排序分与名次。"""
        no_ips = self.ranker.rank_candidates(
            orders=self.intake_batch.valid_orders,
            route_estimates=self.route_batch.estimates,
            noshow_predictions=self.noshow_batch.predictions,
            dispatch_time=self.intake_batch.dispatch_time,
            window_version="w23",
            calibration_hash=self.artifacts.parameter_hash,
            enable_ips=False,
        )
        with_ips = self.ranker.rank_candidates(
            orders=self.intake_batch.valid_orders,
            route_estimates=self.route_batch.estimates,
            noshow_predictions=self.noshow_batch.predictions,
            dispatch_time=self.intake_batch.dispatch_time,
            window_version="w23",
            calibration_hash=self.artifacts.parameter_hash,
            enable_ips=True,
        )
        no_ips_map = {item.order_id: item for item in no_ips.ranked_candidates}
        with_ips_map = {item.order_id: item for item in with_ips.ranked_candidates}
        tail_id = "ORD-4711-004"  # exposure_rank=9, 高可靠度
        head_id = "ORD-4711-002"  # exposure_rank=1
        self.assertGreater(
            with_ips_map[tail_id].final_rank_score,
            no_ips_map[tail_id].final_rank_score,
        )
        self.assertEqual(with_ips_map[head_id].ips_boost_factor, 1.0)
        self.assertGreater(with_ips_map[tail_id].ips_boost_factor, 1.1)

    def test_trap_43_empty_candidates_returns_safe_status_without_zero_division(self) -> None:
        """TRAP-43: 空候选集输入不抛异常，返回 EMPTY_CANDIDATES 与明确空集计数。"""
        result = self.ranker.rank_candidates(
            orders=[],
            route_estimates=[],
            noshow_predictions=[],
            dispatch_time=self.intake_batch.dispatch_time,
            window_version="w23",
            calibration_hash=self.artifacts.parameter_hash,
        )
        self.assertEqual(result.status_code, "EMPTY_CANDIDATES")
        self.assertEqual(result.metrics.status_code, "EMPTY_CANDIDATES")
        self.assertEqual(result.metrics.empty_query_count, 1)
        self.assertEqual(result.metrics.ndcg_at_k, 0.0)
        self.assertEqual(result.metrics.pr_auc, 0.0)

    def test_trap_43_all_negative_bucket_returns_no_positive_labels_safely(self) -> None:
        """TRAP-43: 全负样本桶下 NDCG/PR-AUC/F1 不出现 0/0 崩溃，显式返回 NO_POSITIVE_LABELS。"""
        ranked = self.ranker.rank_candidates(
            orders=self.intake_batch.valid_orders,
            route_estimates=self.route_batch.estimates,
            noshow_predictions=self.noshow_batch.predictions,
            dispatch_time=self.intake_batch.dispatch_time,
            window_version="w23",
            calibration_hash=self.artifacts.parameter_hash,
        )
        all_zero_rel = {item.order_id: 0 for item in ranked.ranked_candidates}
        report = self.ranker.evaluate_ranking_metrics(
            ranked_candidates=ranked.ranked_candidates,
            relevance_map=all_zero_rel,
            top_k=5,
        )
        self.assertEqual(report.status_code, "NO_POSITIVE_LABELS")
        self.assertEqual(report.positive_count, 0)
        self.assertEqual(report.empty_query_count, 1)
        self.assertEqual(report.ndcg_at_k, 0.0)
        self.assertEqual(report.macro_f1, 0.0)

    def test_normal_ranking_produces_bounded_metrics(self) -> None:
        result = self.ranker.rank_candidates(
            orders=self.intake_batch.valid_orders,
            route_estimates=self.route_batch.estimates,
            noshow_predictions=self.noshow_batch.predictions,
            dispatch_time=self.intake_batch.dispatch_time,
            window_version="w23",
            calibration_hash=self.artifacts.parameter_hash,
        )
        self.assertEqual(result.status_code, "OK")
        self.assertEqual(result.metrics.status_code, "OK")
        self.assertGreater(result.metrics.ndcg_at_k, 0.0)
        self.assertLessEqual(result.metrics.ndcg_at_k, 1.0)
        self.assertGreater(result.metrics.pr_auc, 0.0)
        self.assertLessEqual(result.metrics.pr_auc, 1.0)

    def test_channel_percentiles_and_ips_propensity_bounds(self) -> None:
        ranks, pcts = compute_channel_percentiles({"a": 10.0, "b": 30.0, "c": 20.0})
        self.assertEqual(ranks, {"b": 1, "c": 2, "a": 3})
        self.assertEqual(pcts["b"], 1.0)
        self.assertEqual(pcts["a"], 0.0)
        propensity, boost = compute_ips_weight(exposure_rank=50, decay_exponent=0.8, min_propensity=0.12)
        self.assertEqual(propensity, 0.12)
        self.assertGreater(boost, 1.0)

    def test_all_ood_candidates_returns_all_ood_rejected_status(self) -> None:
        forced_ood = [
            type(pred)(
                **{**pred.__dict__, "ood_rejected": True, "rejection_reason": "synthetic"}
            )
            for pred in self.noshow_batch.predictions
        ]
        result = self.ranker.rank_candidates(
            orders=self.intake_batch.valid_orders,
            route_estimates=self.route_batch.estimates,
            noshow_predictions=forced_ood,
            dispatch_time=self.intake_batch.dispatch_time,
            window_version="w23",
            calibration_hash=self.artifacts.parameter_hash,
        )
        self.assertEqual(result.status_code, "ALL_OOD_REJECTED")
        self.assertEqual(len(result.ranked_candidates), 0)
        self.assertEqual(len(result.excluded_ood_order_ids), len(self.intake_batch.valid_orders))


if __name__ == "__main__":
    unittest.main()
