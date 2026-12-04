"""M8 干线往返配对锁价子包（round_trip_pairing）。

公开门面遵循既有 M1–M7 子包约定：跨模块仅通过本包导出的
contracts / service 公开类型与函数交互。
"""

from freight_lane_features.round_trip_pairing.contracts import (
    CancellationRecord,
    CandidateAssessment,
    ConnectivityAssessment,
    PairingQueryFilter,
    ReturnCargoOrder,
    ReturnOrderAlreadyLocked,
    ReturnOrderCancelled,
    ReturnOrderNotFound,
    RoundTripLock,
    RoundTripPolicy,
    RoundTripPriceBreakdown,
    RoundTripQuoteDecision,
    RoundTripError,
    PairingLockConflict,
    CONFIRM_CONFIRMED,
    CONFIRM_PENDING,
    DECISION_LABELS_ZH,
    DECISION_NO_CONNECTABLE_RETURN,
    DECISION_NO_USABLE_RETURN,
    DECISION_RT_QUOTE_PENDING_CONFIRM,
    DECISION_ROUND_TRIP_LOCKED,
    DECISION_SOLO_NEAR_DEPARTURE,
    DECISION_DISPATCH_PASSED,
    DECISION_RETURN_ALREADY_LOCKED,
    DECISION_RETURN_CANCELLED,
    LIFECYCLE_AVAILABLE,
    LIFECYCLE_LOCKED,
    LIFECYCLE_CANCELLED,
    LOCK_STATUS_LOCKED,
    LOCK_STATUS_SETTLED,
    REASON_ROUTE_HUB_MISMATCH,
    REASON_CAPACITY_INSUFFICIENT,
    REASON_TRACTOR_TYPE_MISMATCH,
    REASON_READY_TOO_LATE,
    REASON_PICKUP_DEADLINE_MISSED,
    REASON_DELIVERY_DEADLINE_MISSED,
    REASON_RETURN_CANCELLED,
    REASON_RETURN_ALREADY_LOCKED,
    normalize_confirmation_status,
)
from freight_lane_features.round_trip_pairing.service import (
    RoundTripPairingLedger,
    RoundTripPairingService,
    adjudicate_round_trip_quote,
    assess_connectivity,
    candidate_score,
    compute_price_digest,
    effective_paired_discount,
    generate_lock_id,
    lane_code_reverse_match,
    normalize_hub_name,
    pick_best_candidate,
    price_outbound_only,
    price_round_trip,
    realizable_carrier_quote,
)

# 语义别名（便于按业务语言引用）
ReturnOrder = ReturnCargoOrder
RoundTripQuote = RoundTripQuoteDecision
RoundTripReceipt = RoundTripLock
PairingLedger = RoundTripPairingLedger
RoundTripLockLedger = RoundTripPairingLedger
RoundTripLockService = RoundTripPairingService
RoundTripQuoteService = RoundTripPairingService
RoundTripMatcher = RoundTripPairingService
RoundTripPricingEngine = RoundTripPairingService

__all__ = [
    # 服务与台账
    "RoundTripPairingService",
    "RoundTripPairingLedger",
    "RoundTripLockService",
    "RoundTripLockLedger",
    "RoundTripQuoteService",
    "PairingLedger",
    "RoundTripMatcher",
    "RoundTripPricingEngine",
    # 契约
    "RoundTripPolicy",
    "ReturnCargoOrder",
    "ReturnOrder",
    "CancellationRecord",
    "ConnectivityAssessment",
    "CandidateAssessment",
    "RoundTripPriceBreakdown",
    "RoundTripLock",
    "RoundTripReceipt",
    "RoundTripQuoteDecision",
    "RoundTripQuote",
    "PairingQueryFilter",
    "RoundTripError",
    "ReturnOrderNotFound",
    "ReturnOrderCancelled",
    "ReturnOrderAlreadyLocked",
    "PairingLockConflict",
    # 纯函数
    "adjudicate_round_trip_quote",
    "assess_connectivity",
    "candidate_score",
    "compute_price_digest",
    "effective_paired_discount",
    "generate_lock_id",
    "lane_code_reverse_match",
    "normalize_hub_name",
    "normalize_confirmation_status",
    "pick_best_candidate",
    "price_outbound_only",
    "price_round_trip",
    "realizable_carrier_quote",
    # 状态码
    "CONFIRM_CONFIRMED",
    "CONFIRM_PENDING",
    "DECISION_LABELS_ZH",
    "DECISION_ROUND_TRIP_LOCKED",
    "DECISION_RT_QUOTE_PENDING_CONFIRM",
    "DECISION_SOLO_NEAR_DEPARTURE",
    "DECISION_NO_CONNECTABLE_RETURN",
    "DECISION_NO_USABLE_RETURN",
    "DECISION_DISPATCH_PASSED",
    "DECISION_RETURN_ALREADY_LOCKED",
    "DECISION_RETURN_CANCELLED",
    "LIFECYCLE_AVAILABLE",
    "LIFECYCLE_LOCKED",
    "LIFECYCLE_CANCELLED",
    "LOCK_STATUS_LOCKED",
    "LOCK_STATUS_SETTLED",
    "REASON_ROUTE_HUB_MISMATCH",
    "REASON_CAPACITY_INSUFFICIENT",
    "REASON_TRACTOR_TYPE_MISMATCH",
    "REASON_READY_TOO_LATE",
    "REASON_PICKUP_DEADLINE_MISSED",
    "REASON_DELIVERY_DEADLINE_MISSED",
    "REASON_RETURN_CANCELLED",
    "REASON_RETURN_ALREADY_LOCKED",
]
