from __future__ import annotations

import hashlib
import json
from collections import deque
from typing import Mapping, Sequence

from farm_machinery_rerank.crop_window_ranker.contracts import RankedDispatchCandidate
from farm_machinery_rerank.fleet_mix_reranker.contracts import (
    FleetMixConfig,
    FleetMixResult,
    RerankCacheContext,
    RerankedDispatchItem,
    StageDependencyCycleError,
)

DEFAULT_PIPELINE_DAG: dict[str, tuple[str, ...]] = {
    "harvest_task_intake": (),
    "route_cost_estimator": ("harvest_task_intake",),
    "noshow_calibrator": ("harvest_task_intake", "route_cost_estimator"),
    "dispatch_barrier_guard": ("harvest_task_intake", "noshow_calibrator"),
    "crop_window_ranker": (
        "harvest_task_intake",
        "route_cost_estimator",
        "noshow_calibrator",
        "dispatch_barrier_guard",
    ),
    "fleet_mix_reranker": ("crop_window_ranker",),
    "county_balance_guard": ("harvest_task_intake", "fleet_mix_reranker"),
    "tractor_dispatch_log": (
        "noshow_calibrator",
        "dispatch_barrier_guard",
        "fleet_mix_reranker",
        "county_balance_guard",
    ),
}


def validate_stage_dag(stage_edges: Mapping[str, Sequence[str]]) -> tuple[str, ...]:
    """Validates acyclic multi-stage computation graph and returns deterministic topological order."""
    nodes: set[str] = set(stage_edges.keys())
    for deps in stage_edges.values():
        nodes.update(deps)

    in_degree: dict[str, int] = {node: 0 for node in nodes}
    dependents: dict[str, list[str]] = {node: [] for node in nodes}
    for stage, deps in stage_edges.items():
        unique_deps = sorted(set(deps))
        for upstream in unique_deps:
            if upstream == stage:
                raise StageDependencyCycleError(f"self-loop detected on stage: {stage}")
            dependents[upstream].append(stage)
            in_degree[stage] += 1

    ready = deque(sorted(node for node, deg in in_degree.items() if deg == 0))
    ordered: list[str] = []
    while ready:
        current = ready.popleft()
        ordered.append(current)
        for child in sorted(dependents[current]):
            in_degree[child] -= 1
            if in_degree[child] == 0:
                ready.append(child)

    if len(ordered) != len(nodes):
        cyclic_nodes = sorted(node for node, deg in in_degree.items() if deg > 0)
        raise StageDependencyCycleError(
            f"cyclic stage dependency detected among: {', '.join(cyclic_nodes)}"
        )
    return tuple(ordered)


class FleetMixRerankerService:
    """Diversity-constrained fleet reranker with DAG cycle protection and version-bound caching."""

    def __init__(self, config: FleetMixConfig) -> None:
        if config.top_k < 1:
            raise ValueError("top_k must be >= 1")
        if not (0.0 <= config.diversity_lambda <= 1.0):
            raise ValueError("diversity_lambda must lie in [0.0, 1.0]")
        self._config = config
        self._cache: dict[str, FleetMixResult] = {}
        self._last_context: RerankCacheContext | None = None
        self._last_cache_key: str | None = None

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    def build_cache_key(
        self,
        context: RerankCacheContext,
        candidates: Sequence[RankedDispatchCandidate],
    ) -> str:
        candidate_fingerprint = [
            (item.order_id, item.machine_type, item.township_id, round(item.final_rank_score, 6))
            for item in candidates
        ]
        payload = {
            "code_version": context.code_version,
            "policy_hash": context.policy_hash,
            "window_version": context.window_version,
            "calibration_hash": context.calibration_hash,
            "config": self._config.to_dict(),
            "candidates": candidate_fingerprint,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]

    def _diagnose_invalidation_reason(self, context: RerankCacheContext) -> str:
        if self._last_context is None:
            return "cold_cache"
        changes: list[str] = []
        if context.code_version != self._last_context.code_version:
            changes.append("code_version_changed")
        if context.policy_hash != self._last_context.policy_hash:
            changes.append("policy_hash_changed")
        if context.window_version != self._last_context.window_version:
            changes.append("window_version_changed")
        if context.calibration_hash != self._last_context.calibration_hash:
            changes.append("calibration_hash_changed")
        if not changes:
            return "candidate_pool_changed"
        return ",".join(changes)

    def _pair_similarity(
        self,
        candidate: RankedDispatchCandidate,
        selected_item: RerankedDispatchItem,
    ) -> float:
        same_machine = 1.0 if candidate.machine_type == selected_item.machine_type else 0.0
        same_township = 1.0 if candidate.township_id == selected_item.township_id else 0.0
        return 0.70 * same_machine + 0.30 * same_township

    def rerank(
        self,
        candidates: Sequence[RankedDispatchCandidate],
        context: RerankCacheContext,
    ) -> FleetMixResult:
        """Reranks candidates for fleet diversity while invalidating stale cache on upstream changes."""
        topo_order = validate_stage_dag(context.stage_edges)
        cache_key = self.build_cache_key(context=context, candidates=candidates)
        if cache_key in self._cache:
            cached = self._cache[cache_key]
            return FleetMixResult(
                cache_key=cached.cache_key,
                cache_hit=True,
                cache_invalidation_reason="hit",
                topological_order=cached.topological_order,
                items=cached.items,
                machine_type_distribution=dict(cached.machine_type_distribution),
                max_consecutive_same_type=cached.max_consecutive_same_type,
                floor_constraints_met=cached.floor_constraints_met,
            )

        invalidation_reason = self._diagnose_invalidation_reason(context)
        target_count = min(self._config.top_k, len(candidates))
        if target_count == 0:
            empty_result = FleetMixResult(
                cache_key=cache_key,
                cache_hit=False,
                cache_invalidation_reason=invalidation_reason,
                topological_order=topo_order,
                items=(),
                machine_type_distribution={},
                max_consecutive_same_type=0,
                floor_constraints_met=False,
            )
            self._cache[cache_key] = empty_result
            self._last_context = context
            self._last_cache_key = cache_key
            return empty_result

        remaining = list(candidates)
        selected: list[RerankedDispatchItem] = []
        type_counts: dict[str, int] = {}

        for position in range(1, target_count + 1):
            slots_left = target_count - len(selected)
            deficits: dict[str, int] = {}
            for machine_type, min_required in self._config.min_type_floor.items():
                available = sum(1 for item in remaining if item.machine_type == machine_type)
                needed = max(0, min_required - type_counts.get(machine_type, 0))
                if needed > 0 and available > 0:
                    deficits[machine_type] = min(needed, available)

            total_deficit = sum(deficits.values())
            must_enforce_floor = total_deficit >= slots_left and total_deficit > 0

            pool = [
                cand for cand in remaining if not must_enforce_floor or cand.machine_type in deficits
            ]
            if not pool:
                pool = remaining

            best_candidate: RankedDispatchCandidate | None = None
            best_adjusted = float("-inf")
            best_floor_flag = False

            for cand in pool:
                max_sim = 0.0
                if selected:
                    max_sim = max(self._pair_similarity(cand, chosen) for chosen in selected)
                consecutive_pen = 0.0
                if selected and selected[-1].machine_type == cand.machine_type:
                    consecutive_pen = self._config.consecutive_same_type_penalty

                floor_bonus = 0.0
                floor_protected = False
                if cand.machine_type in deficits:
                    floor_bonus = 0.16 if must_enforce_floor else 0.06
                    floor_protected = must_enforce_floor

                mmr_score = (
                    self._config.diversity_lambda * cand.final_rank_score
                    - (1.0 - self._config.diversity_lambda) * max_sim
                    - consecutive_pen
                    + floor_bonus
                )
                if (
                    best_candidate is None
                    or mmr_score > best_adjusted
                    or (
                        abs(mmr_score - best_adjusted) < 1e-12
                        and cand.order_id < best_candidate.order_id
                    )
                ):
                    best_candidate = cand
                    best_adjusted = mmr_score
                    best_floor_flag = floor_protected

            assert best_candidate is not None
            remaining.remove(best_candidate)
            type_counts[best_candidate.machine_type] = (
                type_counts.get(best_candidate.machine_type, 0) + 1
            )
            selected.append(
                RerankedDispatchItem(
                    dispatch_position=position,
                    order_id=best_candidate.order_id,
                    crew_id=best_candidate.crew_id,
                    crew_name=best_candidate.crew_name,
                    machine_type=best_candidate.machine_type,
                    township_id=best_candidate.township_id,
                    area_mu_str=best_candidate.area_mu_str,
                    base_rank_score=best_candidate.final_rank_score,
                    diversity_adjusted_score=round(best_adjusted, 6),
                    floor_protected=best_floor_flag,
                    calibrated_noshow_prob=best_candidate.calibrated_noshow_prob,
                    total_transfer_cost_cny=best_candidate.total_transfer_cost_cny,
                )
            )

        max_run = 0
        current_run = 0
        prev_type: str | None = None
        for chosen in selected:
            if chosen.machine_type == prev_type:
                current_run += 1
            else:
                current_run = 1
                prev_type = chosen.machine_type
            max_run = max(max_run, current_run)

        available_by_type: dict[str, int] = {}
        for cand in candidates:
            available_by_type[cand.machine_type] = available_by_type.get(cand.machine_type, 0) + 1
        floor_met = all(
            type_counts.get(m_type, 0) >= min(req_count, available_by_type.get(m_type, 0))
            for m_type, req_count in self._config.min_type_floor.items()
        )

        result = FleetMixResult(
            cache_key=cache_key,
            cache_hit=False,
            cache_invalidation_reason=invalidation_reason,
            topological_order=topo_order,
            items=tuple(selected),
            machine_type_distribution=type_counts,
            max_consecutive_same_type=max_run,
            floor_constraints_met=floor_met,
        )
        self._cache[cache_key] = result
        self._last_context = context
        self._last_cache_key = cache_key
        return result
