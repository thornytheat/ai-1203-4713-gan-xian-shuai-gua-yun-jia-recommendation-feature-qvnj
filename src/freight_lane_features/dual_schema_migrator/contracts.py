from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class TransformNodeSpec:
    name: str
    depends_on: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TransformNodeSpec":
        return cls(
            name=str(raw["name"]).strip(),
            depends_on=tuple(str(dep).strip() for dep in (raw.get("depends_on") or [])),
        )


@dataclass(frozen=True)
class TransformGraphConfig:
    nodes: tuple[TransformNodeSpec, ...]
    scale_params: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "nodes": [
                {"name": node.name, "depends_on": list(node.depends_on)}
                for node in self.nodes
            ],
            "scale_params": dict(sorted(self.scale_params.items())),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TransformGraphConfig":
        raw_nodes = raw.get("nodes") or []
        nodes = tuple(TransformNodeSpec.from_dict(item) for item in raw_nodes)
        raw_scales = raw.get("scale_params") or {}
        scale_params = {str(key): float(val) for key, val in raw_scales.items()}
        return cls(nodes=nodes, scale_params=scale_params)


@dataclass(frozen=True)
class TripMetricPoint:
    on_time: float
    delay_hours: float
    score: float

    def to_dict(self) -> dict[str, float]:
        return {
            "on_time": round(self.on_time, 6),
            "delay_hours": round(self.delay_hours, 6),
            "score": round(self.score, 6),
        }


@dataclass(frozen=True)
class CacheInvalidationKey:
    code_version: str
    config_hash: str
    contract_digest: str
    upstream_digest: str
    composite_key: str

    def to_dict(self) -> dict[str, str]:
        return {
            "code_version": self.code_version,
            "config_hash": self.config_hash,
            "contract_digest": self.contract_digest,
            "upstream_digest": self.upstream_digest,
            "composite_key": self.composite_key,
        }


@dataclass(frozen=True)
class CanonicalCarrierFeature:
    carrier_id: str
    lane_code: str
    source_schema_version: str
    target_schema_version: str
    snapshot_utc: datetime
    snapshot_utc_iso: str
    on_time_rate: float
    quote_cny_per_ton_km: float
    tractor_capacity_kg: float
    empty_return_ratio: float
    fleet_tags: tuple[str, ...]
    drop_hook_turns_7d: float
    recent_trip_metrics: tuple[TripMetricPoint, ...]
    scaled_price_z: float
    capacity_index: float
    cache_key: str
    cache_hit: bool
    applied_migrations: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "carrier_id": self.carrier_id,
            "lane_code": self.lane_code,
            "source_schema_version": self.source_schema_version,
            "target_schema_version": self.target_schema_version,
            "snapshot_utc_iso": self.snapshot_utc_iso,
            "on_time_rate": round(self.on_time_rate, 6),
            "quote_cny_per_ton_km": round(self.quote_cny_per_ton_km, 6),
            "tractor_capacity_kg": round(self.tractor_capacity_kg, 2),
            "empty_return_ratio": round(self.empty_return_ratio, 6),
            "fleet_tags": list(self.fleet_tags),
            "drop_hook_turns_7d": round(self.drop_hook_turns_7d, 4),
            "recent_trip_metrics": [point.to_dict() for point in self.recent_trip_metrics],
            "scaled_price_z": round(self.scaled_price_z, 6),
            "capacity_index": round(self.capacity_index, 6),
            "cache_key": self.cache_key,
            "cache_hit": self.cache_hit,
            "applied_migrations": list(self.applied_migrations),
        }


@dataclass(frozen=True)
class MigratorStats:
    cache_hits: int
    cache_misses: int
    cache_entries: int
    active_config_hash: str
    execution_order: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "cache_entries": self.cache_entries,
            "active_config_hash": self.active_config_hash,
            "execution_order": list(self.execution_order),
        }
