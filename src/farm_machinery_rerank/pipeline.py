from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Sequence

from farm_machinery_rerank.config_loader import (
    DispatchRuntimeSettings,
    load_runtime_settings,
)
from farm_machinery_rerank.county_balance_guard import (
    CountyBalanceGuardService,
    TownshipQuotaDemand,
)
from farm_machinery_rerank.crop_window_ranker import (
    CropWindowRankerService,
    RankerConfig,
)
from farm_machinery_rerank.dispatch_barrier_guard import (
    BARRIER_SOURCE_MANUAL_NOTICE,
    BarrierConfig,
    BarrierNotification,
    DispatchBarrierGuardService,
    DispatchBarrierReport,
    ReinstatementRecord,
    parse_operator_roster,
)
from farm_machinery_rerank.fleet_mix_reranker import (
    DEFAULT_PIPELINE_DAG,
    FleetMixConfig,
    FleetMixRerankerService,
    RerankCacheContext,
)
from farm_machinery_rerank.harvest_task_intake import HarvestTaskIntakeService
from farm_machinery_rerank.noshow_calibrator import (
    CalibrationArtifacts,
    CalibrationConfig,
    NoShowCalibratorService,
)
from farm_machinery_rerank.route_cost_estimator import (
    HistoricalRouteSample,
    RouteCostEstimatorService,
    RouteEstimatorConfig,
    load_historical_route_samples,
)
from farm_machinery_rerank.tractor_dispatch_log import TractorDispatchLogService


class FarmMachineryDispatchPipeline:
    """End-to-end county harvest machinery dispatch orchestration across all 7 domain modules."""

    def __init__(self, settings: DispatchRuntimeSettings | None = None) -> None:
        self._settings = settings or load_runtime_settings()
        self._ledger = TractorDispatchLogService(self._settings.db_path)
        self._historical_samples: list[HistoricalRouteSample] = []
        if self._settings.history_csv_path.is_file():
            self._historical_samples = load_historical_route_samples(
                self._settings.history_csv_path
            )
        self._intake = self._build_intake_service()
        self._route_estimator = self._build_route_estimator()
        self._calibrator = self._build_calibrator()
        self._barrier_guard = self._build_barrier_guard()
        self._ranker = self._build_ranker()
        self._fleet_reranker = self._build_fleet_reranker()
        self._balance_guard = CountyBalanceGuardService(
            subsidy_quantum=self._settings.subsidy_quantum
        )
        self._calibration_artifacts: CalibrationArtifacts = self._bootstrap_calibration()

    @property
    def settings(self) -> DispatchRuntimeSettings:
        return self._settings

    @property
    def ledger(self) -> TractorDispatchLogService:
        return self._ledger

    @property
    def calibration_artifacts(self) -> CalibrationArtifacts:
        return self._calibration_artifacts

    def _build_intake_service(self) -> HarvestTaskIntakeService:
        machine_types = self._settings.catalog_data.get("machine_types", {}).keys()
        townships = self._settings.catalog_data.get("townships", {}).keys()
        return HarvestTaskIntakeService(
            allowed_machine_types=machine_types,
            allowed_townships=townships,
            window_version=self._settings.window_version,
            earliest_bound=self._settings.earliest_window_bound,
            latest_bound=self._settings.latest_window_bound,
        )

    def _build_route_estimator(self) -> RouteCostEstimatorService:
        route_cfg = self._settings.policy_data["route_cost"]
        catalog_machines = self._settings.catalog_data["machine_types"]
        fuel_map = {
            m_type: float(spec["fuel_l_per_km"]) for m_type, spec in catalog_machines.items()
        }
        work_map = {
            m_type: float(spec["work_mu_per_hour"]) for m_type, spec in catalog_machines.items()
        }
        config = RouteEstimatorConfig(
            road_detour_factor=float(route_cfg["road_detour_factor"]),
            diesel_price_cny_per_l=Decimal(str(route_cfg["diesel_price_cny_per_l"])),
            toll_cny_per_km_cross_county=Decimal(str(route_cfg["toll_cny_per_km_cross_county"])),
            avg_speed_kmh=float(route_cfg["avg_speed_kmh"]),
            delay_prior_weight=float(route_cfg["delay_prior_weight"]),
            machine_fuel_l_per_km=fuel_map,
            machine_work_mu_per_hour=work_map,
        )
        return RouteCostEstimatorService(config)

    def _build_calibrator(self) -> NoShowCalibratorService:
        cal_cfg = self._settings.policy_data["noshow_calibration"]
        config = CalibrationConfig(
            calibration_version=str(cal_cfg["calibration_version"]),
            default_temperature=float(cal_cfg["default_temperature"]),
            ood_distance_threshold=float(cal_cfg["ood_distance_threshold"]),
            ood_energy_threshold=float(cal_cfg["ood_energy_threshold"]),
            accept_risk_threshold=float(cal_cfg["accept_risk_threshold"]),
            ece_bins=int(cal_cfg.get("ece_bins", 8)),
        )
        return NoShowCalibratorService(config)

    def _build_ranker(self) -> CropWindowRankerService:
        rank_cfg = self._settings.policy_data["ranking"]
        weights = rank_cfg["fusion_weights"]
        config = RankerConfig(
            rrf_k=int(rank_cfg["rrf_k"]),
            urgency_weight=float(weights["window_urgency"]),
            economy_weight=float(weights["route_economy"]),
            reliability_weight=float(weights["reliability"]),
            ips_decay_exponent=float(rank_cfg["ips_decay_exponent"]),
            ips_min_propensity=float(rank_cfg["ips_min_propensity"]),
        )
        return CropWindowRankerService(config)

    def _build_fleet_reranker(self) -> FleetMixRerankerService:
        mix_cfg = self._settings.policy_data["fleet_mix"]
        config = FleetMixConfig(
            top_k=int(mix_cfg["top_k"]),
            diversity_lambda=float(mix_cfg["diversity_lambda"]),
            consecutive_same_type_penalty=float(mix_cfg["consecutive_same_type_penalty"]),
            min_type_floor={
                str(k): int(v) for k, v in mix_cfg.get("min_type_floor", {}).items()
            },
        )
        return FleetMixRerankerService(config)

    def _build_barrier_guard(self) -> DispatchBarrierGuardService:
        barrier_cfg = self._settings.policy_data.get("barrier_guard", {})
        config = BarrierConfig(
            auto_barrier_high_risk=bool(barrier_cfg.get("auto_barrier_high_risk", True)),
            require_fleet_type_floor=bool(barrier_cfg.get("require_fleet_type_floor", True)),
            roster_gap_conservative_hold=bool(
                barrier_cfg.get("roster_gap_conservative_hold", True)
            ),
        )
        return DispatchBarrierGuardService(config)

    def _bootstrap_calibration(self) -> CalibrationArtifacts:
        existing_policy = self._ledger.get_active_policy()
        if existing_policy is not None:
            self._settings.policy_data["window_version"] = existing_policy.window_version
            self._settings.policy_data["noshow_calibration"]["calibration_version"] = (
                existing_policy.calibration_version
            )
            self._settings.policy_data["noshow_calibration"]["ood_distance_threshold"] = (
                existing_policy.ood_distance_threshold
            )
            self._settings.refresh_hash()
            self._intake = self._build_intake_service()
            self._calibrator = self._build_calibrator()
            return self._calibrator.fit_calibration(
                samples=self._historical_samples,
                cutoff_timestamp=self._settings.cutoff_timestamp,
                calibration_version=existing_policy.calibration_version,
                temperature_override=existing_policy.calibration_temperature,
            )

        artifacts = self._calibrator.fit_calibration(
            samples=self._historical_samples,
            cutoff_timestamp=self._settings.cutoff_timestamp,
        )
        self._ledger.register_active_policy(
            window_version=self._settings.window_version,
            calibration_artifacts=artifacts,
            policy_hash=self._settings.policy_hash,
        )
        return artifacts

    def recalibrate(
        self,
        calibration_version: str | None = None,
        temperature_override: float | None = None,
        cutoff_timestamp: datetime | None = None,
    ) -> dict[str, Any]:
        """Refits calibration parameters on historical data and persists new active version."""
        active_cutoff = cutoff_timestamp or self._settings.cutoff_timestamp
        next_version = calibration_version or self._calibration_artifacts.calibration_version
        artifacts = self._calibrator.fit_calibration(
            samples=self._historical_samples,
            cutoff_timestamp=active_cutoff,
            calibration_version=next_version,
            temperature_override=temperature_override,
        )
        self._calibration_artifacts = artifacts
        self._settings.policy_data["noshow_calibration"]["calibration_version"] = next_version
        self._settings.refresh_hash()
        policy_record = self._ledger.register_active_policy(
            window_version=self._settings.window_version,
            calibration_artifacts=artifacts,
            policy_hash=self._settings.policy_hash,
        )
        return {
            "policy_version": policy_record.to_dict(),
            "calibration": artifacts.to_dict(),
        }

    def update_policy_state(
        self,
        window_version: str | None = None,
        calibration_version: str | None = None,
        temperature_override: float | None = None,
        diversity_lambda: float | None = None,
        total_machine_slots: int | None = None,
    ) -> dict[str, Any]:
        """Updates persisted window/calibration/policy versions so downstream caches invalidate."""
        updated_policy = copy.deepcopy(self._settings.policy_data)
        if window_version:
            updated_policy["window_version"] = window_version
        if calibration_version:
            updated_policy["noshow_calibration"]["calibration_version"] = calibration_version
        if diversity_lambda is not None:
            updated_policy["fleet_mix"]["diversity_lambda"] = float(diversity_lambda)
        if total_machine_slots is not None:
            updated_policy["county_balance"]["total_machine_slots"] = int(total_machine_slots)

        self._settings.policy_data = updated_policy
        self._settings.refresh_hash()
        self._intake = self._build_intake_service()
        self._calibrator = self._build_calibrator()
        if diversity_lambda is not None:
            self._fleet_reranker = self._build_fleet_reranker()

        artifacts = self._calibrator.fit_calibration(
            samples=self._historical_samples,
            cutoff_timestamp=self._settings.cutoff_timestamp,
            calibration_version=updated_policy["noshow_calibration"]["calibration_version"],
            temperature_override=temperature_override,
        )
        self._calibration_artifacts = artifacts
        policy_record = self._ledger.register_active_policy(
            window_version=self._settings.window_version,
            calibration_artifacts=artifacts,
            policy_hash=self._settings.policy_hash,
        )
        return {
            "policy_version": policy_record.to_dict(),
            "calibration": artifacts.to_dict(),
            "policy_hash": self._settings.policy_hash,
        }

    def intake_only(self, payload: dict[str, Any]) -> dict[str, Any]:
        batch = self._intake.ingest_payload(payload)
        return {
            "summary": batch.summary.to_dict(),
            "valid_orders": [item.to_dict() for item in batch.valid_orders],
            "quarantined_orders": [item.to_dict() for item in batch.quarantined_orders],
        }

    # ------------------------------------------------------------------
    # 禁入/解封事件接入（同一份通知重试只生效一次）
    # ------------------------------------------------------------------
    def submit_barrier_notice(self, payload: dict[str, Any]) -> dict[str, Any]:
        """登记人工禁入通知；notification_id 唯一，重复重试幂等返回。"""
        notification_id = str(payload.get("notification_id") or "").strip()
        crew_id = str(payload.get("crew_id") or "").strip()
        if not notification_id or not crew_id:
            raise ValueError("notification_id and crew_id are required for barrier notice")
        effective_at = self._resolve_event_time(payload.get("effective_at"))
        applied_at = self._resolve_event_time(payload.get("applied_at"))
        raw_prob = payload.get("calibrated_noshow_prob")
        notification = BarrierNotification(
            notification_id=notification_id,
            crew_id=crew_id,
            source=str(payload.get("source") or BARRIER_SOURCE_MANUAL_NOTICE),
            reason=str(payload.get("reason") or "人工下发高危爽约禁入通知"),
            calibrated_noshow_prob=None if raw_prob is None else float(raw_prob),
            source_order_id=(
                None
                if payload.get("source_order_id") is None
                else str(payload.get("source_order_id"))
            ),
            effective_at=effective_at,
            applied_at=applied_at,
        )
        stored, duplicated = self._ledger.insert_barrier_notification(notification)
        return {
            "notification_id": stored.notification_id,
            "crew_id": stored.crew_id,
            "duplicated": duplicated,
            "already_effective": stored.effective_at <= applied_at,
            "record": stored.to_dict(),
        }

    def submit_reinstatement(self, payload: dict[str, Any]) -> dict[str, Any]:
        """登记解封记录；时间戳晚于最新禁人才恢复资格，旧解封幂等且不恢复。"""
        reinstatement_id = str(payload.get("reinstatement_id") or "").strip()
        crew_id = str(payload.get("crew_id") or "").strip()
        if not reinstatement_id or not crew_id:
            raise ValueError("reinstatement_id and crew_id are required")
        effective_at = self._resolve_event_time(payload.get("effective_at"))
        applied_at = self._resolve_event_time(payload.get("applied_at"))

        active_barriers = self._barrier_guard.resolve_active_barriers(
            notifications=self._ledger.list_barrier_notifications(crew_id),
            reinstatements=self._ledger.list_reinstatements(crew_id),
            decided_at=applied_at,
        )
        current_barrier = active_barriers.get(crew_id)
        # 仅当解封生效时间严格晚于当前禁人生效时间才真正恢复资格
        restores = (
            current_barrier is not None and effective_at > current_barrier.effective_at
        )
        record = ReinstatementRecord(
            reinstatement_id=reinstatement_id,
            crew_id=crew_id,
            reason=str(payload.get("reason") or "申诉通过，恢复派单资格"),
            effective_at=effective_at,
            applied_at=applied_at,
            restored_eligibility=restores,
        )
        stored, duplicated = self._ledger.insert_reinstatement(record)
        return {
            "reinstatement_id": stored.reinstatement_id,
            "crew_id": stored.crew_id,
            "duplicated": duplicated,
            "already_effective": stored.restored_eligibility,
            "restored_eligibility": stored.restored_eligibility,
            "record": stored.to_dict(),
        }

    def query_crew_eligibility(
        self,
        crew_ids: Sequence[str],
        decided_at: datetime | None = None,
    ) -> dict[str, Any]:
        """跨重启从 SQLite 恢复禁入/解封事件并裁定机队当前资格。"""
        moment = decided_at or datetime.now(timezone.utc)
        notices = self._ledger.list_barrier_notifications()
        reinstatements = self._ledger.list_reinstatements()
        active = self._barrier_guard.resolve_active_barriers(
            notifications=notices,
            reinstatements=reinstatements,
            decided_at=moment,
        )
        result = []
        for crew_id in sorted(set(crew_ids)):
            notice = active.get(crew_id)
            result.append(
                {
                    "crew_id": crew_id,
                    "eligibility": "blocked" if notice else "eligible",
                    "barrier_notification_id": notice.notification_id if notice else None,
                    "effective_at": notice.effective_at.isoformat() if notice else None,
                }
            )
        return {"decided_at": moment.isoformat(), "verdicts": result}

    @staticmethod
    def _resolve_event_time(raw_value: Any) -> datetime:
        from farm_machinery_rerank.harvest_task_intake.service import parse_iso_timestamp

        if raw_value in (None, ""):
            return datetime.now(timezone.utc)
        moment = parse_iso_timestamp(raw_value)
        return moment

    def run_dispatch(
        self,
        payload: dict[str, Any],
        township_demands: Sequence[TownshipQuotaDemand] | None = None,
        total_slots_override: int | None = None,
        total_subsidy_mu_override: Decimal | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Executes full M1..M7 dispatch ranking, fleet mix rerank, balance guard, and SQLite log."""
        payload_with_version = dict(payload)
        payload_with_version["window_version"] = self._settings.window_version
        intake_batch = self._intake.ingest_payload(payload_with_version)

        route_batch = self._route_estimator.estimate_batch(
            orders=intake_batch.valid_orders,
            historical_samples=self._historical_samples,
            cutoff_timestamp=self._settings.cutoff_timestamp,
        )
        noshow_batch = self._calibrator.evaluate_batch(
            orders=intake_batch.valid_orders,
            route_estimates=route_batch.estimates,
            artifacts=self._calibration_artifacts,
        )

        # ---- M8 禁入处置：校准高危自动禁入 + 历史禁入/解封事件 + 共用机手连坐 ----
        decided_at = intake_batch.dispatch_time
        auto_notices = self._barrier_guard.build_high_risk_notifications(
            orders=intake_batch.valid_orders,
            predictions=noshow_batch.predictions,
            decided_at=decided_at,
            calibration_version=self._calibration_artifacts.calibration_version,
        )
        # 自动禁入通知幂等落库（同批次/跨批次重试只生效一次）
        for notice in auto_notices:
            self._ledger.insert_barrier_notification(notice)

        all_notices = self._ledger.list_barrier_notifications()
        all_reinstatements = self._ledger.list_reinstatements()
        roster = parse_operator_roster(payload.get("operator_roster"))
        barrier_report: DispatchBarrierReport = self._barrier_guard.adjudicate(
            orders=intake_batch.valid_orders,
            notifications=all_notices,
            reinstatements=all_reinstatements,
            roster=roster,
            decided_at=decided_at,
            fleet_type_floor=self._fleet_reranker_config_floor(),
        )

        ranking_batch = self._ranker.rank_candidates(
            orders=intake_batch.valid_orders,
            route_estimates=route_batch.estimates,
            noshow_predictions=noshow_batch.predictions,
            dispatch_time=intake_batch.dispatch_time,
            window_version=self._settings.window_version,
            calibration_hash=self._calibration_artifacts.parameter_hash,
            blocked_order_ids=barrier_report.blocked_order_ids,
        )
        # 用精排后实际可发车订单（已剔除 OOD）重算齐套缺口，回执反映真实缺口
        eligible_order_id_set = frozenset(ranking_batch.eligible_order_ids)
        eligible_orders = [
            order
            for order in intake_batch.valid_orders
            if order.order_id in eligible_order_id_set
        ]
        barrier_report = self._barrier_guard.refine_fleet_completeness(
            report=barrier_report,
            eligible_orders=eligible_orders,
        )
        # 精排状态码：禁入/齐套性回执优先于精排内部状态
        effective_status_code = self._compose_status_code(
            ranking_status=ranking_batch.status_code,
            barrier_report=barrier_report,
            accepted_count=intake_batch.summary.accepted_count,
        )
        cache_context = RerankCacheContext(
            code_version=self._settings.code_version,
            policy_hash=self._settings.policy_hash,
            window_version=self._settings.window_version,
            calibration_hash=self._calibration_artifacts.parameter_hash,
            stage_edges=DEFAULT_PIPELINE_DAG,
        )
        fleet_result = self._fleet_reranker.rerank(
            candidates=ranking_batch.ranked_candidates,
            context=cache_context,
        )

        demands = (
            list(township_demands)
            if township_demands is not None
            else self._balance_guard.build_demands_from_catalog(
                self._settings.catalog_data["townships"]
            )
        )
        slots_budget = (
            total_slots_override
            if total_slots_override is not None
            else self._settings.total_machine_slots
        )
        subsidy_budget = (
            total_subsidy_mu_override
            if total_subsidy_mu_override is not None
            else self._settings.total_subsidy_mu
        )
        quota_report = self._balance_guard.audit_dispatch_balance(
            reranked_items=fleet_result.items,
            demands=demands,
            total_slots_budget=slots_budget,
            total_subsidy_mu_budget=subsidy_budget,
        )

        response_snapshot: dict[str, Any] = {
            "batch_id": intake_batch.batch_id,
            "status_code": effective_status_code,
            "version_lineage": {
                "window_version": self._settings.window_version,
                "calibration_version": self._calibration_artifacts.calibration_version,
                "calibration_hash": self._calibration_artifacts.parameter_hash,
                "policy_hash": self._settings.policy_hash,
                "code_version": self._settings.code_version,
            },
            "intake": intake_batch.summary.to_dict(),
            "quarantined_orders": [item.to_dict() for item in intake_batch.quarantined_orders],
            "route_prior_profile": route_batch.prior_profile.to_dict(),
            "total_transfer_cost_cny": str(route_batch.total_transfer_cost_cny),
            "calibration": self._calibration_artifacts.to_dict(),
            "ood_rejected_order_ids": list(ranking_batch.excluded_ood_order_ids),
            "ranking_metrics": ranking_batch.metrics.to_dict(),
            "barrier_guard": barrier_report.to_dict(),
            "dispatch_receipt": self._build_dispatch_receipt(
                barrier_report=barrier_report,
                fleet_result=None,
                status_code=effective_status_code,
            ),
            "fleet_mix": fleet_result.to_dict(),
            "county_balance": quota_report.to_dict(),
        }

        if persist:
            ledger_entry = self._ledger.record_dispatch_run(
                intake_summary=intake_batch.summary,
                calibration_artifacts=self._calibration_artifacts,
                fleet_result=fleet_result,
                quota_report=quota_report,
                policy_hash=self._settings.policy_hash,
                status_code=effective_status_code,
                ood_rejected_count=noshow_batch.ood_rejected_count,
                full_snapshot=response_snapshot,
                barrier_report=barrier_report,
            )
            response_snapshot["ledger_entry"] = ledger_entry.to_dict()
            # 回执在拿到实际重排结果后补齐发车明细
            response_snapshot["dispatch_receipt"] = self._build_dispatch_receipt(
                barrier_report=barrier_report,
                fleet_result=fleet_result,
                status_code=effective_status_code,
            )

        return response_snapshot

    def _fleet_reranker_config_floor(self) -> dict[str, int]:
        mix_cfg = self._settings.policy_data["fleet_mix"]
        return {str(k): int(v) for k, v in mix_cfg.get("min_type_floor", {}).items()}

    @staticmethod
    def _compose_status_code(
        ranking_status: str,
        barrier_report: DispatchBarrierReport,
        accepted_count: int,
    ) -> str:
        if accepted_count == 0:
            return "EMPTY_CANDIDATES"
        if ranking_status == "ALL_BARRIER_BLOCKED" or barrier_report.dispatch_decision == "hold_all":
            return "ALL_BARRIER_BLOCKED"
        if ranking_status == "ALL_OOD_REJECTED":
            return "ALL_OOD_REJECTED"
        if not barrier_report.fleet_complete:
            return "INCOMPLETE_FLEET"
        return ranking_status

    @staticmethod
    def _build_dispatch_receipt(
        barrier_report: DispatchBarrierReport,
        fleet_result: FleetMixResult | None,
        status_code: str,
    ) -> dict[str, Any]:
        """派单回执：调度照此安排发车，写清实际停派范围与齐套缺口。"""
        dispatched_order_ids = (
            [item.order_id for item in fleet_result.items] if fleet_result is not None else []
        )
        return {
            "status_code": status_code,
            "dispatch_decision": barrier_report.dispatch_decision,
            "fleet_complete": barrier_report.fleet_complete,
            "dispatched_order_ids": dispatched_order_ids,
            "blocked_order_ids": list(barrier_report.blocked_order_ids),
            "blocked_crew_ids": list(barrier_report.blocked_crew_ids),
            "roster_gap_crew_ids": list(barrier_report.roster_gap_crew_ids),
            "fleet_type_required": dict(barrier_report.fleet_type_required),
            "fleet_type_available": dict(barrier_report.fleet_type_available),
            "fleet_type_gap": dict(barrier_report.fleet_type_gap),
            "gap_detail": [
                f"机型 {machine_type} 补位后仍缺 {gap} 台，不能按齐套发车"
                for machine_type, gap in sorted(barrier_report.fleet_type_gap.items())
            ],
        }

    def run_dispatch_file(
        self,
        input_path: Path | str,
        quota_path: Path | str | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        payload = json.loads(Path(input_path).read_text(encoding="utf-8"))
        demands: list[TownshipQuotaDemand] | None = None
        slots_override: int | None = None
        subsidy_override: Decimal | None = None
        if quota_path is not None:
            quota_data = json.loads(Path(quota_path).read_text(encoding="utf-8"))
            slots_override = int(quota_data["total_machine_slots"])
            subsidy_override = Decimal(str(quota_data["total_subsidy_mu"]))
            demands = [
                TownshipQuotaDemand(
                    township_id=str(item["township_id"]),
                    township_name=str(item["township_name"]),
                    weight=Decimal(str(item["weight"])),
                    requested_slots=int(item.get("requested_slots", 0)),
                )
                for item in quota_data["townships"]
            ]
        return self.run_dispatch(
            payload=payload,
            township_demands=demands,
            total_slots_override=slots_override,
            total_subsidy_mu_override=subsidy_override,
            persist=persist,
        )
