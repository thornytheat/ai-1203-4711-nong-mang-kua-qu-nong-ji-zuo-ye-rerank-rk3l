from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from farm_machinery_rerank import FarmMachineryDispatchPipeline, load_runtime_settings
from farm_machinery_rerank.dispatch_barrier_guard import (
    BARRIER_SOURCE_CALIBRATED_HIGH_RISK,
    BLOCK_REASON_ACTIVE_BARRIER,
    BLOCK_REASON_SHARED_OPERATOR,
    BarrierConfig,
    BarrierNotification,
    DispatchBarrierGuardService,
    OperatorRosterEntry,
    ReinstatementRecord,
)
from farm_machinery_rerank.tractor_dispatch_log import TractorDispatchLogService

TZ_CN = timezone(timedelta(hours=8))


def make_notice(
    notification_id: str,
    crew_id: str,
    effective_at: datetime,
    reason: str = "测试禁入",
) -> BarrierNotification:
    return BarrierNotification(
        notification_id=notification_id,
        crew_id=crew_id,
        source="manual_notice",
        reason=reason,
        calibrated_noshow_prob=None,
        source_order_id=None,
        effective_at=effective_at,
        applied_at=effective_at,
    )


def make_reinstatement(
    reinstatement_id: str,
    crew_id: str,
    effective_at: datetime,
    restored: bool = True,
) -> ReinstatementRecord:
    return ReinstatementRecord(
        reinstatement_id=reinstatement_id,
        crew_id=crew_id,
        reason="测试解封",
        effective_at=effective_at,
        applied_at=effective_at,
        restored_eligibility=restored,
    )


class TestDispatchBarrierGuardService(unittest.TestCase):
    def setUp(self) -> None:
        self.config = BarrierConfig(
            auto_barrier_high_risk=True,
            require_fleet_type_floor=True,
            roster_gap_conservative_hold=True,
        )
        self.service = DispatchBarrierGuardService(self.config)
        self.t0 = datetime(2026, 6, 5, 7, 30, tzinfo=TZ_CN)
        self.t1 = self.t0 + timedelta(hours=1)
        self.t2 = self.t0 + timedelta(hours=2)
        self.t3 = self.t0 + timedelta(hours=3)

    def test_late_old_reinstatement_cannot_restore_eligibility(self) -> None:
        """TRAP-60: 禁人生效后晚到的旧解封记录（effective_at 更旧）不能恢复资格。"""
        notices = [make_notice("N-1", "CREW-A", self.t2)]
        # 解封在禁入之后才到达（applied_at=t3），但其 effective_at=t1 早于禁入 t2
        stale_reinstatement = ReinstatementRecord(
            reinstatement_id="R-STALE",
            crew_id="CREW-A",
            reason="晚到的旧解封",
            effective_at=self.t1,
            applied_at=self.t3,
            restored_eligibility=False,
        )
        active = self.service.resolve_active_barriers(
            notifications=notices,
            reinstatements=[stale_reinstatement],
            decided_at=self.t3,
        )
        self.assertIn("CREW-A", active)

        # 一份 effective_at 严格晚于禁入的新解封才能恢复资格
        valid_reinstatement = make_reinstatement("R-VALID", "CREW-A", self.t3)
        active_after = self.service.resolve_active_barriers(
            notifications=notices,
            reinstatements=[stale_reinstatement, valid_reinstatement],
            decided_at=self.t3,
        )
        self.assertNotIn("CREW-A", active_after)

    def test_future_effective_barrier_does_not_block_current_shift(self) -> None:
        notices = [make_notice("N-FUTURE", "CREW-A", self.t3)]
        active = self.service.resolve_active_barriers(
            notifications=notices,
            reinstatements=[],
            decided_at=self.t1,
        )
        self.assertEqual(active, {})

    def test_shared_operator_contagion_but_independent_crew_kept(self) -> None:
        """TRAP-61: 烘干车停派时共用机手的运粮车连坐，独立机手机队仍可发车。"""
        roster = (
            OperatorRosterEntry("CREW-DRYER", "OP-1", "老赵", True),
            OperatorRosterEntry("CREW-HAULER", "OP-1", "老赵", True),
            OperatorRosterEntry("CREW-HARVEST", "OP-2", "小钱", True),
        )
        chain, _ = self.service.propagate_contagion(
            seed_blocked_crew_ids=frozenset({"CREW-DRYER"}),
            roster=roster,
            candidate_crew_ids=frozenset({"CREW-DRYER", "CREW-HAULER", "CREW-HARVEST"}),
        )
        self.assertEqual(chain["CREW-DRYER"], ("CREW-DRYER",))
        self.assertEqual(chain["CREW-HAULER"], ("CREW-DRYER", "CREW-HAULER"))
        self.assertNotIn("CREW-HARVEST", chain)

    def test_off_duty_or_missing_operator_breaks_contagion_chain(self) -> None:
        roster = (
            OperatorRosterEntry("CREW-DRYER", "OP-1", "老赵", True),
            OperatorRosterEntry("CREW-HAULER", None, None, True),
            OperatorRosterEntry("CREW-REST", "OP-9", "休息", False),
        )
        chain, _ = self.service.propagate_contagion(
            seed_blocked_crew_ids=frozenset({"CREW-DRYER"}),
            roster=roster,
            candidate_crew_ids=frozenset({"CREW-DRYER", "CREW-HAULER", "CREW-REST"}),
        )
        # 缺机手与不在岗机队不会沿机手关系被连坐
        self.assertNotIn("CREW-HAULER", chain)
        self.assertNotIn("CREW-REST", chain)


class TestBarrierLedgerIdempotency(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp_dir.name) / "barrier.sqlite3"
        self.ledger = TractorDispatchLogService(self.db_path)
        self.t0 = datetime(2026, 6, 5, 7, 30, tzinfo=TZ_CN)

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def test_same_barrier_notification_retry_applies_once(self) -> None:
        """TRAP-60: 同一份禁入通知重试只生效一次（UNIQUE + 幂等返回）。"""
        notice = make_notice("NOTICE-DUP-1", "CREW-X", self.t0)
        stored_first, dup_first = self.ledger.insert_barrier_notification(notice)
        stored_second, dup_second = self.ledger.insert_barrier_notification(notice)
        self.assertFalse(dup_first)
        self.assertTrue(dup_second)
        self.assertEqual(stored_first.notification_id, stored_second.notification_id)
        self.assertEqual(len(self.ledger.list_barrier_notifications()), 1)

    def test_same_reinstatement_retry_applies_once(self) -> None:
        record = make_reinstatement("REINSTATE-DUP-1", "CREW-X", self.t0)
        _, dup_first = self.ledger.insert_reinstatement(record)
        _, dup_second = self.ledger.insert_reinstatement(record)
        self.assertFalse(dup_first)
        self.assertTrue(dup_second)
        self.assertEqual(len(self.ledger.list_reinstatements()), 1)

    def test_barrier_state_survives_service_restart(self) -> None:
        notice = make_notice("NOTICE-PERSIST-1", "CREW-Y", self.t0)
        self.ledger.insert_barrier_notification(notice)
        restarted = TractorDispatchLogService(self.db_path)
        recovered = restarted.get_barrier_notification("NOTICE-PERSIST-1")
        self.assertIsNotNone(recovered)
        assert recovered is not None
        self.assertEqual(recovered.crew_id, "CREW-Y")


class TestBarrierPipelineIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp_dir.name)
        self.project_root = Path(__file__).resolve().parents[1]
        self.settings = load_runtime_settings(
            policy_path=self.project_root / "configs" / "dispatch_policy.json",
            catalog_path=self.project_root / "configs" / "machinery_catalog.json",
            db_path=self.tmp_path / "barrier_pipeline.sqlite3",
            history_csv_path=self.project_root / "sample_data" / "machinery_crews_history.csv",
            export_dir=self.tmp_path / "exports",
        )
        self.pipeline = FarmMachineryDispatchPipeline(settings=self.settings)
        self.fixture_path = self.project_root / "sample_data" / "barrier_dispatch_batch.json"

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def test_calibrated_high_risk_dryer_auto_barred_and_contagion_blocks_shared_hauler(self) -> None:
        result = self.pipeline.run_dispatch_file(self.fixture_path)
        report = result["barrier_guard"]
        blocked = {item["order_id"]: item for item in report["blocked_orders"]}

        # 高危烘干车因校准高危爽约被自动禁入
        self.assertIn("BAR-DRYER-HIGH", blocked)
        self.assertEqual(blocked["BAR-DRYER-HIGH"]["reason_code"], BLOCK_REASON_ACTIVE_BARRIER)
        dryer_notice = next(
            n for n in report["barrier_notifications"] if n["crew_id"] == "CREW-DR-HIGH"
        )
        self.assertEqual(dryer_notice["source"], BARRIER_SOURCE_CALIBRATED_HIGH_RISK)

        # 共用机手的运粮车连坐停派，阻断链保留溯源
        self.assertIn("BAR-HAULER-SHARED", blocked)
        self.assertEqual(
            blocked["BAR-HAULER-SHARED"]["reason_code"],
            BLOCK_REASON_SHARED_OPERATOR,
        )
        self.assertEqual(
            blocked["BAR-HAULER-SHARED"]["blocking_crew_chain"],
            ["CREW-DR-HIGH", "CREW-HL-SHARED"],
        )

        # 独立机手的两台收割机仍上场
        dispatched = set(result["dispatch_receipt"]["dispatched_order_ids"])
        self.assertIn("BAR-HARV-INDEP", dispatched)
        self.assertIn("BAR-HARV-SAFE", dispatched)

    def test_roster_gap_is_adjudicated_conservatively(self) -> None:
        """TRAP-62: 当班机手名单缺项时系统仍裁定停派范围并显式记录缺项。"""
        result = self.pipeline.run_dispatch_file(self.fixture_path)
        gap_crew_ids = result["barrier_guard"]["roster_gap_crew_ids"]
        self.assertIn("CREW-HL-GAP", gap_crew_ids)
        gap = result["barrier_guard"]["roster_gaps"][0]
        self.assertEqual(gap["crew_id"], "CREW-HL-GAP")
        self.assertEqual(gap["adjudication"], "roster_gap")

    def test_incomplete_fleet_receipt_records_actual_dryer_gap(self) -> None:
        """TRAP-63: 补位后仍缺烘干车的批次不能按齐套发车，回执写清实际缺口。"""
        result = self.pipeline.run_dispatch_file(self.fixture_path)
        self.assertEqual(result["status_code"], "INCOMPLETE_FLEET")
        receipt = result["dispatch_receipt"]
        self.assertFalse(receipt["fleet_complete"])
        self.assertEqual(receipt["dispatch_decision"], "incomplete_fleet")
        self.assertEqual(receipt["fleet_type_gap"].get("grain_dryer"), 1)
        self.assertTrue(
            any("grain_dryer" in line for line in receipt["gap_detail"])
        )
        # 台账列同步落库
        self.assertEqual(result["ledger_entry"]["dispatch_decision"], "incomplete_fleet")
        self.assertFalse(result["ledger_entry"]["fleet_complete"])
        self.assertGreaterEqual(result["ledger_entry"]["barrier_blocked_count"], 3)

    def test_auto_barrier_notification_is_idempotent_across_retry_runs(self) -> None:
        self.pipeline.run_dispatch_file(self.fixture_path)
        first_count = len(self.pipeline.ledger.list_barrier_notifications())
        # 同批次重试：自动禁入通知幂等，不重复落库
        self.pipeline.run_dispatch_file(self.fixture_path)
        second_count = len(self.pipeline.ledger.list_barrier_notifications())
        self.assertEqual(first_count, second_count)

    def test_manual_reinstatement_after_barrier_restores_eligibility(self) -> None:
        self.pipeline.run_dispatch_file(self.fixture_path)
        # 禁入已生效
        eligibility_before = self.pipeline.query_crew_eligibility(["CREW-DR-HIGH"])
        self.assertEqual(
            eligibility_before["verdicts"][0]["eligibility"], "blocked"
        )
        # 生效时间晚于禁入的解封恢复资格
        reinstate = self.pipeline.submit_reinstatement(
            {
                "reinstatement_id": "REINSTATE-DRYER-1",
                "crew_id": "CREW-DR-HIGH",
                "effective_at": "2026-06-06T09:00:00+08:00",
                "reason": "申诉复核通过",
            }
        )
        self.assertTrue(reinstate["restored_eligibility"])
        decision_moment = datetime(2026, 6, 6, 10, 0, tzinfo=TZ_CN)
        eligibility_after = self.pipeline.query_crew_eligibility(
            ["CREW-DR-HIGH"], decided_at=decision_moment
        )
        self.assertEqual(eligibility_after["verdicts"][0]["eligibility"], "eligible")

    def test_stale_reinstatement_does_not_restore_and_retry_is_idempotent(self) -> None:
        self.pipeline.run_dispatch_file(self.fixture_path)
        # 旧解封（effective_at 早于禁人生效时间 2026-06-05 07:30）
        stale = self.pipeline.submit_reinstatement(
            {
                "reinstatement_id": "REINSTATE-STALE-1",
                "crew_id": "CREW-DR-HIGH",
                "effective_at": "2026-06-04T09:00:00+08:00",
            }
        )
        self.assertFalse(stale["restored_eligibility"])
        eligibility = self.pipeline.query_crew_eligibility(["CREW-DR-HIGH"])
        self.assertEqual(eligibility["verdicts"][0]["eligibility"], "blocked")
        # 重试同一解封请求只生效一次
        retry = self.pipeline.submit_reinstatement(
            {
                "reinstatement_id": "REINSTATE-STALE-1",
                "crew_id": "CREW-DR-HIGH",
                "effective_at": "2026-06-04T09:00:00+08:00",
            }
        )
        self.assertTrue(retry["duplicated"])

    def test_manual_barrier_notice_retry_is_idempotent_and_blocks_dispatch(self) -> None:
        payload = json.loads(self.fixture_path.read_text(encoding="utf-8"))
        target_crew = "CREW-HA-INDEP"
        notice_body = {
            "notification_id": "MANUAL-NOTICE-1",
            "crew_id": target_crew,
            "effective_at": "2026-06-05T06:00:00+08:00",
            "reason": "人工下发高危禁入",
        }
        first = self.pipeline.submit_barrier_notice(notice_body)
        second = self.pipeline.submit_barrier_notice(notice_body)
        self.assertFalse(first["duplicated"])
        self.assertTrue(second["duplicated"])

        result = self.pipeline.run_dispatch(payload)
        blocked_crews = result["barrier_guard"]["blocked_crew_ids"]
        self.assertIn(target_crew, blocked_crews)


if __name__ == "__main__":
    unittest.main()
