"""M8 往返配对锁价（round_trip_pairing）领域契约。

业务目标：在既有干线推荐链路中，为去程单裁定是否/何时可以报出
「可锁定的往返价」。裁定同时依赖：

1. 两程能否接上（反向枢纽、时间窗、甩挂周转、载重与车型）；
2. 去程发车时限（距发车的提前量 + 返程货是否已定）。

只有「两程可接 + 返程货已确认 + 时限策略允许」时才原子锁定返程单并
落台账；临发车且返程货未定时只报不沾返程折扣的去程实价，杜绝
「先报折扣、返程落空赔运费」。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from freight_lane_features.lane_request_schema import (
    normalize_distance_to_km,
    normalize_weight_to_kg,
    parse_utc_timestamp,
)

# ---- 裁定状态码（稳定契约，HTTP/台账/测试共用） -----------------------------

DECISION_ROUND_TRIP_LOCKED = "ROUND_TRIP_LOCKED"
DECISION_RT_QUOTE_PENDING_CONFIRM = "ROUND_TRIP_QUOTE_PENDING_CONFIRM"
DECISION_SOLO_NEAR_DEPARTURE = "OUTBOUND_SOLO_NEAR_DEPARTURE"
DECISION_NO_CONNECTABLE_RETURN = "OUTBOUND_ONLY_NO_CONNECTABLE_RETURN"
DECISION_NO_USABLE_RETURN = "OUTBOUND_ONLY_NO_USABLE_RETURN"
DECISION_DISPATCH_PASSED = "OUTBOUND_DISPATCH_PASSED"
DECISION_RETURN_ALREADY_LOCKED = "RETURN_ORDER_ALREADY_LOCKED"
DECISION_RETURN_CANCELLED = "RETURN_ORDER_CANCELLED"

DECISION_LABELS_ZH: dict[str, str] = {
    DECISION_ROUND_TRIP_LOCKED: "两程可接且返程货已定，往返价已锁定并占用返程单",
    DECISION_RT_QUOTE_PENDING_CONFIRM: "两程可接但返程货未定，仅出指示性往返价，待确认后锁价",
    DECISION_SOLO_NEAR_DEPARTURE: "临近发车且返程货未定，按去程单报实价，不承诺返程折扣",
    DECISION_NO_CONNECTABLE_RETURN: "没有能与去程接上的返程单，按去程单报价",
    DECISION_NO_USABLE_RETURN: "候选返程单均已锁定或撤单，按去程单报价",
    DECISION_DISPATCH_PASSED: "去程发车时刻已过，不再锁价",
    DECISION_RETURN_ALREADY_LOCKED: "返程单已被另一笔去程锁定，本次不能重复锁价",
    DECISION_RETURN_CANCELLED: "返程单已收到撤单记录，不能用于新报价",
}

# ---- 返程单确认状态 / 生命周期状态 -----------------------------------------

CONFIRM_CONFIRMED = "CONFIRMED"
CONFIRM_PENDING = "PENDING"

CONFIRM_ALIASES: dict[str, str] = {
    "confirmed": CONFIRM_CONFIRMED,
    "firm": CONFIRM_CONFIRMED,
    "settled": CONFIRM_CONFIRMED,
    "locked_cargo": CONFIRM_CONFIRMED,
    "已定": CONFIRM_CONFIRMED,
    "已确认": CONFIRM_CONFIRMED,
    "确认": CONFIRM_CONFIRMED,
    "确定": CONFIRM_CONFIRMED,
    "pending": CONFIRM_PENDING,
    "unconfirmed": CONFIRM_PENDING,
    "tentative": CONFIRM_PENDING,
    "waiting": CONFIRM_PENDING,
    "待定": CONFIRM_PENDING,
    "未定": CONFIRM_PENDING,
    "未确认": CONFIRM_PENDING,
    "待确认": CONFIRM_PENDING,
}

LIFECYCLE_AVAILABLE = "AVAILABLE"
LIFECYCLE_LOCKED = "LOCKED"
LIFECYCLE_CANCELLED = "CANCELLED"

LOCK_STATUS_LOCKED = "LOCKED"
LOCK_STATUS_SETTLED = "SETTLED"

# ---- 接驳校验原因码 ---------------------------------------------------------

REASON_ROUTE_HUB_MISMATCH = "ROUTE_HUB_MISMATCH"
REASON_CAPACITY_INSUFFICIENT = "RETURN_WEIGHT_EXCEEDS_CAPACITY"
REASON_TRACTOR_TYPE_MISMATCH = "TRACTOR_TYPE_MISMATCH"
REASON_READY_TOO_LATE = "RETURN_READY_TOO_LATE"
REASON_PICKUP_DEADLINE_MISSED = "PICKUP_DEADLINE_MISSED"
REASON_DELIVERY_DEADLINE_MISSED = "RETURN_DELIVERY_DEADLINE_MISSED"
REASON_RETURN_CANCELLED = "RETURN_CANCELLED"
REASON_RETURN_ALREADY_LOCKED = "RETURN_ALREADY_LOCKED"


class RoundTripError(ValueError):
    """往返配对领域错误基类（ValueError 子类，HTTP 层映射 4xx）。"""


class ReturnOrderNotFound(RoundTripError):
    """指定返程单不存在于配对台账。"""


class ReturnOrderCancelled(RoundTripError):
    """返程单已撤单，不能再锁定。"""


class ReturnOrderAlreadyLocked(RoundTripError):
    """同一返程单已被另一笔去程锁价（并发互斥命中）。"""


class PairingLockConflict(RoundTripError):
    """配对锁冲突（同一去程重复锁不同返程单等）。"""


@dataclass(frozen=True)
class RoundTripPolicy:
    """锁价时限与接驳参数（来自 configs/ranking_runtime.json -> round_trip）。"""

    near_departure_minutes: float = 120.0
    turnaround_hours: float = 2.0
    travel_speed_kmh: float = 60.0
    max_connect_wait_hours: float = 12.0
    paired_discount_rate: float | None = None
    default_return_rate_cny_per_ton_km: float = 0.42
    return_base_fee_cny: float = 0.0
    default_pairing_capacity_kg: float = 34000.0
    min_quote_lead_minutes: float = 0.0
    lock_id_prefix: str = "RTL"

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "RoundTripPolicy":
        raw = raw or {}
        discount = raw.get("paired_discount_rate")
        return cls(
            near_departure_minutes=float(raw.get("near_departure_minutes", 120.0)),
            turnaround_hours=float(raw.get("turnaround_hours", 2.0)),
            travel_speed_kmh=float(raw.get("travel_speed_kmh", 60.0)),
            max_connect_wait_hours=float(raw.get("max_connect_wait_hours", 12.0)),
            paired_discount_rate=(float(discount) if discount is not None else None),
            default_return_rate_cny_per_ton_km=float(
                raw.get("default_return_rate_cny_per_ton_km", 0.42)
            ),
            return_base_fee_cny=float(raw.get("return_base_fee_cny", 0.0)),
            default_pairing_capacity_kg=float(raw.get("default_pairing_capacity_kg", 34000.0)),
            min_quote_lead_minutes=float(raw.get("min_quote_lead_minutes", 0.0)),
            lock_id_prefix=str(raw.get("lock_id_prefix", "RTL")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "near_departure_minutes": self.near_departure_minutes,
            "turnaround_hours": self.turnaround_hours,
            "travel_speed_kmh": self.travel_speed_kmh,
            "max_connect_wait_hours": self.max_connect_wait_hours,
            "paired_discount_rate": self.paired_discount_rate,
            "default_return_rate_cny_per_ton_km": self.default_return_rate_cny_per_ton_km,
            "return_base_fee_cny": self.return_base_fee_cny,
            "default_pairing_capacity_kg": self.default_pairing_capacity_kg,
            "min_quote_lead_minutes": self.min_quote_lead_minutes,
            "lock_id_prefix": self.lock_id_prefix,
        }


def normalize_confirmation_status(raw: Any, confirmed_flag: Any = None) -> str:
    """把各种返程货确认状态写法归一为 CONFIRMED / PENDING。"""
    if isinstance(confirmed_flag, bool):
        return CONFIRM_CONFIRMED if confirmed_flag else CONFIRM_PENDING
    if raw is None or str(raw).strip() == "":
        return CONFIRM_PENDING
    key = str(raw).strip().lower()
    return CONFIRM_ALIASES.get(key, CONFIRM_PENDING)


def _optional_utc(raw: dict[str, Any], keys: tuple[str, ...]) -> datetime | None:
    for key in keys:
        value = raw.get(key)
        if value is None or value == "":
            continue
        return parse_utc_timestamp(value)
    return None


@dataclass(frozen=True)
class ReturnCargoOrder:
    """返程单（D -> O 的回程货）。"""

    return_order_id: str
    origin_hub: str
    destination_hub: str
    ready_utc: datetime
    cargo_weight_kg: float
    lane_code: str = ""
    pickup_deadline_utc: datetime | None = None
    delivery_deadline_utc: datetime | None = None
    distance_km: float = 0.0
    freight_cny: float | None = None
    rate_cny_per_ton_km: float | None = None
    tractor_type: str = ""
    confirmation_status: str = CONFIRM_PENDING
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ReturnCargoOrder":
        if not isinstance(raw, dict):
            raise ValueError("return order must be a JSON object")
        return_order_id = str(
            raw.get("return_order_id")
            or raw.get("return_id")
            or raw.get("order_id")
            or ""
        ).strip()
        if not return_order_id:
            raise ValueError("return_order_id is required for return cargo order")

        ready_utc = _optional_utc(raw, ("ready_utc", "ready_at", "available_from", "ready_time", "pickup_start"))
        if ready_utc is None:
            raise ValueError(f"return order {return_order_id} missing ready time (ready_utc/ready_at)")

        if raw.get("cargo_weight_kg") is not None:
            cargo_weight_kg = float(raw["cargo_weight_kg"])
            if not (cargo_weight_kg > 0):
                raise ValueError("return cargo_weight_kg must be positive")
        elif raw.get("cargo_weight") is not None:
            quantity = normalize_weight_to_kg(raw.get("cargo_weight"), raw.get("weight_unit", "kg"))
            cargo_weight_kg = quantity.canonical_value
        else:
            raise ValueError(f"return order {return_order_id} requires cargo_weight_kg or cargo_weight+weight_unit")

        if raw.get("distance_km") is not None or raw.get("line_distance_km") is not None:
            distance_km = float(raw.get("distance_km") or raw.get("line_distance_km"))
            if distance_km < 0:
                raise ValueError("return distance_km must be non-negative")
        elif raw.get("distance") is not None or raw.get("line_distance") is not None:
            distance_raw = (
                raw.get("distance") if raw.get("distance") is not None else raw.get("line_distance")
            )
            distance_quantity = normalize_distance_to_km(distance_raw, raw.get("distance_unit", "km"))
            distance_km = distance_quantity.canonical_value
        else:
            distance_km = 0.0

        freight_cny = raw.get("freight_cny", raw.get("return_freight_cny"))
        rate = raw.get("rate_cny_per_ton_km", raw.get("quote_cny_per_ton_km"))
        confirmed = raw.get("confirmed", raw.get("cargo_confirmed"))
        confirmation = normalize_confirmation_status(
            raw.get("confirmation_status", raw.get("cargo_status", raw.get("confirm_status"))),
            confirmed if isinstance(confirmed, bool) else None,
        )

        return cls(
            return_order_id=return_order_id,
            lane_code=str(raw.get("lane_code") or raw.get("return_lane_code") or "").strip(),
            origin_hub=str(raw.get("origin_hub") or raw.get("pickup_hub") or "").strip(),
            destination_hub=str(raw.get("destination_hub") or raw.get("delivery_hub") or "").strip(),
            ready_utc=ready_utc,
            pickup_deadline_utc=_optional_utc(
                raw, ("pickup_deadline_utc", "pickup_deadline", "latest_pickup", "pickup_end")
            ),
            delivery_deadline_utc=_optional_utc(
                raw, ("delivery_deadline_utc", "delivery_deadline", "latest_delivery", "delivery_end")
            ),
            distance_km=distance_km,
            cargo_weight_kg=cargo_weight_kg,
            freight_cny=(float(freight_cny) if freight_cny is not None else None),
            rate_cny_per_ton_km=(float(rate) if rate is not None else None),
            tractor_type=str(raw.get("tractor_type") or "").strip(),
            confirmation_status=confirmation,
            raw=dict(raw),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "return_order_id": self.return_order_id,
            "lane_code": self.lane_code,
            "origin_hub": self.origin_hub,
            "destination_hub": self.destination_hub,
            "ready_utc": self.ready_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "pickup_deadline_utc": (
                self.pickup_deadline_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                if self.pickup_deadline_utc
                else None
            ),
            "delivery_deadline_utc": (
                self.delivery_deadline_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                if self.delivery_deadline_utc
                else None
            ),
            "distance_km": round(self.distance_km, 3),
            "cargo_weight_kg": round(self.cargo_weight_kg, 2),
            "freight_cny": (round(self.freight_cny, 2) if self.freight_cny is not None else None),
            "rate_cny_per_ton_km": (
                round(self.rate_cny_per_ton_km, 4) if self.rate_cny_per_ton_km is not None else None
            ),
            "tractor_type": self.tractor_type,
            "confirmation_status": self.confirmation_status,
        }


@dataclass(frozen=True)
class ConnectivityAssessment:
    """两程接驳可行性裁定与时间链明细。"""

    connectable: bool
    route_match: bool
    outbound_transit_hours: float
    outbound_arrival_utc: datetime
    turnaround_hours: float
    truck_ready_utc: datetime
    return_transit_hours: float
    cargo_ready_utc: datetime
    earliest_pickup_utc: datetime
    scheduled_pickup_utc: datetime
    wait_hours: float
    time_slack_hours: float
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "connectable": self.connectable,
            "route_match": self.route_match,
            "outbound_transit_hours": round(self.outbound_transit_hours, 4),
            "outbound_arrival_utc": self.outbound_arrival_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "turnaround_hours": round(self.turnaround_hours, 4),
            "truck_ready_utc": self.truck_ready_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "return_transit_hours": round(self.return_transit_hours, 4),
            "cargo_ready_utc": self.cargo_ready_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "earliest_pickup_utc": self.earliest_pickup_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "scheduled_pickup_utc": self.scheduled_pickup_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "wait_hours": round(self.wait_hours, 4),
            "time_slack_hours": round(self.time_slack_hours, 4),
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class RoundTripPriceBreakdown:
    """往返价测算明细（回执/台账/精排共用同一套数字）。"""

    discount_rate: float
    pricing_basis: str
    outbound_solo_price_cny: float
    locked_outbound_price_cny: float
    discount_amount_cny: float
    return_freight_cny: float
    round_trip_revenue_cny: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "discount_rate": round(self.discount_rate, 6),
            "pricing_basis": self.pricing_basis,
            "outbound_solo_price_cny": round(self.outbound_solo_price_cny, 2),
            "locked_outbound_price_cny": round(self.locked_outbound_price_cny, 2),
            "discount_amount_cny": round(self.discount_amount_cny, 2),
            "return_freight_cny": round(self.return_freight_cny, 2),
            "round_trip_revenue_cny": round(self.round_trip_revenue_cny, 2),
        }


@dataclass(frozen=True)
class CancellationRecord:
    """晚到的返程撤单记录（同时保留撤单事件时间与台账接收时间）。"""

    return_order_id: str
    received_utc: datetime
    cancelled_utc: datetime | None = None
    reason: str = ""
    cancellation_id: int | None = None
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], received_utc: datetime | None = None) -> "CancellationRecord":
        if not isinstance(raw, dict):
            raise ValueError("cancellation record must be a JSON object")
        return_order_id = str(
            raw.get("return_order_id") or raw.get("return_id") or raw.get("order_id") or ""
        ).strip()
        if not return_order_id:
            raise ValueError("cancellation record requires return_order_id")
        cancelled_utc = _optional_utc(
            raw, ("cancelled_utc", "cancel_time", "cancelled_at", "event_utc", "撤单时间")
        )
        received = received_utc or _optional_utc(
            raw, ("received_utc", "received_at", "ingested_utc", "recorded_utc")
        )
        if received is None:
            received = datetime.now(timezone.utc)
        return cls(
            return_order_id=return_order_id,
            cancelled_utc=cancelled_utc,
            received_utc=received,
            reason=str(raw.get("reason") or raw.get("cancel_reason") or "").strip(),
            cancellation_id=raw.get("cancellation_id") if isinstance(raw.get("cancellation_id"), int) else None,
            raw=dict(raw),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "cancellation_id": self.cancellation_id,
            "return_order_id": self.return_order_id,
            "cancelled_utc": (
                self.cancelled_utc.strftime("%Y-%m-%dT%H:%M:%SZ") if self.cancelled_utc else None
            ),
            "received_utc": self.received_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RoundTripLock:
    """一笔实际配对的往返锁价记录（台账行 + 回执本体）。

    价格字段一经写入即不可变：返程事后撤单只翻转
    ``return_cancelled_after_lock``，结算价始终等于锁定价。
    """

    lock_id: str
    request_id: str
    return_order_id: str
    outbound_lane_code: str
    decision_code: str
    price_mode: str
    as_of_utc: datetime
    dispatch_utc: datetime
    lead_minutes: float
    connectivity: ConnectivityAssessment
    pricing: RoundTripPriceBreakdown
    price_digest: str
    created_utc: datetime
    lock_status: str = LOCK_STATUS_LOCKED
    return_cancelled_after_lock: bool = False
    settlement_price_cny: float | None = None
    settled_utc: datetime | None = None
    top_carrier_id: str | None = None
    top_carrier_realizable_price_cny: float | None = None
    replayed: bool = False

    @property
    def receipt_id(self) -> str:
        return self.lock_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.lock_id,
            "lock_id": self.lock_id,
            "pairing_id": self.lock_id,
            "request_id": self.request_id,
            "return_order_id": self.return_order_id,
            "outbound_lane_code": self.outbound_lane_code,
            "decision_code": self.decision_code,
            "decision_label_zh": DECISION_LABELS_ZH.get(self.decision_code, self.decision_code),
            "price_mode": self.price_mode,
            "as_of_utc": self.as_of_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "dispatch_utc": self.dispatch_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "lead_minutes": round(self.lead_minutes, 2),
            "connectivity": self.connectivity.to_dict(),
            "pricing": self.pricing.to_dict(),
            "locked_outbound_price_cny": round(self.pricing.locked_outbound_price_cny, 2),
            "outbound_solo_price_cny": round(self.pricing.outbound_solo_price_cny, 2),
            "return_freight_cny": round(self.pricing.return_freight_cny, 2),
            "round_trip_revenue_cny": round(self.pricing.round_trip_revenue_cny, 2),
            "discount_rate_applied": round(self.pricing.discount_rate, 6),
            "discount_amount_cny": round(self.pricing.discount_amount_cny, 2),
            "price_digest": self.price_digest,
            "lock_status": self.lock_status,
            "return_cancelled_after_lock": self.return_cancelled_after_lock,
            "settlement_price_cny": round(
                self.settlement_price_cny
                if self.settlement_price_cny is not None
                else self.pricing.locked_outbound_price_cny,
                2,
            ),
            "settled_utc": self.settled_utc.strftime("%Y-%m-%dT%H:%M:%SZ") if self.settled_utc else None,
            "top_carrier_id": self.top_carrier_id,
            "top_carrier_realizable_price_cny": (
                round(self.top_carrier_realizable_price_cny, 2)
                if self.top_carrier_realizable_price_cny is not None
                else None
            ),
            "created_utc": self.created_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "replayed": self.replayed,
        }


@dataclass(frozen=True)
class CandidateAssessment:
    """单个返程单的评估结果（含台账生命周期状态）。"""

    return_order: ReturnCargoOrder
    connectivity: ConnectivityAssessment
    lifecycle_status: str = LIFECYCLE_AVAILABLE
    usable: bool = True
    block_reasons: tuple[str, ...] = ()
    score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "return_order": self.return_order.to_dict(),
            "connectivity": self.connectivity.to_dict(),
            "lifecycle_status": self.lifecycle_status,
            "usable": self.usable,
            "block_reasons": list(self.block_reasons),
            "score": round(self.score, 6),
        }


@dataclass(frozen=True)
class RoundTripQuoteDecision:
    """一次去程往返报价裁定的完整回执级结果。"""

    request_id: str
    lane_code: str
    as_of_utc: datetime
    dispatch_utc: datetime
    lead_minutes: float
    decision_code: str
    locked: bool
    price_mode: str
    reason_codes: tuple[str, ...]
    candidates: tuple[CandidateAssessment, ...]
    selected_return_order_id: str | None
    realizable_outbound_price_cny: float
    indicative_round_trip_price_cny: float | None
    lock: RoundTripLock | None
    policy: RoundTripPolicy
    evaluated_utc: datetime
    pricing: RoundTripPriceBreakdown | None = None

    @property
    def decision_label_zh(self) -> str:
        return DECISION_LABELS_ZH.get(self.decision_code, self.decision_code)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "lane_code": self.lane_code,
            "as_of_utc": self.as_of_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "dispatch_utc": self.dispatch_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "lead_minutes": round(self.lead_minutes, 2),
            "decision_code": self.decision_code,
            "decision_label_zh": self.decision_label_zh,
            "locked": self.locked,
            "price_mode": self.price_mode,
            "reason_codes": list(self.reason_codes),
            "selected_return_order_id": self.selected_return_order_id,
            "realizable_outbound_price_cny": round(self.realizable_outbound_price_cny, 2),
            "indicative_round_trip_price_cny": (
                round(self.indicative_round_trip_price_cny, 2)
                if self.indicative_round_trip_price_cny is not None
                else None
            ),
            "lock": self.lock.to_dict() if self.lock is not None else None,
            "receipt": self.lock.to_dict() if self.lock is not None else None,
            "candidates": [item.to_dict() for item in self.candidates],
            "policy": self.policy.to_dict(),
            "pricing": self.pricing.to_dict() if self.pricing is not None else None,
            "evaluated_utc": self.evaluated_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }


@dataclass(frozen=True)
class PairingQueryFilter:
    request_id: str | None = None
    return_order_id: str | None = None
    lock_id: str | None = None
    lock_status: str | None = None
    include_cancelled_returns: bool = True
    limit: int = 100
