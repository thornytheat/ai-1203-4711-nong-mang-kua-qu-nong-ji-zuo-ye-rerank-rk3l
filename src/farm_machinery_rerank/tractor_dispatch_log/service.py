from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from farm_machinery_rerank.county_balance_guard.contracts import QuotaBalanceReport
from farm_machinery_rerank.fleet_mix_reranker.contracts import FleetMixResult
from farm_machinery_rerank.harvest_task_intake.contracts import IntakeSummary
from farm_machinery_rerank.noshow_calibrator.contracts import CalibrationArtifacts
from farm_machinery_rerank.tractor_dispatch_log.contracts import (
    AtomicExportReceipt,
    DispatchRunLedgerEntry,
    LedgerQuerySummary,
    PolicyVersionRecord,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS policy_versions (
    version_id INTEGER PRIMARY KEY AUTOINCREMENT,
    window_version TEXT NOT NULL,
    calibration_version TEXT NOT NULL,
    calibration_temperature REAL NOT NULL,
    calibration_hash TEXT NOT NULL,
    policy_hash TEXT NOT NULL,
    ood_distance_threshold REAL NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dispatch_batches (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    status_code TEXT NOT NULL,
    window_version TEXT NOT NULL,
    calibration_version TEXT NOT NULL,
    calibration_hash TEXT NOT NULL,
    policy_hash TEXT NOT NULL,
    cache_key TEXT NOT NULL,
    cache_hit INTEGER NOT NULL,
    cache_invalidation_reason TEXT NOT NULL,
    accepted_count INTEGER NOT NULL,
    quarantined_count INTEGER NOT NULL,
    ood_rejected_count INTEGER NOT NULL,
    dispatched_count INTEGER NOT NULL,
    total_area_mu TEXT NOT NULL,
    total_slots_budget INTEGER NOT NULL,
    total_subsidy_mu_budget TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dispatch_items (
    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    dispatch_position INTEGER NOT NULL,
    order_id TEXT NOT NULL,
    crew_id TEXT NOT NULL,
    crew_name TEXT NOT NULL,
    machine_type TEXT NOT NULL,
    township_id TEXT NOT NULL,
    area_mu TEXT NOT NULL,
    base_rank_score REAL NOT NULL,
    diversity_adjusted_score REAL NOT NULL,
    calibrated_noshow_prob REAL NOT NULL,
    total_transfer_cost_cny TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES dispatch_batches(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS township_allocations (
    alloc_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    township_id TEXT NOT NULL,
    township_name TEXT NOT NULL,
    allocated_slots INTEGER NOT NULL,
    allocated_subsidy_mu TEXT NOT NULL,
    dispatched_slots INTEGER NOT NULL,
    dispatched_area_mu TEXT NOT NULL,
    slot_gap INTEGER NOT NULL,
    rebalance_action TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES dispatch_batches(run_id) ON DELETE CASCADE
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class TractorDispatchLogService:
    """SQLite WAL ledger storing versioned dispatch runs, policy snapshots, and atomic JSON exports."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._journal_mode = self._initialize_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def journal_mode(self) -> str:
        return self._journal_mode

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _initialize_schema(self) -> str:
        with self._connect() as conn:
            mode_row = conn.execute("PRAGMA journal_mode = WAL;").fetchone()
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.executescript(SCHEMA_SQL)
            conn.commit()
            return str(mode_row[0]).lower() if mode_row else "unknown"

    def register_active_policy(
        self,
        window_version: str,
        calibration_artifacts: CalibrationArtifacts,
        policy_hash: str,
    ) -> PolicyVersionRecord:
        now_iso = utc_now_iso()
        with self._connect() as conn:
            conn.execute("UPDATE policy_versions SET is_active = 0 WHERE is_active = 1;")
            cursor = conn.execute(
                """
                INSERT INTO policy_versions (
                    window_version,
                    calibration_version,
                    calibration_temperature,
                    calibration_hash,
                    policy_hash,
                    ood_distance_threshold,
                    is_active,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    window_version,
                    calibration_artifacts.calibration_version,
                    calibration_artifacts.temperature,
                    calibration_artifacts.parameter_hash,
                    policy_hash,
                    calibration_artifacts.ood_distance_threshold,
                    now_iso,
                ),
            )
            version_id = int(cursor.lastrowid)
            conn.commit()

        return PolicyVersionRecord(
            version_id=version_id,
            window_version=window_version,
            calibration_version=calibration_artifacts.calibration_version,
            calibration_temperature=calibration_artifacts.temperature,
            calibration_hash=calibration_artifacts.parameter_hash,
            policy_hash=policy_hash,
            ood_distance_threshold=calibration_artifacts.ood_distance_threshold,
            is_active=True,
            updated_at=now_iso,
        )

    def get_active_policy(self) -> PolicyVersionRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT version_id, window_version, calibration_version,
                       calibration_temperature, calibration_hash, policy_hash,
                       ood_distance_threshold, is_active, updated_at
                FROM policy_versions
                WHERE is_active = 1
                ORDER BY version_id DESC
                LIMIT 1
                """
            ).fetchone()
        if row is None:
            return None
        return PolicyVersionRecord(
            version_id=int(row["version_id"]),
            window_version=str(row["window_version"]),
            calibration_version=str(row["calibration_version"]),
            calibration_temperature=float(row["calibration_temperature"]),
            calibration_hash=str(row["calibration_hash"]),
            policy_hash=str(row["policy_hash"]),
            ood_distance_threshold=float(row["ood_distance_threshold"]),
            is_active=bool(row["is_active"]),
            updated_at=str(row["updated_at"]),
        )

    def record_dispatch_run(
        self,
        intake_summary: IntakeSummary,
        calibration_artifacts: CalibrationArtifacts,
        fleet_result: FleetMixResult,
        quota_report: QuotaBalanceReport,
        policy_hash: str,
        status_code: str,
        ood_rejected_count: int,
        full_snapshot: dict[str, Any],
    ) -> DispatchRunLedgerEntry:
        now_iso = utc_now_iso()
        snapshot_text = json.dumps(full_snapshot, ensure_ascii=False, sort_keys=True)
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO dispatch_batches (
                    batch_id, status_code, window_version, calibration_version,
                    calibration_hash, policy_hash, cache_key, cache_hit,
                    cache_invalidation_reason, accepted_count, quarantined_count,
                    ood_rejected_count, dispatched_count, total_area_mu,
                    total_slots_budget, total_subsidy_mu_budget, snapshot_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    intake_summary.batch_id,
                    status_code,
                    intake_summary.window_version,
                    calibration_artifacts.calibration_version,
                    calibration_artifacts.parameter_hash,
                    policy_hash,
                    fleet_result.cache_key,
                    1 if fleet_result.cache_hit else 0,
                    fleet_result.cache_invalidation_reason,
                    intake_summary.accepted_count,
                    intake_summary.quarantined_count,
                    ood_rejected_count,
                    len(fleet_result.items),
                    str(intake_summary.total_area_mu),
                    quota_report.total_slots_budget,
                    str(quota_report.total_subsidy_mu_budget),
                    snapshot_text,
                    now_iso,
                ),
            )
            run_id = int(cursor.lastrowid)

            for item in fleet_result.items:
                conn.execute(
                    """
                    INSERT INTO dispatch_items (
                        run_id, dispatch_position, order_id, crew_id, crew_name,
                        machine_type, township_id, area_mu, base_rank_score,
                        diversity_adjusted_score, calibrated_noshow_prob,
                        total_transfer_cost_cny
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        item.dispatch_position,
                        item.order_id,
                        item.crew_id,
                        item.crew_name,
                        item.machine_type,
                        item.township_id,
                        item.area_mu_str,
                        item.base_rank_score,
                        item.diversity_adjusted_score,
                        item.calibrated_noshow_prob,
                        item.total_transfer_cost_cny,
                    ),
                )

            for alloc in quota_report.allocations:
                conn.execute(
                    """
                    INSERT INTO township_allocations (
                        run_id, township_id, township_name, allocated_slots,
                        allocated_subsidy_mu, dispatched_slots, dispatched_area_mu,
                        slot_gap, rebalance_action
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        alloc.township_id,
                        alloc.township_name,
                        alloc.allocated_slots,
                        str(alloc.allocated_subsidy_mu),
                        alloc.dispatched_slots,
                        str(alloc.dispatched_area_mu),
                        alloc.slot_gap,
                        alloc.rebalance_action,
                    ),
                )
            conn.commit()

        return DispatchRunLedgerEntry(
            run_id=run_id,
            batch_id=intake_summary.batch_id,
            status_code=status_code,
            window_version=intake_summary.window_version,
            calibration_version=calibration_artifacts.calibration_version,
            calibration_hash=calibration_artifacts.parameter_hash,
            policy_hash=policy_hash,
            cache_key=fleet_result.cache_key,
            cache_hit=fleet_result.cache_hit,
            cache_invalidation_reason=fleet_result.cache_invalidation_reason,
            accepted_count=intake_summary.accepted_count,
            quarantined_count=intake_summary.quarantined_count,
            ood_rejected_count=ood_rejected_count,
            dispatched_count=len(fleet_result.items),
            total_area_mu=str(intake_summary.total_area_mu),
            total_slots_budget=quota_report.total_slots_budget,
            total_subsidy_mu_budget=str(quota_report.total_subsidy_mu_budget),
            created_at=now_iso,
        )

    def list_runs(self, limit: int = 20) -> LedgerQuerySummary:
        with self._connect() as conn:
            total_row = conn.execute("SELECT COUNT(*) AS cnt FROM dispatch_batches;").fetchone()
            total_runs = int(total_row["cnt"]) if total_row else 0
            rows = conn.execute(
                """
                SELECT run_id, batch_id, status_code, window_version, calibration_version,
                       calibration_hash, policy_hash, cache_key, cache_hit,
                       cache_invalidation_reason, accepted_count, quarantined_count,
                       ood_rejected_count, dispatched_count, total_area_mu,
                       total_slots_budget, total_subsidy_mu_budget, created_at
                FROM dispatch_batches
                ORDER BY run_id DESC
                LIMIT ?
                """,
                (max(1, limit),),
            ).fetchall()

        entries = tuple(
            DispatchRunLedgerEntry(
                run_id=int(row["run_id"]),
                batch_id=str(row["batch_id"]),
                status_code=str(row["status_code"]),
                window_version=str(row["window_version"]),
                calibration_version=str(row["calibration_version"]),
                calibration_hash=str(row["calibration_hash"]),
                policy_hash=str(row["policy_hash"]),
                cache_key=str(row["cache_key"]),
                cache_hit=bool(row["cache_hit"]),
                cache_invalidation_reason=str(row["cache_invalidation_reason"]),
                accepted_count=int(row["accepted_count"]),
                quarantined_count=int(row["quarantined_count"]),
                ood_rejected_count=int(row["ood_rejected_count"]),
                dispatched_count=int(row["dispatched_count"]),
                total_area_mu=str(row["total_area_mu"]),
                total_slots_budget=int(row["total_slots_budget"]),
                total_subsidy_mu_budget=str(row["total_subsidy_mu_budget"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        )
        return LedgerQuerySummary(
            journal_mode=self._journal_mode,
            active_policy=self.get_active_policy(),
            total_runs=total_runs,
            recent_runs=entries,
        )

    def get_run_snapshot(self, run_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT snapshot_json FROM dispatch_batches WHERE run_id = ?;",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return json.loads(str(row["snapshot_json"]))

    def export_run_atomic_json(
        self,
        run_id: int,
        output_path: Path | str,
    ) -> AtomicExportReceipt:
        """Atomically writes a dispatch run snapshot to JSON via temp file + fsync + os.replace."""
        snapshot = self.get_run_snapshot(run_id)
        if snapshot is None:
            raise KeyError(f"dispatch run_id not found: {run_id}")

        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload_bytes = (
            json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        digest = hashlib.sha256(payload_bytes).hexdigest()

        fd, temp_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
        )
        try:
            with os.fdopen(fd, "wb") as temp_file:
                temp_file.write(payload_bytes)
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(temp_name, target)
        except Exception:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
            raise

        return AtomicExportReceipt(
            export_path=str(target),
            run_id=run_id,
            sha256=digest,
            byte_size=len(payload_bytes),
            exported_at=utc_now_iso(),
        )
