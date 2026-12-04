from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

AREA_QUANTUM = Decimal("0.01")
CURRENCY_QUANTUM = Decimal("0.01")
YIELD_QUANTUM = Decimal("0.01")


class WindowParseError(ValueError):
    """Raised when a half-open maturation window cannot be parsed or validated."""


@dataclass(frozen=True)
class MaturationWindow:
    """Half-open crop maturation window [start, end)."""

    start: datetime
    end: datetime
    version: str

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise WindowParseError("maturation window timestamps must include timezone offset")
        if self.end <= self.start:
            raise WindowParseError("maturation window end must be strictly later than start")

    @property
    def duration_hours(self) -> float:
        seconds = (self.end - self.start).total_seconds()
        return round(seconds / 3600.0, 4)

    def contains(self, moment: datetime) -> bool:
        return self.start <= moment < self.end

    def overlaps(self, other: MaturationWindow) -> bool:
        return self.start < other.end and other.start < self.end

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "version": self.version,
            "duration_hours": self.duration_hours,
        }


@dataclass(frozen=True)
class HarvestOrderRecord:
    order_id: str
    crew_id: str
    crew_name: str
    machine_type: str
    township_id: str
    origin_lat: float
    origin_lon: float
    target_lat: float
    target_lon: float
    cross_county: bool
    area_mu: Decimal
    yield_kg_per_mu: Decimal
    unit_fee_cny: Decimal
    estimated_yield_kg: Decimal
    estimated_fee_cny: Decimal
    window: MaturationWindow
    rain_probability: float
    prior_cancel_rate: float
    planned_daily_hours: float
    crew_rating: float
    exposure_rank: int
    historical_relevance: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "crew_id": self.crew_id,
            "crew_name": self.crew_name,
            "machine_type": self.machine_type,
            "township_id": self.township_id,
            "origin_lat": self.origin_lat,
            "origin_lon": self.origin_lon,
            "target_lat": self.target_lat,
            "target_lon": self.target_lon,
            "cross_county": self.cross_county,
            "area_mu": str(self.area_mu),
            "yield_kg_per_mu": str(self.yield_kg_per_mu),
            "unit_fee_cny": str(self.unit_fee_cny),
            "estimated_yield_kg": str(self.estimated_yield_kg),
            "estimated_fee_cny": str(self.estimated_fee_cny),
            "window": self.window.to_dict(),
            "rain_probability": self.rain_probability,
            "prior_cancel_rate": self.prior_cancel_rate,
            "planned_daily_hours": self.planned_daily_hours,
            "crew_rating": self.crew_rating,
            "exposure_rank": self.exposure_rank,
            "historical_relevance": self.historical_relevance,
        }


@dataclass(frozen=True)
class QuarantinedOrder:
    raw_order_id: str
    reason_code: str
    detail: str
    raw_payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_order_id": self.raw_order_id,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class IntakeSummary:
    batch_id: str
    window_version: str
    total_received: int
    accepted_count: int
    quarantined_count: int
    total_area_mu: Decimal
    total_estimated_yield_kg: Decimal
    total_estimated_fee_cny: Decimal
    machine_type_counts: dict[str, int]
    township_area_mu: dict[str, Decimal]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "window_version": self.window_version,
            "total_received": self.total_received,
            "accepted_count": self.accepted_count,
            "quarantined_count": self.quarantined_count,
            "total_area_mu": str(self.total_area_mu),
            "total_estimated_yield_kg": str(self.total_estimated_yield_kg),
            "total_estimated_fee_cny": str(self.total_estimated_fee_cny),
            "machine_type_counts": dict(self.machine_type_counts),
            "township_area_mu": {
                township: str(area) for township, area in self.township_area_mu.items()
            },
        }


@dataclass(frozen=True)
class SlotAllocationReport:
    slot_counts: dict[str, int]
    slot_area_mu: dict[str, Decimal]
    unassigned_order_ids: tuple[str, ...]
    total_assigned_count: int
    total_assigned_area_mu: Decimal


@dataclass(frozen=True)
class IntakeBatchResult:
    batch_id: str
    dispatch_time: datetime
    window_version: str
    valid_orders: tuple[HarvestOrderRecord, ...]
    quarantined_orders: tuple[QuarantinedOrder, ...]
    summary: IntakeSummary
