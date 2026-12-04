from __future__ import annotations

import unittest
from decimal import Decimal

from farm_machinery_rerank.county_balance_guard import (
    CountyBalanceGuardService,
    TownshipQuotaDemand,
    allocate_decimal_largest_remainder,
    allocate_integer_largest_remainder,
)
from farm_machinery_rerank.fleet_mix_reranker import RerankedDispatchItem


class TestCountyBalanceGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.service = CountyBalanceGuardService(subsidy_quantum=Decimal("0.01"))
        self.demands = [
            TownshipQuotaDemand("dongguan", "东关镇", Decimal("0.31"), requested_slots=5),
            TownshipQuotaDemand("liulin", "柳林乡", Decimal("0.26"), requested_slots=4),
            TownshipQuotaDemand("datun", "大屯镇", Decimal("0.24"), requested_slots=3),
            TownshipQuotaDemand("wali", "洼里乡", Decimal("0.19"), requested_slots=3),
        ]

    def test_trap_24_integer_largest_remainder_conserves_exact_total_slots(self) -> None:
        """TRAP-24: 最大余额法分摊无法整除的农机台次后，合计必须精确等于总配额。"""
        equal_three = [
            TownshipQuotaDemand("t1", "东乡", Decimal("1")),
            TownshipQuotaDemand("t2", "西乡", Decimal("1")),
            TownshipQuotaDemand("t3", "南乡", Decimal("1")),
        ]
        allocated = allocate_integer_largest_remainder(equal_three, total_units=10)
        self.assertEqual(sum(allocated.values()), 10)
        self.assertEqual(sorted(allocated.values()), [3, 3, 4])

        county_slots = allocate_integer_largest_remainder(self.demands, total_units=14)
        self.assertEqual(sum(county_slots.values()), 14)
        self.assertEqual(county_slots, {"dongguan": 4, "liulin": 4, "datun": 3, "wali": 3})

    def test_trap_24_decimal_largest_remainder_eliminates_rounding_drift(self) -> None:
        """TRAP-24: Decimal 最小刻度最大余额法分摊补贴亩数，彻底消除逐项四舍五入尾差。"""
        equal_three = [
            TownshipQuotaDemand("t1", "一镇", Decimal("1")),
            TownshipQuotaDemand("t2", "二镇", Decimal("1")),
            TownshipQuotaDemand("t3", "三镇", Decimal("1")),
        ]
        subsidies = allocate_decimal_largest_remainder(
            equal_three, total_amount=Decimal("100.00"), quantum=Decimal("0.01")
        )
        self.assertEqual(sum(subsidies.values(), Decimal("0.00")), Decimal("100.00"))
        self.assertEqual(
            sorted(subsidies.values()),
            [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")],
        )

    def test_audit_dispatch_balance_reports_conservation_and_gap_suggestions(self) -> None:
        dispatched = [
            RerankedDispatchItem(1, "O1", "C1", "队1", "combine_harvester", "dongguan", "80.00", 0.9, 0.8, False, 0.1, "100.00"),
            RerankedDispatchItem(2, "O2", "C2", "队2", "grain_dryer", "dongguan", "70.00", 0.85, 0.75, False, 0.1, "80.00"),
            RerankedDispatchItem(3, "O3", "C3", "队3", "grain_hauler", "liulin", "65.00", 0.8, 0.7, False, 0.12, "90.00"),
        ]
        report = self.service.audit_dispatch_balance(
            reranked_items=dispatched,
            demands=self.demands,
            total_slots_budget=14,
            total_subsidy_mu_budget=Decimal("1200.00"),
        )
        self.assertTrue(report.conservation_verified)
        self.assertEqual(report.allocated_slots_sum, 14)
        self.assertEqual(report.allocated_subsidy_mu_sum, Decimal("1200.00"))
        self.assertGreaterEqual(len(report.rebalance_suggestions), 1)
        alloc_map = {item.township_id: item for item in report.allocations}
        self.assertEqual(alloc_map["dongguan"].dispatched_slots, 2)
        self.assertEqual(alloc_map["dongguan"].dispatched_area_mu, Decimal("150.00"))

    def test_zero_budget_allocates_all_zeros_cleanly(self) -> None:
        slots = allocate_integer_largest_remainder(self.demands, total_units=0)
        self.assertEqual(sum(slots.values()), 0)
        subsidies = allocate_decimal_largest_remainder(
            self.demands, total_amount=Decimal("0.00"), quantum=Decimal("0.01")
        )
        self.assertEqual(sum(subsidies.values(), Decimal("0.00")), Decimal("0.00"))

    def test_negative_weight_or_budget_raises_value_error(self) -> None:
        bad_demands = [TownshipQuotaDemand("x", "异常乡", Decimal("-0.5"))]
        with self.assertRaises(ValueError):
            allocate_integer_largest_remainder(bad_demands, total_units=5)
        with self.assertRaises(ValueError):
            allocate_integer_largest_remainder(self.demands, total_units=-1)

    def test_deterministic_tie_breaking_by_township_id(self) -> None:
        tied = [
            TownshipQuotaDemand("z_town", "Z镇", Decimal("1")),
            TownshipQuotaDemand("a_town", "A镇", Decimal("1")),
        ]
        result_1 = allocate_integer_largest_remainder(tied, total_units=3)
        result_2 = allocate_integer_largest_remainder(list(reversed(tied)), total_units=3)
        self.assertEqual(result_1, result_2)
        self.assertEqual(result_1["a_town"], 2)
        self.assertEqual(result_1["z_town"], 1)


if __name__ == "__main__":
    unittest.main()
