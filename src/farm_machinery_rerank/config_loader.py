from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any


def resolve_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def compute_policy_hash(policy_data: dict[str, Any], catalog_data: dict[str, Any]) -> str:
    combined = {"policy": policy_data, "catalog": catalog_data}
    canonical = json.dumps(combined, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


@dataclass
class DispatchRuntimeSettings:
    policy_path: Path
    catalog_path: Path
    db_path: Path
    history_csv_path: Path
    export_dir: Path
    policy_data: dict[str, Any]
    catalog_data: dict[str, Any]
    policy_hash: str

    @property
    def window_version(self) -> str:
        return str(self.policy_data["window_version"])

    @property
    def code_version(self) -> str:
        return str(self.policy_data.get("code_version", "1.0.0"))

    @property
    def cutoff_timestamp(self) -> datetime:
        raw = str(self.policy_data["cutoff_timestamp"])
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        return datetime.fromisoformat(normalized)

    @property
    def earliest_window_bound(self) -> datetime | None:
        bounds = self.policy_data.get("valid_window_bounds") or {}
        raw = bounds.get("earliest")
        if not raw:
            return None
        return datetime.fromisoformat(str(raw))

    @property
    def latest_window_bound(self) -> datetime | None:
        bounds = self.policy_data.get("valid_window_bounds") or {}
        raw = bounds.get("latest")
        if not raw:
            return None
        return datetime.fromisoformat(str(raw))

    @property
    def total_machine_slots(self) -> int:
        return int(self.policy_data["county_balance"]["total_machine_slots"])

    @property
    def total_subsidy_mu(self) -> Decimal:
        return Decimal(str(self.policy_data["county_balance"]["total_subsidy_mu"]))

    @property
    def subsidy_quantum(self) -> Decimal:
        return Decimal(str(self.policy_data["county_balance"].get("subsidy_quantum", "0.01")))

    def refresh_hash(self) -> str:
        self.policy_hash = compute_policy_hash(self.policy_data, self.catalog_data)
        return self.policy_hash


def load_runtime_settings(
    policy_path: Path | str | None = None,
    catalog_path: Path | str | None = None,
    db_path: Path | str | None = None,
    history_csv_path: Path | str | None = None,
    export_dir: Path | str | None = None,
) -> DispatchRuntimeSettings:
    project_root = resolve_project_root()
    resolved_policy = Path(
        policy_path
        or os.environ.get("FARM_RERANK_POLICY_PATH")
        or project_root / "configs" / "dispatch_policy.json"
    )
    resolved_catalog = Path(
        catalog_path
        or os.environ.get("FARM_RERANK_CATALOG_PATH")
        or project_root / "configs" / "machinery_catalog.json"
    )
    resolved_db = Path(
        db_path
        or os.environ.get("FARM_RERANK_DB_PATH")
        or project_root / "data" / "dispatch_ledger.sqlite3"
    )
    resolved_history = Path(
        history_csv_path
        or os.environ.get("FARM_RERANK_HISTORY_CSV")
        or project_root / "sample_data" / "machinery_crews_history.csv"
    )
    resolved_export = Path(
        export_dir
        or os.environ.get("FARM_RERANK_EXPORT_DIR")
        or project_root / "data" / "exports"
    )

    policy_data = json.loads(resolved_policy.read_text(encoding="utf-8"))
    catalog_data = json.loads(resolved_catalog.read_text(encoding="utf-8"))
    policy_hash = compute_policy_hash(policy_data, catalog_data)

    return DispatchRuntimeSettings(
        policy_path=resolved_policy,
        catalog_path=resolved_catalog,
        db_path=resolved_db,
        history_csv_path=resolved_history,
        export_dir=resolved_export,
        policy_data=policy_data,
        catalog_data=catalog_data,
        policy_hash=policy_hash,
    )
