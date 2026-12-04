from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime
from typing import Sequence

from farm_machinery_rerank.harvest_task_intake.contracts import HarvestOrderRecord
from farm_machinery_rerank.noshow_calibrator.contracts import (
    CalibrationArtifacts,
    CalibrationConfig,
    NoShowEvaluationBatch,
    NoShowPrediction,
)
from farm_machinery_rerank.route_cost_estimator.contracts import (
    HistoricalRouteSample,
    RouteCostEstimate,
)

RAW_LOGIT_WEIGHTS = (0.095, 1.35, 6.2, 8.8, 0.58)
RAW_LOGIT_BIAS = -12.6


def sigmoid(logit: float) -> float:
    if logit >= 0.0:
        exp_neg = math.exp(-min(logit, 60.0))
        return 1.0 / (1.0 + exp_neg)
    exp_pos = math.exp(max(logit, -60.0))
    return exp_pos / (1.0 + exp_pos)


def compute_binary_nll(probs: Sequence[float], labels: Sequence[int]) -> float:
    if not probs or len(probs) != len(labels):
        return 0.0
    eps = 1e-7
    total = 0.0
    for prob, label in zip(probs, labels):
        clipped = min(max(prob, eps), 1.0 - eps)
        if label == 1:
            total -= math.log(clipped)
        else:
            total -= math.log(1.0 - clipped)
    return total / len(probs)


def compute_expected_calibration_error(
    probs: Sequence[float],
    labels: Sequence[int],
    num_bins: int = 8,
) -> float:
    if not probs or len(probs) != len(labels) or num_bins < 1:
        return 0.0
    total_samples = len(probs)
    bin_probs: list[list[float]] = [[] for _ in range(num_bins)]
    bin_labels: list[list[int]] = [[] for _ in range(num_bins)]
    for prob, label in zip(probs, labels):
        clipped = min(max(prob, 0.0), 1.0)
        bin_index = min(int(clipped * num_bins), num_bins - 1)
        bin_probs[bin_index].append(clipped)
        bin_labels[bin_index].append(label)

    ece = 0.0
    for bucket_p, bucket_y in zip(bin_probs, bin_labels):
        if not bucket_p:
            continue
        avg_conf = sum(bucket_p) / len(bucket_p)
        avg_acc = sum(bucket_y) / len(bucket_y)
        ece += (len(bucket_p) / total_samples) * abs(avg_conf - avg_acc)
    return round(ece, 6)


def compute_calibration_hash(
    calibration_version: str,
    temperature: float,
    ood_distance_threshold: float,
    ood_energy_threshold: float,
    feature_means: Sequence[float],
    feature_stds: Sequence[float],
) -> str:
    payload = {
        "calibration_version": calibration_version,
        "temperature": round(temperature, 6),
        "ood_distance_threshold": round(ood_distance_threshold, 6),
        "ood_energy_threshold": round(ood_energy_threshold, 6),
        "feature_means": [round(val, 6) for val in feature_means],
        "feature_stds": [round(val, 6) for val in feature_stds],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


class NoShowCalibratorService:
    """Calibrates machinery crew no-show risk via temperature scaling and OOD rejection."""

    def __init__(self, config: CalibrationConfig) -> None:
        if config.default_temperature <= 0.0:
            raise ValueError("default_temperature must be strictly positive")
        self._config = config

    def extract_feature_vector(
        self,
        distance_km: float,
        cross_county: bool,
        rain_probability: float,
        prior_cancel_rate: float,
        planned_daily_hours: float,
    ) -> tuple[float, float, float, float, float]:
        return (
            distance_km,
            1.0 if cross_county else 0.0,
            rain_probability,
            prior_cancel_rate,
            planned_daily_hours,
        )

    def compute_raw_logit(self, features: Sequence[float]) -> float:
        dot_product = sum(weight * value for weight, value in zip(RAW_LOGIT_WEIGHTS, features))
        return dot_product + RAW_LOGIT_BIAS

    def fit_calibration(
        self,
        samples: Sequence[HistoricalRouteSample],
        cutoff_timestamp: datetime,
        calibration_version: str | None = None,
        temperature_override: float | None = None,
    ) -> CalibrationArtifacts:
        """Fits feature statistics and optimal temperature on historical samples only."""
        active_version = calibration_version or self._config.calibration_version
        historical = [item for item in samples if item.record_time < cutoff_timestamp]
        if not historical:
            means = (28.0, 0.5, 0.25, 0.10, 12.0)
            stds = (18.0, 0.5, 0.16, 0.09, 2.2)
            chosen_temp = (
                temperature_override
                if temperature_override is not None
                else self._config.default_temperature
            )
            param_hash = compute_calibration_hash(
                active_version,
                chosen_temp,
                self._config.ood_distance_threshold,
                self._config.ood_energy_threshold,
                means,
                stds,
            )
            return CalibrationArtifacts(
                calibration_version=active_version,
                temperature=chosen_temp,
                ece_before=0.0,
                ece_after=0.0,
                nll_before=0.0,
                nll_after=0.0,
                fitted_samples=0,
                feature_means=means,
                feature_stds=stds,
                ood_distance_threshold=self._config.ood_distance_threshold,
                ood_energy_threshold=self._config.ood_energy_threshold,
                parameter_hash=param_hash,
            )

        feature_matrix = [
            self.extract_feature_vector(
                distance_km=item.distance_km,
                cross_county=item.cross_county,
                rain_probability=item.rain_probability,
                prior_cancel_rate=item.prior_cancel_rate,
                planned_daily_hours=item.planned_daily_hours,
            )
            for item in historical
        ]
        num_features = len(feature_matrix[0])
        means_list: list[float] = []
        stds_list: list[float] = []
        for col_index in range(num_features):
            col_values = [row[col_index] for row in feature_matrix]
            col_mean = sum(col_values) / len(col_values)
            col_var = sum((val - col_mean) ** 2 for val in col_values) / len(col_values)
            col_std = math.sqrt(col_var) if col_var > 1e-6 else 0.25
            means_list.append(round(col_mean, 6))
            stds_list.append(round(col_std, 6))

        logits = [self.compute_raw_logit(row) for row in feature_matrix]
        labels = [int(item.noshow_label) for item in historical]
        raw_probs = [sigmoid(val) for val in logits]
        ece_before = compute_expected_calibration_error(raw_probs, labels, self._config.ece_bins)
        nll_before = compute_binary_nll(raw_probs, labels)

        if temperature_override is not None and temperature_override > 0.0:
            best_temp = float(temperature_override)
        else:
            best_temp = self._optimize_temperature(logits=logits, labels=labels)

        cal_probs = [sigmoid(val / best_temp) for val in logits]
        ece_after = compute_expected_calibration_error(cal_probs, labels, self._config.ece_bins)
        nll_after = compute_binary_nll(cal_probs, labels)
        param_hash = compute_calibration_hash(
            active_version,
            best_temp,
            self._config.ood_distance_threshold,
            self._config.ood_energy_threshold,
            means_list,
            stds_list,
        )
        return CalibrationArtifacts(
            calibration_version=active_version,
            temperature=round(best_temp, 4),
            ece_before=round(ece_before, 6),
            ece_after=round(ece_after, 6),
            nll_before=round(nll_before, 6),
            nll_after=round(nll_after, 6),
            fitted_samples=len(historical),
            feature_means=tuple(means_list),
            feature_stds=tuple(stds_list),
            ood_distance_threshold=self._config.ood_distance_threshold,
            ood_energy_threshold=self._config.ood_energy_threshold,
            parameter_hash=param_hash,
        )

    def _optimize_temperature(
        self,
        logits: Sequence[float],
        labels: Sequence[int],
    ) -> float:
        best_temp = 1.0
        best_objective = float("inf")
        for step in range(5, 81):
            candidate_temp = step * 0.1
            probs = [sigmoid(val / candidate_temp) for val in logits]
            nll = compute_binary_nll(probs, labels)
            ece = compute_expected_calibration_error(probs, labels, self._config.ece_bins)
            objective = nll + 0.5 * ece
            if objective < best_objective:
                best_objective = objective
                best_temp = candidate_temp
        return best_temp

    def predict_single(
        self,
        order: HarvestOrderRecord,
        route_estimate: RouteCostEstimate,
        artifacts: CalibrationArtifacts,
    ) -> NoShowPrediction:
        features = self.extract_feature_vector(
            distance_km=route_estimate.road_distance_km,
            cross_county=order.cross_county,
            rain_probability=order.rain_probability,
            prior_cancel_rate=order.prior_cancel_rate,
            planned_daily_hours=order.planned_daily_hours,
        )
        raw_logit = self.compute_raw_logit(features)
        uncalibrated_prob = sigmoid(raw_logit)
        scaled_logit = raw_logit / max(artifacts.temperature, 1e-4)
        calibrated_prob = sigmoid(scaled_logit)

        squared_z = 0.0
        for value, mean_val, std_val in zip(
            features, artifacts.feature_means, artifacts.feature_stds
        ):
            z_val = (value - mean_val) / max(std_val, 1e-4)
            squared_z += z_val * z_val
        ood_distance = math.sqrt(squared_z / len(features))

        abs_scaled = min(abs(scaled_logit), 50.0)
        energy_score = abs_scaled + math.log1p(math.exp(-2.0 * abs_scaled))
        ood_reasons: list[str] = []
        if ood_distance > artifacts.ood_distance_threshold:
            ood_reasons.append(
                f"feature_distance={ood_distance:.2f}>{artifacts.ood_distance_threshold:.2f}"
            )
        if order.planned_daily_hours > 20.0:
            ood_reasons.append(f"planned_daily_hours={order.planned_daily_hours:.1f}>20.0")
        if route_estimate.road_distance_km > 350.0:
            ood_reasons.append(f"road_distance_km={route_estimate.road_distance_km:.1f}>350.0")
        if ood_distance > artifacts.ood_distance_threshold * 0.8 and energy_score > artifacts.ood_energy_threshold * 3.0:
            ood_reasons.append(f"energy_anomaly={energy_score:.2f}")

        ood_rejected = bool(ood_reasons)
        rejection_reason = "; ".join(ood_reasons)
        high_risk_flagged = calibrated_prob >= self._config.accept_risk_threshold
        reliability_score = 0.0 if ood_rejected else max(0.0, 1.0 - calibrated_prob)

        return NoShowPrediction(
            order_id=order.order_id,
            raw_logit=round(raw_logit, 4),
            uncalibrated_prob=round(uncalibrated_prob, 4),
            calibrated_noshow_prob=round(calibrated_prob, 4),
            reliability_score=round(reliability_score, 4),
            ood_distance=round(ood_distance, 4),
            energy_score=round(energy_score, 4),
            ood_rejected=ood_rejected,
            rejection_reason=rejection_reason,
            high_risk_flagged=high_risk_flagged,
            calibration_version=artifacts.calibration_version,
            parameter_hash=artifacts.parameter_hash,
        )

    def evaluate_batch(
        self,
        orders: Sequence[HarvestOrderRecord],
        route_estimates: Sequence[RouteCostEstimate],
        artifacts: CalibrationArtifacts,
    ) -> NoShowEvaluationBatch:
        route_by_order = {item.order_id: item for item in route_estimates}
        predictions: list[NoShowPrediction] = []
        ood_rejected_count = 0
        high_risk_count = 0
        for order in orders:
            estimate = route_by_order[order.order_id]
            prediction = self.predict_single(
                order=order,
                route_estimate=estimate,
                artifacts=artifacts,
            )
            predictions.append(prediction)
            if prediction.ood_rejected:
                ood_rejected_count += 1
            if prediction.high_risk_flagged:
                high_risk_count += 1
        return NoShowEvaluationBatch(
            artifacts=artifacts,
            predictions=tuple(predictions),
            ood_rejected_count=ood_rejected_count,
            high_risk_count=high_risk_count,
        )
