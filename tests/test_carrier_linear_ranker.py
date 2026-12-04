from __future__ import annotations

import unittest

from freight_lane_features.carrier_linear_ranker import (
    CarrierLinearRanker,
    OodGuardConfig,
    RankerConfig,
    compute_ece,
    fit_temperature_scaling,
    stable_sigmoid,
)
from freight_lane_features.tariff_feature_join import JoinedCarrierVector


def _make_vector(
    carrier_id: str,
    quote_unit: float = 0.40,
    estimated_quote: float = 10500.0,
    price_z: float = 0.5,
    on_time_z: float = 0.6,
    is_degraded: bool = False,
    capacity_sufficient: bool = True,
) -> JoinedCarrierVector:
    return JoinedCarrierVector(
        request_id="REQ-RANK-1",
        carrier_id=carrier_id,
        lane_code="SH-GZ-TRUNK-01",
        estimated_quote_cny=estimated_quote,
        benchmark_quote_cny=11200.0,
        quote_cny_per_ton_km=quote_unit,
        raw_features={
            "price_competitiveness": 0.06,
            "on_time_rate": 0.95,
            "capacity_headroom": 0.35,
            "empty_return_saving": 0.82,
            "drop_hook_cadence": 0.70,
            "seq_mean_on_time": 0.95,
            "seq_mean_delay_norm": 0.08,
            "seq_weighted_score": 0.93,
        },
        normalized_features={
            "price_competitiveness": price_z,
            "on_time_rate": on_time_z,
            "capacity_headroom": 0.2,
            "empty_return_saving": 0.4,
            "drop_hook_cadence": 0.3,
            "seq_mean_on_time": 0.5,
            "seq_mean_delay_norm": -0.2,
            "seq_weighted_score": 0.4,
        },
        sequence_length=3,
        is_degraded=is_degraded,
        degradation_reason="STALE_FULL_PRIOR_FALLBACK" if is_degraded else "FRESH_ONLINE",
        source_schema_version="v2",
        target_schema_version="v2",
        feature_cache_key=f"key-{carrier_id}",
        capacity_sufficient=capacity_sufficient,
        vector_digest=f"digest-{carrier_id}",
    )


class TestCarrierLinearRanker(unittest.TestCase):
    def setUp(self) -> None:
        self.config = RankerConfig(
            temperature=2.35,
            bias=0.15,
            weights={
                "price_competitiveness": 1.35,
                "on_time_rate": 1.15,
                "capacity_headroom": 0.55,
                "empty_return_saving": 0.65,
                "drop_hook_cadence": 0.45,
                "seq_mean_on_time": 0.85,
                "seq_mean_delay_norm": -0.75,
                "seq_weighted_score": 0.70,
                "degraded_penalty": -0.40,
            },
            ood_guard=OodGuardConfig(
                max_z_distance=5.5,
                max_single_feature_z=4.8,
                max_energy=3.8,
                min_price_cny_per_ton_km=0.12,
                max_price_cny_per_ton_km=1.65,
            ),
            decision_threshold=0.52,
            ece_bins=10,
        )
        self.ranker = CarrierLinearRanker(self.config)

    def test_trap44_temperature_scaling_reduces_ece_on_overconfident_logits(self) -> None:
        """TRAP-44: 温度缩放校准显著降低过度自信 Logits 的 ECE 误差。"""
        logits = [
            5.2, 4.8, 4.1, 3.6, 3.2, 2.7, 2.4, 1.9, 1.5, 1.1,
            -1.1, -1.6, -2.1, -2.6, -3.1, -3.7, -4.2, -4.9,
            3.9, 2.8, -2.4, -3.5,
        ]
        labels = [
            1, 1, 0, 1, 1, 0, 1, 0, 1, 0,
            0, 1, 0, 0, 1, 0, 0, 0,
            0, 1, 1, 0,
        ]
        fitted_temp = fit_temperature_scaling(logits, labels)
        uncal_probs = [stable_sigmoid(val) for val in logits]
        cal_probs = [stable_sigmoid(val / fitted_temp) for val in logits]
        ece_before = compute_ece(uncal_probs, labels, num_bins=10)
        ece_after = compute_ece(cal_probs, labels, num_bins=10)
        self.assertGreater(fitted_temp, 1.2)
        self.assertLess(ece_after, ece_before)

    def test_trap44_synthetic_ood_candidate_is_explicitly_rejected(self) -> None:
        """TRAP-44: 合成分布外高离群特征样本触发显式 OOD 拒识标记，绝不盲目放行。"""
        normal_vec = _make_vector("CAR-IN-DIST", quote_unit=0.39, price_z=0.4, on_time_z=0.5)
        ood_vec = _make_vector(
            "CAR-SYNTH-OOD",
            quote_unit=4.85,
            estimated_quote=98000.0,
            price_z=-14.5,
            on_time_z=9.2,
        )
        result = self.ranker.rank_candidates("REQ-OOD", "SH-GZ-TRUNK-01", [normal_vec, ood_vec])
        self.assertEqual(result.ood_rejected_count, 1)
        self.assertEqual([item.carrier_id for item in result.ranked_offers], ["CAR-IN-DIST"])
        self.assertEqual([item.carrier_id for item in result.rejected_ood_offers], ["CAR-SYNTH-OOD"])
        self.assertTrue(result.rejected_ood_offers[0].ood_assessment.ood_rejected)
        self.assertGreaterEqual(len(result.rejected_ood_offers[0].ood_assessment.reasons), 2)

    def test_trap43_empty_candidates_return_safe_status_without_zero_division(self) -> None:
        """TRAP-43: 空候选输入安全返回约定状态码 EMPTY_CANDIDATES，不抛异常。"""
        result = self.ranker.rank_candidates("REQ-EMPTY", "ZZ-CD-TRUNK-04", [])
        self.assertEqual(result.status_code, "EMPTY_CANDIDATES")
        self.assertTrue(result.empty_candidate_flag)
        self.assertEqual(result.ranked_offers, ())
        self.assertEqual(result.ood_rejected_count, 0)

    def test_trap43_all_negative_buckets_avoid_zero_division_and_report_counts(self) -> None:
        """TRAP-43: 全负样本桶与无命中查询下不发生 0/0 崩溃，返回约定状态码与空集计数。"""
        eval_report = self.ranker.evaluate_ranking_buckets(
            [
                ([1.8, -0.5, -1.2], [0, 0, 0]),
                ([0.4, -0.9], [0, 0]),
            ],
            top_k=3,
        )
        self.assertEqual(eval_report.status_code, "NO_POSITIVE_LABELS")
        self.assertEqual(eval_report.empty_positive_buckets, 2)
        self.assertIsNone(eval_report.pr_auc)
        self.assertIsNone(eval_report.ndcg_at_k)
        self.assertGreaterEqual(eval_report.macro_f1, 0.0)

    def test_trap43_mixed_empty_and_nonempty_positive_buckets_compute_metrics(self) -> None:
        """TRAP-43: 混合空正样本桶与正常正样本桶准确报告 PR-AUC、NDCG、宏微平均与空桶计数。"""
        eval_report = self.ranker.evaluate_ranking_buckets(
            [
                ([2.5, 0.9, -1.4], [1, 0, 0]),
                ([1.2, -0.3, -2.0], [0, 0, 0]),
                ([3.1, 1.4, -0.8], [1, 1, 0]),
            ],
            top_k=2,
        )
        self.assertEqual(eval_report.status_code, "PARTIAL_EMPTY_POSITIVE_BUCKETS")
        self.assertEqual(eval_report.empty_positive_buckets, 1)
        self.assertIsNotNone(eval_report.pr_auc)
        self.assertIsNotNone(eval_report.ndcg_at_k)
        self.assertGreater(eval_report.pr_auc or 0.0, 0.5)

    def test_degraded_candidate_receives_penalty_and_status_marks_fallback(self) -> None:
        fresh = _make_vector("CAR-FRESH", price_z=0.5, on_time_z=0.5, is_degraded=False)
        degraded = _make_vector("CAR-STALE", price_z=0.5, on_time_z=0.5, is_degraded=True)
        result = self.ranker.rank_candidates("REQ-FB", "SH-GZ-TRUNK-01", [degraded, fresh])
        self.assertEqual(result.status_code, "OK_WITH_FALLBACK")
        self.assertEqual(result.degraded_count, 1)
        self.assertEqual(result.ranked_offers[0].carrier_id, "CAR-FRESH")
        self.assertGreater(
            result.ranked_offers[0].calibrated_prob,
            result.ranked_offers[1].calibrated_prob,
        )

    def test_all_ood_candidates_return_explicit_all_ood_status(self) -> None:
        ood_only = _make_vector("CAR-OOD-ONLY", quote_unit=5.2, price_z=-12.0, on_time_z=8.0)
        result = self.ranker.rank_candidates("REQ-ALL-OOD", "SH-GZ-TRUNK-01", [ood_only])
        self.assertEqual(result.status_code, "ALL_OOD_REJECTED")
        self.assertEqual(len(result.ranked_offers), 0)
        self.assertEqual(result.ood_rejected_count, 1)
