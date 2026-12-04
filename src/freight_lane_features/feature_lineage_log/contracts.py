from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class LineageEntry:
    entry_id: int
    request_id: str
    lane_code: str
    utc_bucket: str
    contract_version: str
    contract_digest: str
    config_hash: str
    status_code: str
    top_carrier_id: str
    top_calibrated_prob: float | None
    degraded_count: int
    degradation_reasons: tuple[str, ...]
    ood_rejected_count: int
    feature_cache_keys: tuple[str, ...]
    lineage_hash: str
    recorded_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "request_id": self.request_id,
            "lane_code": self.lane_code,
            "utc_bucket": self.utc_bucket,
            "contract_version": self.contract_version,
            "contract_digest": self.contract_digest,
            "config_hash": self.config_hash,
            "status_code": self.status_code,
            "top_carrier_id": self.top_carrier_id,
            "top_calibrated_prob": (
                round(self.top_calibrated_prob, 6)
                if self.top_calibrated_prob is not None
                else None
            ),
            "degraded_count": self.degraded_count,
            "degradation_reasons": list(self.degradation_reasons),
            "ood_rejected_count": self.ood_rejected_count,
            "feature_cache_keys": list(self.feature_cache_keys),
            "lineage_hash": self.lineage_hash,
            "recorded_utc": self.recorded_utc,
        }


@dataclass(frozen=True)
class LineageQueryFilter:
    lane_code: str | None = None
    contract_version: str | None = None
    utc_bucket: str | None = None
    only_degraded: bool = False
    limit: int = 100


@dataclass(frozen=True)
class LineageSummary:
    total_entries: int
    degraded_entries: int
    ood_rejected_total: int
    by_contract_version: dict[str, int]
    by_status_code: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_entries": self.total_entries,
            "degraded_entries": self.degraded_entries,
            "ood_rejected_total": self.ood_rejected_total,
            "by_contract_version": dict(self.by_contract_version),
            "by_status_code": dict(self.by_status_code),
        }


@dataclass(frozen=True)
class AuditExportReceipt:
    export_path: str
    record_count: int
    export_sha256: str
    exported_utc: str
    atomic_verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "export_path": self.export_path,
            "record_count": self.record_count,
            "export_sha256": self.export_sha256,
            "exported_utc": self.exported_utc,
            "atomic_verified": self.atomic_verified,
        }
