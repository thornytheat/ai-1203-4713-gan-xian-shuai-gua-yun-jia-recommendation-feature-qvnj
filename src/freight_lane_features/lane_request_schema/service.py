from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Iterable

from freight_lane_features.lane_request_schema.contracts import (
    DISTANCE_UNIT_RULES,
    WEIGHT_UNIT_RULES,
    NormalizedLaneRequest,
    NormalizedQuantity,
    QuarantinedRequest,
    RequestBatchResult,
    UnitTotalsSummary,
)

MAX_LEGAL_CARGO_KG = 120000.0
MAX_TRUNK_DISTANCE_KM = 15000.0

_WEIGHT_LOOKUP: dict[str, tuple[str, float]] = {}
for _rule in WEIGHT_UNIT_RULES:
    for _alias in _rule.aliases:
        _WEIGHT_LOOKUP[_alias.lower()] = (_rule.canonical_unit, _rule.factor_to_kg)

_DISTANCE_LOOKUP: dict[str, tuple[str, float]] = {}
for _rule in DISTANCE_UNIT_RULES:
    for _alias in _rule.aliases:
        _DISTANCE_LOOKUP[_alias.lower()] = (_rule.canonical_unit, _rule.factor_to_km)


def parse_utc_timestamp(raw_value: Any) -> datetime:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise ValueError("dispatch_time must be a non-empty ISO-8601 string with timezone")
    cleaned = raw_value.strip()
    if cleaned.endswith("Z") or cleaned.endswith("z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"invalid ISO-8601 timestamp: {raw_value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"timestamp missing explicit timezone offset: {raw_value!r}")
    return parsed.astimezone(timezone.utc)


def compute_utc_bucket(utc_dt: datetime, bucket_minutes: int = 30) -> str:
    if bucket_minutes <= 0 or bucket_minutes > 1440:
        raise ValueError(f"bucket_minutes must be in [1, 1440], got {bucket_minutes}")
    if utc_dt.tzinfo is None:
        raise ValueError("utc_dt must be timezone-aware")
    normalized_utc = utc_dt.astimezone(timezone.utc)
    total_minutes = normalized_utc.hour * 60 + normalized_utc.minute
    floored_minutes = (total_minutes // bucket_minutes) * bucket_minutes
    bucket_hour, bucket_minute = divmod(floored_minutes, 60)
    bucket_dt = normalized_utc.replace(
        hour=bucket_hour,
        minute=bucket_minute,
        second=0,
        microsecond=0,
    )
    return bucket_dt.strftime("%Y-%m-%dT%H:%MZ")


def _parse_finite_positive_number(raw_value: Any, field_name: str) -> float:
    if isinstance(raw_value, bool):
        raise ValueError(f"{field_name} cannot be boolean")
    try:
        numeric = float(raw_value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be numeric, got {raw_value!r}") from exc
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ValueError(f"{field_name} must be finite and positive, got {raw_value!r}")
    return numeric


def normalize_weight_to_kg(raw_value: Any, raw_unit: Any) -> NormalizedQuantity:
    numeric = _parse_finite_positive_number(raw_value, "cargo_weight")
    if not isinstance(raw_unit, str) or not raw_unit.strip():
        raise ValueError("weight_unit must be a non-empty string")
    unit_key = raw_unit.strip().lower()
    if unit_key not in _WEIGHT_LOOKUP:
        raise ValueError(f"unsupported weight unit: {raw_unit!r}")
    _, factor = _WEIGHT_LOOKUP[unit_key]
    kg_value = numeric * factor
    if kg_value > MAX_LEGAL_CARGO_KG:
        raise ValueError(f"cargo weight {kg_value:.2f} kg exceeds upper bound {MAX_LEGAL_CARGO_KG:.0f} kg")
    display_text = f"{numeric:g} {raw_unit.strip()} ({kg_value:.2f} kg)"
    return NormalizedQuantity(
        raw_value=numeric,
        raw_unit=raw_unit.strip(),
        canonical_value=kg_value,
        canonical_unit="kg",
        display_text=display_text,
    )


def normalize_distance_to_km(raw_value: Any, raw_unit: Any) -> NormalizedQuantity:
    numeric = _parse_finite_positive_number(raw_value, "line_distance")
    if not isinstance(raw_unit, str) or not raw_unit.strip():
        raise ValueError("distance_unit must be a non-empty string")
    unit_key = raw_unit.strip().lower()
    if unit_key not in _DISTANCE_LOOKUP:
        raise ValueError(f"unsupported distance unit: {raw_unit!r}")
    _, factor = _DISTANCE_LOOKUP[unit_key]
    km_value = numeric * factor
    if km_value > MAX_TRUNK_DISTANCE_KM:
        raise ValueError(f"line distance {km_value:.2f} km exceeds upper bound {MAX_TRUNK_DISTANCE_KM:.0f} km")
    display_text = f"{numeric:g} {raw_unit.strip()} ({km_value:.2f} km)"
    return NormalizedQuantity(
        raw_value=numeric,
        raw_unit=raw_unit.strip(),
        canonical_value=km_value,
        canonical_unit="km",
        display_text=display_text,
    )


def _classify_error_code(message: str) -> str:
    lowered = message.lower()
    if "timestamp" in lowered or "dispatch_time" in lowered or "timezone" in lowered:
        return "INVALID_DISPATCH_TIME"
    if "weight_unit" in lowered or "weight unit" in lowered:
        return "UNSUPPORTED_WEIGHT_UNIT"
    if "distance_unit" in lowered or "distance unit" in lowered:
        return "UNSUPPORTED_DISTANCE_UNIT"
    if "cargo_weight" in lowered or "cargo weight" in lowered:
        return "INVALID_CARGO_WEIGHT"
    if "line_distance" in lowered or "line distance" in lowered:
        return "INVALID_LINE_DISTANCE"
    if "duplicate request_id" in lowered:
        return "DUPLICATE_REQUEST_ID"
    if "candidate_carrier_ids" in lowered:
        return "INVALID_CANDIDATE_LIST"
    return "MALFORMED_LANE_REQUEST"


class LaneRequestParser:
    def __init__(
        self,
        default_bucket_minutes: int = 30,
        default_contract_version: str = "v2",
    ) -> None:
        if default_bucket_minutes <= 0 or default_bucket_minutes > 1440:
            raise ValueError("default_bucket_minutes must be in [1, 1440]")
        self.default_bucket_minutes = default_bucket_minutes
        self.default_contract_version = default_contract_version

    def parse_single(
        self,
        payload: dict[str, Any],
        bucket_minutes: int | None = None,
    ) -> NormalizedLaneRequest:
        if not isinstance(payload, dict):
            raise ValueError("request record must be a JSON object")

        request_id = str(payload.get("request_id", "")).strip()
        lane_code = str(payload.get("lane_code", "")).strip()
        origin_hub = str(payload.get("origin_hub", "")).strip()
        destination_hub = str(payload.get("destination_hub", "")).strip()
        if not request_id:
            raise ValueError("missing required field: request_id")
        if not lane_code:
            raise ValueError("missing required field: lane_code")
        if not origin_hub or not destination_hub:
            raise ValueError("origin_hub and destination_hub are both required")

        raw_dispatch_time = payload.get("dispatch_time")
        dispatch_utc = parse_utc_timestamp(raw_dispatch_time)
        effective_bucket_minutes = bucket_minutes or self.default_bucket_minutes
        utc_bucket = compute_utc_bucket(dispatch_utc, effective_bucket_minutes)

        cargo_weight = normalize_weight_to_kg(
            payload.get("cargo_weight"),
            payload.get("weight_unit"),
        )
        line_distance = normalize_distance_to_km(
            payload.get("line_distance"),
            payload.get("distance_unit"),
        )

        tractor_type = str(payload.get("tractor_type") or "4x2_drop_hook").strip()
        if not tractor_type:
            tractor_type = "4x2_drop_hook"

        requested_contract_version = str(
            payload.get("requested_contract_version") or self.default_contract_version
        ).strip()

        raw_candidates = payload.get("candidate_carrier_ids", [])
        if not isinstance(raw_candidates, list):
            raise ValueError("candidate_carrier_ids must be a list of carrier IDs")
        dedup_candidates: list[str] = []
        seen_carriers: set[str] = set()
        for item in raw_candidates:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"candidate_carrier_ids contains invalid entry: {item!r}")
            carrier_id = item.strip()
            if carrier_id not in seen_carriers:
                seen_carriers.add(carrier_id)
                dedup_candidates.append(carrier_id)

        ton_km_demand = (cargo_weight.canonical_value / 1000.0) * line_distance.canonical_value
        dispatch_utc_iso = dispatch_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

        return NormalizedLaneRequest(
            request_id=request_id,
            lane_code=lane_code,
            origin_hub=origin_hub,
            destination_hub=destination_hub,
            dispatch_utc=dispatch_utc,
            dispatch_utc_iso=dispatch_utc_iso,
            raw_dispatch_time=str(raw_dispatch_time).strip(),
            utc_bucket=utc_bucket,
            bucket_minutes=effective_bucket_minutes,
            cargo_weight=cargo_weight,
            line_distance=line_distance,
            tractor_type=tractor_type,
            requested_contract_version=requested_contract_version,
            candidate_carrier_ids=tuple(dedup_candidates),
            ton_km_demand=ton_km_demand,
        )

    def parse_batch(
        self,
        records: Iterable[Any],
        bucket_minutes: int | None = None,
    ) -> RequestBatchResult:
        valid_requests: list[NormalizedLaneRequest] = []
        quarantined: list[QuarantinedRequest] = []
        seen_request_ids: set[str] = set()

        for idx, raw_record in enumerate(records):
            fallback_id = (
                str(raw_record.get("request_id", "")).strip()
                if isinstance(raw_record, dict)
                else f"ROW-{idx}"
            ) or f"ROW-{idx}"
            try:
                parsed = self.parse_single(raw_record, bucket_minutes=bucket_minutes)
                if parsed.request_id in seen_request_ids:
                    raise ValueError(f"duplicate request_id detected: {parsed.request_id}")
                seen_request_ids.add(parsed.request_id)
                valid_requests.append(parsed)
            except ValueError as exc:
                quarantined.append(
                    QuarantinedRequest(
                        index=idx,
                        request_id=fallback_id,
                        error_code=_classify_error_code(str(exc)),
                        reason=str(exc),
                        raw_payload=dict(raw_record) if isinstance(raw_record, dict) else {"raw": raw_record},
                    )
                )

        summary = self.summarize_requests(valid_requests)
        return RequestBatchResult(
            valid_requests=tuple(valid_requests),
            quarantined=tuple(quarantined),
            summary=summary,
        )

    def summarize_requests(
        self,
        requests: Iterable[NormalizedLaneRequest],
    ) -> UnitTotalsSummary:
        items = list(requests)
        total_weight_kg = sum(item.cargo_weight_kg for item in items)
        total_weight_tons = total_weight_kg / 1000.0
        total_distance_km = sum(item.line_distance_km for item in items)
        total_ton_km = sum(item.ton_km_demand for item in items)
        bucket_counts: dict[str, int] = {}
        for item in items:
            bucket_counts[item.utc_bucket] = bucket_counts.get(item.utc_bucket, 0) + 1

        return UnitTotalsSummary(
            valid_count=len(items),
            total_weight_kg=total_weight_kg,
            total_weight_tons=total_weight_tons,
            total_distance_km=total_distance_km,
            total_ton_km=total_ton_km,
            weight_display=f"{total_weight_tons:.3f} 吨 ({total_weight_kg:.2f} kg)",
            distance_display=f"{total_distance_km:.2f} km",
            bucket_counts=dict(sorted(bucket_counts.items())),
        )
