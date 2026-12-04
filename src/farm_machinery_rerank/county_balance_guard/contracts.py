from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any


class QuotaConservationError(RuntimeError):
    """Raised if allocated township quotas violate conservation against total budget."""


@dataclass(frozen=True)
class TownshipQuotaDemand:
    township_id: str
    township_name: str
    weight: Decimal
    requested_slots: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "township_id": self.township_id,
            "township_name": self.township_name,
            "weight": str(self.weight),
            "requested_slots": self.requested_slots,
        }


@dataclass(frozen=True)
class TownshipQuotaAllocation:
    township_id: str
    township_name: str
    normalized_share: Decimal
    allocated_slots: int
    allocated_subsidy_mu: Decimal
    dispatched_slots: int
    dispatched_area_mu: Decimal
    slot_gap: int
    rebalance_action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "township_id": self.township_id,
            "township_name": self.township_name,
            "normalized_share": str(self.normalized_share),
            "allocated_slots": self.allocated_slots,
            "allocated_subsidy_mu": str(self.allocated_subsidy_mu),
            "dispatched_slots": self.dispatched_slots,
            "dispatched_area_mu": str(self.dispatched_area_mu),
            "slot_gap": self.slot_gap,
            "rebalance_action": self.rebalance_action,
        }


@dataclass(frozen=True)
class QuotaBalanceReport:
    total_slots_budget: int
    allocated_slots_sum: int
    total_subsidy_mu_budget: Decimal
    allocated_subsidy_mu_sum: Decimal
    conservation_verified: bool
    allocations: tuple[TownshipQuotaAllocation, ...]
    rebalance_suggestions: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_slots_budget": self.total_slots_budget,
            "allocated_slots_sum": self.allocated_slots_sum,
            "total_subsidy_mu_budget": str(self.total_subsidy_mu_budget),
            "allocated_subsidy_mu_sum": str(self.allocated_subsidy_mu_sum),
            "conservation_verified": self.conservation_verified,
            "allocations": [item.to_dict() for item in self.allocations],
            "rebalance_suggestions": list(self.rebalance_suggestions),
        }
