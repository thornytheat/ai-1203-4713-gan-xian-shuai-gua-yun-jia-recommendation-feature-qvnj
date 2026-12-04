from __future__ import annotations

from dataclasses import dataclass
from typing import Any

FEATURE_ORDER: tuple[str, ...] = (
    "price_competitiveness",
    "on_time_rate",
    "capacity_headroom",
    "empty_return_saving",
    "drop_hook_cadence",
    "seq_mean_on_time",
    "seq_mean_delay_norm",
    "seq_weighted_score",
)


@dataclass(frozen=True)
class TariffRateCard:
    lane_code: str
    origin_hub: str
    destination_hub: str
    standard_distance_km: float
    base_hook_fee_cny: float
    benchmark_cny_per_ton_km: float
    trailer_swap_subsidy_cny: float
    return_load_discount_rate: float
    sla_hours: float
    max_legal_payload_kg: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TariffRateCard":
        return cls(
            lane_code=str(raw["lane_code"]).strip(),
            origin_hub=str(raw["origin_hub"]).strip(),
            destination_hub=str(raw["destination_hub"]).strip(),
            standard_distance_km=float(raw["standard_distance_km"]),
            base_hook_fee_cny=float(raw["base_hook_fee_cny"]),
            benchmark_cny_per_ton_km=float(raw["benchmark_cny_per_ton_km"]),
            trailer_swap_subsidy_cny=float(raw.get("trailer_swap_subsidy_cny", 0.0)),
            return_load_discount_rate=float(raw.get("return_load_discount_rate", 0.0)),
            sla_hours=float(raw.get("sla_hours", 24.0)),
            max_legal_payload_kg=float(raw.get("max_legal_payload_kg", 34000.0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane_code": self.lane_code,
            "origin_hub": self.origin_hub,
            "destination_hub": self.destination_hub,
            "standard_distance_km": self.standard_distance_km,
            "base_hook_fee_cny": self.base_hook_fee_cny,
            "benchmark_cny_per_ton_km": self.benchmark_cny_per_ton_km,
            "trailer_swap_subsidy_cny": self.trailer_swap_subsidy_cny,
            "return_load_discount_rate": self.return_load_discount_rate,
            "sla_hours": self.sla_hours,
            "max_legal_payload_kg": self.max_legal_payload_kg,
        }


@dataclass(frozen=True)
class FeatureJoinConfig:
    max_sequence_len: int
    pad_value: float
    feature_means: dict[str, float]
    feature_stds: dict[str, float]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "FeatureJoinConfig":
        return cls(
            max_sequence_len=int(raw.get("max_sequence_len", 6)),
            pad_value=float(raw.get("pad_value", 0.0)),
            feature_means={
                str(key): float(val)
                for key, val in (raw.get("feature_means") or {}).items()
            },
            feature_stds={
                str(key): max(1e-6, float(val))
                for key, val in (raw.get("feature_stds") or {}).items()
            },
        )


@dataclass(frozen=True)
class PaddedSequenceBatch:
    carrier_ids: tuple[str, ...]
    padded_steps: tuple[tuple[tuple[float, float, float], ...], ...]
    valid_masks: tuple[tuple[int, ...], ...]
    effective_lengths: tuple[int, ...]
    batch_max_len: int
    pad_value: float


@dataclass(frozen=True)
class JoinedCarrierVector:
    request_id: str
    carrier_id: str
    lane_code: str
    estimated_quote_cny: float
    benchmark_quote_cny: float
    quote_cny_per_ton_km: float
    raw_features: dict[str, float]
    normalized_features: dict[str, float]
    sequence_length: int
    is_degraded: bool
    degradation_reason: str
    source_schema_version: str
    target_schema_version: str
    feature_cache_key: str
    capacity_sufficient: bool
    vector_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "carrier_id": self.carrier_id,
            "lane_code": self.lane_code,
            "estimated_quote_cny": round(self.estimated_quote_cny, 2),
            "benchmark_quote_cny": round(self.benchmark_quote_cny, 2),
            "quote_cny_per_ton_km": round(self.quote_cny_per_ton_km, 4),
            "raw_features": {key: round(val, 6) for key, val in self.raw_features.items()},
            "normalized_features": {
                key: round(val, 6) for key, val in self.normalized_features.items()
            },
            "sequence_length": self.sequence_length,
            "is_degraded": self.is_degraded,
            "degradation_reason": self.degradation_reason,
            "source_schema_version": self.source_schema_version,
            "target_schema_version": self.target_schema_version,
            "feature_cache_key": self.feature_cache_key,
            "capacity_sufficient": self.capacity_sufficient,
            "vector_digest": self.vector_digest,
        }
