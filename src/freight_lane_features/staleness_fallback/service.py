from __future__ import annotations

import hashlib
import math
from datetime import datetime, timedelta, timezone
from typing import Sequence

from freight_lane_features.dual_schema_migrator import (
    CanonicalCarrierFeature,
    TripMetricPoint,
)
from freight_lane_features.lane_request_schema import NormalizedLaneRequest
from freight_lane_features.staleness_fallback.contracts import (
    HistoricalSettlement,
    PriorSnapshot,
    ResolvedCarrierFeature,
    StalenessPolicy,
)

DEFAULT_GLOBAL_PRIOR: dict[str, float] = {
    "on_time_rate": 0.91,
    "quote_cny_per_ton_km": 0.44,
    "tractor_capacity_kg": 30000.0,
    "empty_return_ratio": 0.24,
    "drop_hook_turns_7d": 4.2,
    "accepted_label": 0.50,
}


def filter_causal_history(
    history: Sequence[HistoricalSettlement],
    as_of_utc: datetime,
    lookback_days: int,
) -> tuple[list[HistoricalSettlement], int]:
    if as_of_utc.tzinfo is None:
        raise ValueError("as_of_utc must be timezone-aware")
    ref_utc = as_of_utc.astimezone(timezone.utc)
    window_start = ref_utc - timedelta(days=max(1, lookback_days))
    causal_rows: list[HistoricalSettlement] = []
    future_excluded = 0
    for row in history:
        event_utc = row.event_utc.astimezone(timezone.utc)
        if event_utc >= ref_utc:
            future_excluded += 1
            continue
        if event_utc >= window_start:
            causal_rows.append(row)
    return causal_rows, future_excluded


def _smoothed_mean(
    values: Sequence[float],
    global_value: float,
    prior_strength: float,
) -> float:
    sample_size = len(values)
    if sample_size == 0:
        return global_value
    total = sum(values)
    return (total + prior_strength * global_value) / (sample_size + prior_strength)


class StalenessFallbackEngine:
    def __init__(self, policy: StalenessPolicy) -> None:
        self.policy = policy
        merged_prior = dict(DEFAULT_GLOBAL_PRIOR)
        merged_prior.update(policy.global_prior)
        self._global_prior = merged_prior

    def compute_causal_prior(
        self,
        history: Sequence[HistoricalSettlement],
        lane_code: str,
        tractor_type: str,
        as_of_utc: datetime,
        exclude_carrier_id: str | None = None,
    ) -> PriorSnapshot:
        ref_utc = as_of_utc.astimezone(timezone.utc)
        window_start = ref_utc - timedelta(days=max(1, self.policy.history_lookback_days))
        causal_rows, future_excluded = filter_causal_history(
            history=history,
            as_of_utc=ref_utc,
            lookback_days=self.policy.history_lookback_days,
        )
        if exclude_carrier_id:
            oof_rows = [row for row in causal_rows if row.carrier_id != exclude_carrier_id]
        else:
            oof_rows = causal_rows

        lane_tractor_rows = [
            row
            for row in oof_rows
            if row.lane_code == lane_code and row.tractor_type == tractor_type
        ]
        lane_rows = [row for row in oof_rows if row.lane_code == lane_code]

        if lane_tractor_rows:
            selected = lane_tractor_rows
            prior_level = "lane_tractor_prior"
        elif lane_rows:
            selected = lane_rows
            prior_level = "lane_prior"
        else:
            selected = []
            prior_level = "global_prior"

        strength = max(0.0, self.policy.smoothing_prior_strength)
        on_time = _smoothed_mean(
            [row.on_time_rate for row in selected],
            self._global_prior["on_time_rate"],
            strength,
        )
        quote = _smoothed_mean(
            [row.quote_cny_per_ton_km for row in selected],
            self._global_prior["quote_cny_per_ton_km"],
            strength,
        )
        capacity = _smoothed_mean(
            [row.tractor_capacity_kg for row in selected],
            self._global_prior["tractor_capacity_kg"],
            strength,
        )
        empty_ratio = _smoothed_mean(
            [row.empty_return_ratio for row in selected],
            self._global_prior["empty_return_ratio"],
            strength,
        )
        turns_7d = _smoothed_mean(
            [row.drop_hook_turns_7d for row in selected],
            self._global_prior["drop_hook_turns_7d"],
            strength,
        )
        accept_prior = _smoothed_mean(
            [float(row.accepted_label) for row in selected],
            self._global_prior["accepted_label"],
            strength,
        )

        return PriorSnapshot(
            prior_level=prior_level,
            sample_count=len(selected),
            future_records_excluded=future_excluded,
            window_start_iso=window_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            window_end_iso=ref_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            on_time_rate=on_time,
            quote_cny_per_ton_km=quote,
            tractor_capacity_kg=capacity,
            empty_return_ratio=empty_ratio,
            drop_hook_turns_7d=turns_7d,
            historical_acceptance_prior=accept_prior,
        )

    def _build_prior_feature(
        self,
        carrier_id: str,
        request: NormalizedLaneRequest,
        prior: PriorSnapshot,
        reason: str,
    ) -> CanonicalCarrierFeature:
        digest_seed = f"prior|{carrier_id}|{request.lane_code}|{request.dispatch_utc_iso}|{reason}"
        cache_key = hashlib.sha256(digest_seed.encode("utf-8")).hexdigest()
        synthetic_point = TripMetricPoint(
            on_time=prior.on_time_rate,
            delay_hours=round(max(0.0, (1.0 - prior.on_time_rate) * 3.5), 4),
            score=prior.on_time_rate,
        )
        return CanonicalCarrierFeature(
            carrier_id=carrier_id,
            lane_code=request.lane_code,
            source_schema_version="prior_fallback",
            target_schema_version=request.requested_contract_version,
            snapshot_utc=request.dispatch_utc,
            snapshot_utc_iso=request.dispatch_utc_iso,
            on_time_rate=prior.on_time_rate,
            quote_cny_per_ton_km=prior.quote_cny_per_ton_km,
            tractor_capacity_kg=prior.tractor_capacity_kg,
            empty_return_ratio=prior.empty_return_ratio,
            fleet_tags=("fallback_prior", prior.prior_level),
            drop_hook_turns_7d=prior.drop_hook_turns_7d,
            recent_trip_metrics=(synthetic_point,),
            scaled_price_z=(prior.quote_cny_per_ton_km - 0.42) / 0.18,
            capacity_index=prior.tractor_capacity_kg / 32000.0,
            cache_key=cache_key,
            cache_hit=False,
            applied_migrations=(f"fallback:{reason}",),
        )

    def resolve_candidate(
        self,
        request: NormalizedLaneRequest,
        carrier_id: str,
        online_feature: CanonicalCarrierFeature | None,
        history: Sequence[HistoricalSettlement],
        upstream_timeout: bool = False,
    ) -> ResolvedCarrierFeature:
        prior = self.compute_causal_prior(
            history=history,
            lane_code=request.lane_code,
            tractor_type=request.tractor_type,
            as_of_utc=request.dispatch_utc,
            exclude_carrier_id=carrier_id,
        )

        if upstream_timeout or online_feature is None:
            reason = "UPSTREAM_TIMEOUT" if upstream_timeout else "MISSING_ONLINE_FEATURE"
            fallback_feature = self._build_prior_feature(carrier_id, request, prior, reason)
            return ResolvedCarrierFeature(
                feature=fallback_feature,
                is_degraded=True,
                degradation_reason=reason,
                staleness_sec=None,
                prior_level=prior.prior_level,
                future_records_excluded=prior.future_records_excluded,
                historical_acceptance_prior=prior.historical_acceptance_prior,
            )

        staleness_sec = (request.dispatch_utc - online_feature.snapshot_utc).total_seconds()
        if staleness_sec < 0.0:
            reason = "FUTURE_SNAPSHOT_BLOCKED"
            fallback_feature = self._build_prior_feature(carrier_id, request, prior, reason)
            return ResolvedCarrierFeature(
                feature=fallback_feature,
                is_degraded=True,
                degradation_reason=reason,
                staleness_sec=staleness_sec,
                prior_level=prior.prior_level,
                future_records_excluded=prior.future_records_excluded + 1,
                historical_acceptance_prior=prior.historical_acceptance_prior,
            )

        if staleness_sec > self.policy.max_staleness_sec:
            excess_ratio = (staleness_sec - self.policy.max_staleness_sec) / max(
                1.0, self.policy.max_staleness_sec
            )
            if excess_ratio >= 1.0:
                fallback_feature = self._build_prior_feature(
                    carrier_id, request, prior, "STALE_FULL_PRIOR_FALLBACK"
                )
                return ResolvedCarrierFeature(
                    feature=fallback_feature,
                    is_degraded=True,
                    degradation_reason="STALE_FULL_PRIOR_FALLBACK",
                    staleness_sec=staleness_sec,
                    prior_level=prior.prior_level,
                    future_records_excluded=prior.future_records_excluded,
                    historical_acceptance_prior=prior.historical_acceptance_prior,
                )

            online_weight = math.exp(-2.0 * excess_ratio)
            prior_weight = 1.0 - online_weight
            blended_on_time = online_weight * online_feature.on_time_rate + prior_weight * prior.on_time_rate
            blended_quote = (
                online_weight * online_feature.quote_cny_per_ton_km
                + prior_weight * prior.quote_cny_per_ton_km
            )
            blended_cap = (
                online_weight * online_feature.tractor_capacity_kg
                + prior_weight * prior.tractor_capacity_kg
            )
            blended_empty = (
                online_weight * online_feature.empty_return_ratio
                + prior_weight * prior.empty_return_ratio
            )
            blended_turns = (
                online_weight * online_feature.drop_hook_turns_7d
                + prior_weight * prior.drop_hook_turns_7d
            )
            blended = CanonicalCarrierFeature(
                carrier_id=online_feature.carrier_id,
                lane_code=online_feature.lane_code,
                source_schema_version=online_feature.source_schema_version,
                target_schema_version=online_feature.target_schema_version,
                snapshot_utc=online_feature.snapshot_utc,
                snapshot_utc_iso=online_feature.snapshot_utc_iso,
                on_time_rate=blended_on_time,
                quote_cny_per_ton_km=blended_quote,
                tractor_capacity_kg=blended_cap,
                empty_return_ratio=blended_empty,
                fleet_tags=online_feature.fleet_tags + ("stale_blended",),
                drop_hook_turns_7d=blended_turns,
                recent_trip_metrics=online_feature.recent_trip_metrics,
                scaled_price_z=(blended_quote - 0.42) / 0.18,
                capacity_index=blended_cap / 32000.0,
                cache_key=online_feature.cache_key,
                cache_hit=online_feature.cache_hit,
                applied_migrations=online_feature.applied_migrations + ("fallback:STALE_BLENDED_PRIOR",),
            )
            return ResolvedCarrierFeature(
                feature=blended,
                is_degraded=True,
                degradation_reason="STALE_BLENDED_PRIOR",
                staleness_sec=staleness_sec,
                prior_level=prior.prior_level,
                future_records_excluded=prior.future_records_excluded,
                historical_acceptance_prior=prior.historical_acceptance_prior,
            )

        return ResolvedCarrierFeature(
            feature=online_feature,
            is_degraded=False,
            degradation_reason="FRESH_ONLINE",
            staleness_sec=staleness_sec,
            prior_level="none",
            future_records_excluded=prior.future_records_excluded,
            historical_acceptance_prior=prior.historical_acceptance_prior,
        )
