from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PolicyVersionRecord:
    version_id: int
    window_version: str
    calibration_version: str
    calibration_temperature: float
    calibration_hash: str
    policy_hash: str
    ood_distance_threshold: float
    is_active: bool
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "window_version": self.window_version,
            "calibration_version": self.calibration_version,
            "calibration_temperature": round(self.calibration_temperature, 4),
            "calibration_hash": self.calibration_hash,
            "policy_hash": self.policy_hash,
            "ood_distance_threshold": round(self.ood_distance_threshold, 4),
            "is_active": self.is_active,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class DispatchRunLedgerEntry:
    run_id: int
    batch_id: str
    status_code: str
    window_version: str
    calibration_version: str
    calibration_hash: str
    policy_hash: str
    cache_key: str
    cache_hit: bool
    cache_invalidation_reason: str
    accepted_count: int
    quarantined_count: int
    ood_rejected_count: int
    dispatched_count: int
    total_area_mu: str
    total_slots_budget: int
    total_subsidy_mu_budget: str
    created_at: str
    barrier_blocked_count: int = 0
    dispatch_decision: str = "full_fleet"
    fleet_complete: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "batch_id": self.batch_id,
            "status_code": self.status_code,
            "window_version": self.window_version,
            "calibration_version": self.calibration_version,
            "calibration_hash": self.calibration_hash,
            "policy_hash": self.policy_hash,
            "cache_key": self.cache_key,
            "cache_hit": self.cache_hit,
            "cache_invalidation_reason": self.cache_invalidation_reason,
            "accepted_count": self.accepted_count,
            "quarantined_count": self.quarantined_count,
            "ood_rejected_count": self.ood_rejected_count,
            "dispatched_count": self.dispatched_count,
            "total_area_mu": self.total_area_mu,
            "total_slots_budget": self.total_slots_budget,
            "total_subsidy_mu_budget": self.total_subsidy_mu_budget,
            "created_at": self.created_at,
            "barrier_blocked_count": self.barrier_blocked_count,
            "dispatch_decision": self.dispatch_decision,
            "fleet_complete": self.fleet_complete,
        }


@dataclass(frozen=True)
class LedgerQuerySummary:
    journal_mode: str
    active_policy: PolicyVersionRecord | None
    total_runs: int
    recent_runs: tuple[DispatchRunLedgerEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "journal_mode": self.journal_mode,
            "active_policy": self.active_policy.to_dict() if self.active_policy else None,
            "total_runs": self.total_runs,
            "recent_runs": [entry.to_dict() for entry in self.recent_runs],
        }


@dataclass(frozen=True)
class AtomicExportReceipt:
    export_path: str
    run_id: int
    sha256: str
    byte_size: int
    exported_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "export_path": self.export_path,
            "run_id": self.run_id,
            "sha256": self.sha256,
            "byte_size": self.byte_size,
            "exported_at": self.exported_at,
        }
