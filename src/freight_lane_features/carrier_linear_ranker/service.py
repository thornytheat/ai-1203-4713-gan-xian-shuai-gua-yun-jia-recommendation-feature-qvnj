from __future__ import annotations

import hashlib
import json
import math
from typing import Sequence

from freight_lane_features.carrier_linear_ranker.contracts import (
    OodAssessment,
    RankedCarrierOffer,
    RankerConfig,
    RankingEvalReport,
    RankingResult,
)
from freight_lane_features.tariff_feature_join import JoinedCarrierVector


def stable_sigmoid(value: float) -> float:
    if value >= 0.0:
        exp_neg = math.exp(-min(value, 60.0))
        return 1.0 / (1.0 + exp_neg)
    exp_pos = math.exp(max(value, -60.0))
    return exp_pos / (1.0 + exp_pos)


def compute_ece(
    probabilities: Sequence[float],
    labels: Sequence[int],
    num_bins: int = 10,
) -> float:
    total = len(probabilities)
    if total == 0:
        return 0.0
    bins = max(1, num_bins)
    bucket_probs: list[list[float]] = [[] for _ in range(bins)]
    bucket_labels: list[list[int]] = [[] for _ in range(bins)]

    for prob, label in zip(probabilities, labels):
        clipped = min(1.0, max(0.0, float(prob)))
        bin_idx = min(bins - 1, int(clipped * bins))
        bucket_probs[bin_idx].append(clipped)
        bucket_labels[bin_idx].append(1 if int(label) > 0 else 0)

    ece = 0.0
    for probs_in_bin, labels_in_bin in zip(bucket_probs, bucket_labels):
        count = len(probs_in_bin)
        if count == 0:
            continue
        avg_conf = sum(probs_in_bin) / count
        avg_acc = sum(labels_in_bin) / count
        ece += (count / total) * abs(avg_acc - avg_conf)
    return ece


def _binary_nll(logits: Sequence[float], labels: Sequence[int], temperature: float) -> float:
    if not logits:
        return 0.0
    inv_temp = 1.0 / max(0.05, temperature)
    loss = 0.0
    for logit, label in zip(logits, labels):
        scaled = float(logit) * inv_temp
        prob = min(1.0 - 1e-12, max(1e-12, stable_sigmoid(scaled)))
        target = 1.0 if int(label) > 0 else 0.0
        loss -= target * math.log(prob) + (1.0 - target) * math.log(1.0 - prob)
    return loss / len(logits)


def fit_temperature_scaling(
    logits: Sequence[float],
    labels: Sequence[int],
    min_temp: float = 0.25,
    max_temp: float = 8.0,
) -> float:
    if not logits or len(logits) != len(labels):
        return 1.0
    best_temp = 1.0
    best_loss = _binary_nll(logits, labels, best_temp)
    coarse_steps = 80
    for step in range(coarse_steps + 1):
        candidate = min_temp + (max_temp - min_temp) * (step / coarse_steps)
        loss = _binary_nll(logits, labels, candidate)
        if loss < best_loss:
            best_loss = loss
            best_temp = candidate

    low = max(min_temp, best_temp - 0.15)
    high = min(max_temp, best_temp + 0.15)
    for step in range(61):
        candidate = low + (high - low) * (step / 60.0)
        loss = _binary_nll(logits, labels, candidate)
        if loss < best_loss:
            best_loss = loss
            best_temp = candidate
    return round(best_temp, 4)


def compute_pr_auc(
    scores: Sequence[float],
    labels: Sequence[int],
) -> float | None:
    positives = sum(1 for item in labels if int(item) > 0)
    if positives == 0 or not scores:
        return None
    paired = sorted(
        zip((float(val) for val in scores), (1 if int(lbl) > 0 else 0 for lbl in labels)),
        key=lambda row: row[0],
        reverse=True,
    )
    true_pos = 0
    false_pos = 0
    prev_recall = 0.0
    pr_auc = 0.0
    for _, label in paired:
        if label == 1:
            true_pos += 1
        else:
            false_pos += 1
        precision = true_pos / (true_pos + false_pos)
        recall = true_pos / positives
        pr_auc += (recall - prev_recall) * precision
        prev_recall = recall
    return pr_auc


def _compute_ndcg_at_k(scores: Sequence[float], labels: Sequence[int], top_k: int) -> float | None:
    positives = sum(1 for item in labels if int(item) > 0)
    if positives == 0 or top_k <= 0:
        return None
    ranked = sorted(
        zip((float(val) for val in scores), (1 if int(lbl) > 0 else 0 for lbl in labels)),
        key=lambda row: row[0],
        reverse=True,
    )[:top_k]
    dcg = 0.0
    for idx, (_, rel) in enumerate(ranked, start=1):
        if rel > 0:
            dcg += (2.0**rel - 1.0) / math.log2(idx + 1.0)
    ideal_hits = min(top_k, positives)
    idcg = sum(1.0 / math.log2(idx + 1.0) for idx in range(1, ideal_hits + 1))
    return dcg / idcg if idcg > 0.0 else None


def _safe_binary_f1(true_pos: int, false_pos: int, false_neg: int) -> float:
    denom = 2 * true_pos + false_pos + false_neg
    if denom == 0:
        return 0.0
    return (2.0 * true_pos) / denom


class CarrierLinearRanker:
    def __init__(self, config: RankerConfig) -> None:
        self.config = config

    def score_vector(
        self,
        vector: JoinedCarrierVector,
    ) -> tuple[float, dict[str, float]]:
        contributions: dict[str, float] = {}
        total_logit = self.config.bias
        for feature_name, norm_val in sorted(vector.normalized_features.items()):
            weight = self.config.weights.get(feature_name, 0.0)
            delta = weight * norm_val
            contributions[feature_name] = delta
            total_logit += delta

        if vector.is_degraded:
            degraded_penalty = self.config.weights.get("degraded_penalty", -0.4)
            contributions["degraded_penalty"] = degraded_penalty
            total_logit += degraded_penalty

        if not vector.capacity_sufficient:
            overload_penalty = -1.8
            contributions["overload_penalty"] = overload_penalty
            total_logit += overload_penalty

        return total_logit, contributions

    def assess_ood(
        self,
        vector: JoinedCarrierVector,
        raw_logit: float,
    ) -> OodAssessment:
        guard = self.config.ood_guard
        z_values = list(vector.normalized_features.values())
        if z_values:
            z_distance = math.sqrt(sum(val * val for val in z_values))
            max_abs_z = max(abs(val) for val in z_values)
        else:
            z_distance = 0.0
            max_abs_z = 0.0

        temp = max(0.05, self.config.temperature)
        scaled = abs(raw_logit) / temp
        energy_score = abs(raw_logit) - temp * math.log(1.0 + math.exp(-min(60.0, 2.0 * scaled)))
        if z_distance > 2.5:
            energy_score += 0.5 * (z_distance - 2.5)

        reasons: list[str] = []
        if z_distance > guard.max_z_distance:
            reasons.append(f"z_distance={z_distance:.2f}>{guard.max_z_distance:.2f}")
        if max_abs_z > guard.max_single_feature_z:
            reasons.append(f"max_abs_z={max_abs_z:.2f}>{guard.max_single_feature_z:.2f}")
        if energy_score > guard.max_energy:
            reasons.append(f"energy={energy_score:.2f}>{guard.max_energy:.2f}")
        if (
            vector.quote_cny_per_ton_km < guard.min_price_cny_per_ton_km
            or vector.quote_cny_per_ton_km > guard.max_price_cny_per_ton_km
        ):
            reasons.append(
                f"quote_out_of_band={vector.quote_cny_per_ton_km:.3f} CNY/ton*km"
            )

        return OodAssessment(
            ood_rejected=bool(reasons),
            z_distance=z_distance,
            max_abs_z=max_abs_z,
            energy_score=energy_score,
            reasons=tuple(reasons),
        )

    def rank_candidates(
        self,
        request_id: str,
        lane_code: str,
        vectors: Sequence[JoinedCarrierVector],
    ) -> RankingResult:
        if not vectors:
            digest = hashlib.sha256(f"{request_id}|{lane_code}|EMPTY".encode("utf-8")).hexdigest()
            return RankingResult(
                request_id=request_id,
                lane_code=lane_code,
                status_code="EMPTY_CANDIDATES",
                ranked_offers=(),
                rejected_ood_offers=(),
                degraded_count=0,
                ood_rejected_count=0,
                empty_candidate_flag=True,
                temperature_used=self.config.temperature,
                ranking_digest=digest,
            )

        accepted_unsorted: list[RankedCarrierOffer] = []
        rejected_ood: list[RankedCarrierOffer] = []
        degraded_count = 0

        for vector in vectors:
            if vector.is_degraded:
                degraded_count += 1
            raw_logit, contributions = self.score_vector(vector)
            uncal_prob = stable_sigmoid(raw_logit)
            cal_prob = stable_sigmoid(raw_logit / self.config.temperature)
            ood_assessment = self.assess_ood(vector, raw_logit)
            quote_display = (
                f"{vector.estimated_quote_cny:.2f} CNY "
                f"({vector.quote_cny_per_ton_km:.3f} CNY/ton*km)"
            )
            offer = RankedCarrierOffer(
                rank=0,
                carrier_id=vector.carrier_id,
                lane_code=vector.lane_code,
                raw_logit=raw_logit,
                uncalibrated_prob=uncal_prob,
                calibrated_prob=cal_prob,
                estimated_quote_cny=vector.estimated_quote_cny,
                benchmark_quote_cny=vector.benchmark_quote_cny,
                quote_display=quote_display,
                ood_assessment=ood_assessment,
                is_degraded=vector.is_degraded,
                degradation_reason=vector.degradation_reason,
                capacity_sufficient=vector.capacity_sufficient,
                source_schema_version=vector.source_schema_version,
                feature_cache_key=vector.feature_cache_key,
                feature_contributions=contributions,
            )
            if ood_assessment.ood_rejected:
                rejected_ood.append(offer)
            else:
                accepted_unsorted.append(offer)

        accepted_sorted = sorted(
            accepted_unsorted,
            key=lambda item: (
                -round(item.calibrated_prob, 8),
                round(item.estimated_quote_cny, 2),
                item.carrier_id,
            ),
        )
        ranked_offers = tuple(
            RankedCarrierOffer(
                rank=rank_idx,
                carrier_id=item.carrier_id,
                lane_code=item.lane_code,
                raw_logit=item.raw_logit,
                uncalibrated_prob=item.uncalibrated_prob,
                calibrated_prob=item.calibrated_prob,
                estimated_quote_cny=item.estimated_quote_cny,
                benchmark_quote_cny=item.benchmark_quote_cny,
                quote_display=item.quote_display,
                ood_assessment=item.ood_assessment,
                is_degraded=item.is_degraded,
                degradation_reason=item.degradation_reason,
                capacity_sufficient=item.capacity_sufficient,
                source_schema_version=item.source_schema_version,
                feature_cache_key=item.feature_cache_key,
                feature_contributions=item.feature_contributions,
            )
            for rank_idx, item in enumerate(accepted_sorted, start=1)
        )

        status_code = "OK" if ranked_offers else "ALL_OOD_REJECTED"
        if status_code == "OK" and degraded_count > 0:
            status_code = "OK_WITH_FALLBACK"

        digest_payload = {
            "request_id": request_id,
            "status_code": status_code,
            "ranked": [(item.carrier_id, round(item.calibrated_prob, 6)) for item in ranked_offers],
            "ood_rejected": [item.carrier_id for item in rejected_ood],
        }
        ranking_digest = hashlib.sha256(
            json.dumps(digest_payload, sort_keys=True).encode("utf-8")
        ).hexdigest()

        return RankingResult(
            request_id=request_id,
            lane_code=lane_code,
            status_code=status_code,
            ranked_offers=ranked_offers,
            rejected_ood_offers=tuple(rejected_ood),
            degraded_count=degraded_count,
            ood_rejected_count=len(rejected_ood),
            empty_candidate_flag=False,
            temperature_used=self.config.temperature,
            ranking_digest=ranking_digest,
        )

    def evaluate_ranking_buckets(
        self,
        bucket_predictions: Sequence[tuple[Sequence[float], Sequence[int]]],
        top_k: int = 3,
        fit_temperature: bool = True,
    ) -> RankingEvalReport:
        all_logits: list[float] = []
        all_labels: list[int] = []
        empty_positive_buckets = 0

        for logits, labels in bucket_predictions:
            if len(logits) != len(labels):
                raise ValueError("logits and labels lengths must match inside each bucket")
            bucket_pos = sum(1 for lbl in labels if int(lbl) > 0)
            if bucket_pos == 0:
                empty_positive_buckets += 1
            all_logits.extend(float(val) for val in logits)
            all_labels.extend(1 if int(lbl) > 0 else 0 for lbl in labels)

        total_samples = len(all_logits)
        positive_samples = sum(all_labels)
        if total_samples == 0:
            return RankingEvalReport(
                status_code="EMPTY_EVAL_SET",
                query_count=len(bucket_predictions),
                total_samples=0,
                positive_samples=0,
                empty_positive_buckets=empty_positive_buckets,
                pr_auc=None,
                macro_f1=0.0,
                micro_f1=0.0,
                ndcg_at_k=None,
                ece_uncalibrated=0.0,
                ece_calibrated=0.0,
                calibrated_temperature=self.config.temperature,
            )

        used_temp = (
            fit_temperature_scaling(all_logits, all_labels)
            if (fit_temperature and positive_samples > 0 and positive_samples < total_samples)
            else self.config.temperature
        )
        uncal_probs = [stable_sigmoid(val) for val in all_logits]
        cal_probs = [stable_sigmoid(val / used_temp) for val in all_logits]
        ece_uncal = compute_ece(uncal_probs, all_labels, num_bins=self.config.ece_bins)
        ece_cal = compute_ece(cal_probs, all_labels, num_bins=self.config.ece_bins)

        threshold = self.config.decision_threshold
        tp = sum(1 for prob, lbl in zip(cal_probs, all_labels) if prob >= threshold and lbl == 1)
        fp = sum(1 for prob, lbl in zip(cal_probs, all_labels) if prob >= threshold and lbl == 0)
        fn = sum(1 for prob, lbl in zip(cal_probs, all_labels) if prob < threshold and lbl == 1)
        tn = sum(1 for prob, lbl in zip(cal_probs, all_labels) if prob < threshold and lbl == 0)

        pos_f1 = _safe_binary_f1(tp, fp, fn)
        neg_f1 = _safe_binary_f1(tn, fn, fp)
        macro_f1 = 0.5 * (pos_f1 + neg_f1)
        micro_f1 = (tp + tn) / total_samples

        pr_auc = compute_pr_auc(cal_probs, all_labels)
        ndcg_values: list[float] = []
        for logits, labels in bucket_predictions:
            bucket_cal = [stable_sigmoid(float(val) / used_temp) for val in logits]
            ndcg_val = _compute_ndcg_at_k(bucket_cal, labels, top_k=top_k)
            if ndcg_val is not None:
                ndcg_values.append(ndcg_val)

        mean_ndcg = (sum(ndcg_values) / len(ndcg_values)) if ndcg_values else None
        if positive_samples == 0:
            status_code = "NO_POSITIVE_LABELS"
        elif empty_positive_buckets > 0:
            status_code = "PARTIAL_EMPTY_POSITIVE_BUCKETS"
        else:
            status_code = "OK"

        return RankingEvalReport(
            status_code=status_code,
            query_count=len(bucket_predictions),
            total_samples=total_samples,
            positive_samples=positive_samples,
            empty_positive_buckets=empty_positive_buckets,
            pr_auc=pr_auc,
            macro_f1=macro_f1,
            micro_f1=micro_f1,
            ndcg_at_k=mean_ndcg,
            ece_uncalibrated=ece_uncal,
            ece_calibrated=ece_cal,
            calibrated_temperature=used_temp,
        )
