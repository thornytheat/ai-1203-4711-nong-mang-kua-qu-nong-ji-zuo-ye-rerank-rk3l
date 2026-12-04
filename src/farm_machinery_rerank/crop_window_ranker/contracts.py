from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RankerConfig:
    rrf_k: int
    urgency_weight: float
    economy_weight: float
    reliability_weight: float
    ips_decay_exponent: float
    ips_min_propensity: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "rrf_k": self.rrf_k,
            "urgency_weight": self.urgency_weight,
            "economy_weight": self.economy_weight,
            "reliability_weight": self.reliability_weight,
            "ips_decay_exponent": self.ips_decay_exponent,
            "ips_min_propensity": self.ips_min_propensity,
        }


@dataclass(frozen=True)
class ChannelScoreSnapshot:
    urgency_raw: float
    economy_raw: float
    reliability_raw: float
    urgency_rank: int
    economy_rank: int
    reliability_rank: int
    urgency_percentile: float
    economy_percentile: float
    reliability_percentile: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "urgency_raw": round(self.urgency_raw, 4),
            "economy_raw": round(self.economy_raw, 4),
            "reliability_raw": round(self.reliability_raw, 4),
            "urgency_rank": self.urgency_rank,
            "economy_rank": self.economy_rank,
            "reliability_rank": self.reliability_rank,
            "urgency_percentile": round(self.urgency_percentile, 4),
            "economy_percentile": round(self.economy_percentile, 4),
            "reliability_percentile": round(self.reliability_percentile, 4),
        }


@dataclass(frozen=True)
class RankedDispatchCandidate:
    order_id: str
    crew_id: str
    crew_name: str
    machine_type: str
    township_id: str
    area_mu_str: str
    exposure_rank: int
    propensity: float
    ips_boost_factor: float
    rrf_fusion_score: float
    final_rank_score: float
    calibrated_noshow_prob: float
    total_transfer_cost_cny: str
    channels: ChannelScoreSnapshot

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "crew_id": self.crew_id,
            "crew_name": self.crew_name,
            "machine_type": self.machine_type,
            "township_id": self.township_id,
            "area_mu": self.area_mu_str,
            "exposure_rank": self.exposure_rank,
            "propensity": round(self.propensity, 4),
            "ips_boost_factor": round(self.ips_boost_factor, 4),
            "rrf_fusion_score": round(self.rrf_fusion_score, 6),
            "final_rank_score": round(self.final_rank_score, 6),
            "calibrated_noshow_prob": round(self.calibrated_noshow_prob, 4),
            "total_transfer_cost_cny": self.total_transfer_cost_cny,
            "channels": self.channels.to_dict(),
        }


@dataclass(frozen=True)
class RankingMetricsReport:
    status_code: str
    candidate_count: int
    positive_count: int
    empty_query_count: int
    ndcg_at_k: float
    pr_auc: float
    macro_f1: float
    micro_f1: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_code": self.status_code,
            "candidate_count": self.candidate_count,
            "positive_count": self.positive_count,
            "empty_query_count": self.empty_query_count,
            "ndcg_at_k": round(self.ndcg_at_k, 4),
            "pr_auc": round(self.pr_auc, 4),
            "macro_f1": round(self.macro_f1, 4),
            "micro_f1": round(self.micro_f1, 4),
        }


@dataclass(frozen=True)
class RankingBatchResult:
    status_code: str
    window_version: str
    calibration_hash: str
    ranked_candidates: tuple[RankedDispatchCandidate, ...]
    excluded_ood_order_ids: tuple[str, ...]
    metrics: RankingMetricsReport
    blocked_order_ids: tuple[str, ...] = ()
    eligible_order_ids: tuple[str, ...] = ()
