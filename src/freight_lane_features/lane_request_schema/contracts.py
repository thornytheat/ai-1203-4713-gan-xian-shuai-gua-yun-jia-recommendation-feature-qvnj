from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class WeightUnitRule:
    canonical_unit: str
    factor_to_kg: float
    aliases: tuple[str, ...]


@dataclass(frozen=True)
class DistanceUnitRule:
    canonical_unit: str
    factor_to_km: float
    aliases: tuple[str, ...]


WEIGHT_UNIT_RULES: tuple[WeightUnitRule, ...] = (
    WeightUnitRule(
        canonical_unit="ton",
        factor_to_kg=1000.0,
        aliases=("t", "ton", "tons", "tonne", "tonnes", "吨", "公吨"),
    ),
    WeightUnitRule(
        canonical_unit="kg",
        factor_to_kg=1.0,
        aliases=("kg", "kgs", "kilogram", "kilograms", "公斤", "千克"),
    ),
    WeightUnitRule(
        canonical_unit="g",
        factor_to_kg=0.001,
        aliases=("g", "gram", "grams", "克"),
    ),
)

DISTANCE_UNIT_RULES: tuple[DistanceUnitRule, ...] = (
    DistanceUnitRule(
        canonical_unit="km",
        factor_to_km=1.0,
        aliases=("km", "kms", "kilometer", "kilometers", "kilometre", "公里", "千米"),
    ),
    DistanceUnitRule(
        canonical_unit="m",
        factor_to_km=0.001,
        aliases=("m", "meter", "meters", "metre", "metres", "米"),
    ),
)


@dataclass(frozen=True)
class NormalizedQuantity:
    raw_value: float
    raw_unit: str
    canonical_value: float
    canonical_unit: str
    display_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_value": self.raw_value,
            "raw_unit": self.raw_unit,
            "canonical_value": round(self.canonical_value, 6),
            "canonical_unit": self.canonical_unit,
            "display_text": self.display_text,
        }


@dataclass(frozen=True)
class NormalizedLaneRequest:
    request_id: str
    lane_code: str
    origin_hub: str
    destination_hub: str
    dispatch_utc: datetime
    dispatch_utc_iso: str
    raw_dispatch_time: str
    utc_bucket: str
    bucket_minutes: int
    cargo_weight: NormalizedQuantity
    line_distance: NormalizedQuantity
    tractor_type: str
    requested_contract_version: str
    candidate_carrier_ids: tuple[str, ...]
    ton_km_demand: float

    @property
    def cargo_weight_kg(self) -> float:
        return self.cargo_weight.canonical_value

    @property
    def cargo_weight_tons(self) -> float:
        return self.cargo_weight.canonical_value / 1000.0

    @property
    def line_distance_km(self) -> float:
        return self.line_distance.canonical_value

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "lane_code": self.lane_code,
            "origin_hub": self.origin_hub,
            "destination_hub": self.destination_hub,
            "dispatch_utc_iso": self.dispatch_utc_iso,
            "raw_dispatch_time": self.raw_dispatch_time,
            "utc_bucket": self.utc_bucket,
            "bucket_minutes": self.bucket_minutes,
            "cargo_weight": self.cargo_weight.to_dict(),
            "line_distance": self.line_distance.to_dict(),
            "tractor_type": self.tractor_type,
            "requested_contract_version": self.requested_contract_version,
            "candidate_carrier_ids": list(self.candidate_carrier_ids),
            "ton_km_demand": round(self.ton_km_demand, 4),
            "ton_km_display": f"{self.ton_km_demand:.2f} ton*km",
        }


@dataclass(frozen=True)
class QuarantinedRequest:
    index: int
    request_id: str
    error_code: str
    reason: str
    raw_payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "request_id": self.request_id,
            "error_code": self.error_code,
            "reason": self.reason,
            "raw_payload": dict(self.raw_payload),
        }


@dataclass(frozen=True)
class UnitTotalsSummary:
    valid_count: int
    total_weight_kg: float
    total_weight_tons: float
    total_distance_km: float
    total_ton_km: float
    weight_display: str
    distance_display: str
    bucket_counts: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid_count": self.valid_count,
            "total_weight_kg": round(self.total_weight_kg, 4),
            "total_weight_tons": round(self.total_weight_tons, 4),
            "total_distance_km": round(self.total_distance_km, 4),
            "total_ton_km": round(self.total_ton_km, 4),
            "weight_display": self.weight_display,
            "distance_display": self.distance_display,
            "bucket_counts": dict(self.bucket_counts),
        }


@dataclass(frozen=True)
class RequestBatchResult:
    valid_requests: tuple[NormalizedLaneRequest, ...]
    quarantined: tuple[QuarantinedRequest, ...]
    summary: UnitTotalsSummary

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid_count": len(self.valid_requests),
            "quarantined_count": len(self.quarantined),
            "summary": self.summary.to_dict(),
            "valid_requests": [req.to_dict() for req in self.valid_requests],
            "quarantined": [item.to_dict() for item in self.quarantined],
        }
