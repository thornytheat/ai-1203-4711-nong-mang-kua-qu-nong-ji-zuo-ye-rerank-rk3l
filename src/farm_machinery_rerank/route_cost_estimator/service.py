from __future__ import annotations

import csv
import math
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Sequence

from farm_machinery_rerank.harvest_task_intake.contracts import (
    CURRENCY_QUANTUM,
    HarvestOrderRecord,
)
from farm_machinery_rerank.route_cost_estimator.contracts import (
    HistoricalRouteSample,
    OutOfFoldDelayFeature,
    RouteCostEstimate,
    RouteEstimationBatch,
    RouteEstimatorConfig,
    RoutePriorProfile,
)

EARTH_RADIUS_KM = 6371.0088


def haversine_distance_km(
    origin_lat: float,
    origin_lon: float,
    target_lat: float,
    target_lon: float,
) -> float:
    lat1_rad = math.radians(origin_lat)
    lat2_rad = math.radians(target_lat)
    delta_lat = math.radians(target_lat - origin_lat)
    delta_lon = math.radians(target_lon - origin_lon)
    sin_lat = math.sin(delta_lat / 2.0)
    sin_lon = math.sin(delta_lon / 2.0)
    chord = sin_lat * sin_lat + math.cos(lat1_rad) * math.cos(lat2_rad) * sin_lon * sin_lon
    central_angle = 2.0 * math.atan2(math.sqrt(chord), math.sqrt(max(0.0, 1.0 - chord)))
    return EARTH_RADIUS_KM * central_angle


def load_historical_route_samples(csv_path: Path | str) -> list[HistoricalRouteSample]:
    path = Path(csv_path)
    samples: list[HistoricalRouteSample] = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            raw_ts = row["record_time"].strip()
            normalized_ts = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
            record_time = datetime.fromisoformat(normalized_ts)
            if record_time.tzinfo is None:
                raise ValueError(f"historical sample {row['record_id']} missing timezone")
            samples.append(
                HistoricalRouteSample(
                    record_id=row["record_id"].strip(),
                    record_time=record_time,
                    township_id=row["township_id"].strip(),
                    machine_type=row["machine_type"].strip(),
                    distance_km=float(row["distance_km"]),
                    cross_county=row["cross_county"].strip().lower() in {"1", "true", "yes"},
                    rain_probability=float(row["rain_probability"]),
                    prior_cancel_rate=float(row["prior_cancel_rate"]),
                    planned_daily_hours=float(row["planned_daily_hours"]),
                    actual_delay_min=float(row["actual_delay_min"]),
                    noshow_label=int(row["noshow_label"]),
                )
            )
    return samples


class RouteCostEstimatorService:
    """Estimates machinery transfer cost and strictly leak-free historical delay priors."""

    def __init__(self, config: RouteEstimatorConfig) -> None:
        if config.road_detour_factor <= 0.0 or config.avg_speed_kmh <= 0.0:
            raise ValueError("road_detour_factor and avg_speed_kmh must be positive")
        self._config = config

    def fit_historical_priors(
        self,
        samples: Sequence[HistoricalRouteSample],
        cutoff_timestamp: datetime,
        smoothing_strength: float = 2.0,
    ) -> RoutePriorProfile:
        """Fits delay and distance priors strictly from samples with record_time < cutoff_timestamp."""
        if cutoff_timestamp.tzinfo is None:
            raise ValueError("cutoff_timestamp must include timezone information")

        historical_only = [
            item for item in samples if item.record_time < cutoff_timestamp
        ]
        excluded_future_count = len(samples) - len(historical_only)
        if not historical_only:
            return RoutePriorProfile(
                cutoff_timestamp=cutoff_timestamp,
                fitted_sample_count=0,
                excluded_future_count=excluded_future_count,
                global_mean_delay_min=15.0,
                global_std_delay_min=8.0,
                global_mean_distance_km=25.0,
                bucket_mean_delay_min={},
            )

        delays = [item.actual_delay_min for item in historical_only]
        distances = [item.distance_km for item in historical_only]
        global_mean_delay = sum(delays) / len(delays)
        global_mean_distance = sum(distances) / len(distances)
        variance = sum((val - global_mean_delay) ** 2 for val in delays) / len(delays)
        global_std_delay = math.sqrt(variance) if variance > 1e-9 else 1.0

        grouped_delays: dict[str, list[float]] = {}
        for item in historical_only:
            bucket_key = f"{item.township_id}:{item.machine_type}"
            grouped_delays.setdefault(bucket_key, []).append(item.actual_delay_min)

        bucket_means: dict[str, float] = {}
        for bucket_key, bucket_values in grouped_delays.items():
            count = len(bucket_values)
            smoothed = (sum(bucket_values) + smoothing_strength * global_mean_delay) / (
                count + smoothing_strength
            )
            bucket_means[bucket_key] = round(smoothed, 4)

        return RoutePriorProfile(
            cutoff_timestamp=cutoff_timestamp,
            fitted_sample_count=len(historical_only),
            excluded_future_count=excluded_future_count,
            global_mean_delay_min=round(global_mean_delay, 4),
            global_std_delay_min=round(global_std_delay, 4),
            global_mean_distance_km=round(global_mean_distance, 4),
            bucket_mean_delay_min=bucket_means,
        )

    def compute_oof_delay_features(
        self,
        samples: Sequence[HistoricalRouteSample],
        cutoff_timestamp: datetime,
        num_folds: int = 3,
        smoothing_strength: float = 2.0,
    ) -> list[OutOfFoldDelayFeature]:
        """Computes leakage-free Out-of-Fold target encoding strictly within historical records."""
        if num_folds < 2:
            raise ValueError("num_folds must be at least 2")
        eligible = sorted(
            (item for item in samples if item.record_time < cutoff_timestamp),
            key=lambda entry: (entry.record_time, entry.record_id),
        )
        if not eligible:
            return []

        features: list[OutOfFoldDelayFeature] = []
        for sample_index, sample in enumerate(eligible):
            fold_index = sample_index % num_folds
            train_fold = [
                other
                for other_index, other in enumerate(eligible)
                if other_index % num_folds != fold_index
            ]
            if not train_fold:
                train_fold = [other for other in eligible if other.record_id != sample.record_id]
            fold_delays = [item.actual_delay_min for item in train_fold]
            fold_mean = sum(fold_delays) / len(fold_delays) if fold_delays else 15.0
            fold_var = (
                sum((val - fold_mean) ** 2 for val in fold_delays) / len(fold_delays)
                if fold_delays
                else 64.0
            )
            fold_std = math.sqrt(fold_var) if fold_var > 1e-9 else 1.0
            bucket_key = f"{sample.township_id}:{sample.machine_type}"
            bucket_vals = [
                item.actual_delay_min
                for item in train_fold
                if f"{item.township_id}:{item.machine_type}" == bucket_key
            ]
            oof_prior = (sum(bucket_vals) + smoothing_strength * fold_mean) / (
                len(bucket_vals) + smoothing_strength
            )
            oof_zscore = (oof_prior - fold_mean) / fold_std
            features.append(
                OutOfFoldDelayFeature(
                    record_id=sample.record_id,
                    fold_index=fold_index,
                    oof_delay_prior_min=round(oof_prior, 4),
                    oof_delay_zscore=round(oof_zscore, 4),
                )
            )
        return features

    def estimate_order_route(
        self,
        order: HarvestOrderRecord,
        prior_profile: RoutePriorProfile,
    ) -> RouteCostEstimate:
        straight_km = haversine_distance_km(
            order.origin_lat,
            order.origin_lon,
            order.target_lat,
            order.target_lon,
        )
        road_km = straight_km * self._config.road_detour_factor
        fuel_per_km = self._config.machine_fuel_l_per_km.get(order.machine_type, 0.35)
        fuel_liters = road_km * fuel_per_km
        fuel_decimal = Decimal(f"{fuel_liters:.6f}")
        fuel_cost = (fuel_decimal * self._config.diesel_price_cny_per_l).quantize(
            CURRENCY_QUANTUM, rounding=ROUND_HALF_UP
        )
        toll_cost = Decimal("0.00")
        if order.cross_county:
            road_decimal = Decimal(f"{road_km:.6f}")
            toll_cost = (road_decimal * self._config.toll_cny_per_km_cross_county).quantize(
                CURRENCY_QUANTUM, rounding=ROUND_HALF_UP
            )
        total_transfer_cost = (fuel_cost + toll_cost).quantize(
            CURRENCY_QUANTUM, rounding=ROUND_HALF_UP
        )

        bucket_key = f"{order.township_id}:{order.machine_type}"
        delay_prior = prior_profile.bucket_mean_delay_min.get(
            bucket_key, prior_profile.global_mean_delay_min
        )
        base_transit_min = (road_km / self._config.avg_speed_kmh) * 60.0
        estimated_transit_min = base_transit_min + self._config.delay_prior_weight * delay_prior

        work_rate = self._config.machine_work_mu_per_hour.get(order.machine_type, 16.0)
        estimated_work_hours = float(order.area_mu) / work_rate

        revenue_float = float(order.estimated_fee_cny)
        cost_float = float(total_transfer_cost)
        net_margin_ratio = (revenue_float - cost_float) / max(revenue_float, 1.0)
        transit_penalty = estimated_transit_min / 240.0
        route_economy_raw_score = 100.0 * net_margin_ratio - 18.0 * transit_penalty

        return RouteCostEstimate(
            order_id=order.order_id,
            straight_distance_km=round(straight_km, 4),
            road_distance_km=round(road_km, 4),
            fuel_liters=round(fuel_liters, 4),
            fuel_cost_cny=fuel_cost,
            toll_cost_cny=toll_cost,
            total_transfer_cost_cny=total_transfer_cost,
            estimated_transit_min=round(estimated_transit_min, 3),
            historical_delay_prior_min=round(delay_prior, 3),
            estimated_work_hours=round(estimated_work_hours, 3),
            route_economy_raw_score=round(route_economy_raw_score, 4),
        )

    def estimate_batch(
        self,
        orders: Sequence[HarvestOrderRecord],
        historical_samples: Sequence[HistoricalRouteSample],
        cutoff_timestamp: datetime,
    ) -> RouteEstimationBatch:
        prior_profile = self.fit_historical_priors(
            samples=historical_samples,
            cutoff_timestamp=cutoff_timestamp,
        )
        estimates: list[RouteCostEstimate] = []
        total_cost = Decimal("0.00")
        for order in orders:
            estimate = self.estimate_order_route(order=order, prior_profile=prior_profile)
            estimates.append(estimate)
            total_cost = (total_cost + estimate.total_transfer_cost_cny).quantize(
                CURRENCY_QUANTUM, rounding=ROUND_HALF_UP
            )
        return RouteEstimationBatch(
            prior_profile=prior_profile,
            estimates=tuple(estimates),
            total_transfer_cost_cny=total_cost,
        )
