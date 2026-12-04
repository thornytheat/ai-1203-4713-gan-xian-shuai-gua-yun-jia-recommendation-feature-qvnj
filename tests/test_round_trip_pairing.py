from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from freight_lane_features import FreightLanePipeline, load_runtime_settings
from freight_lane_features.cli import run_cli
from freight_lane_features.http_server import create_http_server
from freight_lane_features.lane_request_schema import LaneRequestParser
from freight_lane_features.round_trip_pairing import (
    DECISION_NO_CONNECTABLE_RETURN,
    DECISION_NO_USABLE_RETURN,
    DECISION_ROUND_TRIP_LOCKED,
    DECISION_RT_QUOTE_PENDING_CONFIRM,
    DECISION_SOLO_NEAR_DEPARTURE,
    PairingQueryFilter,
    RoundTripLock,
    RoundTripPairingLedger,
    RoundTripPairingService,
    RoundTripPolicy,
    ReturnOrderAlreadyLocked,
    assess_connectivity,
    price_outbound_only,
    price_round_trip,
    realizable_carrier_quote,
)
from freight_lane_features.round_trip_locking.service import RoundTripLockService as AliasLockService
from freight_lane_features.round_trip import RoundTripPairingService as FlatAliasService
from freight_lane_features.tariff_feature_join import TariffRateCard

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DIR = PROJECT_ROOT / "sample_data"

DISPATCH = "2026-12-12T02:00:00Z"
AS_OF_EARLY = "2026-12-11T10:00:00Z"


def make_rate_card() -> TariffRateCard:
    return TariffRateCard.from_dict(
        {
            "lane_code": "SH-GZ-TRUNK-01",
            "origin_hub": "上海嘉定分拨中心",
            "destination_hub": "广州白云甩挂站",
            "standard_distance_km": 1000.0,
            "base_hook_fee_cny": 600.0,
            "benchmark_cny_per_ton_km": 0.40,
            "trailer_swap_subsidy_cny": 200.0,
            "return_load_discount_rate": 0.08,
            "sla_hours": 20.0,
            "max_legal_payload_kg": 34000.0,
        }
    )


def make_request(
    request_id: str = "REQ-RT-TEST-001",
    dispatch_time: str = DISPATCH,
    weight: float = 20.0,
    weight_unit: str = "吨",
    distance: float = 1000.0,
    distance_unit: str = "km",
    tractor_type: str = "4x2_drop_hook",
) -> dict:
    return {
        "request_id": request_id,
        "lane_code": "SH-GZ-TRUNK-01",
        "origin_hub": "上海嘉定分拨中心",
        "destination_hub": "广州白云甩挂站",
        "dispatch_time": dispatch_time,
        "cargo_weight": weight,
        "weight_unit": weight_unit,
        "line_distance": distance,
        "distance_unit": distance_unit,
        "tractor_type": tractor_type,
        "candidate_carrier_ids": ["CAR-HUADONG-01"],
    }


def make_return(
    return_order_id: str = "RT-TEST-001",
    *,
    confirmation: str = "confirmed",
    ready: str = "2026-12-12T19:00:00Z",
    pickup_deadline: str | None = "2026-12-12T23:00:00Z",
    delivery_deadline: str | None = "2026-12-13T20:00:00Z",
    weight: float = 18.0,
    weight_unit: str = "吨",
    distance: float = 1000.0,
    distance_unit: str = "km",
    origin_hub: str = "广州白云甩挂站",
    destination_hub: str = "上海嘉定分拨中心",
    lane_code: str = "GZ-SH-TRUNK-01",
    tractor_type: str = "4x2_drop_hook",
    freight_cny: float | None = None,
    rate_cny_per_ton_km: float | None = None,
) -> dict:
    payload = {
        "return_order_id": return_order_id,
        "lane_code": lane_code,
        "origin_hub": origin_hub,
        "destination_hub": destination_hub,
        "ready_utc": ready,
        "distance": distance,
        "distance_unit": distance_unit,
        "cargo_weight": weight,
        "weight_unit": weight_unit,
        "tractor_type": tractor_type,
        "confirmation_status": confirmation,
    }
    if pickup_deadline:
        payload["pickup_deadline_utc"] = pickup_deadline
    if delivery_deadline:
        payload["delivery_deadline_utc"] = delivery_deadline
    if freight_cny is not None:
        payload["freight_cny"] = freight_cny
    if rate_cny_per_ton_km is not None:
        payload["rate_cny_per_ton_km"] = rate_cny_per_ton_km
    return payload


class TestRoundTripConnectivity(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = LaneRequestParser()
        self.policy = RoundTripPolicy()
        self.card = make_rate_card()
        self.request = self.parser.parse_single(make_request())

    def test_connectable_chain_matches_reverse_hubs_and_time_window(self) -> None:
        ret = self._parse_return(make_return())
        assessment = assess_connectivity(self.request, ret, self.policy, self.card.max_legal_payload_kg)
        self.assertTrue(assessment.route_match)
        self.assertTrue(assessment.connectable, assessment.reasons)
        # 1000km / 60kmh = 16h40m；02:00 + 16:40 = 18:40 到广州；+2h 周转 = 20:40 可接
        self.assertEqual(assessment.outbound_arrival_utc.strftime("%H:%M"), "18:40")
        self.assertEqual(assessment.truck_ready_utc.strftime("%H:%M"), "20:40")
        # 返程货 19:00 已好，但卡车 20:40 才就绪，实际接驳取后者
        self.assertEqual(assessment.scheduled_pickup_utc.strftime("%H:%M"), "20:40")
        self.assertEqual(assessment.reasons, ())

    def test_hub_mismatch_is_rejected_without_lane_fallback(self) -> None:
        raw = make_return(origin_hub="深圳平湖枢纽", destination_hub="武汉东西湖甩挂园")
        ret = self._parse_return(raw)
        assessment = assess_connectivity(self.request, ret, self.policy)
        self.assertFalse(assessment.connectable)
        self.assertIn("ROUTE_HUB_MISMATCH", assessment.reasons)

    def test_reverse_lane_code_used_when_hubs_absent(self) -> None:
        raw = make_return(origin_hub="", destination_hub="", lane_code="GZ-SH-TRUNK-01")
        ret = self._parse_return(raw)
        assessment = assess_connectivity(self.request, ret, self.policy)
        self.assertTrue(assessment.route_match)
        self.assertTrue(assessment.connectable, assessment.reasons)

    def test_return_ready_too_late_beyond_wait_limit(self) -> None:
        # 卡车 20:40 就绪；max_wait=12h -> 次日 08:40 后到货即不可接
        raw = make_return(ready="2026-12-13T09:00:00Z", pickup_deadline="2026-12-13T23:00:00Z",
                          delivery_deadline="2026-12-14T20:00:00Z")
        ret = self._parse_return(raw)
        assessment = assess_connectivity(self.request, ret, self.policy)
        self.assertFalse(assessment.connectable)
        self.assertIn("RETURN_READY_TOO_LATE", assessment.reasons)

    def test_pickup_and_delivery_deadline_violations(self) -> None:
        raw_pickup = make_return("RT-PICKUP", pickup_deadline="2026-12-12T20:00:00Z")
        assessment_pickup = assess_connectivity(
            self.request, self._parse_return(raw_pickup), self.policy
        )
        self.assertIn("PICKUP_DEADLINE_MISSED", assessment_pickup.reasons)

        raw_delivery = make_return(
            "RT-DELIVERY",
            ready="2026-12-12T19:00:00Z",
            pickup_deadline="2026-12-13T23:00:00Z",
            delivery_deadline="2026-12-13T10:00:00Z",
        )
        assessment_delivery = assess_connectivity(
            self.request, self._parse_return(raw_delivery), self.policy
        )
        self.assertIn("RETURN_DELIVERY_DEADLINE_MISSED", assessment_delivery.reasons)

    def test_capacity_and_tractor_type_guards(self) -> None:
        overweight = self._parse_return(make_return(weight=35.0))
        assessment = assess_connectivity(self.request, overweight, self.policy, 34000.0)
        self.assertIn("RETURN_WEIGHT_EXCEEDS_CAPACITY", assessment.reasons)

        wrong_tractor = self._parse_return(make_return(tractor_type="6x4_drop_hook"))
        assessment = assess_connectivity(self.request, wrong_tractor, self.policy)
        self.assertIn("TRACTOR_TYPE_MISMATCH", assessment.reasons)

    def test_weight_and_distance_units_normalized(self) -> None:
        raw = make_return(weight=18000, weight_unit="公斤", distance=1000000, distance_unit="m")
        ret = self._parse_return(raw)
        self.assertAlmostEqual(ret.cargo_weight_kg, 18000.0)
        self.assertAlmostEqual(ret.distance_km, 1000.0)

    def _parse_return(self, raw: dict) -> object:
        from freight_lane_features.round_trip_pairing import ReturnCargoOrder

        return ReturnCargoOrder.from_dict(raw)


class TestRoundTripAdjudication(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service = RoundTripPairingService(Path(self.tmp.name) / "rt.sqlite3")
        self.parser = LaneRequestParser()
        self.card = make_rate_card()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _req(self, rid: str = "REQ-ADJ-1", **kw) -> object:
        return self.parser.parse_single(make_request(rid, **kw))

    def test_trap57_early_confirmed_return_locks_round_trip_price(self) -> None:
        decision = self.service.quote_outbound(
            self._req(), self.card, [make_return()], as_of=AS_OF_EARLY
        )
        self.assertEqual(decision.decision_code, DECISION_ROUND_TRIP_LOCKED)
        self.assertTrue(decision.locked)
        self.assertIsNotNone(decision.lock)
        # 卡基准价：600 + 20t*1000km*0.40*(1-0.08) - 200 = 7760.0
        self.assertAlmostEqual(decision.lock.pricing.locked_outbound_price_cny, 7760.0, places=2)
        self.assertAlmostEqual(decision.lock.pricing.outbound_solo_price_cny, 8400.0, places=2)
        self.assertEqual(decision.lock.return_order_id, "RT-TEST-001")
        # 返程单被占用
        self.assertEqual(self.service.ledger.get_lifecycle_status("RT-TEST-001"), "LOCKED")
        self.assertEqual(len(self.service.query_pairings()), 1)

    def test_trap57_near_departure_pending_return_withholds_discount(self) -> None:
        pending = make_return("RT-PEND", confirmation="pending")
        # 距发车 60 分钟，处于 120 分钟临发车窗口内
        decision = self.service.quote_outbound(
            self._req("REQ-NEAR"), self.card, [pending], as_of="2026-12-12T01:00:00Z"
        )
        self.assertEqual(decision.decision_code, DECISION_SOLO_NEAR_DEPARTURE)
        self.assertFalse(decision.locked)
        self.assertIsNone(decision.lock)
        solo = price_outbound_only(self._req("REQ-NEAR"), self.card, self.service.policy)
        self.assertAlmostEqual(decision.realizable_outbound_price_cny,
                               solo.outbound_solo_price_cny, places=2)
        # 指示性往返价仍展示折扣空间，但不兑现
        self.assertLess(decision.indicative_round_trip_price_cny,
                        decision.realizable_outbound_price_cny)
        # 未锁价 -> 返程单保持 AVAILABLE，台账无配对
        self.assertEqual(self.service.ledger.get_lifecycle_status("RT-PEND"), "AVAILABLE")
        self.assertEqual(self.service.query_pairings(), [])

    def test_near_window_boundary_uses_less_or_equal(self) -> None:
        pending = make_return("RT-PEND-B", confirmation="pending")
        # 恰好 120 分钟：仍裁定为临发车 solo
        decision = self.service.quote_outbound(
            self._req("REQ-BOUND"), self.card, [pending], as_of="2026-12-12T00:00:00Z"
        )
        self.assertEqual(decision.decision_code, DECISION_SOLO_NEAR_DEPARTURE)
        # 121 分钟：时间充裕，给指示性往返价但不锁
        decision2 = self.service.quote_outbound(
            self._req("REQ-BOUND2"), self.card,
            [make_return("RT-PEND-C", confirmation="pending")],
            as_of="2026-12-11T23:59:00Z",
        )
        self.assertEqual(decision2.decision_code, DECISION_RT_QUOTE_PENDING_CONFIRM)
        self.assertFalse(decision2.locked)

    def test_early_pending_return_gives_indicative_quote_without_lock(self) -> None:
        pending = make_return("RT-PEND-E", confirmation="pending")
        decision = self.service.quote_outbound(
            self._req("REQ-EARLYP"), self.card, [pending], as_of=AS_OF_EARLY
        )
        self.assertEqual(decision.decision_code, DECISION_RT_QUOTE_PENDING_CONFIRM)
        self.assertFalse(decision.locked)
        self.assertEqual(decision.selected_return_order_id, "RT-PEND-E")
        self.assertEqual(self.service.query_pairings(), [])

    def test_no_connectable_return_falls_back_to_solo(self) -> None:
        bad = make_return("RT-BAD", origin_hub="深圳平湖枢纽", destination_hub="武汉东西湖甩挂园")
        decision = self.service.quote_outbound(
            self._req("REQ-BAD"), self.card, [bad], as_of=AS_OF_EARLY
        )
        self.assertEqual(decision.decision_code, DECISION_NO_CONNECTABLE_RETURN)
        self.assertFalse(decision.locked)
        self.assertIn("ROUTE_HUB_MISMATCH", decision.reason_codes)

    def test_dispatch_passed_is_not_locked(self) -> None:
        decision = self.service.quote_outbound(
            self._req("REQ-PAST"), self.card, [make_return()], as_of="2026-12-12T03:00:00Z"
        )
        self.assertEqual(decision.decision_code, "OUTBOUND_DISPATCH_PASSED")
        self.assertFalse(decision.locked)

    def test_carrier_realizable_quote_uses_carrier_rate_and_discount(self) -> None:
        class Feature:
            carrier_id = "CAR-HUADONG-01"
            quote_cny_per_ton_km = 0.39
            fleet_tags = ("drop_hook", "gps_verified")

        req = self._req("REQ-CARRIER")
        # 锁价折扣 0.08：600 + 20000*0.39*(0.92) - 200 = 7576.0
        price = realizable_carrier_quote(req, self.card, Feature(), 0.08)
        self.assertAlmostEqual(price, 7576.0, places=2)
        # 未锁价折扣 0：600 + 20000*0.39 - 200 = 8200.0
        solo = realizable_carrier_quote(req, self.card, Feature(), 0.0)
        self.assertAlmostEqual(solo, 8200.0, places=2)

    def test_same_request_replay_returns_same_receipt(self) -> None:
        d1 = self.service.quote_outbound(self._req("REQ-REPLAY"), self.card, [make_return("RT-RP")],
                                         as_of=AS_OF_EARLY)
        d2 = self.service.quote_outbound(self._req("REQ-REPLAY"), self.card, [make_return("RT-RP")],
                                         as_of=AS_OF_EARLY)
        self.assertTrue(d1.locked and d2.locked)
        self.assertEqual(d1.lock.lock_id, d2.lock.lock_id)
        self.assertTrue(d2.lock.replayed)
        self.assertEqual(len(self.service.query_pairings()), 1)


class TestRoundTripConcurrency(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "rt_conc.sqlite3"
        self.service = RoundTripPairingService(self.db_path)
        self.parser = LaneRequestParser()
        self.card = make_rate_card()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _request(self, rid: str):
        return self.parser.parse_single(make_request(rid))

    def test_trap55_threads_same_return_only_one_outbound_lock(self) -> None:
        ret = make_return("RT-CONC-SHARED")
        n_threads = 16
        outcomes: list[str] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(n_threads)
        lock = threading.Lock()

        def worker(index: int) -> None:
            try:
                barrier.wait(timeout=10)
                decision = self.service.quote_outbound(
                    self._request(f"REQ-CONC-{index:02d}"),
                    self.card,
                    [dict(ret)],
                    as_of=AS_OF_EARLY,
                )
                with lock:
                    outcomes.append(decision.decision_code)
            except Exception as exc:  # noqa: BLE001 - 并发测试收集所有异常
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(errors, [])
        locked = [code for code in outcomes if code == DECISION_ROUND_TRIP_LOCKED]
        self.assertEqual(len(locked), 1, outcomes)
        locks = self.service.query_pairings()
        self.assertEqual(len(locks), 1)
        self.assertEqual(locks[0].return_order_id, "RT-CONC-SHARED")
        self.assertEqual(self.service.ledger.get_lifecycle_status("RT-CONC-SHARED"), "LOCKED")

    def test_trap55_cross_connection_unique_constraint_serializes_claims(self) -> None:
        from freight_lane_features.round_trip_pairing import ReturnCargoOrder

        ledger = RoundTripPairingLedger(self.db_path)
        ret = ReturnCargoOrder.from_dict(make_return("RT-RACE-DB"))
        ledger.register_return_order(ret)
        request = self._request("REQ-RACE-BASE")
        policy = RoundTripPolicy()
        connectivity = assess_connectivity(request, ret, policy, self.card.max_legal_payload_kg)
        pricing = price_round_trip(request, self.card, ret, policy)
        as_of = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)

        n = 8
        barrier = threading.Barrier(n)
        successes: list[str] = []
        conflicts = 0
        errors: list[Exception] = []
        race_lock = threading.Lock()

        def worker(index: int) -> None:
            nonlocal conflicts
            barrier.wait(timeout=10)
            worker_ledger = RoundTripPairingLedger(self.db_path)
            lock_record = RoundTripLock(
                lock_id=f"RTL-RACE-{index:02d}",
                request_id=f"REQ-RACE-{index:02d}",
                return_order_id="RT-RACE-DB",
                outbound_lane_code=request.lane_code,
                decision_code=DECISION_ROUND_TRIP_LOCKED,
                price_mode=DECISION_ROUND_TRIP_LOCKED,
                as_of_utc=as_of,
                dispatch_utc=request.dispatch_utc,
                lead_minutes=38 * 60.0,
                connectivity=connectivity,
                pricing=pricing,
                price_digest=f"digest-{index}",
                created_utc=as_of,
            )
            try:
                _, created = worker_ledger.create_pairing_lock(lock_record)
                if created:
                    with race_lock:
                        successes.append(lock_record.lock_id)
            except ReturnOrderAlreadyLocked:
                with race_lock:
                    conflicts += 1
            except Exception as exc:  # noqa: BLE001
                with race_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(errors, [])
        self.assertEqual(len(successes), 1, successes)
        self.assertEqual(conflicts, n - 1)
        all_locks = ledger.query_locks()
        self.assertEqual(len(all_locks), 1)


class TestLateCancellationAndSettlement(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service = RoundTripPairingService(Path(self.tmp.name) / "rt_cancel.sqlite3")
        self.parser = LaneRequestParser()
        self.card = make_rate_card()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_trap56_late_cancellation_excludes_new_quotes_but_lock_settles_original(self) -> None:
        ret = make_return("RT-LATE-CANC")
        first = self.service.quote_outbound(
            self.parser.parse_single(make_request("REQ-LOCKED-OLD")),
            self.card,
            [ret],
            as_of="2026-12-11T10:00:00Z",
        )
        self.assertTrue(first.locked)
        original_price = first.lock.pricing.locked_outbound_price_cny
        lock_id = first.lock.lock_id
        self.assertFalse(first.lock.return_cancelled_after_lock)

        # 晚到撤单记录（撤单事件时间晚于锁价，台账接收更晚）
        record = self.service.record_cancellation(
            {
                "return_order_id": "RT-LATE-CANC",
                "cancelled_utc": "2026-12-11T12:00:00Z",
                "received_utc": "2026-12-11T12:30:00Z",
                "reason": "返程货主撤单",
            }
        )
        self.assertEqual(record.cancellation_id, 1)

        # 旧锁打上撤单标记，但价格列不变
        old_lock = self.service.get_pairing(lock_id=lock_id)
        assert old_lock is not None
        self.assertTrue(old_lock.return_cancelled_after_lock)
        self.assertAlmostEqual(old_lock.settlement_price_cny, original_price, places=2)

        # 新报价不能再用这笔返程货
        fresh = self.service.quote_outbound(
            self.parser.parse_single(make_request("REQ-NEW-AFTER-CANC")),
            self.card,
            [dict(ret)],
            as_of="2026-12-11T13:00:00Z",
        )
        self.assertEqual(fresh.decision_code, DECISION_NO_USABLE_RETURN)
        self.assertFalse(fresh.locked)
        candidate = fresh.candidates[0]
        self.assertFalse(candidate.usable)
        self.assertIn("RETURN_CANCELLED", candidate.block_reasons)

        # 已锁价去程仍按原价结算
        settled = self.service.settle_pairing(lock_id=lock_id)
        self.assertEqual(settled.lock_status, "SETTLED")
        self.assertIsNotNone(settled.settled_utc)
        self.assertAlmostEqual(settled.settlement_price_cny, original_price, places=2)
        self.assertTrue(settled.return_cancelled_after_lock)

        # 台账按返程单仍能查到唯一实际配对，且价格未被撤单改写
        by_return = self.service.query_pairings(
            PairingQueryFilter(return_order_id="RT-LATE-CANC")
        )
        self.assertEqual(len(by_return), 1)
        self.assertEqual(by_return[0].lock_id, lock_id)
        self.assertAlmostEqual(
            by_return[0].pricing.locked_outbound_price_cny, original_price, places=2
        )
        self.assertEqual(len(self.service.list_cancellations()), 1)


class TestPipelineRoundTripIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = load_runtime_settings(data_dir=Path(self.tmp.name) / "data")
        self.pipeline = FreightLanePipeline(self.settings)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_rank_batch_uses_realizable_rate_and_records_pairing(self) -> None:
        request = make_request(
            "REQ-RT-INT-001",
            dispatch_time="2026-12-03T02:00:00Z",
            weight=18.5,
            weight_unit="吨",
            distance=1460,
            distance_unit="km",
        )
        ret = make_return(
            "RT-INT-CONF-1",
            ready="2026-12-04T03:30:00Z",
            pickup_deadline="2026-12-04T09:00:00Z",
            delivery_deadline="2026-12-05T09:00:00Z",
            weight=16.0,
            distance=1460,
            rate_cny_per_ton_km=0.42,
        )
        result = self.pipeline.process_request_batch(
            [request],
            return_orders=[ret],
            as_of_utc="2026-12-02T20:00:00Z",
        )
        self.assertTrue(result["round_trip_enabled"])
        self.assertEqual(result["round_trip_locked_count"], 1)
        decision_row = result["decisions"][0]
        rt = decision_row["round_trip"]
        self.assertEqual(rt["decision_code"], DECISION_ROUND_TRIP_LOCKED)
        self.assertTrue(rt["locked"])
        # 卡基准往返锁定价：680 + 27010*0.41*0.92 - 220 = 10648.17
        self.assertEqual(rt["lock"]["locked_outbound_price_cny"], 10648.17)

        offers = decision_row["ranking"]["ranked_offers"]
        by_carrier = {offer["carrier_id"]: offer for offer in offers}
        top = offers[0]
        self.assertEqual(top["carrier_id"], "CAR-HUADONG-01")
        # 精排使用实际可兑现运价（车队自身 0.39 率 + 真实配对 8% 折扣 + 挂厢补贴）
        # 680 + 27010*0.39*0.92 - 220 = 10151.19
        self.assertEqual(by_carrier["CAR-HUADONG-01"]["estimated_quote_cny"], 10151.19)
        self.assertEqual(rt["realizable_quote_by_carrier"]["CAR-HUADONG-01"], 10151.19)
        # 台账回填中标车队
        self.assertEqual(rt["lock"]["top_carrier_id"], "CAR-HUADONG-01")
        self.assertEqual(rt["lock"]["top_carrier_realizable_price_cny"], 10151.19)
        # 既有血缘台账照常记录
        self.assertIsNotNone(decision_row["lineage"]["lineage_hash"])
        self.assertEqual(self.pipeline.lineage_ledger.summarize().total_entries, 1)
        # 往返台账可查实际配对
        pairings = self.pipeline.query_round_trip_pairings(
            PairingQueryFilter(request_id="REQ-RT-INT-001")
        )
        self.assertEqual(len(pairings["pairings"]), 1)

    def test_rank_batch_without_round_trip_context_keeps_legacy_pricing(self) -> None:
        request = make_request(
            "REQ-RT-LEGACY-001",
            dispatch_time="2026-12-03T02:00:00Z",
            weight=18.5,
            weight_unit="吨",
            distance=1460,
            distance_unit="km",
        )
        result = self.pipeline.process_request_batch([request])
        self.assertFalse(result["round_trip_enabled"])
        self.assertIsNone(result["decisions"][0]["round_trip"])
        top = result["decisions"][0]["ranking"]["ranked_offers"][0]
        # 既有统计折扣公式输出保持不变（非覆盖值）
        self.assertEqual(top["carrier_id"], "CAR-HUADONG-01")
        self.assertNotEqual(top["estimated_quote_cny"], 10151.19)


class TestRoundTripHTTPAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = load_runtime_settings(data_dir=Path(self.tmp.name) / "data")
        self.pipeline = FreightLanePipeline(self.settings)
        self.server = create_http_server(self.pipeline, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def _post(self, path: str, payload: dict):
        request = Request(
            f"{self.base}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def _get(self, path: str):
        with urlopen(f"{self.base}{path}", timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_routes_health_and_full_quote_cancel_settle_flow(self) -> None:
        status, routes_body = self._get("/routes")
        self.assertEqual(status, 200)
        paths = {item["path"] for item in routes_body["routes"]}
        for expected in (
            "/api/v1/round-trip/quote",
            "/api/v1/round-trip/locks",
            "/api/v1/round-trip/cancellations",
            "/api/v1/round-trip/settlements",
            "/api/v1/round-trip/pairings",
            "/api/v1/round-trip/return-orders",
        ):
            self.assertIn(expected, paths)

        status, health = self._get("/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(health["round_trip_db_journal"], "wal")

        payload = {
            "as_of_utc": AS_OF_EARLY,
            "request": make_request("REQ-HTTP-FLOW-1"),
            "return_orders": [make_return("RT-HTTP-FLOW-1")],
            "rate_cards": [make_rate_card().to_dict()],
        }
        status, body = self._post("/api/v1/round-trip/quote", payload)
        self.assertEqual(status, 200, body)
        decision = body["decision"]
        self.assertEqual(decision["decision_code"], DECISION_ROUND_TRIP_LOCKED)
        lock_id = decision["lock"]["lock_id"]
        locked_price = decision["lock"]["locked_outbound_price_cny"]
        self.assertEqual(locked_price, 7760.0)
        self.assertIsNotNone(body["ranking"])

        # 台账查询能查到实际配对（回执 ID 即台账 lock_id）
        status, found = self._get(
            f"/api/v1/round-trip/pairings?request_id=REQ-HTTP-FLOW-1"
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(found["pairings"]), 1)
        self.assertEqual(found["pairings"][0]["lock_id"], lock_id)

        # 同一返程单再走显式锁价 -> 409 冲突
        status, conflict = self._post(
            "/api/v1/round-trip/locks",
            {"as_of_utc": AS_OF_EARLY, "request": make_request("REQ-HTTP-LOCK-2"),
             "return_order_id": "RT-HTTP-FLOW-1"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"], "ROUND_TRIP_CONFLICT")

        # 晚到撤单入库
        status, cancel_body = self._post(
            "/api/v1/round-trip/cancellations",
            {"return_order_id": "RT-HTTP-FLOW-1",
             "cancelled_utc": "2026-12-11T12:00:00Z",
             "received_utc": "2026-12-11T12:30:00Z",
             "reason": "晚到撤单"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(cancel_body["cancellations"][0]["return_order_id"], "RT-HTTP-FLOW-1")

        # 新报价不能再用该返程货
        status, new_body = self._post(
            "/api/v1/round-trip/quote",
            {
                "as_of_utc": "2026-12-11T13:00:00Z",
                "request": make_request("REQ-HTTP-NEW-2"),
                "return_orders": [make_return("RT-HTTP-FLOW-1")],
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(new_body["decision"]["decision_code"], DECISION_NO_USABLE_RETURN)
        self.assertFalse(new_body["decision"]["locked"])

        # 旧锁按原价结算
        status, settle_body = self._post(
            "/api/v1/round-trip/settlements", {"lock_id": lock_id}
        )
        self.assertEqual(status, 200)
        settlement = settle_body["settlement"]
        self.assertEqual(settlement["lock_status"], "SETTLED")
        self.assertTrue(settlement["return_cancelled_after_lock"])
        self.assertEqual(settlement["settlement_price_cny"], locked_price)

    def test_rank_carriers_endpoint_accepts_round_trip_context(self) -> None:
        rank_payload = {
            "requests": [
                make_request(
                    "REQ-HTTP-RANK-RT",
                    dispatch_time="2026-12-03T02:00:00Z",
                    weight=18.5, weight_unit="吨", distance=1460,
                )
            ],
            "as_of_utc": "2026-12-02T20:00:00Z",
            "return_orders": [
                make_return(
                    "RT-HTTP-RANK-1",
                    ready="2026-12-04T03:30:00Z",
                    pickup_deadline="2026-12-04T09:00:00Z",
                    delivery_deadline="2026-12-05T09:00:00Z",
                    weight=16.0, distance=1460, rate_cny_per_ton_km=0.42,
                )
            ],
        }
        status, body = self._post("/api/v1/rank-carriers", rank_payload)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["round_trip_enabled"])
        self.assertEqual(body["round_trip_locked_count"], 1)
        rt = body["decisions"][0]["round_trip"]
        self.assertEqual(rt["decision_code"], DECISION_ROUND_TRIP_LOCKED)
        self.assertEqual(
            body["decisions"][0]["ranking"]["ranked_offers"][0]["estimated_quote_cny"],
            10151.19,
        )

    def test_underscore_path_alias_routes_to_round_trip_api(self) -> None:
        status, body = self._get("/api/v1/round_trip/return-orders")
        self.assertEqual(status, 200)
        self.assertIn("return_orders", body)


class TestRoundTripCLISamplePayload(unittest.TestCase):
    def test_rt_quote_cli_on_sample_scenario(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            export_path = Path(tmp) / "pairings.json"
            stdout_buf = io.StringIO()
            with redirect_stdout(stdout_buf):
                exit_code = run_cli(
                    [
                        "--data-dir", str(Path(tmp) / "cli_data"),
                        "rt-quote",
                        "--payload", str(SAMPLE_DIR / "round_trip_quote_payload.json"),
                        "--export-pairings", str(export_path),
                    ]
                )
            self.assertEqual(exit_code, 0)
            payload = json.loads(stdout_buf.getvalue())
            decision = payload["decision"]
            self.assertEqual(decision["decision_code"], DECISION_ROUND_TRIP_LOCKED)
            self.assertEqual(decision["selected_return_order_id"], "RT-GZSH-20261203-CONF-01")
            self.assertEqual(decision["lock"]["locked_outbound_price_cny"], 10648.17)
            self.assertTrue(payload["pairing_export"]["atomic_verified"])
            self.assertTrue(export_path.is_file())

    def test_alias_modules_export_service(self) -> None:
        self.assertIs(AliasLockService, RoundTripPairingService)
        self.assertIs(FlatAliasService, RoundTripPairingService)


if __name__ == "__main__":
    unittest.main()
