from __future__ import annotations

from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Sequence

from farm_machinery_rerank.county_balance_guard.contracts import (
    QuotaBalanceReport,
    QuotaConservationError,
    TownshipQuotaAllocation,
    TownshipQuotaDemand,
)
from farm_machinery_rerank.fleet_mix_reranker.contracts import RerankedDispatchItem
from farm_machinery_rerank.harvest_task_intake.contracts import AREA_QUANTUM


def allocate_integer_largest_remainder(
    demands: Sequence[TownshipQuotaDemand],
    total_units: int,
) -> dict[str, int]:
    """Allocates integer units using the Hamilton largest-remainder method with exact conservation."""
    if total_units < 0:
        raise ValueError("total_units must be non-negative")
    if not demands:
        if total_units != 0:
            raise ValueError("cannot allocate positive units to an empty township list")
        return {}

    weight_sum = sum((item.weight for item in demands), Decimal("0"))
    if weight_sum <= Decimal("0"):
        raise ValueError("sum of township weights must be strictly positive")

    floors: dict[str, int] = {}
    remainders: list[tuple[Decimal, str]] = []
    for item in demands:
        if item.weight < Decimal("0"):
            raise ValueError(f"negative weight for township {item.township_id}")
        exact_share = (Decimal(total_units) * item.weight) / weight_sum
        floor_val = int(exact_share.to_integral_value(rounding=ROUND_DOWN))
        remainder = exact_share - Decimal(floor_val)
        floors[item.township_id] = floor_val
        remainders.append((remainder, item.township_id))

    allocated_sum = sum(floors.values())
    leftover = total_units - allocated_sum
    remainders.sort(key=lambda pair: (-pair[0], pair[1]))

    for idx in range(leftover):
        target_township = remainders[idx][1]
        floors[target_township] += 1

    final_sum = sum(floors.values())
    if final_sum != total_units:
        raise QuotaConservationError(
            f"integer quota conservation failed: sum={final_sum} != budget={total_units}"
        )
    return floors


def allocate_decimal_largest_remainder(
    demands: Sequence[TownshipQuotaDemand],
    total_amount: Decimal,
    quantum: Decimal = AREA_QUANTUM,
) -> dict[str, Decimal]:
    """Allocates Decimal budget quantized to minimum quantum with guaranteed exact sum conservation."""
    if quantum <= Decimal("0"):
        raise ValueError("quantum must be strictly positive")
    quantized_total = total_amount.quantize(quantum, rounding=ROUND_HALF_UP)
    if quantized_total < Decimal("0"):
        raise ValueError("total_amount must be non-negative")
    if not demands:
        if quantized_total != Decimal("0"):
            raise ValueError("cannot allocate positive budget to an empty township list")
        return {}

    scaled_units_decimal = quantized_total / quantum
    scaled_units = int(scaled_units_decimal.to_integral_value(rounding=ROUND_HALF_UP))
    if Decimal(scaled_units) * quantum != quantized_total:
        raise ValueError("total_amount is not an exact multiple of quantum")

    integer_allocations = allocate_integer_largest_remainder(
        demands=demands,
        total_units=scaled_units,
    )
    decimal_allocations: dict[str, Decimal] = {}
    for township_id, unit_count in integer_allocations.items():
        decimal_allocations[township_id] = (Decimal(unit_count) * quantum).quantize(
            quantum, rounding=ROUND_HALF_UP
        )

    allocated_total = sum(decimal_allocations.values(), Decimal("0")).quantize(
        quantum, rounding=ROUND_HALF_UP
    )
    if allocated_total != quantized_total:
        raise QuotaConservationError(
            f"decimal quota conservation failed: sum={allocated_total} != budget={quantized_total}"
        )
    return decimal_allocations


class CountyBalanceGuardService:
    """Computes conserved county-to-township quotas and audits actual dispatched workload balance."""

    def __init__(self, subsidy_quantum: Decimal = AREA_QUANTUM) -> None:
        if subsidy_quantum <= Decimal("0"):
            raise ValueError("subsidy_quantum must be strictly positive")
        self._subsidy_quantum = subsidy_quantum

    def build_demands_from_catalog(
        self,
        township_catalog: dict[str, dict[str, str | float]],
    ) -> list[TownshipQuotaDemand]:
        demands: list[TownshipQuotaDemand] = []
        for township_id in sorted(township_catalog.keys()):
            entry = township_catalog[township_id]
            demands.append(
                TownshipQuotaDemand(
                    township_id=township_id,
                    township_name=str(entry.get("name", township_id)),
                    weight=Decimal(str(entry.get("urgency_weight", "1.0"))),
                    requested_slots=int(entry.get("requested_slots", 0)),
                )
            )
        return demands

    def audit_dispatch_balance(
        self,
        reranked_items: Sequence[RerankedDispatchItem],
        demands: Sequence[TownshipQuotaDemand],
        total_slots_budget: int,
        total_subsidy_mu_budget: Decimal,
    ) -> QuotaBalanceReport:
        slot_targets = allocate_integer_largest_remainder(
            demands=demands,
            total_units=total_slots_budget,
        )
        subsidy_targets = allocate_decimal_largest_remainder(
            demands=demands,
            total_amount=total_subsidy_mu_budget,
            quantum=self._subsidy_quantum,
        )

        dispatched_slots_map: dict[str, int] = {}
        dispatched_area_map: dict[str, Decimal] = {}
        for item in reranked_items:
            dispatched_slots_map[item.township_id] = dispatched_slots_map.get(item.township_id, 0) + 1
            prev_area = dispatched_area_map.get(item.township_id, Decimal("0.00"))
            dispatched_area_map[item.township_id] = (
                prev_area + Decimal(item.area_mu_str)
            ).quantize(AREA_QUANTUM, rounding=ROUND_HALF_UP)

        weight_sum = sum((item.weight for item in demands), Decimal("0"))
        allocations: list[TownshipQuotaAllocation] = []
        suggestions: list[str] = []

        for demand in demands:
            tid = demand.township_id
            norm_share = (demand.weight / weight_sum).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
            target_slots = slot_targets[tid]
            target_subsidy = subsidy_targets[tid]
            actual_slots = dispatched_slots_map.get(tid, 0)
            actual_area = dispatched_area_map.get(tid, Decimal("0.00"))
            slot_gap = target_slots - actual_slots
            if slot_gap > 0:
                action = f"supplement_{slot_gap}_slots"
                suggestions.append(
                    f"{demand.township_name}({tid}) 尚缺 {slot_gap} 台次，建议从备选池补派"
                )
            elif slot_gap < 0:
                action = f"overflow_{abs(slot_gap)}_slots"
                suggestions.append(
                    f"{demand.township_name}({tid}) 超额 {abs(slot_gap)} 台次，可向紧缺乡镇调剂"
                )
            else:
                action = "balanced"

            allocations.append(
                TownshipQuotaAllocation(
                    township_id=tid,
                    township_name=demand.township_name,
                    normalized_share=norm_share,
                    allocated_slots=target_slots,
                    allocated_subsidy_mu=target_subsidy,
                    dispatched_slots=actual_slots,
                    dispatched_area_mu=actual_area,
                    slot_gap=slot_gap,
                    rebalance_action=action,
                )
            )

        slots_sum = sum(item.allocated_slots for item in allocations)
        subsidy_sum = sum(
            (item.allocated_subsidy_mu for item in allocations), Decimal("0.00")
        ).quantize(self._subsidy_quantum, rounding=ROUND_HALF_UP)
        expected_subsidy = total_subsidy_mu_budget.quantize(
            self._subsidy_quantum, rounding=ROUND_HALF_UP
        )
        conserved = slots_sum == total_slots_budget and subsidy_sum == expected_subsidy
        if not conserved:
            raise QuotaConservationError(
                f"balance report conservation violated: slots={slots_sum}/{total_slots_budget}, "
                f"subsidy={subsidy_sum}/{expected_subsidy}"
            )

        return QuotaBalanceReport(
            total_slots_budget=total_slots_budget,
            allocated_slots_sum=slots_sum,
            total_subsidy_mu_budget=expected_subsidy,
            allocated_subsidy_mu_sum=subsidy_sum,
            conservation_verified=conserved,
            allocations=tuple(allocations),
            rebalance_suggestions=tuple(suggestions),
        )
