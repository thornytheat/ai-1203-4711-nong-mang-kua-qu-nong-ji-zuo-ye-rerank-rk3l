from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class RouteEstimatorConfig:
    road_detour_factor: float
    diesel_price_cny_per_l: Decimal
    toll_cny_per_km_cross_county: Decimal
    avg_speed_kmh: float
    delay_prior_weight: float
    machine_fuel_l_per_km: dict[str, float]
    machine_work_mu_per_hour: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "road_detour_factor": self.road_detour_factor,
            "diesel_price_cny_per_l": str(self.diesel_price_cny_per_l),
            "toll_cny_per_km_cross_county": str(self.toll_cny_per_km_cross_county),
            "avg_speed_kmh": self.avg_speed_kmh,
            "delay_prior_weight": self.delay_prior_weight,
        }


@dataclass(frozen=True)
class HistoricalRouteSample:
    record_id: str
    record_time: datetime
    township_id: str
    machine_type: str
    distance_km: float
    cross_county: bool
    rain_probability: float
    prior_cancel_rate: float
    planned_daily_hours: float
    actual_delay_min: float
    noshow_label: int


@dataclass(frozen=True)
class RoutePriorProfile:
    cutoff_timestamp: datetime
    fitted_sample_count: int
    excluded_future_count: int
    global_mean_delay_min: float
    global_std_delay_min: float
    global_mean_distance_km: float
    bucket_mean_delay_min: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cutoff_timestamp": self.cutoff_timestamp.isoformat(),
            "fitted_sample_count": self.fitted_sample_count,
            "excluded_future_count": self.excluded_future_count,
            "global_mean_delay_min": round(self.global_mean_delay_min, 4),
            "global_std_delay_min": round(self.global_std_delay_min, 4),
            "global_mean_distance_km": round(self.global_mean_distance_km, 4),
            "bucket_count": len(self.bucket_mean_delay_min),
        }


@dataclass(frozen=True)
class OutOfFoldDelayFeature:
    record_id: str
    fold_index: int
    oof_delay_prior_min: float
    oof_delay_zscore: float


@dataclass(frozen=True)
class RouteCostEstimate:
    order_id: str
    straight_distance_km: float
    road_distance_km: float
    fuel_liters: float
    fuel_cost_cny: Decimal
    toll_cost_cny: Decimal
    total_transfer_cost_cny: Decimal
    estimated_transit_min: float
    historical_delay_prior_min: float
    estimated_work_hours: float
    route_economy_raw_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "straight_distance_km": round(self.straight_distance_km, 3),
            "road_distance_km": round(self.road_distance_km, 3),
            "fuel_liters": round(self.fuel_liters, 3),
            "fuel_cost_cny": str(self.fuel_cost_cny),
            "toll_cost_cny": str(self.toll_cost_cny),
            "total_transfer_cost_cny": str(self.total_transfer_cost_cny),
            "estimated_transit_min": round(self.estimated_transit_min, 2),
            "historical_delay_prior_min": round(self.historical_delay_prior_min, 2),
            "estimated_work_hours": round(self.estimated_work_hours, 2),
            "route_economy_raw_score": round(self.route_economy_raw_score, 4),
        }


@dataclass(frozen=True)
class RouteEstimationBatch:
    prior_profile: RoutePriorProfile
    estimates: tuple[RouteCostEstimate, ...]
    total_transfer_cost_cny: Decimal
