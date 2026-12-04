from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from freight_lane_features.dual_schema_migrator import CanonicalCarrierFeature


@dataclass(frozen=True)
class HistoricalSettlement:
    lane_code: str
    tractor_type: str
    carrier_id: str
    event_utc: datetime
    on_time_rate: float
    quote_cny_per_ton_km: float
    tractor_capacity_kg: float
    empty_return_ratio: float
    drop_hook_turns_7d: float
    accepted_label: int

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "HistoricalSettlement":
        raw_ts = str(raw["event_utc"]).strip()
        if raw_ts.endswith("Z") or raw_ts.endswith("z"):
            raw_ts = raw_ts[:-1] + "+00:00"
        event_dt = datetime.fromisoformat(raw_ts).astimezone(timezone.utc)
        return cls(
            lane_code=str(raw["lane_code"]).strip(),
            tractor_type=str(raw.get("tractor_type", "4x2_drop_hook")).strip(),
            carrier_id=str(raw["carrier_id"]).strip(),
            event_utc=event_dt,
            on_time_rate=float(raw["on_time_rate"]),
            quote_cny_per_ton_km=float(raw["quote_cny_per_ton_km"]),
            tractor_capacity_kg=float(raw["tractor_capacity_kg"]),
            empty_return_ratio=float(raw["empty_return_ratio"]),
            drop_hook_turns_7d=float(raw.get("drop_hook_turns_7d", 4.0)),
            accepted_label=int(raw.get("accepted_label", 0)),
        )


@dataclass(frozen=True)
class StalenessPolicy:
    max_staleness_sec: float
    history_lookback_days: int
    smoothing_prior_strength: float
    global_prior: dict[str, float]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "StalenessPolicy":
        return cls(
            max_staleness_sec=float(raw.get("max_staleness_sec", 900.0)),
            history_lookback_days=int(raw.get("history_lookback_days", 30)),
            smoothing_prior_strength=float(raw.get("smoothing_prior_strength", 3.0)),
            global_prior={
                str(key): float(val)
                for key, val in (raw.get("global_prior") or {}).items()
            },
        )


@dataclass(frozen=True)
class PriorSnapshot:
    prior_level: str
    sample_count: int
    future_records_excluded: int
    window_start_iso: str
    window_end_iso: str
    on_time_rate: float
    quote_cny_per_ton_km: float
    tractor_capacity_kg: float
    empty_return_ratio: float
    drop_hook_turns_7d: float
    historical_acceptance_prior: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "prior_level": self.prior_level,
            "sample_count": self.sample_count,
            "future_records_excluded": self.future_records_excluded,
            "window_start_iso": self.window_start_iso,
            "window_end_iso": self.window_end_iso,
            "on_time_rate": round(self.on_time_rate, 6),
            "quote_cny_per_ton_km": round(self.quote_cny_per_ton_km, 6),
            "tractor_capacity_kg": round(self.tractor_capacity_kg, 2),
            "empty_return_ratio": round(self.empty_return_ratio, 6),
            "drop_hook_turns_7d": round(self.drop_hook_turns_7d, 4),
            "historical_acceptance_prior": round(self.historical_acceptance_prior, 6),
        }


@dataclass(frozen=True)
class ResolvedCarrierFeature:
    feature: CanonicalCarrierFeature
    is_degraded: bool
    degradation_reason: str
    staleness_sec: float | None
    prior_level: str
    future_records_excluded: int
    historical_acceptance_prior: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "carrier_id": self.feature.carrier_id,
            "lane_code": self.feature.lane_code,
            "is_degraded": self.is_degraded,
            "degradation_reason": self.degradation_reason,
            "staleness_sec": round(self.staleness_sec, 2) if self.staleness_sec is not None else None,
            "prior_level": self.prior_level,
            "future_records_excluded": self.future_records_excluded,
            "historical_acceptance_prior": round(self.historical_acceptance_prior, 6),
            "feature": self.feature.to_dict(),
        }
