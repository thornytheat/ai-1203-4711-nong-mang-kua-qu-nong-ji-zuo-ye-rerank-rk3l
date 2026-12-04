from __future__ import annotations

import csv
import json
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable, Sequence

from farm_machinery_rerank.harvest_task_intake.contracts import (
    AREA_QUANTUM,
    CURRENCY_QUANTUM,
    YIELD_QUANTUM,
    HarvestOrderRecord,
    IntakeBatchResult,
    IntakeSummary,
    MaturationWindow,
    QuarantinedOrder,
    SlotAllocationReport,
    WindowParseError,
)

REQUIRED_FIELDS = (
    "order_id",
    "crew_id",
    "crew_name",
    "machine_type",
    "township_id",
    "origin_lat",
    "origin_lon",
    "target_lat",
    "target_lon",
    "area_mu",
    "yield_kg_per_mu",
    "unit_fee_cny",
    "window_start",
    "window_end",
)


def quantize_decimal(raw_value: Any, quantum: Decimal = AREA_QUANTUM) -> Decimal:
    if isinstance(raw_value, bool):
        raise InvalidOperation("boolean cannot be parsed as Decimal")
    text = str(raw_value).strip()
    if not text:
        raise InvalidOperation("empty decimal text")
    parsed = Decimal(text)
    if not parsed.is_finite():
        raise InvalidOperation("non-finite decimal value")
    return parsed.quantize(quantum, rounding=ROUND_HALF_UP)


def parse_iso_timestamp(raw_value: Any) -> datetime:
    if isinstance(raw_value, datetime):
        parsed = raw_value
    else:
        text = str(raw_value or "").strip()
        if not text:
            raise WindowParseError("empty timestamp")
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise WindowParseError(f"invalid ISO timestamp: {text}") from exc
    if parsed.tzinfo is None:
        raise WindowParseError("timestamp missing timezone offset")
    return parsed


def parse_bool_flag(raw_value: Any) -> bool:
    if isinstance(raw_value, bool):
        return raw_value
    normalized = str(raw_value).strip().lower()
    if normalized in {"1", "true", "yes", "y"}:
        return True
    if normalized in {"0", "false", "no", "n", ""}:
        return False
    raise ValueError(f"invalid boolean value: {raw_value}")


class HarvestTaskIntakeService:
    """Validates cross-region harvest candidates with half-open windows and exact Decimal totals."""

    def __init__(
        self,
        allowed_machine_types: Iterable[str],
        allowed_townships: Iterable[str],
        window_version: str,
        earliest_bound: datetime | None = None,
        latest_bound: datetime | None = None,
    ) -> None:
        self._allowed_machine_types = frozenset(allowed_machine_types)
        self._allowed_townships = frozenset(allowed_townships)
        self._window_version = window_version
        self._earliest_bound = earliest_bound
        self._latest_bound = latest_bound

    @property
    def window_version(self) -> str:
        return self._window_version

    def parse_window(
        self,
        raw_start: Any,
        raw_end: Any,
        window_version: str | None = None,
    ) -> MaturationWindow:
        start_dt = parse_iso_timestamp(raw_start)
        end_dt = parse_iso_timestamp(raw_end)
        version = window_version or self._window_version
        window = MaturationWindow(start=start_dt, end=end_dt, version=version)
        if self._earliest_bound is not None and window.start < self._earliest_bound:
            raise WindowParseError("window start precedes active harvest season bound")
        if self._latest_bound is not None and window.end > self._latest_bound:
            raise WindowParseError("window end exceeds active harvest season bound")
        return window

    def ingest_payload(self, payload: dict[str, Any]) -> IntakeBatchResult:
        batch_id = str(payload.get("batch_id") or "batch-unnamed").strip()
        raw_dispatch_time = payload.get("dispatch_time")
        dispatch_time = (
            parse_iso_timestamp(raw_dispatch_time)
            if raw_dispatch_time
            else parse_iso_timestamp("2026-06-05T07:30:00+08:00")
        )
        window_version = str(payload.get("window_version") or self._window_version).strip()
        raw_candidates = payload.get("candidates")
        if not isinstance(raw_candidates, list):
            raw_candidates = []
        return self.ingest_records(
            batch_id=batch_id,
            dispatch_time=dispatch_time,
            raw_records=raw_candidates,
            window_version=window_version,
        )

    def ingest_json_file(self, file_path: Path | str) -> IntakeBatchResult:
        path = Path(file_path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        return self.ingest_payload(payload)

    def ingest_csv_file(
        self,
        file_path: Path | str,
        batch_id: str,
        dispatch_time: datetime,
        window_version: str | None = None,
    ) -> IntakeBatchResult:
        path = Path(file_path)
        with path.open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        return self.ingest_records(
            batch_id=batch_id,
            dispatch_time=dispatch_time,
            raw_records=rows,
            window_version=window_version or self._window_version,
        )

    def ingest_records(
        self,
        batch_id: str,
        dispatch_time: datetime,
        raw_records: Sequence[dict[str, Any]],
        window_version: str | None = None,
    ) -> IntakeBatchResult:
        active_version = window_version or self._window_version
        valid_orders: list[HarvestOrderRecord] = []
        quarantined_orders: list[QuarantinedOrder] = []
        seen_order_ids: set[str] = set()

        total_area_mu = Decimal("0.00")
        total_yield_kg = Decimal("0.00")
        total_fee_cny = Decimal("0.00")
        machine_type_counts: dict[str, int] = {}
        township_area_mu: dict[str, Decimal] = {}

        for row_index, raw_item in enumerate(raw_records):
            if not isinstance(raw_item, dict):
                quarantined_orders.append(
                    QuarantinedOrder(
                        raw_order_id=f"ROW-{row_index + 1}",
                        reason_code="MALFORMED_RECORD",
                        detail="candidate entry must be a mapping object",
                        raw_payload={},
                    )
                )
                continue
            raw_order_id = str(raw_item.get("order_id") or f"ROW-{row_index + 1}").strip()
            if raw_order_id in seen_order_ids:
                quarantined_orders.append(
                    QuarantinedOrder(
                        raw_order_id=raw_order_id,
                        reason_code="DUPLICATE_ORDER_ID",
                        detail=f"duplicate order_id encountered: {raw_order_id}",
                        raw_payload=dict(raw_item),
                    )
                )
                continue

            parsed_record, quarantine_entry = self._parse_single_record(
                raw_item=raw_item,
                raw_order_id=raw_order_id,
                active_version=active_version,
            )
            if quarantine_entry is not None:
                quarantined_orders.append(quarantine_entry)
                continue

            assert parsed_record is not None
            seen_order_ids.add(parsed_record.order_id)
            valid_orders.append(parsed_record)
            total_area_mu = (total_area_mu + parsed_record.area_mu).quantize(
                AREA_QUANTUM, rounding=ROUND_HALF_UP
            )
            total_yield_kg = (total_yield_kg + parsed_record.estimated_yield_kg).quantize(
                YIELD_QUANTUM, rounding=ROUND_HALF_UP
            )
            total_fee_cny = (total_fee_cny + parsed_record.estimated_fee_cny).quantize(
                CURRENCY_QUANTUM, rounding=ROUND_HALF_UP
            )
            machine_type_counts[parsed_record.machine_type] = (
                machine_type_counts.get(parsed_record.machine_type, 0) + 1
            )
            prev_township_area = township_area_mu.get(parsed_record.township_id, Decimal("0.00"))
            township_area_mu[parsed_record.township_id] = (
                prev_township_area + parsed_record.area_mu
            ).quantize(AREA_QUANTUM, rounding=ROUND_HALF_UP)

        summary = IntakeSummary(
            batch_id=batch_id,
            window_version=active_version,
            total_received=len(raw_records),
            accepted_count=len(valid_orders),
            quarantined_count=len(quarantined_orders),
            total_area_mu=total_area_mu,
            total_estimated_yield_kg=total_yield_kg,
            total_estimated_fee_cny=total_fee_cny,
            machine_type_counts=machine_type_counts,
            township_area_mu=township_area_mu,
        )
        return IntakeBatchResult(
            batch_id=batch_id,
            dispatch_time=dispatch_time,
            window_version=active_version,
            valid_orders=tuple(valid_orders),
            quarantined_orders=tuple(quarantined_orders),
            summary=summary,
        )

    def _parse_single_record(
        self,
        raw_item: dict[str, Any],
        raw_order_id: str,
        active_version: str,
    ) -> tuple[HarvestOrderRecord | None, QuarantinedOrder | None]:
        missing_fields = [
            field_name
            for field_name in REQUIRED_FIELDS
            if raw_item.get(field_name) is None or str(raw_item.get(field_name)).strip() == ""
        ]
        if missing_fields:
            return None, QuarantinedOrder(
                raw_order_id=raw_order_id,
                reason_code="MISSING_REQUIRED_FIELD",
                detail=f"missing fields: {', '.join(missing_fields)}",
                raw_payload=dict(raw_item),
            )

        machine_type = str(raw_item["machine_type"]).strip()
        if self._allowed_machine_types and machine_type not in self._allowed_machine_types:
            return None, QuarantinedOrder(
                raw_order_id=raw_order_id,
                reason_code="UNKNOWN_MACHINE_TYPE",
                detail=f"unsupported machine_type: {machine_type}",
                raw_payload=dict(raw_item),
            )

        township_id = str(raw_item["township_id"]).strip()
        if self._allowed_townships and township_id not in self._allowed_townships:
            return None, QuarantinedOrder(
                raw_order_id=raw_order_id,
                reason_code="UNKNOWN_TOWNSHIP",
                detail=f"unsupported township_id: {township_id}",
                raw_payload=dict(raw_item),
            )

        try:
            window = self.parse_window(
                raw_item["window_start"],
                raw_item["window_end"],
                window_version=active_version,
            )
        except WindowParseError as exc:
            return None, QuarantinedOrder(
                raw_order_id=raw_order_id,
                reason_code="INVALID_MATURATION_WINDOW",
                detail=str(exc),
                raw_payload=dict(raw_item),
            )

        try:
            area_mu = quantize_decimal(raw_item["area_mu"], AREA_QUANTUM)
            yield_kg_per_mu = quantize_decimal(raw_item["yield_kg_per_mu"], YIELD_QUANTUM)
            unit_fee_cny = quantize_decimal(raw_item["unit_fee_cny"], CURRENCY_QUANTUM)
        except InvalidOperation as exc:
            return None, QuarantinedOrder(
                raw_order_id=raw_order_id,
                reason_code="INVALID_DECIMAL_METRIC",
                detail=str(exc),
                raw_payload=dict(raw_item),
            )

        if area_mu <= Decimal("0.00") or yield_kg_per_mu <= Decimal("0.00") or unit_fee_cny < Decimal("0.00"):
            return None, QuarantinedOrder(
                raw_order_id=raw_order_id,
                reason_code="NON_POSITIVE_METRIC",
                detail="area_mu and yield_kg_per_mu must be positive; unit_fee_cny must be non-negative",
                raw_payload=dict(raw_item),
            )

        try:
            origin_lat = float(raw_item["origin_lat"])
            origin_lon = float(raw_item["origin_lon"])
            target_lat = float(raw_item["target_lat"])
            target_lon = float(raw_item["target_lon"])
            rain_probability = float(raw_item.get("rain_probability", 0.15))
            prior_cancel_rate = float(raw_item.get("prior_cancel_rate", 0.05))
            planned_daily_hours = float(raw_item.get("planned_daily_hours", 10.0))
            crew_rating = float(raw_item.get("crew_rating", 4.5))
            exposure_rank = int(raw_item.get("exposure_rank", 1))
            cross_county = parse_bool_flag(raw_item.get("cross_county", False))
            raw_rel = raw_item.get("historical_relevance")
            historical_relevance = None if raw_rel in (None, "") else int(raw_rel)
        except (TypeError, ValueError) as exc:
            return None, QuarantinedOrder(
                raw_order_id=raw_order_id,
                reason_code="INVALID_NUMERIC_FIELD",
                detail=str(exc),
                raw_payload=dict(raw_item),
            )

        if not (-90.0 <= origin_lat <= 90.0 and -90.0 <= target_lat <= 90.0):
            return None, QuarantinedOrder(
                raw_order_id=raw_order_id,
                reason_code="INVALID_COORDINATE",
                detail="latitude out of [-90, 90] bounds",
                raw_payload=dict(raw_item),
            )
        if not (-180.0 <= origin_lon <= 180.0 and -180.0 <= target_lon <= 180.0):
            return None, QuarantinedOrder(
                raw_order_id=raw_order_id,
                reason_code="INVALID_COORDINATE",
                detail="longitude out of [-180, 180] bounds",
                raw_payload=dict(raw_item),
            )
        if not (0.0 <= rain_probability <= 1.0 and 0.0 <= prior_cancel_rate <= 1.0):
            return None, QuarantinedOrder(
                raw_order_id=raw_order_id,
                reason_code="PROBABILITY_OUT_OF_RANGE",
                detail="rain_probability and prior_cancel_rate must be within [0, 1]",
                raw_payload=dict(raw_item),
            )
        if exposure_rank < 1:
            return None, QuarantinedOrder(
                raw_order_id=raw_order_id,
                reason_code="INVALID_EXPOSURE_RANK",
                detail="exposure_rank must be >= 1",
                raw_payload=dict(raw_item),
            )

        estimated_yield_kg = (area_mu * yield_kg_per_mu).quantize(
            YIELD_QUANTUM, rounding=ROUND_HALF_UP
        )
        estimated_fee_cny = (area_mu * unit_fee_cny).quantize(
            CURRENCY_QUANTUM, rounding=ROUND_HALF_UP
        )

        record = HarvestOrderRecord(
            order_id=str(raw_item["order_id"]).strip(),
            crew_id=str(raw_item["crew_id"]).strip(),
            crew_name=str(raw_item["crew_name"]).strip(),
            machine_type=machine_type,
            township_id=township_id,
            origin_lat=origin_lat,
            origin_lon=origin_lon,
            target_lat=target_lat,
            target_lon=target_lon,
            cross_county=cross_county,
            area_mu=area_mu,
            yield_kg_per_mu=yield_kg_per_mu,
            unit_fee_cny=unit_fee_cny,
            estimated_yield_kg=estimated_yield_kg,
            estimated_fee_cny=estimated_fee_cny,
            window=window,
            rain_probability=rain_probability,
            prior_cancel_rate=prior_cancel_rate,
            planned_daily_hours=planned_daily_hours,
            crew_rating=crew_rating,
            exposure_rank=exposure_rank,
            historical_relevance=historical_relevance,
        )
        return record, None

    def partition_orders_by_half_open_slots(
        self,
        orders: Sequence[HarvestOrderRecord],
        slots: Sequence[tuple[str, MaturationWindow]],
    ) -> SlotAllocationReport:
        """Assigns each order by its window.start into contiguous half-open slots [start, end)."""
        ordered_slots = list(slots)
        for left_index in range(len(ordered_slots)):
            for right_index in range(left_index + 1, len(ordered_slots)):
                if ordered_slots[left_index][1].overlaps(ordered_slots[right_index][1]):
                    raise WindowParseError(
                        f"overlapping dispatch slots detected: "
                        f"{ordered_slots[left_index][0]} vs {ordered_slots[right_index][0]}"
                    )

        slot_counts: dict[str, int] = {slot_name: 0 for slot_name, _ in ordered_slots}
        slot_area_mu: dict[str, Decimal] = {
            slot_name: Decimal("0.00") for slot_name, _ in ordered_slots
        }
        unassigned: list[str] = []
        total_assigned_count = 0
        total_assigned_area = Decimal("0.00")

        for order in orders:
            matched_slot: str | None = None
            for slot_name, slot_window in ordered_slots:
                if slot_window.contains(order.window.start):
                    matched_slot = slot_name
                    break
            if matched_slot is None:
                unassigned.append(order.order_id)
            else:
                slot_counts[matched_slot] += 1
                slot_area_mu[matched_slot] = (
                    slot_area_mu[matched_slot] + order.area_mu
                ).quantize(AREA_QUANTUM, rounding=ROUND_HALF_UP)
                total_assigned_count += 1
                total_assigned_area = (total_assigned_area + order.area_mu).quantize(
                    AREA_QUANTUM, rounding=ROUND_HALF_UP
                )

        return SlotAllocationReport(
            slot_counts=slot_counts,
            slot_area_mu=slot_area_mu,
            unassigned_order_ids=tuple(unassigned),
            total_assigned_count=total_assigned_count,
            total_assigned_area_mu=total_assigned_area,
        )
