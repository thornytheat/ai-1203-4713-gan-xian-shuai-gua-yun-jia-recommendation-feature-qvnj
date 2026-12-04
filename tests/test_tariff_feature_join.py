from __future__ import annotations

import unittest
from datetime import datetime, timezone

from freight_lane_features.dual_schema_migrator import (
    CanonicalCarrierFeature,
    TripMetricPoint,
)
from freight_lane_features.lane_request_schema import LaneRequestParser
from freight_lane_features.staleness_fallback import ResolvedCarrierFeature
from freight_lane_features.tariff_feature_join import (
    FEATURE_ORDER,
    FeatureJoinConfig,
    TariffFeatureJoiner,
    TariffRateCard,
    estimate_tariff_quote,
    pack_dynamic_sequence_batch,
)


def _build_candidate(
    carrier_id: str,
    quote: float,
    seq_len: int,
    capacity_kg: float = 32000.0,
    tags: tuple[str, ...] = ("drop_hook",),
) -> ResolvedCarrierFeature:
    points = tuple(
        TripMetricPoint(
            on_time=max(0.75, 0.98 - idx * 0.03),
            delay_hours=0.15 + idx * 0.2,
            score=max(0.70, 0.96 - idx * 0.04),
        )
        for idx in range(seq_len)
    )
    feat = CanonicalCarrierFeature(
        carrier_id=carrier_id,
        lane_code="SH-GZ-TRUNK-01",
        source_schema_version="v2",
        target_schema_version="v2",
        snapshot_utc=datetime(2026, 12, 3, 1, 55, tzinfo=timezone.utc),
        snapshot_utc_iso="2026-12-03T01:55:00Z",
        on_time_rate=0.95,
        quote_cny_per_ton_km=quote,
        tractor_capacity_kg=capacity_kg,
        empty_return_ratio=0.16,
        fleet_tags=tags,
        drop_hook_turns_7d=6.2,
        recent_trip_metrics=points,
        scaled_price_z=(quote - 0.42) / 0.18,
        capacity_index=capacity_kg / 32000.0,
        cache_key=f"cache-{carrier_id}",
        cache_hit=False,
    )
    return ResolvedCarrierFeature(
        feature=feat,
        is_degraded=False,
        degradation_reason="FRESH_ONLINE",
        staleness_sec=300.0,
        prior_level="none",
        future_records_excluded=0,
        historical_acceptance_prior=0.72,
    )


class TestTariffFeatureJoin(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = LaneRequestParser()
        self.request = self.parser.parse_single(
            {
                "request_id": "REQ-JOIN-01",
                "lane_code": "SH-GZ-TRUNK-01",
                "origin_hub": "上海嘉定分拨中心",
                "destination_hub": "广州白云甩挂站",
                "dispatch_time": "2026-12-03T02:00:00Z",
                "cargo_weight": 18.5,
                "weight_unit": "吨",
                "line_distance": 1460,
                "distance_unit": "km",
                "candidate_carrier_ids": ["C1"],
            }
        )
        self.rate_card = TariffRateCard(
            lane_code="SH-GZ-TRUNK-01",
            origin_hub="上海嘉定分拨中心",
            destination_hub="广州白云甩挂站",
            standard_distance_km=1460.0,
            base_hook_fee_cny=680.0,
            benchmark_cny_per_ton_km=0.41,
            trailer_swap_subsidy_cny=220.0,
            return_load_discount_rate=0.08,
            sla_hours=24.0,
            max_legal_payload_kg=34000.0,
        )
        self.joiner = TariffFeatureJoiner(
            FeatureJoinConfig(
                max_sequence_len=6,
                pad_value=-999.0,
                feature_means={},
                feature_stds={},
            )
        )

    def test_trap53_batch8_mixed_length_padding_matches_batch1_within_1e6(self) -> None:
        """TRAP-53: batch=8 混长短序列动态 Padding 拼批与 batch=1 逐条拼接结果误差 < 1e-6。"""
        seq_lengths = [0, 1, 2, 3, 5, 6, 1, 4]
        candidates = [
            _build_candidate(f"CAR-MIX-{idx}", quote=0.38 + idx * 0.01, seq_len=length)
            for idx, length in enumerate(seq_lengths)
        ]
        batch_vectors = self.joiner.join_batch(self.request, self.rate_card, candidates)
        single_vectors = [
            self.joiner.join_single(self.request, self.rate_card, candidate)
            for candidate in candidates
        ]
        self.assertEqual(len(batch_vectors), 8)
        for batch_vec, single_vec in zip(batch_vectors, single_vectors):
            self.assertEqual(batch_vec.carrier_id, single_vec.carrier_id)
            self.assertEqual(batch_vec.vector_digest, single_vec.vector_digest)
            for key in FEATURE_ORDER:
                self.assertLess(
                    abs(batch_vec.raw_features[key] - single_vec.raw_features[key]),
                    1e-6,
                )
                self.assertLess(
                    abs(batch_vec.normalized_features[key] - single_vec.normalized_features[key]),
                    1e-6,
                )

    def test_trap53_nonzero_pad_sentinel_never_leaks_into_pooled_features(self) -> None:
        """TRAP-53: 极端 pad 占位值 (-999.0) 在严格掩码传播下绝不污染有效序列池化值。"""
        short_candidate = _build_candidate("CAR-SHORT", quote=0.40, seq_len=1)
        long_candidate = _build_candidate("CAR-LONG", quote=0.40, seq_len=6)
        paired = self.joiner.join_batch(
            self.request, self.rate_card, [short_candidate, long_candidate]
        )
        short_vec = paired[0]
        self.assertGreater(short_vec.raw_features["seq_mean_on_time"], 0.9)
        self.assertGreater(short_vec.raw_features["seq_weighted_score"], 0.9)
        self.assertLess(short_vec.raw_features["seq_mean_delay_norm"], 0.5)

    def test_pack_dynamic_sequence_batch_clips_and_builds_exact_masks(self) -> None:
        cands = [
            _build_candidate("C-ZERO", 0.40, seq_len=0),
            _build_candidate("C-OVER", 0.40, seq_len=9),
        ]
        packed = pack_dynamic_sequence_batch(cands, max_sequence_len=6, pad_value=-1.0)
        self.assertEqual(packed.batch_max_len, 6)
        self.assertEqual(packed.effective_lengths, (0, 6))
        self.assertEqual(packed.valid_masks[0], (0, 0, 0, 0, 0, 0))
        self.assertEqual(packed.valid_masks[1], (1, 1, 1, 1, 1, 1))

    def test_drop_hook_subsidy_reduces_estimated_quote(self) -> None:
        drop_hook_cand = _build_candidate("C-DH", 0.41, seq_len=2, tags=("drop_hook",))
        regular_cand = _build_candidate("C-REG", 0.41, seq_len=2, tags=("standard",))
        quote_dh, _ = estimate_tariff_quote(self.request, self.rate_card, drop_hook_cand)
        quote_reg, _ = estimate_tariff_quote(self.request, self.rate_card, regular_cand)
        self.assertAlmostEqual(quote_reg - quote_dh, 220.0, places=4)

    def test_overload_candidate_marks_capacity_insufficient(self) -> None:
        small_truck = _build_candidate("C-SMALL", 0.39, seq_len=2, capacity_kg=12000.0)
        vec = self.joiner.join_single(self.request, self.rate_card, small_truck)
        self.assertFalse(vec.capacity_sufficient)
        self.assertLess(vec.raw_features["capacity_headroom"], 0.0)

    def test_empty_candidate_batch_returns_empty_list(self) -> None:
        self.assertEqual(self.joiner.join_batch(self.request, self.rate_card, []), [])

    def test_vector_digest_changes_when_quote_changes(self) -> None:
        cand_a = _build_candidate("C-DIGEST", 0.39, seq_len=2)
        cand_b = _build_candidate("C-DIGEST", 0.45, seq_len=2)
        vec_a = self.joiner.join_single(self.request, self.rate_card, cand_a)
        vec_b = self.joiner.join_single(self.request, self.rate_card, cand_b)
        self.assertNotEqual(vec_a.vector_digest, vec_b.vector_digest)
