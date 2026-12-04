from __future__ import annotations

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

        self._default_rate_cards: dict[str, TariffRateCard] = {}
        self._default_snapshots: list[dict[str, Any]] = []
        self._default_history: list[HistoricalSettlement] = []
        self._load_default_reference_data()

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
    ) -> dict[str, Any]:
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
            joined_vectors = self.feature_joiner.join_batch(
                request=request,
                rate_card=rate_card,
                resolved_candidates=resolved_candidates,
            )
            ranking_result: RankingResult = self.ranker.rank_candidates(
                request_id=request.request_id,
                lane_code=request.lane_code,
                vectors=joined_vectors,
            )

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
                    "lineage": lineage_entry.to_dict() if lineage_entry else None,
                }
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

    def health_status(self) -> dict[str, Any]:
        active_contract = self.registry.get_active_contract()
        return {
            "status": "ok",
            "service": "freight_lane_features",
            "code_version": CODE_VERSION,
            "active_contract_version": active_contract.version,
            "active_contract_digest": active_contract.digest,
            "config_hash": self.migrator.config_hash,
            "contracts_db_journal": self.registry.get_journal_mode(),
            "lineage_db_journal": self.lineage_ledger.get_journal_mode(),
            "registered_contracts": len(self.registry.list_contracts()),
            "lineage_entries": self.lineage_ledger.summarize().total_entries,
        }
