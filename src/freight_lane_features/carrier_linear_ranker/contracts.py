from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class OodGuardConfig:
    max_z_distance: float = 5.5
    max_single_feature_z: float = 4.8
    max_energy: float = 3.8
    min_price_cny_per_ton_km: float = 0.12
    max_price_cny_per_ton_km: float = 1.65

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "OodGuardConfig":
        return cls(
            max_z_distance=float(raw.get("max_z_distance", 5.5)),
            max_single_feature_z=float(raw.get("max_single_feature_z", 4.8)),
            max_energy=float(raw.get("max_energy", 3.8)),
            min_price_cny_per_ton_km=float(raw.get("min_price_cny_per_ton_km", 0.12)),
            max_price_cny_per_ton_km=float(raw.get("max_price_cny_per_ton_km", 1.65)),
        )


@dataclass(frozen=True)
class RankerConfig:
    temperature: float
    bias: float
    weights: dict[str, float]
    ood_guard: OodGuardConfig
    decision_threshold: float = 0.52
    ece_bins: int = 10

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RankerConfig":
        return cls(
            temperature=max(0.05, float(raw.get("temperature", 2.0))),
            bias=float(raw.get("bias", 0.0)),
            weights={str(key): float(val) for key, val in (raw.get("weights") or {}).items()},
            ood_guard=OodGuardConfig.from_dict(raw.get("ood_guard") or {}),
            decision_threshold=float(raw.get("decision_threshold", 0.52)),
            ece_bins=max(2, int(raw.get("ece_bins", 10))),
        )


@dataclass(frozen=True)
class OodAssessment:
    ood_rejected: bool
    z_distance: float
    max_abs_z: float
    energy_score: float
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ood_rejected": self.ood_rejected,
            "z_distance": round(self.z_distance, 4),
            "max_abs_z": round(self.max_abs_z, 4),
            "energy_score": round(self.energy_score, 4),
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class RankedCarrierOffer:
    rank: int
    carrier_id: str
    lane_code: str
    raw_logit: float
    uncalibrated_prob: float
    calibrated_prob: float
    estimated_quote_cny: float
    benchmark_quote_cny: float
    quote_display: str
    ood_assessment: OodAssessment
    is_degraded: bool
    degradation_reason: str
    capacity_sufficient: bool
    source_schema_version: str
    feature_cache_key: str
    feature_contributions: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "carrier_id": self.carrier_id,
            "lane_code": self.lane_code,
            "raw_logit": round(self.raw_logit, 6),
            "uncalibrated_prob": round(self.uncalibrated_prob, 6),
            "calibrated_prob": round(self.calibrated_prob, 6),
            "estimated_quote_cny": round(self.estimated_quote_cny, 2),
            "benchmark_quote_cny": round(self.benchmark_quote_cny, 2),
            "quote_display": self.quote_display,
            "ood_assessment": self.ood_assessment.to_dict(),
            "is_degraded": self.is_degraded,
            "degradation_reason": self.degradation_reason,
            "capacity_sufficient": self.capacity_sufficient,
            "source_schema_version": self.source_schema_version,
            "feature_cache_key": self.feature_cache_key,
            "feature_contributions": {
                key: round(val, 6) for key, val in self.feature_contributions.items()
            },
        }


@dataclass(frozen=True)
class RankingResult:
    request_id: str
    lane_code: str
    status_code: str
    ranked_offers: tuple[RankedCarrierOffer, ...]
    rejected_ood_offers: tuple[RankedCarrierOffer, ...]
    degraded_count: int
    ood_rejected_count: int
    empty_candidate_flag: bool
    temperature_used: float
    ranking_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "lane_code": self.lane_code,
            "status_code": self.status_code,
            "ranked_offers": [offer.to_dict() for offer in self.ranked_offers],
            "rejected_ood_offers": [offer.to_dict() for offer in self.rejected_ood_offers],
            "degraded_count": self.degraded_count,
            "ood_rejected_count": self.ood_rejected_count,
            "empty_candidate_flag": self.empty_candidate_flag,
            "temperature_used": round(self.temperature_used, 4),
            "ranking_digest": self.ranking_digest,
        }


@dataclass(frozen=True)
class RankingEvalReport:
    status_code: str
    query_count: int
    total_samples: int
    positive_samples: int
    empty_positive_buckets: int
    pr_auc: float | None
    macro_f1: float
    micro_f1: float
    ndcg_at_k: float | None
    ece_uncalibrated: float
    ece_calibrated: float
    calibrated_temperature: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_code": self.status_code,
            "query_count": self.query_count,
            "total_samples": self.total_samples,
            "positive_samples": self.positive_samples,
            "empty_positive_buckets": self.empty_positive_buckets,
            "pr_auc": round(self.pr_auc, 6) if self.pr_auc is not None else None,
            "macro_f1": round(self.macro_f1, 6),
            "micro_f1": round(self.micro_f1, 6),
            "ndcg_at_k": round(self.ndcg_at_k, 6) if self.ndcg_at_k is not None else None,
            "ece_uncalibrated": round(self.ece_uncalibrated, 6),
            "ece_calibrated": round(self.ece_calibrated, 6),
            "calibrated_temperature": round(self.calibrated_temperature, 4),
        }
