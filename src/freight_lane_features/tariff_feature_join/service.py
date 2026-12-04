from __future__ import annotations

import hashlib
import json
import math
from typing import Sequence

from freight_lane_features.lane_request_schema import NormalizedLaneRequest
from freight_lane_features.staleness_fallback import ResolvedCarrierFeature
from freight_lane_features.tariff_feature_join.contracts import (
    FEATURE_ORDER,
    FeatureJoinConfig,
    JoinedCarrierVector,
    PaddedSequenceBatch,
    TariffRateCard,
)

DEFAULT_MEANS: dict[str, float] = {
    "price_competitiveness": 0.05,
    "on_time_rate": 0.92,
    "capacity_headroom": 0.35,
    "empty_return_saving": 0.76,
    "drop_hook_cadence": 0.65,
    "seq_mean_on_time": 0.91,
    "seq_mean_delay_norm": 0.12,
    "seq_weighted_score": 0.88,
}

DEFAULT_STDS: dict[str, float] = {
    "price_competitiveness": 0.28,
    "on_time_rate": 0.06,
    "capacity_headroom": 0.22,
    "empty_return_saving": 0.14,
    "drop_hook_cadence": 0.25,
    "seq_mean_on_time": 0.07,
    "seq_mean_delay_norm": 0.15,
    "seq_weighted_score": 0.09,
}


def estimate_tariff_quote(
    request: NormalizedLaneRequest,
    rate_card: TariffRateCard,
    resolved: ResolvedCarrierFeature,
) -> tuple[float, float]:
    feature = resolved.feature
    ton_km = request.ton_km_demand
    benchmark_quote = (
        rate_card.base_hook_fee_cny
        + ton_km * rate_card.benchmark_cny_per_ton_km
        - rate_card.trailer_swap_subsidy_cny * 0.5
    )
    has_drop_hook = "drop_hook" in feature.fleet_tags
    subsidy = rate_card.trailer_swap_subsidy_cny if has_drop_hook else 0.0
    return_discount = (
        rate_card.return_load_discount_rate
        * max(0.0, 1.0 - feature.empty_return_ratio)
    )
    raw_linehaul = ton_km * feature.quote_cny_per_ton_km
    estimated_quote = (
        rate_card.base_hook_fee_cny
        + raw_linehaul * (1.0 - return_discount)
        - subsidy
    )
    return max(100.0, estimated_quote), max(100.0, benchmark_quote)


def pack_dynamic_sequence_batch(
    resolved_list: Sequence[ResolvedCarrierFeature],
    max_sequence_len: int = 6,
    pad_value: float = 0.0,
) -> PaddedSequenceBatch:
    if max_sequence_len <= 0:
        raise ValueError("max_sequence_len must be positive")
    clipped_sequences: list[list[tuple[float, float, float]]] = []
    lengths: list[int] = []
    carrier_ids: list[str] = []

    for resolved in resolved_list:
        carrier_ids.append(resolved.feature.carrier_id)
        raw_points = resolved.feature.recent_trip_metrics[:max_sequence_len]
        step_rows = [
            (point.on_time, min(1.0, point.delay_hours / 4.0), point.score)
            for point in raw_points
        ]
        clipped_sequences.append(step_rows)
        lengths.append(len(step_rows))

    batch_max_len = max(lengths) if lengths else 0
    pad_step = (pad_value, pad_value, pad_value)
    padded_steps: list[tuple[tuple[float, float, float], ...]] = []
    valid_masks: list[tuple[int, ...]] = []

    for step_rows in clipped_sequences:
        valid_len = len(step_rows)
        pad_needed = batch_max_len - valid_len
        padded_row = tuple(step_rows) + (pad_step,) * pad_needed
        mask_row = (1,) * valid_len + (0,) * pad_needed
        padded_steps.append(padded_row)
        valid_masks.append(mask_row)

    return PaddedSequenceBatch(
        carrier_ids=tuple(carrier_ids),
        padded_steps=tuple(padded_steps),
        valid_masks=tuple(valid_masks),
        effective_lengths=tuple(lengths),
        batch_max_len=batch_max_len,
        pad_value=pad_value,
    )


def pool_masked_sequence_batch(
    batch: PaddedSequenceBatch,
    resolved_list: Sequence[ResolvedCarrierFeature],
) -> list[dict[str, float]]:
    pooled_rows: list[dict[str, float]] = []
    for row_idx, steps in enumerate(batch.padded_steps):
        mask_row = batch.valid_masks[row_idx]
        fallback_on_time = resolved_list[row_idx].feature.on_time_rate
        valid_count = 0.0
        sum_on_time = 0.0
        sum_delay = 0.0
        weighted_score_num = 0.0
        weighted_score_den = 0.0
        valid_pos = 0

        for step_idx, step_tuple in enumerate(steps):
            mask_bit = mask_row[step_idx]
            if mask_bit == 0:
                continue
            on_time_val, delay_norm_val, score_val = step_tuple
            recency_weight = math.exp(-0.22 * valid_pos)
            valid_count += 1.0
            sum_on_time += on_time_val
            sum_delay += delay_norm_val
            weighted_score_num += score_val * recency_weight
            weighted_score_den += recency_weight
            valid_pos += 1

        if valid_count == 0.0:
            pooled_rows.append(
                {
                    "seq_mean_on_time": fallback_on_time,
                    "seq_mean_delay_norm": max(0.0, (1.0 - fallback_on_time) * 0.85),
                    "seq_weighted_score": fallback_on_time * 0.96,
                }
            )
        else:
            pooled_rows.append(
                {
                    "seq_mean_on_time": sum_on_time / valid_count,
                    "seq_mean_delay_norm": sum_delay / valid_count,
                    "seq_weighted_score": weighted_score_num / weighted_score_den,
                }
            )
    return pooled_rows


class TariffFeatureJoiner:
    def __init__(self, config: FeatureJoinConfig) -> None:
        self.config = config
        merged_means = dict(DEFAULT_MEANS)
        merged_means.update(config.feature_means)
        merged_stds = dict(DEFAULT_STDS)
        merged_stds.update(config.feature_stds)
        self._means = merged_means
        self._stds = {key: max(1e-6, val) for key, val in merged_stds.items()}

    def _standardize_fixed(self, raw_features: dict[str, float]) -> dict[str, float]:
        normalized: dict[str, float] = {}
        for name in FEATURE_ORDER:
            raw_val = raw_features[name]
            mean_val = self._means[name]
            std_val = self._stds[name]
            normalized[name] = (raw_val - mean_val) / std_val
        return normalized

    def join_batch(
        self,
        request: NormalizedLaneRequest,
        rate_card: TariffRateCard,
        resolved_candidates: Sequence[ResolvedCarrierFeature],
        quote_overrides: dict[str, float] | None = None,
    ) -> list[JoinedCarrierVector]:
        if not resolved_candidates:
            return []

        padded_batch = pack_dynamic_sequence_batch(
            resolved_candidates,
            max_sequence_len=self.config.max_sequence_len,
            pad_value=self.config.pad_value,
        )
        pooled_sequences = pool_masked_sequence_batch(padded_batch, resolved_candidates)
        vectors: list[JoinedCarrierVector] = []
        overrides = quote_overrides or {}

        for idx, resolved in enumerate(resolved_candidates):
            feature = resolved.feature
            estimated_quote, benchmark_quote = estimate_tariff_quote(
                request, rate_card, resolved
            )
            # 往返配对锁价链路传入「实际能兑现的运价」覆盖统计折扣报价；
            # 缺省（既有链路）时保持原公式与输出完全不变。
            override = overrides.get(feature.carrier_id)
            if override is not None:
                estimated_quote = max(100.0, float(override))
            price_competitiveness = (benchmark_quote - estimated_quote) / max(1.0, benchmark_quote)
            capacity_sufficient = feature.tractor_capacity_kg >= request.cargo_weight_kg
            capacity_headroom = (
                feature.tractor_capacity_kg - request.cargo_weight_kg
            ) / max(1000.0, rate_card.max_legal_payload_kg)
            empty_return_saving = 1.0 - feature.empty_return_ratio
            drop_hook_cadence = feature.drop_hook_turns_7d / 10.0

            seq_stats = pooled_sequences[idx]
            raw_features: dict[str, float] = {
                "price_competitiveness": price_competitiveness,
                "on_time_rate": feature.on_time_rate,
                "capacity_headroom": capacity_headroom,
                "empty_return_saving": empty_return_saving,
                "drop_hook_cadence": drop_hook_cadence,
                "seq_mean_on_time": seq_stats["seq_mean_on_time"],
                "seq_mean_delay_norm": seq_stats["seq_mean_delay_norm"],
                "seq_weighted_score": seq_stats["seq_weighted_score"],
            }
            normalized_features = self._standardize_fixed(raw_features)
            digest_payload = {
                "request_id": request.request_id,
                "carrier_id": feature.carrier_id,
                "raw": {key: round(val, 8) for key, val in raw_features.items()},
                "norm": {key: round(val, 8) for key, val in normalized_features.items()},
                "cache_key": feature.cache_key,
                "degradation": resolved.degradation_reason,
            }
            vector_digest = hashlib.sha256(
                json.dumps(digest_payload, sort_keys=True).encode("utf-8")
            ).hexdigest()

            vectors.append(
                JoinedCarrierVector(
                    request_id=request.request_id,
                    carrier_id=feature.carrier_id,
                    lane_code=request.lane_code,
                    estimated_quote_cny=estimated_quote,
                    benchmark_quote_cny=benchmark_quote,
                    quote_cny_per_ton_km=feature.quote_cny_per_ton_km,
                    raw_features=raw_features,
                    normalized_features=normalized_features,
                    sequence_length=padded_batch.effective_lengths[idx],
                    is_degraded=resolved.is_degraded,
                    degradation_reason=resolved.degradation_reason,
                    source_schema_version=feature.source_schema_version,
                    target_schema_version=feature.target_schema_version,
                    feature_cache_key=feature.cache_key,
                    capacity_sufficient=capacity_sufficient,
                    vector_digest=vector_digest,
                )
            )
        return vectors

    def join_single(
        self,
        request: NormalizedLaneRequest,
        rate_card: TariffRateCard,
        resolved_candidate: ResolvedCarrierFeature,
    ) -> JoinedCarrierVector:
        return self.join_batch(request, rate_card, [resolved_candidate])[0]
