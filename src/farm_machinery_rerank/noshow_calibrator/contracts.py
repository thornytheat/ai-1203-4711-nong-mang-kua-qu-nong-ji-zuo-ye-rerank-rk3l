from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CalibrationConfig:
    calibration_version: str
    default_temperature: float
    ood_distance_threshold: float
    ood_energy_threshold: float
    accept_risk_threshold: float
    ece_bins: int = 8

    def to_dict(self) -> dict[str, Any]:
        return {
            "calibration_version": self.calibration_version,
            "default_temperature": self.default_temperature,
            "ood_distance_threshold": self.ood_distance_threshold,
            "ood_energy_threshold": self.ood_energy_threshold,
            "accept_risk_threshold": self.accept_risk_threshold,
            "ece_bins": self.ece_bins,
        }


@dataclass(frozen=True)
class CalibrationArtifacts:
    calibration_version: str
    temperature: float
    ece_before: float
    ece_after: float
    nll_before: float
    nll_after: float
    fitted_samples: int
    feature_means: tuple[float, ...]
    feature_stds: tuple[float, ...]
    ood_distance_threshold: float
    ood_energy_threshold: float
    parameter_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "calibration_version": self.calibration_version,
            "temperature": round(self.temperature, 4),
            "ece_before": round(self.ece_before, 4),
            "ece_after": round(self.ece_after, 4),
            "nll_before": round(self.nll_before, 4),
            "nll_after": round(self.nll_after, 4),
            "fitted_samples": self.fitted_samples,
            "ood_distance_threshold": round(self.ood_distance_threshold, 4),
            "ood_energy_threshold": round(self.ood_energy_threshold, 4),
            "parameter_hash": self.parameter_hash,
        }


@dataclass(frozen=True)
class NoShowPrediction:
    order_id: str
    raw_logit: float
    uncalibrated_prob: float
    calibrated_noshow_prob: float
    reliability_score: float
    ood_distance: float
    energy_score: float
    ood_rejected: bool
    rejection_reason: str
    high_risk_flagged: bool
    calibration_version: str
    parameter_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "raw_logit": round(self.raw_logit, 4),
            "uncalibrated_prob": round(self.uncalibrated_prob, 4),
            "calibrated_noshow_prob": round(self.calibrated_noshow_prob, 4),
            "reliability_score": round(self.reliability_score, 4),
            "ood_distance": round(self.ood_distance, 4),
            "energy_score": round(self.energy_score, 4),
            "ood_rejected": self.ood_rejected,
            "rejection_reason": self.rejection_reason,
            "high_risk_flagged": self.high_risk_flagged,
            "calibration_version": self.calibration_version,
            "parameter_hash": self.parameter_hash,
        }


@dataclass(frozen=True)
class NoShowEvaluationBatch:
    artifacts: CalibrationArtifacts
    predictions: tuple[NoShowPrediction, ...]
    ood_rejected_count: int
    high_risk_count: int
