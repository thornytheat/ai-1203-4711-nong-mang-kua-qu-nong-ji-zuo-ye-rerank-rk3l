from __future__ import annotations

import math
from datetime import datetime
from typing import Mapping, Sequence

from farm_machinery_rerank.crop_window_ranker.contracts import (
    ChannelScoreSnapshot,
    RankedDispatchCandidate,
    RankerConfig,
    RankingBatchResult,
    RankingMetricsReport,
)
from farm_machinery_rerank.harvest_task_intake.contracts import HarvestOrderRecord
from farm_machinery_rerank.noshow_calibrator.contracts import NoShowPrediction
from farm_machinery_rerank.route_cost_estimator.contracts import RouteCostEstimate


def compute_channel_percentiles(
    raw_scores: Mapping[str, float],
) -> tuple[dict[str, int], dict[str, float]]:
    """Converts arbitrary-scale channel scores into scale-invariant 1-based ranks and [0, 1] percentiles."""
    if not raw_scores:
        return {}, {}
    ordered = sorted(raw_scores.items(), key=lambda pair: (-pair[1], pair[0]))
    total = len(ordered)
    ranks: dict[str, int] = {}
    percentiles: dict[str, float] = {}
    for idx, (order_id, _) in enumerate(ordered):
        rank_pos = idx + 1
        ranks[order_id] = rank_pos
        if total == 1:
            percentiles[order_id] = 1.0
        else:
            percentiles[order_id] = (total - rank_pos) / (total - 1)
    return ranks, percentiles


def compute_ips_weight(
    exposure_rank: int,
    decay_exponent: float,
    min_propensity: float,
) -> tuple[float, float]:
    """Computes position propensity and stabilized inverse-propensity boost factor."""
    clamped_rank = max(1, int(exposure_rank))
    raw_propensity = 1.0 / (clamped_rank ** decay_exponent)
    propensity = max(min_propensity, min(1.0, raw_propensity))
    inv_propensity = 1.0 / propensity
    stabilized_boost = 1.0 + 0.12 * math.log(inv_propensity)
    return propensity, stabilized_boost


class CropWindowRankerService:
    """Scale-invariant RRF/percentile ranker with IPS debiasing and zero-safe evaluation."""

    def __init__(self, config: RankerConfig) -> None:
        if config.rrf_k < 1:
            raise ValueError("rrf_k must be >= 1")
        weight_sum = config.urgency_weight + config.economy_weight + config.reliability_weight
        if weight_sum <= 0.0:
            raise ValueError("fusion weights sum must be positive")
        self._config = config
        self._norm_urgency_weight = config.urgency_weight / weight_sum
        self._norm_economy_weight = config.economy_weight / weight_sum
        self._norm_reliability_weight = config.reliability_weight / weight_sum

    def compute_window_urgency_raw(
        self,
        order: HarvestOrderRecord,
        dispatch_time: datetime,
    ) -> float:
        """Computes raw harvest urgency score (0..1000 scale) from remaining maturation window."""
        hours_until_close = (order.window.end - dispatch_time).total_seconds() / 3600.0
        hours_until_start = max(0.0, (order.window.start - dispatch_time).total_seconds() / 3600.0)
        if hours_until_close <= 0.0:
            return 5.0
        immediacy = 600.0 / (1.0 + 0.22 * hours_until_close + 0.15 * hours_until_start)
        scale_bonus = min(350.0, float(order.area_mu) * 2.4)
        rain_rush = 80.0 * order.rain_probability
        return round(immediacy + scale_bonus + rain_rush, 4)

    def rank_candidates(
        self,
        orders: Sequence[HarvestOrderRecord],
        route_estimates: Sequence[RouteCostEstimate],
        noshow_predictions: Sequence[NoShowPrediction],
        dispatch_time: datetime,
        window_version: str,
        calibration_hash: str,
        channel_scale_multipliers: tuple[float, float, float] = (1.0, 1.0, 1.0),
        enable_ips: bool = True,
        eval_top_k: int = 5,
        blocked_order_ids: Sequence[str] | None = None,
    ) -> RankingBatchResult:
        """Fuses heterogeneous channels via rank-percentile + RRF and applies IPS position debiasing."""
        barrier_blocked = frozenset(blocked_order_ids or ())
        if not orders:
            empty_metrics = self.evaluate_ranking_metrics([], {}, top_k=eval_top_k)
            return RankingBatchResult(
                status_code="EMPTY_CANDIDATES",
                window_version=window_version,
                calibration_hash=calibration_hash,
                ranked_candidates=(),
                excluded_ood_order_ids=(),
                metrics=empty_metrics,
                blocked_order_ids=tuple(sorted(barrier_blocked)),
                eligible_order_ids=(),
            )

        route_map = {item.order_id: item for item in route_estimates}
        pred_map = {item.order_id: item for item in noshow_predictions}

        # 禁入处置在精排前生效：高危爽约/连坐停派单不参与排序
        orders_after_barrier = [
            order for order in orders if order.order_id not in barrier_blocked
        ]
        if not orders_after_barrier:
            empty_metrics = self.evaluate_ranking_metrics([], {}, top_k=eval_top_k)
            return RankingBatchResult(
                status_code="ALL_BARRIER_BLOCKED",
                window_version=window_version,
                calibration_hash=calibration_hash,
                ranked_candidates=(),
                excluded_ood_order_ids=(),
                metrics=empty_metrics,
                blocked_order_ids=tuple(
                    sorted(order.order_id for order in orders if order.order_id in barrier_blocked)
                ),
                eligible_order_ids=(),
            )

        eligible_orders: list[HarvestOrderRecord] = []
        excluded_ood: list[str] = []
        for order in orders_after_barrier:
            pred = pred_map[order.order_id]
            if pred.ood_rejected:
                excluded_ood.append(order.order_id)
            else:
                eligible_orders.append(order)

        if not eligible_orders:
            empty_metrics = self.evaluate_ranking_metrics([], {}, top_k=eval_top_k)
            return RankingBatchResult(
                status_code="ALL_OOD_REJECTED",
                window_version=window_version,
                calibration_hash=calibration_hash,
                ranked_candidates=(),
                excluded_ood_order_ids=tuple(excluded_ood),
                metrics=empty_metrics,
                blocked_order_ids=tuple(sorted(barrier_blocked)),
                eligible_order_ids=(),
            )

        urg_mult, eco_mult, rel_mult = channel_scale_multipliers
        if urg_mult <= 0.0 or eco_mult <= 0.0 or rel_mult <= 0.0:
            raise ValueError("channel_scale_multipliers must be strictly positive")

        urgency_raw_map: dict[str, float] = {}
        economy_raw_map: dict[str, float] = {}
        reliability_raw_map: dict[str, float] = {}
        for order in eligible_orders:
            route_item = route_map[order.order_id]
            pred_item = pred_map[order.order_id]
            urgency_raw_map[order.order_id] = (
                self.compute_window_urgency_raw(order, dispatch_time) * urg_mult
            )
            economy_raw_map[order.order_id] = route_item.route_economy_raw_score * eco_mult
            reliability_raw_map[order.order_id] = pred_item.reliability_score * rel_mult

        urg_ranks, urg_pcts = compute_channel_percentiles(urgency_raw_map)
        eco_ranks, eco_pcts = compute_channel_percentiles(economy_raw_map)
        rel_ranks, rel_pcts = compute_channel_percentiles(reliability_raw_map)

        ranked_items: list[RankedDispatchCandidate] = []
        relevance_map: dict[str, int] = {}
        rrf_k = self._config.rrf_k

        for order in eligible_orders:
            order_id = order.order_id
            route_item = route_map[order_id]
            pred_item = pred_map[order_id]
            if order.historical_relevance is not None:
                relevance_map[order_id] = int(order.historical_relevance)

            rrf_component = (
                self._norm_urgency_weight / (rrf_k + urg_ranks[order_id])
                + self._norm_economy_weight / (rrf_k + eco_ranks[order_id])
                + self._norm_reliability_weight / (rrf_k + rel_ranks[order_id])
            ) * rrf_k
            pct_component = (
                self._norm_urgency_weight * urg_pcts[order_id]
                + self._norm_economy_weight * eco_pcts[order_id]
                + self._norm_reliability_weight * rel_pcts[order_id]
            )
            fused_score = 0.55 * rrf_component + 0.45 * pct_component

            propensity, ips_boost = compute_ips_weight(
                exposure_rank=order.exposure_rank,
                decay_exponent=self._config.ips_decay_exponent,
                min_propensity=self._config.ips_min_propensity,
            )
            effective_boost = ips_boost if enable_ips else 1.0
            quality_gate = 0.35 + 0.65 * rel_pcts[order_id]
            final_score = fused_score * (1.0 + (effective_boost - 1.0) * quality_gate)

            snapshot = ChannelScoreSnapshot(
                urgency_raw=urgency_raw_map[order_id],
                economy_raw=economy_raw_map[order_id],
                reliability_raw=reliability_raw_map[order_id],
                urgency_rank=urg_ranks[order_id],
                economy_rank=eco_ranks[order_id],
                reliability_rank=rel_ranks[order_id],
                urgency_percentile=urg_pcts[order_id],
                economy_percentile=eco_pcts[order_id],
                reliability_percentile=rel_pcts[order_id],
            )
            ranked_items.append(
                RankedDispatchCandidate(
                    order_id=order_id,
                    crew_id=order.crew_id,
                    crew_name=order.crew_name,
                    machine_type=order.machine_type,
                    township_id=order.township_id,
                    area_mu_str=str(order.area_mu),
                    exposure_rank=order.exposure_rank,
                    propensity=round(propensity, 4),
                    ips_boost_factor=round(effective_boost, 4),
                    rrf_fusion_score=round(fused_score, 6),
                    final_rank_score=round(final_score, 6),
                    calibrated_noshow_prob=pred_item.calibrated_noshow_prob,
                    total_transfer_cost_cny=str(route_item.total_transfer_cost_cny),
                    channels=snapshot,
                )
            )

        ranked_items.sort(key=lambda item: (-item.final_rank_score, item.order_id))
        metrics = self.evaluate_ranking_metrics(
            ranked_candidates=ranked_items,
            relevance_map=relevance_map,
            top_k=eval_top_k,
        )
        return RankingBatchResult(
            status_code="OK",
            window_version=window_version,
            calibration_hash=calibration_hash,
            ranked_candidates=tuple(ranked_items),
            excluded_ood_order_ids=tuple(excluded_ood),
            metrics=metrics,
            blocked_order_ids=tuple(
                sorted(order.order_id for order in orders if order.order_id in barrier_blocked)
            ),
            eligible_order_ids=tuple(order.order_id for order in eligible_orders),
        )

    def evaluate_ranking_metrics(
        self,
        ranked_candidates: Sequence[RankedDispatchCandidate],
        relevance_map: Mapping[str, int],
        top_k: int = 5,
    ) -> RankingMetricsReport:
        """Computes NDCG@k, PR-AUC, Macro-F1 and Micro-F1 safely under empty or all-negative buckets."""
        if not ranked_candidates:
            return RankingMetricsReport(
                status_code="EMPTY_CANDIDATES",
                candidate_count=0,
                positive_count=0,
                empty_query_count=1,
                ndcg_at_k=0.0,
                pr_auc=0.0,
                macro_f1=0.0,
                micro_f1=0.0,
            )

        labels = [1 if int(relevance_map.get(item.order_id, 0)) > 0 else 0 for item in ranked_candidates]
        positive_count = sum(labels)
        if positive_count == 0:
            return RankingMetricsReport(
                status_code="NO_POSITIVE_LABELS",
                candidate_count=len(ranked_candidates),
                positive_count=0,
                empty_query_count=1,
                ndcg_at_k=0.0,
                pr_auc=0.0,
                macro_f1=0.0,
                micro_f1=0.0,
            )

        cutoff = max(1, min(top_k, len(labels)))
        dcg = sum(
            labels[pos] / math.log2(pos + 2)
            for pos in range(cutoff)
            if labels[pos] > 0
        )
        ideal_positives = min(positive_count, cutoff)
        idcg = sum(1.0 / math.log2(pos + 2) for pos in range(ideal_positives))
        ndcg_at_k = dcg / idcg if idcg > 0.0 else 0.0

        cumulative_tp = 0
        precision_sum = 0.0
        for pos, rel_label in enumerate(labels, start=1):
            if rel_label == 1:
                cumulative_tp += 1
                precision_sum += cumulative_tp / pos
        pr_auc = precision_sum / positive_count

        predicted_positive = [1 if idx < cutoff else 0 for idx in range(len(labels))]
        tp = sum(1 for pred, truth in zip(predicted_positive, labels) if pred == 1 and truth == 1)
        fp = sum(1 for pred, truth in zip(predicted_positive, labels) if pred == 1 and truth == 0)
        fn = sum(1 for pred, truth in zip(predicted_positive, labels) if pred == 0 and truth == 1)
        tn = sum(1 for pred, truth in zip(predicted_positive, labels) if pred == 0 and truth == 0)

        pos_denom = 2 * tp + fp + fn
        pos_f1 = (2.0 * tp / pos_denom) if pos_denom > 0 else 0.0
        neg_denom = 2 * tn + fp + fn
        neg_f1 = (2.0 * tn / neg_denom) if neg_denom > 0 else 0.0
        macro_f1 = 0.5 * (pos_f1 + neg_f1)
        micro_f1 = (tp + tn) / len(labels)

        return RankingMetricsReport(
            status_code="OK",
            candidate_count=len(ranked_candidates),
            positive_count=positive_count,
            empty_query_count=0,
            ndcg_at_k=round(ndcg_at_k, 4),
            pr_auc=round(pr_auc, 4),
            macro_f1=round(macro_f1, 4),
            micro_f1=round(micro_f1, 4),
        )
