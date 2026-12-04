from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class StageDependencyCycleError(ValueError):
    """Raised when a multi-stage reranking DAG contains a cyclic dependency."""


@dataclass(frozen=True)
class FleetMixConfig:
    top_k: int
    diversity_lambda: float
    consecutive_same_type_penalty: float
    min_type_floor: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "top_k": self.top_k,
            "diversity_lambda": self.diversity_lambda,
            "consecutive_same_type_penalty": self.consecutive_same_type_penalty,
            "min_type_floor": dict(self.min_type_floor),
        }


@dataclass(frozen=True)
class RerankCacheContext:
    code_version: str
    policy_hash: str
    window_version: str
    calibration_hash: str
    stage_edges: dict[str, tuple[str, ...]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "code_version": self.code_version,
            "policy_hash": self.policy_hash,
            "window_version": self.window_version,
            "calibration_hash": self.calibration_hash,
            "stage_count": len(self.stage_edges),
        }


@dataclass(frozen=True)
class RerankedDispatchItem:
    dispatch_position: int
    order_id: str
    crew_id: str
    crew_name: str
    machine_type: str
    township_id: str
    area_mu_str: str
    base_rank_score: float
    diversity_adjusted_score: float
    floor_protected: bool
    calibrated_noshow_prob: float
    total_transfer_cost_cny: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "dispatch_position": self.dispatch_position,
            "order_id": self.order_id,
            "crew_id": self.crew_id,
            "crew_name": self.crew_name,
            "machine_type": self.machine_type,
            "township_id": self.township_id,
            "area_mu": self.area_mu_str,
            "base_rank_score": round(self.base_rank_score, 6),
            "diversity_adjusted_score": round(self.diversity_adjusted_score, 6),
            "floor_protected": self.floor_protected,
            "calibrated_noshow_prob": round(self.calibrated_noshow_prob, 4),
            "total_transfer_cost_cny": self.total_transfer_cost_cny,
        }


@dataclass(frozen=True)
class FleetMixResult:
    cache_key: str
    cache_hit: bool
    cache_invalidation_reason: str
    topological_order: tuple[str, ...]
    items: tuple[RerankedDispatchItem, ...]
    machine_type_distribution: dict[str, int]
    max_consecutive_same_type: int
    floor_constraints_met: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_key": self.cache_key,
            "cache_hit": self.cache_hit,
            "cache_invalidation_reason": self.cache_invalidation_reason,
            "topological_order": list(self.topological_order),
            "machine_type_distribution": dict(self.machine_type_distribution),
            "max_consecutive_same_type": self.max_consecutive_same_type,
            "floor_constraints_met": self.floor_constraints_met,
            "items": [item.to_dict() for item in self.items],
        }
