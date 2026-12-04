from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from farm_machinery_rerank.harvest_task_intake import (
    HarvestTaskIntakeService,
    MaturationWindow,
    WindowParseError,
)

TZ_CN = timezone(timedelta(hours=8))


def make_raw_order(
    order_id: str,
    area_mu: str = "10.00",
    yield_kg_per_mu: str = "550.00",
    unit_fee_cny: str = "68.50",
    window_start: str = "2026-06-05T08:00:00+08:00",
    window_end: str = "2026-06-05T12:00:00+08:00",
    machine_type: str = "combine_harvester",
    township_id: str = "dongguan",
) -> dict[str, object]:
    return {
        "order_id": order_id,
        "crew_id": f"CREW-{order_id}",
        "crew_name": f"跨区机队-{order_id}",
        "machine_type": machine_type,
        "township_id": township_id,
        "origin_lat": 34.88,
        "origin_lon": 115.66,
        "target_lat": 34.8125,
        "target_lon": 115.621,
        "cross_county": True,
        "area_mu": area_mu,
        "yield_kg_per_mu": yield_kg_per_mu,
        "unit_fee_cny": unit_fee_cny,
        "window_start": window_start,
        "window_end": window_end,
        "rain_probability": 0.15,
        "prior_cancel_rate": 0.05,
        "planned_daily_hours": 11.0,
        "crew_rating": 4.8,
        "exposure_rank": 2,
        "historical_relevance": 1,
    }


class TestHarvestTaskIntake(unittest.TestCase):
    def setUp(self) -> None:
        self.service = HarvestTaskIntakeService(
            allowed_machine_types=("combine_harvester", "grain_dryer", "grain_hauler"),
            allowed_townships=("dongguan", "liulin", "datun", "wali"),
            window_version="wheat-maturation-2026-w23",
            earliest_bound=datetime(2026, 6, 1, 0, 0, tzinfo=TZ_CN),
            latest_bound=datetime(2026, 6, 25, 0, 0, tzinfo=TZ_CN),
        )
        self.dispatch_time = datetime(2026, 6, 5, 7, 30, tzinfo=TZ_CN)

    def test_trap_10_decimal_exact_accumulation_over_1000_orders(self) -> None:
        """TRAP-10: 1000 条 0.07 亩与 0.10 元单累加必须与 Decimal 期望精确相等，无浮点漂移。"""
        records = [
            make_raw_order(
                order_id=f"ORD-DEC-{idx:04d}",
                area_mu="0.07",
                yield_kg_per_mu="500.00",
                unit_fee_cny="0.10",
            )
            for idx in range(1000)
        ]
        result = self.service.ingest_records(
            batch_id="batch-trap-10",
            dispatch_time=self.dispatch_time,
            raw_records=records,
        )
        self.assertEqual(result.summary.accepted_count, 1000)
        self.assertEqual(result.summary.quarantined_count, 0)
        self.assertEqual(result.summary.total_area_mu, Decimal("70.00"))
        self.assertEqual(result.summary.total_estimated_yield_kg, Decimal("35000.00"))
        self.assertEqual(result.summary.total_estimated_fee_cny, Decimal("10.00"))

    def test_trap_23_half_open_window_boundary_no_overlap_or_drop(self) -> None:
        """TRAP-23: 相邻半开成熟窗 [08:00, 12:00) 与 [12:00, 16:00) 在临界点 12:00 不重不漏。"""
        slot_morning = MaturationWindow(
            start=datetime(2026, 6, 5, 8, 0, tzinfo=TZ_CN),
            end=datetime(2026, 6, 5, 12, 0, tzinfo=TZ_CN),
            version="w23",
        )
        slot_afternoon = MaturationWindow(
            start=datetime(2026, 6, 5, 12, 0, tzinfo=TZ_CN),
            end=datetime(2026, 6, 5, 16, 0, tzinfo=TZ_CN),
            version="w23",
        )
        boundary_moment = datetime(2026, 6, 5, 12, 0, tzinfo=TZ_CN)
        self.assertFalse(slot_morning.contains(boundary_moment))
        self.assertTrue(slot_afternoon.contains(boundary_moment))
        self.assertFalse(slot_morning.overlaps(slot_afternoon))

        raw_orders = [
            make_raw_order("ORD-AM-1", area_mu="20.50", window_start="2026-06-05T08:00:00+08:00", window_end="2026-06-05T11:30:00+08:00"),
            make_raw_order("ORD-BND-2", area_mu="31.25", window_start="2026-06-05T12:00:00+08:00", window_end="2026-06-05T15:30:00+08:00"),
            make_raw_order("ORD-PM-3", area_mu="18.25", window_start="2026-06-05T15:59:59+08:00", window_end="2026-06-05T18:00:00+08:00"),
            make_raw_order("ORD-OUT-4", area_mu="12.00", window_start="2026-06-05T16:00:00+08:00", window_end="2026-06-05T19:00:00+08:00"),
        ]
        batch = self.service.ingest_records("batch-trap-23", self.dispatch_time, raw_orders)
        report = self.service.partition_orders_by_half_open_slots(
            orders=batch.valid_orders,
            slots=(("morning", slot_morning), ("afternoon", slot_afternoon)),
        )
        self.assertEqual(report.slot_counts, {"morning": 1, "afternoon": 2})
        self.assertEqual(report.slot_area_mu["morning"], Decimal("20.50"))
        self.assertEqual(report.slot_area_mu["afternoon"], Decimal("49.50"))
        self.assertEqual(report.total_assigned_count, 3)
        self.assertEqual(report.total_assigned_area_mu, Decimal("70.00"))
        self.assertEqual(report.unassigned_order_ids, ("ORD-OUT-4",))

    def test_quarantines_dirty_records_without_failing_valid_orders(self) -> None:
        inverted = make_raw_order(
            "BAD-WIN",
            window_start="2026-06-05T15:00:00+08:00",
            window_end="2026-06-05T12:00:00+08:00",
        )
        negative_area = make_raw_order("BAD-AREA", area_mu="-5.00")
        bad_machine = make_raw_order("BAD-TYPE", machine_type="helicopter")
        good_order = make_raw_order("GOOD-01", area_mu="42.10")

        result = self.service.ingest_records(
            "batch-dirty",
            self.dispatch_time,
            [inverted, negative_area, bad_machine, good_order],
        )
        self.assertEqual(result.summary.accepted_count, 1)
        self.assertEqual(result.summary.quarantined_count, 3)
        reasons = {entry.raw_order_id: entry.reason_code for entry in result.quarantined_orders}
        self.assertEqual(reasons["BAD-WIN"], "INVALID_MATURATION_WINDOW")
        self.assertEqual(reasons["BAD-AREA"], "NON_POSITIVE_METRIC")
        self.assertEqual(reasons["BAD-TYPE"], "UNKNOWN_MACHINE_TYPE")

    def test_duplicate_order_id_is_quarantined(self) -> None:
        first = make_raw_order("DUP-01", area_mu="25.00")
        second = make_raw_order("DUP-01", area_mu="30.00")
        result = self.service.ingest_records("batch-dup", self.dispatch_time, [first, second])
        self.assertEqual(result.summary.accepted_count, 1)
        self.assertEqual(result.summary.quarantined_count, 1)
        self.assertEqual(result.quarantined_orders[0].reason_code, "DUPLICATE_ORDER_ID")

    def test_rejects_window_outside_season_bounds(self) -> None:
        out_of_season = make_raw_order(
            "OUT-SEASON",
            window_start="2026-07-02T08:00:00+08:00",
            window_end="2026-07-02T12:00:00+08:00",
        )
        result = self.service.ingest_records("batch-season", self.dispatch_time, [out_of_season])
        self.assertEqual(result.summary.accepted_count, 0)
        self.assertEqual(result.quarantined_orders[0].reason_code, "INVALID_MATURATION_WINDOW")

    def test_overlapping_slots_raise_window_parse_error(self) -> None:
        slot_a = MaturationWindow(
            start=datetime(2026, 6, 5, 8, 0, tzinfo=TZ_CN),
            end=datetime(2026, 6, 5, 13, 0, tzinfo=TZ_CN),
            version="w23",
        )
        slot_b = MaturationWindow(
            start=datetime(2026, 6, 5, 12, 0, tzinfo=TZ_CN),
            end=datetime(2026, 6, 5, 16, 0, tzinfo=TZ_CN),
            version="w23",
        )
        with self.assertRaises(WindowParseError):
            self.service.partition_orders_by_half_open_slots([], (("a", slot_a), ("b", slot_b)))

    def test_csv_file_ingestion_supports_batch_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            csv_path = Path(tmp_dir) / "orders.csv"
            csv_path.write_text(
                "order_id,crew_id,crew_name,machine_type,township_id,origin_lat,origin_lon,"
                "target_lat,target_lon,cross_county,area_mu,yield_kg_per_mu,unit_fee_cny,"
                "window_start,window_end,rain_probability,prior_cancel_rate,planned_daily_hours,"
                "crew_rating,exposure_rank,historical_relevance\n"
                "CSV-01,CREW-1,东关一队,combine_harvester,dongguan,34.85,115.65,34.81,115.62,"
                "true,50.25,560.00,68.50,2026-06-05T08:00:00+08:00,2026-06-05T14:00:00+08:00,"
                "0.12,0.03,10.5,4.9,3,1\n",
                encoding="utf-8",
            )
            result = self.service.ingest_csv_file(csv_path, "batch-csv", self.dispatch_time)
            self.assertEqual(result.summary.accepted_count, 1)
            self.assertEqual(result.summary.total_area_mu, Decimal("50.25"))


if __name__ == "__main__":
    unittest.main()
