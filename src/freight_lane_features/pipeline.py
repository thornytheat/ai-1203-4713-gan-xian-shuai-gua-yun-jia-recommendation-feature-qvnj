from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable, Sequence

from freight_lane_features.carrier_linear_ranker import (
    CarrierLinearRanker,
    RankerConfig,
    RankingResult,
)
from freight_lane_features.dual_schema_migrator import (
    CanonicalCarrierFeature,
    DualSchemaMigrator,
    TransformGraphConfig,
)
from freight_lane_features.feature_contract_reg import (
    ContractRegistrationReceipt,
    ContractSchema,
    FeatureContractRegistry,
    SchemaEvolutionDiff,
)
from freight_lane_features.feature_lineage_log import (
    AuditExportReceipt,
    FeatureLineageLedger,
    LineageEntry,
    LineageQueryFilter,
)
from freight_lane_features.lane_request_schema import (
    LaneRequestParser,
    NormalizedLaneRequest,
)
from freight_lane_features.round_trip_pairing import (
    PairingQueryFilter,
    RoundTripPairingService,
    RoundTripPolicy,
    realizable_carrier_quote,
)
from freight_lane_features.settings import CODE_VERSION, RuntimeSettings, load_json_file
from freight_lane_features.staleness_fallback import (
    HistoricalSettlement,
    ResolvedCarrierFeature,
    StalenessFallbackEngine,
    StalenessPolicy,
)
from freight_lane_features.tariff_feature_join import (
    FeatureJoinConfig,
    TariffFeatureJoiner,
    TariffRateCard,
)


def _fallback_rate_card(request: NormalizedLaneRequest) -> TariffRateCard:
    return TariffRateCard(
        lane_code=request.lane_code,
        origin_hub=request.origin_hub,
        destination_hub=request.destination_hub,
        standard_distance_km=request.line_distance_km,
        base_hook_fee_cny=520.0,
        benchmark_cny_per_ton_km=0.44,
        trailer_swap_subsidy_cny=180.0,
        return_load_discount_rate=0.06,
        sla_hours=max(8.0, request.line_distance_km / 60.0),
        max_legal_payload_kg=34000.0,
    )


class FreightLanePipeline:
    def __init__(self, settings: RuntimeSettings) -> None:
        self.settings = settings
        self.parser = LaneRequestParser(
            default_bucket_minutes=settings.time_bucket_minutes,
            default_contract_version=str(settings.contract_config.get("active_version", "v2")),
        )
        self.registry = FeatureContractRegistry(settings.contracts_db_path)
        self.registry.bootstrap_from_config(settings.contract_config)

        graph_cfg = TransformGraphConfig.from_dict(
            settings.contract_config.get("transform_graph") or {}
        )
        self.migrator = DualSchemaMigrator(
            registry=self.registry,
            graph_config=graph_cfg,
            code_version=CODE_VERSION,
        )
        staleness_policy = StalenessPolicy.from_dict(
            settings.runtime_config.get("staleness") or {}
        )
        self.fallback_engine = StalenessFallbackEngine(staleness_policy)
        join_cfg = FeatureJoinConfig.from_dict(
            settings.runtime_config.get("feature_join") or {}
        )
        self.feature_joiner = TariffFeatureJoiner(join_cfg)
        ranker_cfg = RankerConfig.from_dict(
            settings.runtime_config.get("ranker") or {}
        )
        self.ranker = CarrierLinearRanker(ranker_cfg)
        self.lineage_ledger = FeatureLineageLedger(settings.lineage_db_path)

        rt_policy = RoundTripPolicy.from_dict(settings.runtime_config.get("round_trip") or {})
        self.round_trip = RoundTripPairingService(
            settings.data_dir / "round_trip_pairing.sqlite3",
            policy=rt_policy,
        )

        self._default_rate_cards: dict[str, TariffRateCard] = {}
        self._default_snapshots: list[dict[str, Any]] = []
        self._default_history: list[HistoricalSettlement] = []
        self._load_default_reference_data()
        self._seed_default_return_orders()

    def _seed_default_return_orders(self) -> None:
        """样例返程单目录幂等入库（已锁定/已撤单的生命周期状态不被覆盖）。"""
        return_file = self.settings.sample_data_dir / "return_orders.json"
        if not return_file.is_file():
            return
        raw_bundle = load_json_file(return_file)
        raw_orders = (
            raw_bundle.get("return_orders")
            if isinstance(raw_bundle, dict)
            else raw_bundle
            if isinstance(raw_bundle, list)
            else []
        )
        if raw_orders:
            self.round_trip.register_return_orders(raw_orders)

    def _load_default_reference_data(self) -> None:
        rate_card_file = self.settings.sample_data_dir / "tariff_rate_cards.json"
        if rate_card_file.is_file():
            raw_cards = load_json_file(rate_card_file)
            self._default_rate_cards = {
                card.lane_code: card
                for card in (TariffRateCard.from_dict(item) for item in raw_cards)
            }
        snapshot_file = self.settings.sample_data_dir / "carrier_feature_snapshots.json"
        if snapshot_file.is_file():
            raw_bundle = load_json_file(snapshot_file)
            self._default_snapshots = list(raw_bundle.get("online_snapshots") or [])
            self._default_history = [
                HistoricalSettlement.from_dict(item)
                for item in (raw_bundle.get("historical_settlements") or [])
            ]

    def register_contract_payload(
        self,
        raw_contract: dict[str, Any],
        activate: bool = False,
    ) -> ContractRegistrationReceipt:
        schema = ContractSchema.from_dict(raw_contract)
        return self.registry.register_contract(schema, activate=activate)

    def diff_contracts(self, source_version: str, target_version: str) -> SchemaEvolutionDiff:
        return self.registry.diff_versions(source_version, target_version)

    def list_contracts(self) -> list[dict[str, Any]]:
        active_ver = self.registry.get_active_contract().version
        return [
            {**schema.to_dict(), "is_active": schema.version == active_ver}
            for schema in self.registry.list_contracts()
        ]

    def _index_migrated_snapshots(
        self,
        raw_snapshots: Sequence[dict[str, Any]],
        target_version: str,
    ) -> dict[tuple[str, str], CanonicalCarrierFeature]:
        indexed: dict[tuple[str, str], CanonicalCarrierFeature] = {}
        for raw_snap in raw_snapshots:
            migrated = self.migrator.migrate_record(raw_snap, target_version=target_version)
            indexed[(migrated.lane_code, migrated.carrier_id)] = migrated
        return indexed

    def process_request_batch(
        self,
        raw_requests: Iterable[dict[str, Any]],
        online_snapshots: Sequence[dict[str, Any]] | None = None,
        historical_settlements: Sequence[dict[str, Any]] | None = None,
        rate_cards: Sequence[dict[str, Any]] | None = None,
        timeout_carrier_ids: Iterable[str] | None = None,
        record_lineage: bool = True,
        return_orders: Sequence[dict[str, Any]] | None = None,
        cancellations: Sequence[dict[str, Any]] | None = None,
        as_of_utc: str | None = None,
        round_trip: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        rt_config = round_trip or {}
        rt_return_orders = (
            return_orders
            if return_orders is not None
            else rt_config.get("return_orders")
        )
        rt_cancellations = (
            cancellations
            if cancellations is not None
            else rt_config.get("cancellations")
        )
        rt_as_of = as_of_utc or rt_config.get("as_of_utc") or rt_config.get("now")
        rt_enabled = bool(
            rt_config.get("enabled", True)
            and (rt_return_orders is not None or rt_cancellations is not None)
        )
        if rt_cancellations:
            self.round_trip.ingest_cancellations(list(rt_cancellations))

        batch_result = self.parser.parse_batch(raw_requests)
        active_contract = self.registry.get_active_contract()
        snapshots_source = (
            list(online_snapshots) if online_snapshots is not None else self._default_snapshots
        )
        history_source = (
            [HistoricalSettlement.from_dict(item) for item in historical_settlements]
            if historical_settlements is not None
            else self._default_history
        )
        card_map = (
            {
                card.lane_code: card
                for card in (TariffRateCard.from_dict(item) for item in rate_cards)
            }
            if rate_cards is not None
            else self._default_rate_cards
        )
        timeout_set = {str(cid).strip() for cid in (timeout_carrier_ids or ())}

        snapshot_cache_by_version: dict[str, dict[tuple[str, str], CanonicalCarrierFeature]] = {}
        decisions: list[dict[str, Any]] = []

        for request in batch_result.valid_requests:
            target_ver = request.requested_contract_version
            try:
                target_contract = self.registry.get_contract(target_ver)
            except KeyError:
                target_contract = active_contract
                target_ver = active_contract.version

            if target_ver not in snapshot_cache_by_version:
                snapshot_cache_by_version[target_ver] = self._index_migrated_snapshots(
                    snapshots_source,
                    target_version=target_ver,
                )
            migrated_index = snapshot_cache_by_version[target_ver]

            resolved_candidates: list[ResolvedCarrierFeature] = []
            for carrier_id in request.candidate_carrier_ids:
                online_feat = migrated_index.get((request.lane_code, carrier_id))
                is_timeout = carrier_id in timeout_set or "TIMEOUT" in carrier_id.upper()
                resolved = self.fallback_engine.resolve_candidate(
                    request=request,
                    carrier_id=carrier_id,
                    online_feature=online_feat,
                    history=history_source,
                    upstream_timeout=is_timeout,
                )
                resolved_candidates.append(resolved)

            rate_card = card_map.get(request.lane_code) or _fallback_rate_card(request)

            # ---- M8 往返配对锁价裁定（可选链路；缺省时与既有行为完全一致）----
            rt_decision = None
            rt_overrides: dict[str, float] | None = None
            if rt_enabled:
                rt_decision = self.round_trip.quote_outbound(
                    request=request,
                    rate_card=rate_card,
                    return_orders=list(rt_return_orders) if rt_return_orders is not None else None,
                    as_of=rt_as_of,
                )
                discount_rate = (
                    rt_decision.lock.pricing.discount_rate
                    if rt_decision.lock is not None
                    else 0.0
                )
                rt_overrides = {
                    resolved.feature.carrier_id: realizable_carrier_quote(
                        request=request,
                        rate_card=rate_card,
                        carrier_feature=resolved.feature,
                        discount_rate=discount_rate,
                    )
                    for resolved in resolved_candidates
                }

            joined_vectors = self.feature_joiner.join_batch(
                request=request,
                rate_card=rate_card,
                resolved_candidates=resolved_candidates,
                quote_overrides=rt_overrides,
            )
            ranking_result: RankingResult = self.ranker.rank_candidates(
                request_id=request.request_id,
                lane_code=request.lane_code,
                vectors=joined_vectors,
            )

            rt_block: dict[str, Any] | None = None
            if rt_decision is not None:
                if rt_decision.lock is not None and ranking_result.ranked_offers:
                    top_offer = ranking_result.ranked_offers[0]
                    updated_lock = self.round_trip.bind_top_carrier(
                        rt_decision.lock.lock_id,
                        top_offer.carrier_id,
                        top_offer.estimated_quote_cny,
                    )
                    rt_decision = replace(rt_decision, lock=updated_lock)
                rt_block = rt_decision.to_dict()
                if rt_overrides:
                    rt_block["realizable_quote_by_carrier"] = {
                        carrier_id: round(price, 2)
                        for carrier_id, price in sorted(rt_overrides.items())
                    }

            lineage_entry: LineageEntry | None = None
            if record_lineage:
                lineage_entry = self.lineage_ledger.record_decision(
                    request=request,
                    contract_schema=target_contract,
                    config_hash=self.migrator.config_hash,
                    ranking_result=ranking_result,
                )

            decisions.append(
                {
                    "request": request.to_dict(),
                    "contract_version": target_contract.version,
                    "contract_digest": target_contract.digest,
                    "ranking": ranking_result.to_dict(),
                    "round_trip": rt_block,
                    "round_trip_quote": rt_block,
                    "lineage": lineage_entry.to_dict() if lineage_entry else None,
                }
            )

        locked_pairings = sum(
            1
            for decision in decisions
            if decision.get("round_trip") and decision["round_trip"].get("locked")
        )
        return {
            "code_version": CODE_VERSION,
            "active_contract_version": active_contract.version,
            "config_hash": self.migrator.config_hash,
            "migrator_stats": self.migrator.stats().to_dict(),
            "batch_summary": batch_result.summary.to_dict(),
            "valid_count": len(batch_result.valid_requests),
            "quarantined_count": len(batch_result.quarantined),
            "quarantined": [item.to_dict() for item in batch_result.quarantined],
            "round_trip_enabled": rt_enabled,
            "round_trip_locked_count": locked_pairings,
            "decisions": decisions,
        }

    def query_lineage(self, query_filter: LineageQueryFilter | None = None) -> dict[str, Any]:
        entries = self.lineage_ledger.query_entries(query_filter)
        return {
            "summary": self.lineage_ledger.summarize().to_dict(),
            "entries": [entry.to_dict() for entry in entries],
        }

    def export_lineage(
        self,
        output_path: str | Path,
        query_filter: LineageQueryFilter | None = None,
    ) -> AuditExportReceipt:
        return self.lineage_ledger.export_atomic_json(output_path, query_filter=query_filter)

    # ---- M8 往返配对锁价门面 ----------------------------------------------

    def quote_round_trip_payload(self, body: dict[str, Any]) -> dict[str, Any]:
        """``POST /api/v1/round-trip/quote`` 的请求级入口。

        直接复用干线推荐批处理链路：往返裁定/锁价与精排使用同一份
        「实际能兑现运价」，保证回执里的配对与排序价格同源。

        body 支持两种形态：``{"request": {...去程单...}, "return_orders": [...],
        "cancellations": [...], "as_of_utc": "..."}``，或去程单字段平铺在顶层。
        """
        raw_request = body.get("request")
        if not isinstance(raw_request, dict):
            if body.get("request_id") and body.get("lane_code"):
                raw_request = body
            else:
                raise ValueError("round-trip quote body must include a 'request' object")

        raw_returns = (
            body.get("return_orders")
            or body.get("return_order_list")
            or body.get("return_cargo_orders")
            or body.get("returns")
        )
        if raw_returns is not None and not isinstance(raw_returns, list):
            raise ValueError("'return_orders' must be a list")
        raw_cancellations = (
            body.get("cancellations")
            or body.get("cancel_records")
            or body.get("cancellation_records")
            or body.get("return_cancellations")
            or []
        )
        if not isinstance(raw_cancellations, list):
            raise ValueError("'cancellations' must be a list")
        rt_as_of = body.get("as_of_utc") or body.get("as_of") or body.get("now") or body.get("quote_time")

        batch = self.process_request_batch(
            [raw_request],
            rate_cards=body.get("rate_cards"),
            online_snapshots=body.get("online_snapshots"),
            historical_settlements=body.get("historical_settlements"),
            timeout_carrier_ids=body.get("timeout_carrier_ids"),
            return_orders=raw_returns,
            cancellations=raw_cancellations,
            as_of_utc=rt_as_of,
            record_lineage=bool(body.get("record_lineage", True)),
        )
        if batch["valid_count"] == 0 or not batch["decisions"]:
            quarantined = batch["quarantined"][0] if batch["quarantined"] else {}
            raise ValueError(
                f"outbound request rejected: {quarantined.get('reason', 'unknown parse error')}"
            )
        decision_row = batch["decisions"][0]
        rt_block = decision_row.get("round_trip")
        return {
            "decision": rt_block,
            "round_trip": rt_block,
            "round_trip_quote": rt_block,
            "ranking": decision_row.get("ranking"),
            "contract_version": decision_row.get("contract_version"),
            "batch_summary": batch["batch_summary"],
            "round_trip_locked_count": batch["round_trip_locked_count"],
            "pairing_summary": self.round_trip.summarize(),
        }

    def lock_round_trip_pairing(self, body: dict[str, Any]) -> dict[str, Any]:
        """``POST /api/v1/round-trip/locks``：对指定返程单执行显式锁价。"""
        raw_request = body.get("request")
        if not isinstance(raw_request, dict):
            raise ValueError("lock body must include a 'request' object")
        request = self.parser.parse_single(raw_request)
        return_order_id = str(body.get("return_order_id") or "").strip()
        if not return_order_id:
            raise ValueError("return_order_id is required")
        raw_return = body.get("return_order")
        card_map = self._default_rate_cards
        rate_card = card_map.get(request.lane_code) or _fallback_rate_card(request)
        decision = self.round_trip.lock_pairing(
            request=request,
            rate_card=rate_card,
            return_order_id=return_order_id,
            as_of=body.get("as_of_utc") or body.get("now"),
            return_order=raw_return if isinstance(raw_return, dict) else None,
        )
        return {"decision": decision.to_dict()}

    def ingest_round_trip_cancellation(self, body: dict[str, Any]) -> dict[str, Any]:
        raw_records = body.get("cancellations") or body.get("records")
        if raw_records is None:
            raw_records = [body.get("cancellation") or body]
        if isinstance(raw_records, dict):
            raw_records = [raw_records]
        if not isinstance(raw_records, list):
            raise ValueError("cancellation payload must be an object or a list")
        records = self.round_trip.ingest_cancellations(raw_records)
        return {"cancellations": [item.to_dict() for item in records]}

    def query_round_trip_pairings(self, query_filter: PairingQueryFilter | None = None) -> dict[str, Any]:
        active = query_filter or PairingQueryFilter()
        locks = self.round_trip.query_pairings(active)
        return {
            "summary": self.round_trip.summarize(),
            "pairings": [lock.to_dict() for lock in locks],
        }

    def settle_round_trip_pairing(self, body: dict[str, Any]) -> dict[str, Any]:
        lock = self.round_trip.settle_pairing(
            lock_id=body.get("lock_id") or body.get("pairing_id"),
            request_id=body.get("request_id"),
            return_order_id=body.get("return_order_id"),
        )
        return {"settlement": lock.to_dict()}

    def list_round_trip_returns(self) -> dict[str, Any]:
        return {
            "return_orders": [item.to_dict() for item in self.round_trip.list_return_orders()],
            "cancellations": [item.to_dict() for item in self.round_trip.list_cancellations()],
            "summary": self.round_trip.summarize(),
        }

    def register_round_trip_returns(self, body: dict[str, Any]) -> dict[str, Any]:
        raw_orders = body.get("return_orders") if isinstance(body, dict) else None
        if raw_orders is None and isinstance(body, list):
            raw_orders = body
        if not isinstance(raw_orders, list):
            raise ValueError("body must include 'return_orders' list")
        self.round_trip.register_return_orders(raw_orders)
        return {"registered": len(raw_orders), "return_orders": self.list_round_trip_returns()["return_orders"]}

    def health_status(self) -> dict[str, Any]:
        active_contract = self.registry.get_active_contract()
        rt_summary = self.round_trip.summarize()
        return {
            "status": "ok",
            "service": "freight_lane_features",
            "code_version": CODE_VERSION,
            "active_contract_version": active_contract.version,
            "active_contract_digest": active_contract.digest,
            "config_hash": self.migrator.config_hash,
            "contracts_db_journal": self.registry.get_journal_mode(),
            "lineage_db_journal": self.lineage_ledger.get_journal_mode(),
            "round_trip_db_journal": self.round_trip.get_journal_mode(),
            "registered_contracts": len(self.registry.list_contracts()),
            "lineage_entries": self.lineage_ledger.summarize().total_entries,
            "round_trip_pairings": rt_summary["pairing_count"],
            "round_trip_return_orders": rt_summary["return_order_count"],
        }
