from __future__ import annotations

import unittest
from datetime import datetime, timezone

from freight_lane_features.dual_schema_migrator import (
    CanonicalCarrierFeature,
    TripMetricPoint,
)
from freight_lane_features.lane_request_schema import LaneRequestParser
from freight_lane_features.staleness_fallback import (
    HistoricalSettlement,
    StalenessFallbackEngine,
    StalenessPolicy,
    filter_causal_history,
)


def _make_online_feature(
    carrier_id: str,
    lane_code: str,
    snapshot_utc: datetime,
    quote: float = 0.39,
) -> CanonicalCarrierFeature:
    return CanonicalCarrierFeature(
        carrier_id=carrier_id,
        lane_code=lane_code,
        source_schema_version="v2",
        target_schema_version="v2",
        snapshot_utc=snapshot_utc,
        snapshot_utc_iso=snapshot_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        on_time_rate=0.95,
        quote_cny_per_ton_km=quote,
        tractor_capacity_kg=32000.0,
        empty_return_ratio=0.16,
        fleet_tags=("drop_hook",),
        drop_hook_turns_7d=6.0,
        recent_trip_metrics=(TripMetricPoint(0.95, 0.2, 0.93),),
        scaled_price_z=-0.15,
        capacity_index=1.0,
        cache_key="test-cache-key",
        cache_hit=False,
    )


class TestStalenessFallback(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = LaneRequestParser()
        self.request = self.parser.parse_single(
            {
                "request_id": "REQ-STALE-TEST",
                "lane_code": "SH-GZ-TRUNK-01",
                "origin_hub": "上海",
                "destination_hub": "广州",
                "dispatch_time": "2026-12-03T02:00:00Z",
                "cargo_weight": 18.0,
                "weight_unit": "吨",
                "line_distance": 1460,
                "distance_unit": "km",
                "tractor_type": "4x2_drop_hook",
                "candidate_carrier_ids": ["CAR-A"],
            }
        )
        self.policy = StalenessPolicy(
            max_staleness_sec=900.0,
            history_lookback_days=30,
            smoothing_prior_strength=3.0,
            global_prior={
                "on_time_rate": 0.91,
                "quote_cny_per_ton_km": 0.44,
                "tractor_capacity_kg": 30000.0,
                "empty_return_ratio": 0.24,
                "drop_hook_turns_7d": 4.2,
            },
        )
        self.engine = StalenessFallbackEngine(self.policy)
        self.base_history = [
            HistoricalSettlement.from_dict(
                {
                    "lane_code": "SH-GZ-TRUNK-01",
                    "tractor_type": "4x2_drop_hook",
                    "carrier_id": "CAR-HIST-1",
                    "event_utc": "2026-11-29T06:00:00Z",
                    "on_time_rate": 0.94,
                    "quote_cny_per_ton_km": 0.40,
                    "tractor_capacity_kg": 32000.0,
                    "empty_return_ratio": 0.18,
                    "drop_hook_turns_7d": 6.0,
                    "accepted_label": 1,
                }
            ),
            HistoricalSettlement.from_dict(
                {
                    "lane_code": "SH-GZ-TRUNK-01",
                    "tractor_type": "4x2_drop_hook",
                    "carrier_id": "CAR-HIST-2",
                    "event_utc": "2026-12-01T12:00:00Z",
                    "on_time_rate": 0.92,
                    "quote_cny_per_ton_km": 0.42,
                    "tractor_capacity_kg": 31000.0,
                    "empty_return_ratio": 0.20,
                    "drop_hook_turns_7d": 5.0,
                    "accepted_label": 1,
                }
            ),
        ]

    def test_trap42_modifying_future_records_does_not_alter_causal_prior(self) -> None:
        """TRAP-42: 修改或新增未来时刻数据绝不改变当前时刻的先验与兜底特征值。"""
        prior_clean = self.engine.compute_causal_prior(
            history=self.base_history,
            lane_code="SH-GZ-TRUNK-01",
            tractor_type="4x2_drop_hook",
            as_of_utc=self.request.dispatch_utc,
        )
        poisoned_future = self.base_history + [
            HistoricalSettlement.from_dict(
                {
                    "lane_code": "SH-GZ-TRUNK-01",
                    "tractor_type": "4x2_drop_hook",
                    "carrier_id": "CAR-FUTURE-POISON",
                    "event_utc": "2026-12-03T02:00:00Z",
                    "on_time_rate": 0.10,
                    "quote_cny_per_ton_km": 9.99,
                    "tractor_capacity_kg": 5000.0,
                    "empty_return_ratio": 0.95,
                    "drop_hook_turns_7d": 0.0,
                    "accepted_label": 0,
                }
            ),
            HistoricalSettlement.from_dict(
                {
                    "lane_code": "SH-GZ-TRUNK-01",
                    "tractor_type": "4x2_drop_hook",
                    "carrier_id": "CAR-FUTURE-2",
                    "event_utc": "2026-12-06T08:00:00Z",
                    "on_time_rate": 0.05,
                    "quote_cny_per_ton_km": 8.88,
                    "tractor_capacity_kg": 4000.0,
                    "empty_return_ratio": 0.99,
                    "drop_hook_turns_7d": 0.0,
                    "accepted_label": 0,
                }
            ),
        ]
        prior_with_future = self.engine.compute_causal_prior(
            history=poisoned_future,
            lane_code="SH-GZ-TRUNK-01",
            tractor_type="4x2_drop_hook",
            as_of_utc=self.request.dispatch_utc,
        )
        self.assertEqual(prior_with_future.future_records_excluded, 2)
        self.assertEqual(prior_clean.on_time_rate, prior_with_future.on_time_rate)
        self.assertEqual(prior_clean.quote_cny_per_ton_km, prior_with_future.quote_cny_per_ton_km)
        self.assertEqual(
            prior_clean.historical_acceptance_prior,
            prior_with_future.historical_acceptance_prior,
        )

    def test_trap42_future_online_snapshot_is_blocked_and_falls_back(self) -> None:
        """TRAP-42: 在线快照时间戳晚于请求时刻时拦截穿越并回退因果先验。"""
        future_snap = _make_online_feature(
            "CAR-FUTURE-SNAP",
            "SH-GZ-TRUNK-01",
            datetime(2026, 12, 3, 2, 15, tzinfo=timezone.utc),
            quote=0.25,
        )
        resolved = self.engine.resolve_candidate(
            self.request,
            "CAR-FUTURE-SNAP",
            future_snap,
            self.base_history,
        )
        self.assertTrue(resolved.is_degraded)
        self.assertEqual(resolved.degradation_reason, "FUTURE_SNAPSHOT_BLOCKED")
        self.assertEqual(resolved.feature.source_schema_version, "prior_fallback")

    def test_fresh_online_feature_passes_without_degradation(self) -> None:
        fresh_snap = _make_online_feature(
            "CAR-FRESH",
            "SH-GZ-TRUNK-01",
            datetime(2026, 12, 3, 1, 55, tzinfo=timezone.utc),
        )
        resolved = self.engine.resolve_candidate(
            self.request, "CAR-FRESH", fresh_snap, self.base_history
        )
        self.assertFalse(resolved.is_degraded)
        self.assertEqual(resolved.degradation_reason, "FRESH_ONLINE")
        self.assertAlmostEqual(resolved.staleness_sec or 0.0, 300.0)

    def test_upstream_timeout_falls_back_to_lane_tractor_prior(self) -> None:
        fresh_snap = _make_online_feature(
            "CAR-TIMEOUT",
            "SH-GZ-TRUNK-01",
            datetime(2026, 12, 3, 1, 55, tzinfo=timezone.utc),
        )
        resolved = self.engine.resolve_candidate(
            self.request,
            "CAR-TIMEOUT",
            fresh_snap,
            self.base_history,
            upstream_timeout=True,
        )
        self.assertTrue(resolved.is_degraded)
        self.assertEqual(resolved.degradation_reason, "UPSTREAM_TIMEOUT")
        self.assertEqual(resolved.prior_level, "lane_tractor_prior")

    def test_mild_staleness_blends_online_and_prior(self) -> None:
        stale_snap = _make_online_feature(
            "CAR-MILD-STALE",
            "SH-GZ-TRUNK-01",
            datetime(2026, 12, 3, 1, 40, tzinfo=timezone.utc),
            quote=0.35,
        )
        resolved = self.engine.resolve_candidate(
            self.request, "CAR-MILD-STALE", stale_snap, self.base_history
        )
        self.assertTrue(resolved.is_degraded)
        self.assertEqual(resolved.degradation_reason, "STALE_BLENDED_PRIOR")
        self.assertGreater(resolved.feature.quote_cny_per_ton_km, 0.35)

    def test_severe_staleness_uses_full_prior_fallback(self) -> None:
        very_old_snap = _make_online_feature(
            "CAR-OLD",
            "SH-GZ-TRUNK-01",
            datetime(2026, 12, 3, 0, 10, tzinfo=timezone.utc),
            quote=0.30,
        )
        resolved = self.engine.resolve_candidate(
            self.request, "CAR-OLD", very_old_snap, self.base_history
        )
        self.assertTrue(resolved.is_degraded)
        self.assertEqual(resolved.degradation_reason, "STALE_FULL_PRIOR_FALLBACK")
        self.assertEqual(resolved.feature.source_schema_version, "prior_fallback")

    def test_unknown_lane_falls_back_to_global_prior_and_respects_lookback(self) -> None:
        old_rows, excluded = filter_causal_history(
            self.base_history,
            as_of_utc=datetime(2026, 12, 3, 2, 0, tzinfo=timezone.utc),
            lookback_days=1,
        )
        self.assertEqual(excluded, 0)
        self.assertEqual(len(old_rows), 0)
        prior = self.engine.compute_causal_prior(
            history=self.base_history,
            lane_code="UNKNOWN-LANE-99",
            tractor_type="6x4_drop_hook",
            as_of_utc=self.request.dispatch_utc,
        )
        self.assertEqual(prior.prior_level, "global_prior")
        self.assertAlmostEqual(prior.quote_cny_per_ton_km, 0.44)
