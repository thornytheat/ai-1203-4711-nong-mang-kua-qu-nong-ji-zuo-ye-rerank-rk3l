from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

# ---- 禁入来源与停派原因码 -------------------------------------------------

BARRIER_SOURCE_CALIBRATED_HIGH_RISK = "calibrated_high_risk"
BARRIER_SOURCE_MANUAL_NOTICE = "manual_notice"

BLOCK_REASON_ACTIVE_BARRIER = "active_barrier"
BLOCK_REASON_SHARED_OPERATOR = "shared_operator_contagion"
BLOCK_REASON_FLEET_TYPE_GAP = "fleet_type_gap"

ELIGIBILITY_BLOCKED = "blocked"
ELIGIBILITY_ELIGIBLE = "eligible"
ELIGIBILITY_ROSTER_GAP = "roster_gap"

# ---- 派单发车回执状态 -----------------------------------------------------

DISPATCH_DECISION_FULL_FLEET = "full_fleet"
DISPATCH_DECISION_INCOMPLETE_FLEET = "incomplete_fleet"
DISPATCH_DECISION_HOLD_ALL = "hold_all"


@dataclass(frozen=True)
class BarrierConfig:
    """禁入处置策略配置。"""

    auto_barrier_high_risk: bool
    require_fleet_type_floor: bool
    # 当班机手名单缺项时是否保守停派（True=停派，False=保留资格并显式标记缺项）
    roster_gap_conservative_hold: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "auto_barrier_high_risk": self.auto_barrier_high_risk,
            "require_fleet_type_floor": self.require_fleet_type_floor,
            "roster_gap_conservative_hold": self.roster_gap_conservative_hold,
        }


@dataclass(frozen=True)
class BarrierNotification:
    """一份禁入通知（机手/机队级），notification_id 全局唯一、重试只生效一次。"""

    notification_id: str
    crew_id: str
    source: str
    reason: str
    calibrated_noshow_prob: float | None
    source_order_id: str | None
    effective_at: datetime
    applied_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "notification_id": self.notification_id,
            "crew_id": self.crew_id,
            "source": self.source,
            "reason": self.reason,
            "calibrated_noshow_prob": (
                round(self.calibrated_noshow_prob, 4)
                if self.calibrated_noshow_prob is not None
                else None
            ),
            "source_order_id": self.source_order_id,
            "effective_at": self.effective_at.isoformat(),
            "applied_at": self.applied_at.isoformat(),
        }


@dataclass(frozen=True)
class ReinstatementRecord:
    """一份解封记录；effective_at 早于最新禁入生效时间的旧解封不恢复资格。"""

    reinstatement_id: str
    crew_id: str
    reason: str
    effective_at: datetime
    applied_at: datetime
    restored_eligibility: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "reinstatement_id": self.reinstatement_id,
            "crew_id": self.crew_id,
            "reason": self.reason,
            "effective_at": self.effective_at.isoformat(),
            "applied_at": self.applied_at.isoformat(),
            "restored_eligibility": self.restored_eligibility,
        }


@dataclass(frozen=True)
class OperatorRosterEntry:
    """当班机手名单中的一条：某机队当前班次由哪个机手驾驶。"""

    crew_id: str
    operator_id: str | None
    operator_name: str | None
    on_duty: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "crew_id": self.crew_id,
            "operator_id": self.operator_id,
            "operator_name": self.operator_name,
            "on_duty": self.on_duty,
        }


@dataclass(frozen=True)
class EligibilityVerdict:
    """单个机队的禁入资格裁定结果。"""

    crew_id: str
    eligibility: str
    barrier_notification_id: str | None
    blocking_crew_chain: tuple[str, ...]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "crew_id": self.crew_id,
            "eligibility": self.eligibility,
            "barrier_notification_id": self.barrier_notification_id,
            "blocking_crew_chain": list(self.blocking_crew_chain),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class BlockedOrder:
    """被停派的候选单及其原因链。"""

    order_id: str
    crew_id: str
    machine_type: str
    reason_code: str
    reason_detail: str
    blocking_crew_chain: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "crew_id": self.crew_id,
            "machine_type": self.machine_type,
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "blocking_crew_chain": list(self.blocking_crew_chain),
        }


@dataclass(frozen=True)
class RosterGap:
    """当班机手名单缺项记录（系统仍须给出停派范围裁定）。"""

    crew_id: str
    expected_machine_type: str
    adjudication: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "crew_id": self.crew_id,
            "expected_machine_type": self.expected_machine_type,
            "adjudication": self.adjudication,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class DispatchBarrierReport:
    """禁入处置与停派范围裁定的完整产物，供精排过滤与派单回执使用。"""

    decided_at: datetime
    barrier_notifications: tuple[BarrierNotification, ...]
    reinstatement_records: tuple[ReinstatementRecord, ...]
    eligibility_verdicts: tuple[EligibilityVerdict, ...]
    blocked_orders: tuple[BlockedOrder, ...]
    roster_gaps: tuple[RosterGap, ...]
    blocked_order_ids: tuple[str, ...]
    blocked_crew_ids: tuple[str, ...]
    eligible_crew_ids: tuple[str, ...]
    roster_gap_crew_ids: tuple[str, ...]
    # 齐套性：各机型实际可发车数量相对配比下限的缺口
    fleet_type_required: dict[str, int]
    fleet_type_available: dict[str, int]
    fleet_type_gap: dict[str, int]
    fleet_complete: bool
    dispatch_decision: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "decided_at": self.decided_at.isoformat(),
            "barrier_notifications": [item.to_dict() for item in self.barrier_notifications],
            "reinstatement_records": [item.to_dict() for item in self.reinstatement_records],
            "eligibility_verdicts": [item.to_dict() for item in self.eligibility_verdicts],
            "blocked_orders": [item.to_dict() for item in self.blocked_orders],
            "roster_gaps": [item.to_dict() for item in self.roster_gaps],
            "blocked_order_ids": list(self.blocked_order_ids),
            "blocked_crew_ids": list(self.blocked_crew_ids),
            "eligible_crew_ids": list(self.eligible_crew_ids),
            "roster_gap_crew_ids": list(self.roster_gap_crew_ids),
            "fleet_type_required": dict(self.fleet_type_required),
            "fleet_type_available": dict(self.fleet_type_available),
            "fleet_type_gap": dict(self.fleet_type_gap),
            "fleet_complete": self.fleet_complete,
            "dispatch_decision": self.dispatch_decision,
        }


@dataclass(frozen=True)
class BarrierNoticeIngestResult:
    """禁入/解封通知写入回执，天然表达重试幂等。"""

    notification_id: str
    crew_id: str
    duplicated: bool
    already_effective: bool
    record: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "notification_id": self.notification_id,
            "crew_id": self.crew_id,
            "duplicated": self.duplicated,
            "already_effective": self.already_effective,
            "record": dict(self.record),
        }
