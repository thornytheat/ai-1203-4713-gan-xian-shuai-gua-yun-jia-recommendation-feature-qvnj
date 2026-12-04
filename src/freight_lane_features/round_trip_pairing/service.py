"""M8 往返配对锁价服务：接驳裁定、时限锁价、并发互斥台账与撤单因果处理。

设计要点（对应业务陷阱登记）：

* TRAP-55 并发双锁：``rt_pairing_locks.return_order_id`` 与
  ``request_id`` 双 UNIQUE，claim 事务以 ``BEGIN IMMEDIATE`` 串行化，
  进程内再挂可重入锁；同一返程单在任何时刻最多存在一笔去程锁价。
* TRAP-56 晚到撤单：撤单记录入台账后，新报价的候选评估立即把该返程单
  判为不可用；已落库锁价的价格列永不被撤单流程改写，结算价恒为锁定价。
* TRAP-57 临发车折扣风险：距发车 <= ``near_departure_minutes`` 且返程货
  仍 PENDING 时，只报去程全价（discount=0），不创建往返锁。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from freight_lane_features.lane_request_schema import NormalizedLaneRequest, parse_utc_timestamp
from freight_lane_features.round_trip_pairing.contracts import (
    CancellationRecord,
    CandidateAssessment,
    CONFIRM_CONFIRMED,
    CONFIRM_PENDING,
    ConnectivityAssessment,
    DECISION_NO_CONNECTABLE_RETURN,
    DECISION_NO_USABLE_RETURN,
    DECISION_RT_QUOTE_PENDING_CONFIRM,
    DECISION_ROUND_TRIP_LOCKED,
    DECISION_SOLO_NEAR_DEPARTURE,
    DECISION_DISPATCH_PASSED,
    LIFECYCLE_AVAILABLE,
    LIFECYCLE_CANCELLED,
    LIFECYCLE_LOCKED,
    LOCK_STATUS_LOCKED,
    LOCK_STATUS_SETTLED,
    PairingQueryFilter,
    ReturnCargoOrder,
    ReturnOrderAlreadyLocked,
    ReturnOrderCancelled,
    ReturnOrderNotFound,
    RoundTripLock,
    RoundTripPolicy,
    RoundTripPriceBreakdown,
    RoundTripQuoteDecision,
    REASON_CAPACITY_INSUFFICIENT,
    REASON_DELIVERY_DEADLINE_MISSED,
    REASON_PICKUP_DEADLINE_MISSED,
    REASON_READY_TOO_LATE,
    REASON_RETURN_ALREADY_LOCKED,
    REASON_RETURN_CANCELLED,
    REASON_ROUTE_HUB_MISMATCH,
    REASON_TRACTOR_TYPE_MISMATCH,
)
from freight_lane_features.tariff_feature_join import TariffRateCard

ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime(ISO_FMT)


def coerce_utc(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return parse_utc_timestamp(value)


def normalize_hub_name(name: str | None) -> str:
    """枢纽名归一：去全部空白并小写，兼容中文/英文与排版差异。"""
    return "".join(str(name or "").split()).strip().lower()


def lane_code_reverse_match(outbound_lane_code: str, return_lane_code: str) -> bool:
    """判断返程线路编码是否为去程线路的反向走廊（如 SH-GZ-TRUNK-01 -> GZ-SH-...）。"""
    out_parts = [part.strip().upper() for part in str(outbound_lane_code).split("-") if part.strip()]
    ret_parts = [part.strip().upper() for part in str(return_lane_code).split("-") if part.strip()]
    if len(out_parts) < 2 or len(ret_parts) < 2:
        return False
    reversed_out = [out_parts[1], out_parts[0], *out_parts[2:]]
    return ret_parts == reversed_out


def generate_lock_id(prefix: str = "RTL") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


def compute_price_digest(
    request_id: str,
    return_order_id: str,
    decision_code: str,
    pricing: RoundTripPriceBreakdown,
    policy: RoundTripPolicy,
) -> str:
    payload = {
        "request_id": request_id,
        "return_order_id": return_order_id,
        "decision_code": decision_code,
        "discount_rate": round(pricing.discount_rate, 8),
        "outbound_solo_price_cny": round(pricing.outbound_solo_price_cny, 2),
        "locked_outbound_price_cny": round(pricing.locked_outbound_price_cny, 2),
        "return_freight_cny": round(pricing.return_freight_cny, 2),
        "policy": policy.to_dict(),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------
# 两程接驳裁定
# ---------------------------------------------------------------------------


def assess_connectivity(
    request: NormalizedLaneRequest,
    ret: ReturnCargoOrder,
    policy: RoundTripPolicy,
    capacity_kg: float | None = None,
) -> ConnectivityAssessment:
    """按反向枢纽、时间链、周转、等待上限、截止时刻、载重与车型裁定能否接上。"""
    reasons: list[str] = []
    cap = float(capacity_kg if capacity_kg is not None else policy.default_pairing_capacity_kg)

    out_hub_match = normalize_hub_name(ret.origin_hub) == normalize_hub_name(request.destination_hub)
    back_hub_match = normalize_hub_name(ret.destination_hub) == normalize_hub_name(request.origin_hub)
    hub_route_match = bool(ret.origin_hub and ret.destination_hub and out_hub_match and back_hub_match)
    lane_route_match = bool(ret.lane_code and lane_code_reverse_match(request.lane_code, ret.lane_code))
    # 显式枢纽是权威接驳依据；仅当返程单未给枢纽时才回退到反向线路编码判断。
    route_match = hub_route_match if (ret.origin_hub and ret.destination_hub) else lane_route_match
    if not route_match:
        reasons.append(REASON_ROUTE_HUB_MISMATCH)

    if ret.cargo_weight_kg > cap + 1e-6:
        reasons.append(REASON_CAPACITY_INSUFFICIENT)

    if ret.tractor_type and request.tractor_type:
        if normalize_hub_name(ret.tractor_type) != normalize_hub_name(request.tractor_type):
            reasons.append(REASON_TRACTOR_TYPE_MISMATCH)

    speed = max(1e-6, policy.travel_speed_kmh)
    outbound_transit_hours = max(0.0, request.line_distance_km) / speed
    outbound_arrival = request.dispatch_utc + timedelta(hours=outbound_transit_hours)
    truck_ready = outbound_arrival + timedelta(hours=policy.turnaround_hours)

    return_distance_km = ret.distance_km if ret.distance_km > 0 else request.line_distance_km
    return_transit_hours = return_distance_km / speed

    cargo_ready = ret.ready_utc
    earliest_pickup = max(cargo_ready, truck_ready)
    scheduled_pickup = earliest_pickup
    wait_hours = max(0.0, (cargo_ready - truck_ready).total_seconds() / 3600.0)

    slack_parts: list[float] = [policy.max_connect_wait_hours - wait_hours]
    if cargo_ready > truck_ready + timedelta(hours=policy.max_connect_wait_hours):
        reasons.append(REASON_READY_TOO_LATE)

    if ret.pickup_deadline_utc is not None:
        pickup_margin = (ret.pickup_deadline_utc - scheduled_pickup).total_seconds() / 3600.0
        slack_parts.append(pickup_margin)
        if scheduled_pickup > ret.pickup_deadline_utc:
            reasons.append(REASON_PICKUP_DEADLINE_MISSED)

    if ret.delivery_deadline_utc is not None:
        return_delivery = scheduled_pickup + timedelta(hours=return_transit_hours)
        delivery_margin = (ret.delivery_deadline_utc - return_delivery).total_seconds() / 3600.0
        slack_parts.append(delivery_margin)
        if return_delivery > ret.delivery_deadline_utc:
            reasons.append(REASON_DELIVERY_DEADLINE_MISSED)

    time_slack_hours = min(slack_parts) if slack_parts else 0.0
    connectable = not reasons

    return ConnectivityAssessment(
        connectable=connectable,
        route_match=route_match,
        outbound_transit_hours=outbound_transit_hours,
        outbound_arrival_utc=outbound_arrival,
        turnaround_hours=policy.turnaround_hours,
        truck_ready_utc=truck_ready,
        return_transit_hours=return_transit_hours,
        cargo_ready_utc=cargo_ready,
        earliest_pickup_utc=earliest_pickup,
        scheduled_pickup_utc=scheduled_pickup,
        wait_hours=wait_hours,
        time_slack_hours=time_slack_hours,
        reasons=tuple(reasons),
    )


def candidate_score(assessment: ConnectivityAssessment) -> float:
    """候选返程单确定性排序分：时间裕量越大、等待越短越优。"""
    return float(assessment.time_slack_hours) - 0.01 * float(assessment.wait_hours)


def pick_best_candidate(candidates: Sequence[CandidateAssessment]) -> CandidateAssessment:
    return sorted(
        candidates,
        key=lambda item: (
            -item.score,
            item.connectivity.scheduled_pickup_utc,
            item.return_order.return_order_id,
        ),
    )[0]


# ---------------------------------------------------------------------------
# 运价测算（精排与回执/台账共用）
# ---------------------------------------------------------------------------


def effective_paired_discount(policy: RoundTripPolicy, rate_card: TariffRateCard) -> float:
    raw = (
        policy.paired_discount_rate
        if policy.paired_discount_rate is not None
        else rate_card.return_load_discount_rate
    )
    return max(0.0, min(1.0, float(raw)))


def _outbound_price(
    request: NormalizedLaneRequest,
    rate_card: TariffRateCard,
    discount_rate: float,
    carrier_rate: float,
    has_drop_hook: bool,
) -> tuple[float, float, float]:
    ton_km = request.ton_km_demand
    subsidy = rate_card.trailer_swap_subsidy_cny if has_drop_hook else 0.0
    solo = max(100.0, rate_card.base_hook_fee_cny + ton_km * carrier_rate - subsidy)
    locked = max(
        100.0,
        rate_card.base_hook_fee_cny + ton_km * carrier_rate * (1.0 - discount_rate) - subsidy,
    )
    return solo, locked, max(0.0, solo - locked)


def price_round_trip(
    request: NormalizedLaneRequest,
    rate_card: TariffRateCard,
    ret: ReturnCargoOrder,
    policy: RoundTripPolicy,
    *,
    discount_rate: float | None = None,
    carrier_rate: float | None = None,
    has_drop_hook: bool | None = None,
    pricing_basis: str = "rate_card_benchmark",
) -> RoundTripPriceBreakdown:
    """计算往返价明细。

    去程价沿用既有运价卡公式族（base + ton_km*rate*(1-discount) - 挂厢补贴），
    但折扣来源从「车队历史空返率统计折扣」替换为「已实际配对返程单支撑的
    真实返程折扣」；未锁价时 discount=0，即不兑现的折扣一律不报。
    """
    discount = effective_paired_discount(policy, rate_card) if discount_rate is None else max(
        0.0, min(1.0, float(discount_rate))
    )
    rate = rate_card.benchmark_cny_per_ton_km if carrier_rate is None else float(carrier_rate)
    if has_drop_hook is None:
        has_drop_hook = "drop_hook" in (request.tractor_type or "").lower()
    solo, locked, discount_amount = _outbound_price(
        request, rate_card, discount, rate, bool(has_drop_hook)
    )

    if ret.freight_cny is not None:
        return_freight = float(ret.freight_cny)
    else:
        return_km = ret.distance_km if ret.distance_km > 0 else request.line_distance_km
        return_rate = (
            ret.rate_cny_per_ton_km
            if ret.rate_cny_per_ton_km is not None
            else policy.default_return_rate_cny_per_ton_km
        )
        return_freight = (
            policy.return_base_fee_cny
            + (ret.cargo_weight_kg / 1000.0) * return_km * float(return_rate)
        )

    return RoundTripPriceBreakdown(
        discount_rate=discount,
        pricing_basis=pricing_basis,
        outbound_solo_price_cny=solo,
        locked_outbound_price_cny=locked,
        discount_amount_cny=discount_amount,
        return_freight_cny=return_freight,
        round_trip_revenue_cny=locked + return_freight,
    )


def price_outbound_only(
    request: NormalizedLaneRequest,
    rate_card: TariffRateCard,
    policy: RoundTripPolicy,
    *,
    carrier_rate: float | None = None,
    has_drop_hook: bool | None = None,
    pricing_basis: str = "rate_card_benchmark",
) -> RoundTripPriceBreakdown:
    """无实际配对时的去程可兑现全价（折扣率 0）。"""
    rate = rate_card.benchmark_cny_per_ton_km if carrier_rate is None else float(carrier_rate)
    if has_drop_hook is None:
        has_drop_hook = "drop_hook" in (request.tractor_type or "").lower()
    solo, _, _ = _outbound_price(request, rate_card, 0.0, rate, bool(has_drop_hook))
    return RoundTripPriceBreakdown(
        discount_rate=0.0,
        pricing_basis=pricing_basis,
        outbound_solo_price_cny=solo,
        locked_outbound_price_cny=solo,
        discount_amount_cny=0.0,
        return_freight_cny=0.0,
        round_trip_revenue_cny=solo,
    )


def realizable_carrier_quote(
    request: NormalizedLaneRequest,
    rate_card: TariffRateCard,
    carrier_feature: Any,
    discount_rate: float,
) -> float:
    """精排使用的「实际能兑现运价」：按候选车队自身报价率与挂厢标签，
    套用本次裁定允许的真实折扣（锁价=配对折扣；未锁=0）。"""
    tags = tuple(getattr(carrier_feature, "fleet_tags", ()) or ())
    has_drop_hook = "drop_hook" in {str(tag).lower() for tag in tags}
    _, locked, _ = _outbound_price(
        request,
        rate_card,
        max(0.0, min(1.0, float(discount_rate))),
        float(carrier_feature.quote_cny_per_ton_km),
        has_drop_hook,
    )
    return locked


# ---------------------------------------------------------------------------
# 时限裁定（纯函数，便于单测）
# ---------------------------------------------------------------------------


def adjudicate_round_trip_quote(
    request: NormalizedLaneRequest,
    candidates: Sequence[CandidateAssessment],
    as_of: datetime,
    policy: RoundTripPolicy,
    rate_card: TariffRateCard,
) -> RoundTripQuoteDecision:
    """按「两程能否接上 + 去程发车时限 + 返程货确认状态」裁定锁价动作。

    返回决策的 ``decision_code`` 即动作；``lock`` 由持久化层在原子占用
    返程单后回填。本函数不触碰数据库。
    """
    now = as_of.astimezone(timezone.utc) if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
    lead_minutes = (request.dispatch_utc - now).total_seconds() / 60.0
    scored = tuple(replace(candidate, score=candidate_score(candidate.connectivity)) for candidate in candidates)

    base_kwargs: dict[str, Any] = {
        "request_id": request.request_id,
        "lane_code": request.lane_code,
        "as_of_utc": now,
        "dispatch_utc": request.dispatch_utc,
        "lead_minutes": lead_minutes,
        "candidates": scored,
        "policy": policy,
        "evaluated_utc": utc_now(),
        "lock": None,
        "locked": False,
    }

    if lead_minutes < policy.min_quote_lead_minutes:
        pricing = price_outbound_only(request, rate_card, policy)
        return RoundTripQuoteDecision(
            **base_kwargs,
            decision_code=DECISION_DISPATCH_PASSED,
            price_mode="OUTBOUND_ONLY",
            reason_codes=(DECISION_DISPATCH_PASSED,),
            selected_return_order_id=None,
            realizable_outbound_price_cny=pricing.outbound_solo_price_cny,
            indicative_round_trip_price_cny=None,
            pricing=pricing,
        )

    connectable = [item for item in scored if item.connectivity.connectable]
    if not connectable:
        pricing = price_outbound_only(request, rate_card, policy)
        reasons = tuple(
            sorted({reason for item in scored for reason in item.connectivity.reasons})
        )
        return RoundTripQuoteDecision(
            **base_kwargs,
            decision_code=DECISION_NO_CONNECTABLE_RETURN,
            price_mode="OUTBOUND_ONLY",
            reason_codes=(DECISION_NO_CONNECTABLE_RETURN, *reasons),
            selected_return_order_id=None,
            realizable_outbound_price_cny=pricing.outbound_solo_price_cny,
            indicative_round_trip_price_cny=None,
            pricing=pricing,
        )

    usable = [item for item in connectable if item.usable]
    if not usable:
        pricing = price_outbound_only(request, rate_card, policy)
        reasons = tuple(sorted({block for item in connectable for block in item.block_reasons}))
        return RoundTripQuoteDecision(
            **base_kwargs,
            decision_code=DECISION_NO_USABLE_RETURN,
            price_mode="OUTBOUND_ONLY",
            reason_codes=(DECISION_NO_USABLE_RETURN, *reasons),
            selected_return_order_id=None,
            realizable_outbound_price_cny=pricing.outbound_solo_price_cny,
            indicative_round_trip_price_cny=None,
            pricing=pricing,
        )

    confirmed = [item for item in usable if item.return_order.confirmation_status == CONFIRM_CONFIRMED]
    pending = [item for item in usable if item.return_order.confirmation_status != CONFIRM_CONFIRMED]
    discount = effective_paired_discount(policy, rate_card)

    if confirmed:
        chosen = pick_best_candidate(confirmed)
        pricing = price_round_trip(
            request, rate_card, chosen.return_order, policy, discount_rate=discount
        )
        return RoundTripQuoteDecision(
            **base_kwargs,
            decision_code=DECISION_ROUND_TRIP_LOCKED,
            price_mode=DECISION_ROUND_TRIP_LOCKED,
            reason_codes=(),
            selected_return_order_id=chosen.return_order.return_order_id,
            realizable_outbound_price_cny=pricing.locked_outbound_price_cny,
            indicative_round_trip_price_cny=pricing.locked_outbound_price_cny,
            pricing=pricing,
        )

    chosen = pick_best_candidate(pending)
    indicative = price_round_trip(
        request, rate_card, chosen.return_order, policy, discount_rate=discount
    )
    solo_pricing = price_outbound_only(request, rate_card, policy)
    if lead_minutes <= policy.near_departure_minutes:
        return RoundTripQuoteDecision(
            **base_kwargs,
            decision_code=DECISION_SOLO_NEAR_DEPARTURE,
            price_mode="OUTBOUND_ONLY",
            reason_codes=("NEAR_DEPARTURE_WITH_PENDING_RETURN",),
            selected_return_order_id=chosen.return_order.return_order_id,
            realizable_outbound_price_cny=solo_pricing.outbound_solo_price_cny,
            indicative_round_trip_price_cny=indicative.locked_outbound_price_cny,
            pricing=solo_pricing,
        )

    return RoundTripQuoteDecision(
        **base_kwargs,
        decision_code=DECISION_RT_QUOTE_PENDING_CONFIRM,
        price_mode="ROUND_TRIP_INDICATIVE",
        reason_codes=("PENDING_RETURN_NOT_CONFIRMED",),
        selected_return_order_id=chosen.return_order.return_order_id,
        realizable_outbound_price_cny=solo_pricing.outbound_solo_price_cny,
        indicative_round_trip_price_cny=indicative.locked_outbound_price_cny,
        pricing=solo_pricing,
    )


# ---------------------------------------------------------------------------
# SQLite WAL 配对台账
# ---------------------------------------------------------------------------

_LOCK_COLUMNS = (
    "lock_id, request_id, return_order_id, outbound_lane_code, decision_code, price_mode, "
    "as_of_utc, dispatch_utc, lead_minutes, connectivity_json, pricing_json, "
    "discount_rate_applied, outbound_solo_price_cny, locked_outbound_price_cny, "
    "return_freight_cny, round_trip_revenue_cny, discount_amount_cny, "
    "top_carrier_id, top_carrier_realizable_price_cny, lock_status, "
    "return_cancelled_after_lock, settlement_price_cny, settled_utc, price_digest, "
    "created_utc, updated_utc"
)


class RoundTripPairingLedger:
    """往返配对 SQLite WAL 台账：返程单目录、撤单记录、不可变配对锁。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        return conn

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _initialize_db(self) -> None:
        with self._session() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rt_return_orders (
                    return_order_id TEXT PRIMARY KEY,
                    lane_code TEXT NOT NULL DEFAULT '',
                    origin_hub TEXT NOT NULL DEFAULT '',
                    destination_hub TEXT NOT NULL DEFAULT '',
                    ready_utc TEXT,
                    pickup_deadline_utc TEXT,
                    delivery_deadline_utc TEXT,
                    distance_km REAL NOT NULL DEFAULT 0,
                    cargo_weight_kg REAL,
                    freight_cny REAL,
                    rate_cny_per_ton_km REAL,
                    tractor_type TEXT NOT NULL DEFAULT '',
                    confirmation_status TEXT NOT NULL DEFAULT 'PENDING',
                    lifecycle_status TEXT NOT NULL DEFAULT 'AVAILABLE',
                    raw_json TEXT NOT NULL DEFAULT '{}',
                    created_utc TEXT NOT NULL,
                    updated_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rt_cancellations (
                    cancellation_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    return_order_id TEXT NOT NULL UNIQUE,
                    cancelled_utc TEXT,
                    received_utc TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    raw_json TEXT NOT NULL DEFAULT '{}',
                    created_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rt_pairing_locks (
                    lock_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL UNIQUE,
                    return_order_id TEXT NOT NULL UNIQUE,
                    outbound_lane_code TEXT NOT NULL,
                    decision_code TEXT NOT NULL,
                    price_mode TEXT NOT NULL,
                    as_of_utc TEXT NOT NULL,
                    dispatch_utc TEXT NOT NULL,
                    lead_minutes REAL NOT NULL,
                    connectivity_json TEXT NOT NULL,
                    pricing_json TEXT NOT NULL,
                    discount_rate_applied REAL NOT NULL,
                    outbound_solo_price_cny REAL NOT NULL,
                    locked_outbound_price_cny REAL NOT NULL,
                    return_freight_cny REAL NOT NULL,
                    round_trip_revenue_cny REAL NOT NULL,
                    discount_amount_cny REAL NOT NULL,
                    top_carrier_id TEXT,
                    top_carrier_realizable_price_cny REAL,
                    lock_status TEXT NOT NULL DEFAULT 'LOCKED',
                    return_cancelled_after_lock INTEGER NOT NULL DEFAULT 0,
                    settlement_price_cny REAL NOT NULL,
                    settled_utc TEXT,
                    price_digest TEXT NOT NULL,
                    created_utc TEXT NOT NULL,
                    updated_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rt_returns_route "
                "ON rt_return_orders(origin_hub, destination_hub)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rt_locks_return ON rt_pairing_locks(return_order_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rt_locks_request ON rt_pairing_locks(request_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rt_locks_status ON rt_pairing_locks(lock_status)"
            )
            conn.commit()

    def get_journal_mode(self) -> str:
        with self._session() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    # ---- 返程单目录 -------------------------------------------------------

    def register_return_order(self, ret: ReturnCargoOrder) -> None:
        now = iso_utc(utc_now()) or ""
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO rt_return_orders (
                    return_order_id, lane_code, origin_hub, destination_hub, ready_utc,
                    pickup_deadline_utc, delivery_deadline_utc, distance_km, cargo_weight_kg,
                    freight_cny, rate_cny_per_ton_km, tractor_type, confirmation_status,
                    lifecycle_status, raw_json, created_utc, updated_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'AVAILABLE', ?, ?, ?)
                ON CONFLICT(return_order_id) DO UPDATE SET
                    lane_code=excluded.lane_code,
                    origin_hub=excluded.origin_hub,
                    destination_hub=excluded.destination_hub,
                    ready_utc=excluded.ready_utc,
                    pickup_deadline_utc=excluded.pickup_deadline_utc,
                    delivery_deadline_utc=excluded.delivery_deadline_utc,
                    distance_km=excluded.distance_km,
                    cargo_weight_kg=excluded.cargo_weight_kg,
                    freight_cny=excluded.freight_cny,
                    rate_cny_per_ton_km=excluded.rate_cny_per_ton_km,
                    tractor_type=excluded.tractor_type,
                    confirmation_status=excluded.confirmation_status,
                    raw_json=excluded.raw_json,
                    updated_utc=excluded.updated_utc
                """,
                (
                    ret.return_order_id,
                    ret.lane_code,
                    ret.origin_hub,
                    ret.destination_hub,
                    iso_utc(ret.ready_utc),
                    iso_utc(ret.pickup_deadline_utc),
                    iso_utc(ret.delivery_deadline_utc),
                    ret.distance_km,
                    ret.cargo_weight_kg,
                    ret.freight_cny,
                    ret.rate_cny_per_ton_km,
                    ret.tractor_type,
                    ret.confirmation_status,
                    json.dumps(ret.raw, ensure_ascii=False, sort_keys=True),
                    now,
                    now,
                ),
            )
            conn.commit()

    def register_return_orders(self, orders: Sequence[ReturnCargoOrder | dict[str, Any]]) -> None:
        for item in orders:
            ret = item if isinstance(item, ReturnCargoOrder) else ReturnCargoOrder.from_dict(item)
            self.register_return_order(ret)

    def _row_to_return(self, row: sqlite3.Row) -> ReturnCargoOrder:
        ready_raw = row["ready_utc"]
        ready = parse_utc_timestamp(ready_raw) if ready_raw else datetime(1970, 1, 1, tzinfo=timezone.utc)
        raw: dict[str, Any] = {}
        try:
            raw = json.loads(row["raw_json"] or "{}")
        except json.JSONDecodeError:
            raw = {}
        return ReturnCargoOrder(
            return_order_id=str(row["return_order_id"]),
            lane_code=str(row["lane_code"] or ""),
            origin_hub=str(row["origin_hub"] or ""),
            destination_hub=str(row["destination_hub"] or ""),
            ready_utc=ready,
            pickup_deadline_utc=coerce_utc(row["pickup_deadline_utc"]),
            delivery_deadline_utc=coerce_utc(row["delivery_deadline_utc"]),
            distance_km=float(row["distance_km"] or 0.0),
            cargo_weight_kg=float(row["cargo_weight_kg"] or 0.0),
            freight_cny=(float(row["freight_cny"]) if row["freight_cny"] is not None else None),
            rate_cny_per_ton_km=(
                float(row["rate_cny_per_ton_km"]) if row["rate_cny_per_ton_km"] is not None else None
            ),
            tractor_type=str(row["tractor_type"] or ""),
            confirmation_status=str(row["confirmation_status"] or CONFIRM_PENDING),
            raw=raw,
        )

    def get_return_order(self, return_order_id: str) -> ReturnCargoOrder | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM rt_return_orders WHERE return_order_id = ?",
                (return_order_id,),
            ).fetchone()
        return self._row_to_return(row) if row else None

    def list_return_orders(self) -> list[ReturnCargoOrder]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM rt_return_orders ORDER BY return_order_id ASC"
            ).fetchall()
        return [self._row_to_return(row) for row in rows]

    def get_lifecycle_status(self, return_order_id: str) -> str | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT lifecycle_status FROM rt_return_orders WHERE return_order_id = ?",
                (return_order_id,),
            ).fetchone()
        return str(row["lifecycle_status"]) if row else None

    def has_cancellation(self, return_order_id: str) -> bool:
        with self._session() as conn:
            row = conn.execute(
                "SELECT 1 FROM rt_cancellations WHERE return_order_id = ? LIMIT 1",
                (return_order_id,),
            ).fetchone()
        return row is not None

    # ---- 撤单记录 ---------------------------------------------------------

    def record_cancellation(self, record: CancellationRecord) -> CancellationRecord:
        now = iso_utc(utc_now()) or ""
        received_iso = iso_utc(record.received_utc) or now
        with self._session() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO rt_cancellations (
                    return_order_id, cancelled_utc, received_utc, reason, raw_json, created_utc
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    record.return_order_id,
                    iso_utc(record.cancelled_utc),
                    received_iso,
                    record.reason,
                    json.dumps(record.raw, ensure_ascii=False, sort_keys=True),
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO rt_return_orders (
                    return_order_id, lane_code, origin_hub, destination_hub, ready_utc,
                    distance_km, cargo_weight_kg, confirmation_status, lifecycle_status,
                    raw_json, created_utc, updated_utc
                ) VALUES (?, '', '', '', NULL, 0, NULL, 'PENDING', 'CANCELLED', '{}', ?, ?)
                ON CONFLICT(return_order_id) DO UPDATE SET
                    lifecycle_status = 'CANCELLED',
                    updated_utc = excluded.updated_utc
                """,
                (record.return_order_id, now, now),
            )
            # 已锁价的去程配对只打撤单标记，价格行原样保留（仍按原价结算）。
            conn.execute(
                "UPDATE rt_pairing_locks SET return_cancelled_after_lock = 1, updated_utc = ? "
                "WHERE return_order_id = ?",
                (now, record.return_order_id),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM rt_cancellations WHERE return_order_id = ?",
                (record.return_order_id,),
            ).fetchone()

        assert row is not None
        return CancellationRecord(
            cancellation_id=int(row["cancellation_id"]),
            return_order_id=str(row["return_order_id"]),
            cancelled_utc=coerce_utc(row["cancelled_utc"]),
            received_utc=coerce_utc(row["received_utc"]) or utc_now(),
            reason=str(row["reason"] or ""),
        )

    def list_cancellations(self) -> list[CancellationRecord]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM rt_cancellations ORDER BY cancellation_id ASC"
            ).fetchall()
        return [
            CancellationRecord(
                cancellation_id=int(row["cancellation_id"]),
                return_order_id=str(row["return_order_id"]),
                cancelled_utc=coerce_utc(row["cancelled_utc"]),
                received_utc=coerce_utc(row["received_utc"]) or utc_now(),
                reason=str(row["reason"] or ""),
            )
            for row in rows
        ]

    # ---- 配对锁（并发互斥核心） -------------------------------------------

    def create_pairing_lock(self, lock: RoundTripLock) -> tuple[RoundTripLock, bool]:
        """原子占用返程单并写入配对锁。

        返回 ``(lock, created)``；若同一 request_id 已有配对则幂等返回旧锁
        （``created=False``）。同一 return_order_id 的第二笔去程在
        ``BEGIN IMMEDIATE`` + UNIQUE 约束下必败并抛
        :class:`ReturnOrderAlreadyLocked`。
        """
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("BEGIN IMMEDIATE")

            existing_request = conn.execute(
                "SELECT * FROM rt_pairing_locks WHERE request_id = ?",
                (lock.request_id,),
            ).fetchone()
            if existing_request is not None:
                conn.commit()
                return self._row_to_lock(existing_request), False

            ret_row = conn.execute(
                "SELECT lifecycle_status FROM rt_return_orders WHERE return_order_id = ?",
                (lock.return_order_id,),
            ).fetchone()
            cancel_row = conn.execute(
                "SELECT 1 FROM rt_cancellations WHERE return_order_id = ? LIMIT 1",
                (lock.return_order_id,),
            ).fetchone()
            if cancel_row is not None or (
                ret_row is not None and str(ret_row["lifecycle_status"]) == LIFECYCLE_CANCELLED
            ):
                conn.rollback()
                raise ReturnOrderCancelled(
                    f"return order {lock.return_order_id} has a cancellation record"
                )
            if ret_row is None:
                conn.rollback()
                raise ReturnOrderNotFound(f"return order {lock.return_order_id} not registered")
            if str(ret_row["lifecycle_status"]) == LIFECYCLE_LOCKED:
                conn.rollback()
                raise ReturnOrderAlreadyLocked(
                    f"return order {lock.return_order_id} is already locked by another outbound"
                )

            now = iso_utc(utc_now()) or ""
            params = (
                lock.lock_id,
                lock.request_id,
                lock.return_order_id,
                lock.outbound_lane_code,
                lock.decision_code,
                lock.price_mode,
                iso_utc(lock.as_of_utc),
                iso_utc(lock.dispatch_utc),
                lock.lead_minutes,
                json.dumps(lock.connectivity.to_dict(), ensure_ascii=False, sort_keys=True),
                json.dumps(lock.pricing.to_dict(), ensure_ascii=False, sort_keys=True),
                lock.pricing.discount_rate,
                lock.pricing.outbound_solo_price_cny,
                lock.pricing.locked_outbound_price_cny,
                lock.pricing.return_freight_cny,
                lock.pricing.round_trip_revenue_cny,
                lock.pricing.discount_amount_cny,
                lock.top_carrier_id,
                lock.top_carrier_realizable_price_cny,
                lock.lock_status,
                1 if lock.return_cancelled_after_lock else 0,
                lock.settlement_price_cny
                if lock.settlement_price_cny is not None
                else lock.pricing.locked_outbound_price_cny,
                iso_utc(lock.settled_utc),
                lock.price_digest,
                iso_utc(lock.created_utc) or now,
                now,
            )
            try:
                conn.execute(
                    f"""
                    INSERT INTO rt_pairing_locks ({_LOCK_COLUMNS})
                    VALUES ({", ".join("?" for _ in _LOCK_COLUMNS.split(","))})
                    """,
                    params,
                )
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise ReturnOrderAlreadyLocked(
                    f"return order {lock.return_order_id} is already paired (unique constraint)"
                ) from exc

            conn.execute(
                "UPDATE rt_return_orders SET lifecycle_status = ?, updated_utc = ? "
                "WHERE return_order_id = ?",
                (LIFECYCLE_LOCKED, now, lock.return_order_id),
            )
            conn.commit()
            return lock, True
        finally:
            conn.close()

    def bind_top_carrier(
        self, lock_id: str, carrier_id: str, realizable_price_cny: float
    ) -> RoundTripLock:
        now = iso_utc(utc_now()) or ""
        with self._session() as conn:
            conn.execute(
                "UPDATE rt_pairing_locks SET top_carrier_id = ?, "
                "top_carrier_realizable_price_cny = ?, updated_utc = ? WHERE lock_id = ?",
                (carrier_id, float(realizable_price_cny), now, lock_id),
            )
            conn.commit()
        lock = self.get_lock(lock_id)
        if lock is None:
            raise ReturnOrderNotFound(f"pairing lock {lock_id} not found")
        return lock

    def settle_lock(
        self,
        lock_id: str | None = None,
        request_id: str | None = None,
        return_order_id: str | None = None,
    ) -> RoundTripLock:
        lock = self._find_lock(lock_id=lock_id, request_id=request_id, return_order_id=return_order_id)
        if lock is None:
            raise ReturnOrderNotFound(
                f"pairing lock not found (lock_id={lock_id}, request_id={request_id}, "
                f"return_order_id={return_order_id})"
            )
        if lock.lock_status != LOCK_STATUS_SETTLED:
            now = iso_utc(utc_now()) or ""
            with self._session() as conn:
                conn.execute(
                    "UPDATE rt_pairing_locks SET lock_status = ?, settled_utc = ?, updated_utc = ? "
                    "WHERE lock_id = ?",
                    (LOCK_STATUS_SETTLED, now, now, lock.lock_id),
                )
                conn.commit()
        refreshed = self.get_lock(lock.lock_id)
        assert refreshed is not None
        return refreshed

    def _find_lock(
        self,
        lock_id: str | None = None,
        request_id: str | None = None,
        return_order_id: str | None = None,
    ) -> RoundTripLock | None:
        clauses: list[str] = []
        params: list[Any] = []
        if lock_id:
            clauses.append("lock_id = ?")
            params.append(lock_id)
        if request_id:
            clauses.append("request_id = ?")
            params.append(request_id)
        if return_order_id:
            clauses.append("return_order_id = ?")
            params.append(return_order_id)
        if not clauses:
            return None
        sql = f"SELECT * FROM rt_pairing_locks WHERE {' AND '.join(clauses)} ORDER BY created_utc DESC LIMIT 1"
        with self._session() as conn:
            row = conn.execute(sql, tuple(params)).fetchone()
        return self._row_to_lock(row) if row else None

    def get_lock(self, lock_id: str) -> RoundTripLock | None:
        return self._find_lock(lock_id=lock_id)

    def get_lock_by_request_id(self, request_id: str) -> RoundTripLock | None:
        return self._find_lock(request_id=request_id)

    def get_lock_by_return_order_id(self, return_order_id: str) -> RoundTripLock | None:
        return self._find_lock(return_order_id=return_order_id)

    def query_locks(self, query_filter: PairingQueryFilter | None = None) -> list[RoundTripLock]:
        active = query_filter or PairingQueryFilter()
        clauses: list[str] = []
        params: list[Any] = []
        if active.request_id:
            clauses.append("request_id = ?")
            params.append(active.request_id)
        if active.return_order_id:
            clauses.append("return_order_id = ?")
            params.append(active.return_order_id)
        if active.lock_id:
            clauses.append("lock_id = ?")
            params.append(active.lock_id)
        if active.lock_status:
            clauses.append("lock_status = ?")
            params.append(active.lock_status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit = max(1, min(1000, active.limit))
        with self._session() as conn:
            rows = conn.execute(
                f"SELECT * FROM rt_pairing_locks {where} ORDER BY rowid DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [self._row_to_lock(row) for row in rows]

    def summarize(self) -> dict[str, Any]:
        with self._session() as conn:
            lock_rows = conn.execute(
                "SELECT decision_code, lock_status, return_cancelled_after_lock, "
                "locked_outbound_price_cny, round_trip_revenue_cny FROM rt_pairing_locks"
            ).fetchall()
            return_rows = conn.execute("SELECT lifecycle_status FROM rt_return_orders").fetchall()
            cancel_count = conn.execute("SELECT COUNT(*) AS cnt FROM rt_cancellations").fetchone()["cnt"]
        by_decision: dict[str, int] = {}
        by_status: dict[str, int] = {}
        cancelled_after_lock = 0
        locked_revenue = 0.0
        settlement_total = 0.0
        for row in lock_rows:
            by_decision[str(row["decision_code"])] = by_decision.get(str(row["decision_code"]), 0) + 1
            by_status[str(row["lock_status"])] = by_status.get(str(row["lock_status"]), 0) + 1
            if int(row["return_cancelled_after_lock"]):
                cancelled_after_lock += 1
            locked_revenue += float(row["round_trip_revenue_cny"] or 0.0)
            settlement_total += float(row["locked_outbound_price_cny"] or 0.0)
        by_lifecycle: dict[str, int] = {}
        for row in return_rows:
            key = str(row["lifecycle_status"])
            by_lifecycle[key] = by_lifecycle.get(key, 0) + 1
        return {
            "pairing_count": len(lock_rows),
            "by_decision_code": dict(sorted(by_decision.items())),
            "by_lock_status": dict(sorted(by_status.items())),
            "return_order_count": len(return_rows),
            "return_by_lifecycle": dict(sorted(by_lifecycle.items())),
            "cancellation_record_count": int(cancel_count),
            "return_cancelled_after_lock_count": cancelled_after_lock,
            "locked_round_trip_revenue_cny": round(locked_revenue, 2),
            "settlement_price_total_cny": round(settlement_total, 2),
        }

    def export_pairings_atomic_json(
        self,
        target_path: str | Path,
        query_filter: PairingQueryFilter | None = None,
    ) -> dict[str, Any]:
        destination = Path(target_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        locks = self.query_locks(query_filter)
        exported_utc = iso_utc(utc_now()) or ""
        document = {
            "exported_utc": exported_utc,
            "record_count": len(locks),
            "summary": self.summarize(),
            "pairings": [lock.to_dict() for lock in locks],
            "cancellations": [item.to_dict() for item in self.list_cancellations()],
        }
        payload_bytes = json.dumps(document, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8")
        expected_sha = hashlib.sha256(payload_bytes).hexdigest()
        fd, temp_name = tempfile.mkstemp(
            prefix=".round_trip_export_", suffix=".tmp", dir=str(destination.parent)
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, destination)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
        verified_sha = hashlib.sha256(destination.read_bytes()).hexdigest()
        return {
            "export_path": str(destination),
            "record_count": len(locks),
            "export_sha256": verified_sha,
            "exported_utc": exported_utc,
            "atomic_verified": verified_sha == expected_sha,
        }

    def _row_to_connectivity(self, data: dict[str, Any]) -> ConnectivityAssessment:
        return ConnectivityAssessment(
            connectable=bool(data["connectable"]),
            route_match=bool(data["route_match"]),
            outbound_transit_hours=float(data["outbound_transit_hours"]),
            outbound_arrival_utc=parse_utc_timestamp(data["outbound_arrival_utc"]),
            turnaround_hours=float(data["turnaround_hours"]),
            truck_ready_utc=parse_utc_timestamp(data["truck_ready_utc"]),
            return_transit_hours=float(data["return_transit_hours"]),
            cargo_ready_utc=parse_utc_timestamp(data["cargo_ready_utc"]),
            earliest_pickup_utc=parse_utc_timestamp(data["earliest_pickup_utc"]),
            scheduled_pickup_utc=parse_utc_timestamp(data["scheduled_pickup_utc"]),
            wait_hours=float(data["wait_hours"]),
            time_slack_hours=float(data["time_slack_hours"]),
            reasons=tuple(data.get("reasons") or ()),
        )

    def _row_to_pricing(self, data: dict[str, Any]) -> RoundTripPriceBreakdown:
        return RoundTripPriceBreakdown(
            discount_rate=float(data["discount_rate"]),
            pricing_basis=str(data.get("pricing_basis") or "rate_card_benchmark"),
            outbound_solo_price_cny=float(data["outbound_solo_price_cny"]),
            locked_outbound_price_cny=float(data["locked_outbound_price_cny"]),
            discount_amount_cny=float(data["discount_amount_cny"]),
            return_freight_cny=float(data["return_freight_cny"]),
            round_trip_revenue_cny=float(data["round_trip_revenue_cny"]),
        )

    def _row_to_lock(self, row: sqlite3.Row) -> RoundTripLock:
        connectivity = self._row_to_connectivity(json.loads(row["connectivity_json"]))
        pricing = self._row_to_pricing(json.loads(row["pricing_json"]))
        settled_raw = row["settled_utc"]
        return RoundTripLock(
            lock_id=str(row["lock_id"]),
            request_id=str(row["request_id"]),
            return_order_id=str(row["return_order_id"]),
            outbound_lane_code=str(row["outbound_lane_code"]),
            decision_code=str(row["decision_code"]),
            price_mode=str(row["price_mode"]),
            as_of_utc=parse_utc_timestamp(row["as_of_utc"]),
            dispatch_utc=parse_utc_timestamp(row["dispatch_utc"]),
            lead_minutes=float(row["lead_minutes"]),
            connectivity=connectivity,
            pricing=pricing,
            price_digest=str(row["price_digest"]),
            created_utc=parse_utc_timestamp(row["created_utc"]),
            lock_status=str(row["lock_status"]),
            return_cancelled_after_lock=bool(int(row["return_cancelled_after_lock"])),
            settlement_price_cny=float(row["settlement_price_cny"]),
            settled_utc=parse_utc_timestamp(settled_raw) if settled_raw else None,
            top_carrier_id=(str(row["top_carrier_id"]) if row["top_carrier_id"] is not None else None),
            top_carrier_realizable_price_cny=(
                float(row["top_carrier_realizable_price_cny"])
                if row["top_carrier_realizable_price_cny"] is not None
                else None
            ),
        )


# ---------------------------------------------------------------------------
# 对外门面：编排注册 -> 评估 -> 原子锁价 -> 冲突重裁
# ---------------------------------------------------------------------------


class RoundTripPairingService:
    """往返配对锁价门面，组合纯裁定引擎与 SQLite 台账。"""

    def __init__(
        self,
        db_path: str | Path,
        policy: RoundTripPolicy | dict[str, Any] | None = None,
    ) -> None:
        if policy is None:
            self.policy = RoundTripPolicy()
        elif isinstance(policy, RoundTripPolicy):
            self.policy = policy
        else:
            self.policy = RoundTripPolicy.from_dict(policy)
        self.ledger = RoundTripPairingLedger(db_path)
        self._claim_lock = threading.RLock()

    # ---- 目录与撤单 -------------------------------------------------------

    def register_return_orders(self, orders: Sequence[ReturnCargoOrder | dict[str, Any]]) -> None:
        self.ledger.register_return_orders(orders)

    def record_cancellation(self, record: CancellationRecord | dict[str, Any]) -> CancellationRecord:
        parsed = record if isinstance(record, CancellationRecord) else CancellationRecord.from_dict(record)
        return self.ledger.record_cancellation(parsed)

    def ingest_cancellations(
        self, records: Sequence[CancellationRecord | dict[str, Any]]
    ) -> list[CancellationRecord]:
        return [self.record_cancellation(item) for item in records]

    def list_return_orders(self) -> list[ReturnCargoOrder]:
        return self.ledger.list_return_orders()

    def list_cancellations(self) -> list[CancellationRecord]:
        return self.ledger.list_cancellations()

    def query_pairings(self, query_filter: PairingQueryFilter | None = None) -> list[RoundTripLock]:
        return self.ledger.query_locks(query_filter)

    def get_pairing(
        self,
        lock_id: str | None = None,
        request_id: str | None = None,
        return_order_id: str | None = None,
    ) -> RoundTripLock | None:
        return self.ledger._find_lock(  # noqa: SLF001 - 门面透传
            lock_id=lock_id, request_id=request_id, return_order_id=return_order_id
        )

    def settle_pairing(
        self,
        lock_id: str | None = None,
        request_id: str | None = None,
        return_order_id: str | None = None,
    ) -> RoundTripLock:
        return self.ledger.settle_lock(
            lock_id=lock_id, request_id=request_id, return_order_id=return_order_id
        )

    def bind_top_carrier(
        self, lock_id: str, carrier_id: str, realizable_price_cny: float
    ) -> RoundTripLock:
        return self.ledger.bind_top_carrier(lock_id, carrier_id, realizable_price_cny)

    def summarize(self) -> dict[str, Any]:
        return self.ledger.summarize()

    def export_pairings(self, target_path: str | Path, query_filter: PairingQueryFilter | None = None) -> dict[str, Any]:
        return self.ledger.export_pairings_atomic_json(target_path, query_filter)

    def get_journal_mode(self) -> str:
        return self.ledger.get_journal_mode()

    # ---- 核心报价/锁价 ----------------------------------------------------

    def _build_assessments(
        self,
        request: NormalizedLaneRequest,
        orders: Sequence[ReturnCargoOrder],
        rate_card: TariffRateCard,
    ) -> list[CandidateAssessment]:
        assessments: list[CandidateAssessment] = []
        for ret in orders:
            lifecycle = self.ledger.get_lifecycle_status(ret.return_order_id) or LIFECYCLE_AVAILABLE
            cancelled = self.ledger.has_cancellation(ret.return_order_id)
            block_reasons: list[str] = []
            if cancelled or lifecycle == LIFECYCLE_CANCELLED:
                block_reasons.append(REASON_RETURN_CANCELLED)
            if lifecycle == LIFECYCLE_LOCKED:
                block_reasons.append(REASON_RETURN_ALREADY_LOCKED)
            connectivity = assess_connectivity(
                request, ret, self.policy, capacity_kg=rate_card.max_legal_payload_kg
            )
            assessments.append(
                CandidateAssessment(
                    return_order=ret,
                    connectivity=connectivity,
                    lifecycle_status=lifecycle,
                    usable=not block_reasons,
                    block_reasons=tuple(block_reasons),
                    score=candidate_score(connectivity),
                )
            )
        return assessments

    def _build_lock_record(
        self,
        decision: RoundTripQuoteDecision,
        chosen: CandidateAssessment,
        lock_id: str,
        created_utc: datetime,
    ) -> RoundTripLock:
        assert decision.pricing is not None
        digest = compute_price_digest(
            decision.request_id,
            chosen.return_order.return_order_id,
            decision.decision_code,
            decision.pricing,
            self.policy,
        )
        return RoundTripLock(
            lock_id=lock_id,
            request_id=decision.request_id,
            return_order_id=chosen.return_order.return_order_id,
            outbound_lane_code=decision.lane_code,
            decision_code=DECISION_ROUND_TRIP_LOCKED,
            price_mode=DECISION_ROUND_TRIP_LOCKED,
            as_of_utc=decision.as_of_utc,
            dispatch_utc=decision.dispatch_utc,
            lead_minutes=decision.lead_minutes,
            connectivity=chosen.connectivity,
            pricing=decision.pricing,
            price_digest=digest,
            created_utc=created_utc,
            lock_status=LOCK_STATUS_LOCKED,
            settlement_price_cny=decision.pricing.locked_outbound_price_cny,
        )

    def quote_outbound(
        self,
        request: NormalizedLaneRequest,
        rate_card: TariffRateCard,
        return_orders: Sequence[ReturnCargoOrder | dict[str, Any]] | None = None,
        as_of: str | datetime | None = None,
        *,
        lock: bool = True,
        lock_id: str | None = None,
    ) -> RoundTripQuoteDecision:
        """对一笔去程单执行往返报价裁定，并在裁定允许时原子锁价。

        ``return_orders`` 为 None 时使用台账内已登记的返程单目录；传入列表
        （含空列表）时先登记再仅评估该批返程单。
        """
        now = coerce_utc(as_of) or utc_now()

        if return_orders is not None:
            orders = [
                item if isinstance(item, ReturnCargoOrder) else ReturnCargoOrder.from_dict(item)
                for item in return_orders
            ]
            self.ledger.register_return_orders(orders)
        else:
            orders = self.ledger.list_return_orders()

        # 幂等回放：同一去程单在台账中已有实际配对时，直接回原回执。
        # 即使关联返程事后撤单/被占用，锁价与结算价也保持不变。
        if lock:
            existing = self.ledger.get_lock_by_request_id(request.request_id)
            if existing is not None:
                return self._replay_decision(request, existing, now)

        with self._claim_lock:
            decision = self._adjudicate(
                request=request, orders=orders, rate_card=rate_card, now=now
            )
            if not lock or decision.decision_code != DECISION_ROUND_TRIP_LOCKED:
                return decision

            # 并发竞争时最多重裁一次：落败返程单此刻已是 LOCKED，重裁会选
            # 下一个可用候选或回退去程实价，保证不产生第二笔锁。
            for attempt in range(2):
                chosen = next(
                    item
                    for item in decision.candidates
                    if item.return_order.return_order_id == decision.selected_return_order_id
                )
                proposed_id = lock_id or generate_lock_id(self.policy.lock_id_prefix)
                lock_record = self._build_lock_record(
                    decision, chosen, proposed_id, utc_now()
                )
                try:
                    stored, created = self.ledger.create_pairing_lock(lock_record)
                except ReturnOrderAlreadyLocked:
                    if attempt == 0:
                        decision = self._adjudicate(
                            request=request, orders=orders, rate_card=rate_card, now=now
                        )
                        if decision.decision_code != DECISION_ROUND_TRIP_LOCKED:
                            return decision
                        continue
                    raise
                if not created:
                    return replace(
                        decision,
                        locked=True,
                        lock=replace(stored, replayed=True),
                        selected_return_order_id=stored.return_order_id,
                    )
                return replace(decision, locked=True, lock=stored)

            return decision  # pragma: no cover

    def _replay_decision(
        self,
        request: NormalizedLaneRequest,
        existing: RoundTripLock,
        now: datetime,
    ) -> RoundTripQuoteDecision:
        """把台账中已有的实际配对重建为报价回执（幂等重放，价格不变）。"""
        replayed_lock = replace(existing, replayed=True)
        return RoundTripQuoteDecision(
            request_id=request.request_id,
            lane_code=request.lane_code,
            as_of_utc=existing.as_of_utc,
            dispatch_utc=existing.dispatch_utc,
            lead_minutes=existing.lead_minutes,
            decision_code=existing.decision_code,
            locked=True,
            price_mode=existing.price_mode,
            reason_codes=("IDEMPOTENT_REPLAY",),
            candidates=(),
            selected_return_order_id=existing.return_order_id,
            realizable_outbound_price_cny=existing.pricing.locked_outbound_price_cny,
            indicative_round_trip_price_cny=existing.pricing.locked_outbound_price_cny,
            lock=replayed_lock,
            policy=self.policy,
            evaluated_utc=now,
            pricing=existing.pricing,
        )

    def _adjudicate(
        self,
        request: NormalizedLaneRequest,
        orders: Sequence[ReturnCargoOrder],
        rate_card: TariffRateCard,
        now: datetime,
    ) -> RoundTripQuoteDecision:
        assessments = self._build_assessments(request, orders, rate_card)
        return adjudicate_round_trip_quote(
            request=request,
            candidates=assessments,
            as_of=now,
            policy=self.policy,
            rate_card=rate_card,
        )

    def lock_pairing(
        self,
        request: NormalizedLaneRequest,
        rate_card: TariffRateCard,
        return_order_id: str,
        as_of: str | datetime | None = None,
        return_order: ReturnCargoOrder | dict[str, Any] | None = None,
    ) -> RoundTripQuoteDecision:
        """显式锁定指定返程单（用于确认后的锁价动作）。

        若该返程单按策略此刻不应锁（未确认且临发车、不可接等），返回的
        决策 ``locked=False``，由调用方映射为 4xx/业务拒绝；若返程单已被
        其他去程锁定或已撤单，则直接抛并发/撤单冲突异常。
        """
        if return_order is not None:
            ret = (
                return_order
                if isinstance(return_order, ReturnCargoOrder)
                else ReturnCargoOrder.from_dict(return_order)
            )
            if ret.return_order_id != return_order_id:
                raise ValueError("return_order_id does not match the supplied return order")
            orders: list[ReturnCargoOrder] = [ret]
            self.ledger.register_return_order(ret)
        else:
            stored = self.ledger.get_return_order(return_order_id)
            if stored is None:
                raise ReturnOrderNotFound(f"return order {return_order_id} not registered")
            orders = [stored]

        lifecycle = self.ledger.get_lifecycle_status(return_order_id)
        if self.ledger.has_cancellation(return_order_id) or lifecycle == LIFECYCLE_CANCELLED:
            raise ReturnOrderCancelled(
                f"return order {return_order_id} has a cancellation record"
            )
        if lifecycle == LIFECYCLE_LOCKED:
            existing = self.ledger.get_lock_by_request_id(request.request_id)
            if existing is not None and existing.return_order_id == return_order_id:
                return self.quote_outbound(
                    request, rate_card, return_orders=orders, as_of=as_of, lock=True
                )
            raise ReturnOrderAlreadyLocked(
                f"return order {return_order_id} is already locked by another outbound"
            )

        return self.quote_outbound(
            request, rate_card, return_orders=orders, as_of=as_of, lock=True
        )
