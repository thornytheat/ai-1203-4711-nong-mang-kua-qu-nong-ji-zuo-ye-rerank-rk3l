from __future__ import annotations

from collections import deque
from datetime import datetime
from typing import Any, Mapping, Sequence

from farm_machinery_rerank.dispatch_barrier_guard.contracts import (
    BARRIER_SOURCE_CALIBRATED_HIGH_RISK,
    BARRIER_SOURCE_MANUAL_NOTICE,
    BLOCK_REASON_ACTIVE_BARRIER,
    BLOCK_REASON_SHARED_OPERATOR,
    DISPATCH_DECISION_FULL_FLEET,
    DISPATCH_DECISION_HOLD_ALL,
    DISPATCH_DECISION_INCOMPLETE_FLEET,
    ELIGIBILITY_BLOCKED,
    ELIGIBILITY_ELIGIBLE,
    ELIGIBILITY_ROSTER_GAP,
    BarrierConfig,
    BarrierNotification,
    BlockedOrder,
    DispatchBarrierReport,
    EligibilityVerdict,
    OperatorRosterEntry,
    ReinstatementRecord,
    RosterGap,
)
from farm_machinery_rerank.harvest_task_intake.contracts import HarvestOrderRecord
from farm_machinery_rerank.harvest_task_intake.service import parse_iso_timestamp
from farm_machinery_rerank.noshow_calibrator.contracts import NoShowPrediction


def _coerce_datetime(raw_value: Any) -> datetime:
    if isinstance(raw_value, datetime):
        moment = raw_value
    else:
        moment = parse_iso_timestamp(raw_value)
    if moment.tzinfo is None:
        raise ValueError("barrier timestamps must include timezone offset")
    return moment


def parse_operator_roster(raw_entries: Sequence[Mapping[str, Any]] | None) -> tuple[OperatorRosterEntry, ...]:
    """解析当班机手名单；operator 缺项保留 None 以便后续保守裁定。"""
    if not raw_entries:
        return ()
    parsed: list[OperatorRosterEntry] = []
    for entry in raw_entries:
        crew_id = str(entry.get("crew_id") or "").strip()
        if not crew_id:
            continue
        raw_operator = entry.get("operator_id")
        operator_id = None if raw_operator in (None, "") else str(raw_operator).strip()
        raw_name = entry.get("operator_name")
        operator_name = None if raw_name in (None, "") else str(raw_name).strip()
        on_duty = bool(entry.get("on_duty", True))
        parsed.append(
            OperatorRosterEntry(
                crew_id=crew_id,
                operator_id=operator_id,
                operator_name=operator_name,
                on_duty=on_duty,
            )
        )
    return tuple(parsed)


class DispatchBarrierGuardService:
    """高危爽约禁入处置、共用机手连坐停派裁定与齐套性回执。

    纯内存裁定引擎：禁入/解封事件的持久化与幂等由 ``TractorDispatchLogService``
    负责，本服务只消费已落库事件并给出确定性的停派范围。
    """

    def __init__(self, config: BarrierConfig) -> None:
        self._config = config

    @property
    def config(self) -> BarrierConfig:
        return self._config

    # ------------------------------------------------------------------
    # 事件裁定
    # ------------------------------------------------------------------
    def resolve_active_barriers(
        self,
        notifications: Sequence[BarrierNotification],
        reinstatements: Sequence[ReinstatementRecord],
        decided_at: datetime,
    ) -> dict[str, BarrierNotification]:
        """按事件生效时间裁决每个机队当前是否仍处于禁入态。

        规则：取该机队最新生效（effective_at）的禁入通知；仅当存在一份
        ``effective_at`` 严格晚于该禁人生效时间的解封记录时才恢复资格。
        因此禁人生效后晚到、但 effective_at 更旧的解封记录无法恢复资格。
        """
        latest_barrier_by_crew: dict[str, BarrierNotification] = {}
        for notice in notifications:
            if notice.effective_at > decided_at:
                # 尚未生效的未来禁入通知不影响本班次
                continue
            current = latest_barrier_by_crew.get(notice.crew_id)
            if current is None or notice.effective_at >= current.effective_at:
                latest_barrier_by_crew[notice.crew_id] = notice

        latest_reinstatement_by_crew: dict[str, datetime] = {}
        for record in reinstatements:
            if record.effective_at > decided_at:
                continue
            current = latest_reinstatement_by_crew.get(record.crew_id)
            if current is None or record.effective_at > current:
                latest_reinstatement_by_crew[record.crew_id] = record.effective_at

        active: dict[str, BarrierNotification] = {}
        for crew_id, notice in latest_barrier_by_crew.items():
            restored_at = latest_reinstatement_by_crew.get(crew_id)
            if restored_at is not None and restored_at > notice.effective_at:
                continue
            active[crew_id] = notice
        return active

    def propagate_contagion(
        self,
        seed_blocked_crew_ids: frozenset[str],
        roster: Sequence[OperatorRosterEntry],
        candidate_crew_ids: frozenset[str],
    ) -> tuple[dict[str, tuple[str, ...]], dict[str, OperatorRosterEntry]]:
        """沿当班机手名单做 BFS 连坐传播，返回 机队->阻断链 与 缺项名单。"""
        roster_by_crew: dict[str, OperatorRosterEntry] = {entry.crew_id: entry for entry in roster}

        # operator_id -> 当班驾驶该机手的机队列表（仅当班、且机手明确）
        operator_to_crews: dict[str, list[str]] = {}
        for entry in roster:
            if entry.on_duty and entry.operator_id:
                operator_to_crews.setdefault(entry.operator_id, []).append(entry.crew_id)

        blocking_chain: dict[str, tuple[str, ...]] = {
            crew_id: (crew_id,) for crew_id in seed_blocked_crew_ids if crew_id in candidate_crew_ids
        }
        queue: deque[str] = deque(sorted(blocking_chain.keys()))
        visited: set[str] = set(blocking_chain.keys())

        while queue:
            current_crew = queue.popleft()
            current_entry = roster_by_crew.get(current_crew)
            if current_entry is None or not current_entry.on_duty or not current_entry.operator_id:
                continue
            for neighbor in operator_to_crews.get(current_entry.operator_id, []):
                if neighbor in visited or neighbor not in candidate_crew_ids:
                    continue
                visited.add(neighbor)
                blocking_chain[neighbor] = blocking_chain[current_crew] + (neighbor,)
                queue.append(neighbor)

        return blocking_chain, roster_by_crew

    def adjudicate(
        self,
        orders: Sequence[HarvestOrderRecord],
        notifications: Sequence[BarrierNotification],
        reinstatements: Sequence[ReinstatementRecord],
        roster: Sequence[OperatorRosterEntry],
        decided_at: datetime,
        fleet_type_floor: Mapping[str, int],
    ) -> DispatchBarrierReport:
        """执行完整禁入处置并输出停派范围与齐套回执。"""
        candidate_crew_ids = frozenset(order.crew_id for order in orders)

        # 1) 时间戳裁决当前生效禁入（晚到旧解封不恢复资格）
        active_barriers = self.resolve_active_barriers(
            notifications=notifications,
            reinstatements=reinstatements,
            decided_at=decided_at,
        )
        seed_blocked = frozenset(active_barriers.keys()) & candidate_crew_ids

        # 2) 共用机手连坐 BFS 传播
        blocking_chain, roster_by_crew = self.propagate_contagion(
            seed_blocked_crew_ids=seed_blocked,
            roster=roster,
            candidate_crew_ids=candidate_crew_ids,
        )

        # 3) 当班名单缺项裁定：
        #    - 完全未提供名单 => 不产生缺项（无机手关系可裁，不无故停派）
        #    - 提供了名单但某机队缺项/不在岗/operator 为空 => 记录缺项并按策略裁定
        roster_provided = len(roster) > 0
        roster_gaps: list[RosterGap] = []
        roster_gap_crew_ids: set[str] = set()
        if roster_provided:
            for order in orders:
                entry = roster_by_crew.get(order.crew_id)
                missing = (
                    entry is None
                    or not entry.on_duty
                    or not entry.operator_id
                )
                if not missing:
                    continue
                if entry is None:
                    detail = "当班机手名单缺少该机队记录，系统按保守策略裁定停派范围"
                elif not entry.on_duty:
                    detail = "机队当班状态为不在岗，无法确认共用机手关系"
                else:
                    detail = "当班机手名单存在缺项（operator_id 为空），无法确认共用机手关系"
                if self._config.roster_gap_conservative_hold:
                    adjudication = ELIGIBILITY_ROSTER_GAP
                    roster_gap_crew_ids.add(order.crew_id)
                else:
                    adjudication = ELIGIBILITY_ELIGIBLE
                roster_gaps.append(
                    RosterGap(
                        crew_id=order.crew_id,
                        expected_machine_type=order.machine_type,
                        adjudication=adjudication,
                        detail=detail,
                    )
                )

        # 4) 逐机队资格裁定
        verdicts: list[EligibilityVerdict] = []
        blocked_crew_set: set[str] = set()
        eligible_crew_set: set[str] = set()
        for crew_id in sorted(candidate_crew_ids):
            if crew_id in blocking_chain:
                chain = blocking_chain[crew_id]
                root_notice = active_barriers.get(chain[0])
                if crew_id in seed_blocked:
                    reason = BLOCK_REASON_ACTIVE_BARRIER
                    detail = (
                        f"机队 {crew_id} 命中生效禁入通知 "
                        f"{root_notice.notification_id if root_notice else 'n/a'}（{root_notice.reason if root_notice else ''}）"
                    )
                else:
                    reason = BLOCK_REASON_SHARED_OPERATOR
                    detail = (
                        f"机队 {crew_id} 与禁入机队 {chain[0]} 共用当班机手，"
                        f"连坐停派链: {' -> '.join(chain)}"
                    )
                blocked_crew_set.add(crew_id)
                verdicts.append(
                    EligibilityVerdict(
                        crew_id=crew_id,
                        eligibility=ELIGIBILITY_BLOCKED,
                        barrier_notification_id=root_notice.notification_id if root_notice else None,
                        blocking_crew_chain=chain,
                        detail=detail,
                    )
                )
            elif crew_id in roster_gap_crew_ids:
                blocked_crew_set.add(crew_id)
                verdicts.append(
                    EligibilityVerdict(
                        crew_id=crew_id,
                        eligibility=ELIGIBILITY_ROSTER_GAP,
                        barrier_notification_id=None,
                        blocking_crew_chain=(crew_id,),
                        detail="当班机手名单缺项，保守停派",
                    )
                )
            else:
                eligible_crew_set.add(crew_id)
                verdicts.append(
                    EligibilityVerdict(
                        crew_id=crew_id,
                        eligibility=ELIGIBILITY_ELIGIBLE,
                        barrier_notification_id=None,
                        blocking_crew_chain=(),
                        detail="资格有效，可参与本班次派单",
                    )
                )

        # 5) 订单级停派单（含原因链）
        blocked_orders: list[BlockedOrder] = []
        for order in orders:
            if order.crew_id not in blocked_crew_set:
                continue
            chain = blocking_chain.get(order.crew_id, (order.crew_id,))
            if order.crew_id in seed_blocked:
                reason_code = BLOCK_REASON_ACTIVE_BARRIER
                reason_detail = "机队处于生效禁入态，校准高危爽约停派"
            elif order.crew_id in roster_gap_crew_ids:
                reason_code = ELIGIBILITY_ROSTER_GAP
                reason_detail = "当班机手名单缺项，保守裁定停派"
            else:
                reason_code = BLOCK_REASON_SHARED_OPERATOR
                reason_detail = f"共用当班机手连坐停派，阻断链: {' -> '.join(chain)}"
            blocked_orders.append(
                BlockedOrder(
                    order_id=order.order_id,
                    crew_id=order.crew_id,
                    machine_type=order.machine_type,
                    reason_code=reason_code,
                    reason_detail=reason_detail,
                    blocking_crew_chain=chain,
                )
            )

        # 6) 齐套性：按机型统计可发车数量与配比下限缺口
        available_by_type: dict[str, int] = {}
        for order in orders:
            if order.crew_id in eligible_crew_set:
                available_by_type[order.machine_type] = available_by_type.get(order.machine_type, 0) + 1
        required_by_type = {str(k): int(v) for k, v in fleet_type_floor.items()}
        gap_by_type: dict[str, int] = {}
        for machine_type, required in required_by_type.items():
            shortfall = max(0, required - available_by_type.get(machine_type, 0))
            if shortfall > 0:
                gap_by_type[machine_type] = shortfall

        fleet_complete = not gap_by_type if self._config.require_fleet_type_floor else True
        if not eligible_crew_set:
            dispatch_decision = DISPATCH_DECISION_HOLD_ALL
        elif fleet_complete:
            dispatch_decision = DISPATCH_DECISION_FULL_FLEET
        else:
            dispatch_decision = DISPATCH_DECISION_INCOMPLETE_FLEET

        return DispatchBarrierReport(
            decided_at=decided_at,
            barrier_notifications=tuple(sorted(notifications, key=lambda item: item.notification_id)),
            reinstatement_records=tuple(sorted(reinstatements, key=lambda item: item.reinstatement_id)),
            eligibility_verdicts=tuple(verdicts),
            blocked_orders=tuple(blocked_orders),
            roster_gaps=tuple(roster_gaps),
            blocked_order_ids=tuple(item.order_id for item in blocked_orders),
            blocked_crew_ids=tuple(sorted(blocked_crew_set)),
            eligible_crew_ids=tuple(sorted(eligible_crew_set)),
            roster_gap_crew_ids=tuple(sorted(roster_gap_crew_ids)),
            fleet_type_required=required_by_type,
            fleet_type_available=dict(sorted(available_by_type.items())),
            fleet_type_gap=dict(sorted(gap_by_type.items())),
            fleet_complete=fleet_complete,
            dispatch_decision=dispatch_decision,
        )

    def refine_fleet_completeness(
        self,
        report: DispatchBarrierReport,
        eligible_orders: Sequence[HarvestOrderRecord],
    ) -> DispatchBarrierReport:
        """按精排后实际可发车订单（已剔除 OOD/禁入）重算齐套缺口与发车裁定。"""
        available_by_type: dict[str, int] = {}
        for order in eligible_orders:
            available_by_type[order.machine_type] = available_by_type.get(order.machine_type, 0) + 1
        gap_by_type: dict[str, int] = {}
        for machine_type, required in report.fleet_type_required.items():
            shortfall = max(0, int(required) - available_by_type.get(machine_type, 0))
            if shortfall > 0:
                gap_by_type[machine_type] = shortfall
        fleet_complete = not gap_by_type if self._config.require_fleet_type_floor else True
        if not eligible_orders:
            dispatch_decision = DISPATCH_DECISION_HOLD_ALL
        elif fleet_complete:
            dispatch_decision = DISPATCH_DECISION_FULL_FLEET
        else:
            dispatch_decision = DISPATCH_DECISION_INCOMPLETE_FLEET
        return DispatchBarrierReport(
            decided_at=report.decided_at,
            barrier_notifications=report.barrier_notifications,
            reinstatement_records=report.reinstatement_records,
            eligibility_verdicts=report.eligibility_verdicts,
            blocked_orders=report.blocked_orders,
            roster_gaps=report.roster_gaps,
            blocked_order_ids=report.blocked_order_ids,
            blocked_crew_ids=report.blocked_crew_ids,
            eligible_crew_ids=report.eligible_crew_ids,
            roster_gap_crew_ids=report.roster_gap_crew_ids,
            fleet_type_required=dict(report.fleet_type_required),
            fleet_type_available=dict(sorted(available_by_type.items())),
            fleet_type_gap=dict(sorted(gap_by_type.items())),
            fleet_complete=fleet_complete,
            dispatch_decision=dispatch_decision,
        )

    # ------------------------------------------------------------------
    # 高危自动禁入通知构造
    # ------------------------------------------------------------------
    def build_high_risk_notifications(
        self,
        orders: Sequence[HarvestOrderRecord],
        predictions: Sequence[NoShowPrediction],
        decided_at: datetime,
        calibration_version: str,
    ) -> tuple[BarrierNotification, ...]:
        """为校准出的高危爽约机手生成确定性通知 ID（同批次重试天然幂等）。"""
        if not self._config.auto_barrier_high_risk:
            return ()
        order_by_id = {item.order_id: item for item in orders}
        notices: list[BarrierNotification] = []
        seen_crews: set[str] = set()
        for pred in predictions:
            if not pred.high_risk_flagged or pred.ood_rejected:
                continue
            order = order_by_id.get(pred.order_id)
            if order is None or order.crew_id in seen_crews:
                continue
            seen_crews.add(order.crew_id)
            notification_id = (
                f"AUTO-BARRIER|{calibration_version}|{pred.parameter_hash}|{order.crew_id}"
            )
            notices.append(
                BarrierNotification(
                    notification_id=notification_id,
                    crew_id=order.crew_id,
                    source=BARRIER_SOURCE_CALIBRATED_HIGH_RISK,
                    reason=(
                        f"校准高危爽约: calibrated_noshow_prob="
                        f"{pred.calibrated_noshow_prob:.4f} >= 门限，来源单 {order.order_id}"
                    ),
                    calibrated_noshow_prob=pred.calibrated_noshow_prob,
                    source_order_id=order.order_id,
                    effective_at=decided_at,
                    applied_at=decided_at,
                )
            )
        return tuple(notices)
