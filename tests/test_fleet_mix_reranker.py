from __future__ import annotations

import unittest

from farm_machinery_rerank.crop_window_ranker import (
    ChannelScoreSnapshot,
    RankedDispatchCandidate,
)
from farm_machinery_rerank.fleet_mix_reranker import (
    DEFAULT_PIPELINE_DAG,
    FleetMixConfig,
    FleetMixRerankerService,
    RerankCacheContext,
    StageDependencyCycleError,
    validate_stage_dag,
)


def make_candidate(
    order_id: str,
    machine_type: str,
    township_id: str,
    score: float,
) -> RankedDispatchCandidate:
    snap = ChannelScoreSnapshot(
        urgency_raw=500.0,
        economy_raw=75.0,
        reliability_raw=0.9,
        urgency_rank=1,
        economy_rank=1,
        reliability_rank=1,
        urgency_percentile=0.8,
        economy_percentile=0.8,
        reliability_percentile=0.9,
    )
    return RankedDispatchCandidate(
        order_id=order_id,
        crew_id=f"CREW-{order_id}",
        crew_name=f"农机队-{order_id}",
        machine_type=machine_type,
        township_id=township_id,
        area_mu_str="60.00",
        exposure_rank=2,
        propensity=0.6,
        ips_boost_factor=1.05,
        rrf_fusion_score=score,
        final_rank_score=score,
        calibrated_noshow_prob=0.1,
        total_transfer_cost_cny="120.00",
        channels=snap,
    )


class TestFleetMixReranker(unittest.TestCase):
    def setUp(self) -> None:
        self.config = FleetMixConfig(
            top_k=6,
            diversity_lambda=0.65,
            consecutive_same_type_penalty=0.22,
            min_type_floor={
                "combine_harvester": 2,
                "grain_dryer": 1,
                "grain_hauler": 1,
            },
        )
        self.service = FleetMixRerankerService(self.config)
        self.candidates = [
            make_candidate("ORD-1", "combine_harvester", "dongguan", 0.96),
            make_candidate("ORD-2", "combine_harvester", "dongguan", 0.94),
            make_candidate("ORD-3", "combine_harvester", "liulin", 0.92),
            make_candidate("ORD-4", "combine_harvester", "datun", 0.90),
            make_candidate("ORD-5", "grain_dryer", "liulin", 0.72),
            make_candidate("ORD-6", "grain_hauler", "wali", 0.68),
            make_candidate("ORD-7", "grain_dryer", "datun", 0.65),
        ]
        self.base_context = RerankCacheContext(
            code_version="1.0.0",
            policy_hash="policyhash-v1",
            window_version="wheat-maturation-2026-w23",
            calibration_hash="calhash-v1",
            stage_edges=DEFAULT_PIPELINE_DAG,
        )

    def test_trap_54_cyclic_stage_dag_is_rejected(self) -> None:
        """TRAP-54: 多阶段计算图含环依赖时必须拒绝执行并抛出 StageDependencyCycleError。"""
        cyclic_edges = {
            "harvest_task_intake": ("fleet_mix_reranker",),
            "crop_window_ranker": ("harvest_task_intake",),
            "fleet_mix_reranker": ("crop_window_ranker",),
        }
        with self.assertRaises(StageDependencyCycleError):
            validate_stage_dag(cyclic_edges)

        bad_ctx = RerankCacheContext(
            code_version="1.0.0",
            policy_hash="policyhash-v1",
            window_version="w23",
            calibration_hash="calhash-v1",
            stage_edges=cyclic_edges,
        )
        with self.assertRaises(StageDependencyCycleError):
            self.service.rerank(self.candidates, bad_ctx)

    def test_trap_54_upstream_param_or_version_change_invalidates_stale_cache(self) -> None:
        """TRAP-54: 改动成熟窗版本或校准参数哈希后，自动失效旧缓存并重算下游重排。"""
        first_run = self.service.rerank(self.candidates, self.base_context)
        self.assertFalse(first_run.cache_hit)
        self.assertEqual(first_run.cache_invalidation_reason, "cold_cache")

        second_run = self.service.rerank(self.candidates, self.base_context)
        self.assertTrue(second_run.cache_hit)
        self.assertEqual(second_run.cache_key, first_run.cache_key)

        updated_cal_ctx = RerankCacheContext(
            code_version="1.0.0",
            policy_hash="policyhash-v1",
            window_version="wheat-maturation-2026-w23",
            calibration_hash="calhash-v2-recalibrated",
            stage_edges=DEFAULT_PIPELINE_DAG,
        )
        third_run = self.service.rerank(self.candidates, updated_cal_ctx)
        self.assertFalse(third_run.cache_hit)
        self.assertNotEqual(third_run.cache_key, first_run.cache_key)
        self.assertIn("calibration_hash_changed", third_run.cache_invalidation_reason)

        updated_window_ctx = RerankCacheContext(
            code_version="1.0.0",
            policy_hash="policyhash-v2",
            window_version="wheat-maturation-2026-w24",
            calibration_hash="calhash-v2-recalibrated",
            stage_edges=DEFAULT_PIPELINE_DAG,
        )
        fourth_run = self.service.rerank(self.candidates, updated_window_ctx)
        self.assertFalse(fourth_run.cache_hit)
        self.assertIn("window_version_changed", fourth_run.cache_invalidation_reason)
        self.assertIn("policy_hash_changed", fourth_run.cache_invalidation_reason)

    def test_enforces_minimum_machine_type_floor_across_all_three_types(self) -> None:
        result = self.service.rerank(self.candidates, self.base_context)
        self.assertTrue(result.floor_constraints_met)
        self.assertGreaterEqual(result.machine_type_distribution.get("combine_harvester", 0), 2)
        self.assertGreaterEqual(result.machine_type_distribution.get("grain_dryer", 0), 1)
        self.assertGreaterEqual(result.machine_type_distribution.get("grain_hauler", 0), 1)

    def test_diversity_penalty_breaks_up_consecutive_same_machine_type(self) -> None:
        result = self.service.rerank(self.candidates, self.base_context)
        types = [item.machine_type for item in result.items]
        self.assertEqual(len(types), 6)
        self.assertNotEqual(types[0], types[1])
        self.assertLessEqual(result.max_consecutive_same_type, 2)

    def test_empty_candidates_handled_cleanly_with_valid_dag(self) -> None:
        result = self.service.rerank([], self.base_context)
        self.assertEqual(len(result.items), 0)
        self.assertEqual(result.max_consecutive_same_type, 0)
        self.assertEqual(len(result.topological_order), len(DEFAULT_PIPELINE_DAG))

    def test_self_loop_in_dag_is_rejected(self) -> None:
        with self.assertRaises(StageDependencyCycleError):
            validate_stage_dag({"stage_a": ("stage_a",)})


if __name__ == "__main__":
    unittest.main()
