from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freight_lane_features.carrier_linear_ranker import (
    OodAssessment,
    RankedCarrierOffer,
    RankingResult,
)
from freight_lane_features.feature_contract_reg import ContractSchema, FieldSpec
from freight_lane_features.feature_lineage_log import (
    FeatureLineageLedger,
    LineageQueryFilter,
    compute_lineage_hash,
)
from freight_lane_features.lane_request_schema import LaneRequestParser


def _sample_contract() -> ContractSchema:
    return ContractSchema(
        version="v2",
        status="active",
        description="test v2 contract",
        fields={"carrier_id": FieldSpec("carrier_id", "str", required=True)},
        digest="contract-digest-v2-abc",
    )


def _sample_ranking(request_id: str, degraded: bool = False, ood_count: int = 0) -> RankingResult:
    offer = RankedCarrierOffer(
        rank=1,
        carrier_id="CAR-HUADONG-01",
        lane_code="SH-GZ-TRUNK-01",
        raw_logit=1.4,
        uncalibrated_prob=0.80,
        calibrated_prob=0.64,
        estimated_quote_cny=10600.0,
        benchmark_quote_cny=11200.0,
        quote_display="10600.00 CNY (0.390 CNY/ton*km)",
        ood_assessment=OodAssessment(False, 1.2, 0.9, 1.1, ()),
        is_degraded=degraded,
        degradation_reason="STALE_FULL_PRIOR_FALLBACK" if degraded else "FRESH_ONLINE",
        capacity_sufficient=True,
        source_schema_version="v2",
        feature_cache_key="cache-key-001",
        feature_contributions={"price_competitiveness": 0.8},
    )
    return RankingResult(
        request_id=request_id,
        lane_code="SH-GZ-TRUNK-01",
        status_code="OK_WITH_FALLBACK" if degraded else "OK",
        ranked_offers=(offer,),
        rejected_ood_offers=(),
        degraded_count=1 if degraded else 0,
        ood_rejected_count=ood_count,
        empty_candidate_flag=False,
        temperature_used=2.35,
        ranking_digest="rank-digest-xyz",
    )


class TestFeatureLineageLog(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "lineage.sqlite3"
        self.ledger = FeatureLineageLedger(self.db_path)
        self.parser = LaneRequestParser()
        self.request = self.parser.parse_single(
            {
                "request_id": "REQ-LIN-01",
                "lane_code": "SH-GZ-TRUNK-01",
                "origin_hub": "上海",
                "destination_hub": "广州",
                "dispatch_time": "2026-12-03T10:00:00+08:00",
                "cargo_weight": 18.0,
                "weight_unit": "吨",
                "line_distance": 1460,
                "distance_unit": "km",
                "candidate_carrier_ids": ["CAR-HUADONG-01"],
            }
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_wal_mode_enabled_on_lineage_db(self) -> None:
        self.assertEqual(self.ledger.get_journal_mode(), "wal")

    def test_record_and_retrieve_decision_by_request_id(self) -> None:
        entry = self.ledger.record_decision(
            request=self.request,
            contract_schema=_sample_contract(),
            config_hash="cfg-hash-001",
            ranking_result=_sample_ranking("REQ-LIN-01", degraded=False),
        )
        fetched = self.ledger.get_by_request_id("REQ-LIN-01")
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual(fetched.lineage_hash, entry.lineage_hash)
        self.assertEqual(fetched.contract_version, "v2")
        self.assertEqual(fetched.utc_bucket, "2026-12-03T02:00Z")

    def test_query_filter_only_degraded_returns_matching_rows(self) -> None:
        self.ledger.record_decision(
            self.request, _sample_contract(), "cfg-1", _sample_ranking("REQ-LIN-01", degraded=False)
        )
        degraded_req = self.parser.parse_single(
            {
                "request_id": "REQ-LIN-02",
                "lane_code": "SH-GZ-TRUNK-01",
                "origin_hub": "上海",
                "destination_hub": "广州",
                "dispatch_time": "2026-12-03T02:00:00Z",
                "cargo_weight": 18.0,
                "weight_unit": "吨",
                "line_distance": 1460,
                "distance_unit": "km",
                "candidate_carrier_ids": ["CAR-HUADONG-01"],
            }
        )
        self.ledger.record_decision(
            degraded_req, _sample_contract(), "cfg-1", _sample_ranking("REQ-LIN-02", degraded=True)
        )
        degraded_only = self.ledger.query_entries(LineageQueryFilter(only_degraded=True))
        self.assertEqual(len(degraded_only), 1)
        self.assertEqual(degraded_only[0].request_id, "REQ-LIN-02")
        self.assertIn("STALE_FULL_PRIOR_FALLBACK", degraded_only[0].degradation_reasons)

    def test_atomic_json_export_verifies_sha256_and_leaves_no_temp_files(self) -> None:
        self.ledger.record_decision(
            self.request, _sample_contract(), "cfg-2", _sample_ranking("REQ-LIN-01", degraded=True, ood_count=1)
        )
        export_dir = Path(self.tmp_dir.name) / "exports"
        export_file = export_dir / "audit_snapshot.json"
        receipt = self.ledger.export_atomic_json(export_file)
        self.assertTrue(receipt.atomic_verified)
        self.assertEqual(receipt.record_count, 1)
        self.assertTrue(export_file.is_file())
        leftovers = list(export_dir.glob(".lineage_export_*.tmp"))
        self.assertEqual(leftovers, [])
        parsed = json.loads(export_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["record_count"], 1)
        self.assertEqual(parsed["entries"][0]["request_id"], "REQ-LIN-01")

    def test_lineage_hash_is_deterministic_and_sensitive_to_config_hash(self) -> None:
        hash_a = compute_lineage_hash("R1", "2026-12-03T02:00Z", "v2", "cd1", "cfgA", "rd1", ())
        hash_b = compute_lineage_hash("R1", "2026-12-03T02:00Z", "v2", "cd1", "cfgA", "rd1", ())
        hash_c = compute_lineage_hash("R1", "2026-12-03T02:00Z", "v2", "cd1", "cfgB", "rd1", ())
        self.assertEqual(hash_a, hash_b)
        self.assertNotEqual(hash_a, hash_c)

    def test_summary_aggregates_contract_versions_and_ood_counts(self) -> None:
        self.ledger.record_decision(
            self.request, _sample_contract(), "cfg-s", _sample_ranking("REQ-LIN-01", degraded=True, ood_count=2)
        )
        summary = self.ledger.summarize()
        self.assertEqual(summary.total_entries, 1)
        self.assertEqual(summary.degraded_entries, 1)
        self.assertEqual(summary.ood_rejected_total, 2)
        self.assertEqual(summary.by_contract_version, {"v2": 1})

    def test_query_by_lane_and_utc_bucket_filters_accurately(self) -> None:
        self.ledger.record_decision(
            self.request, _sample_contract(), "cfg-q", _sample_ranking("REQ-LIN-01")
        )
        matched = self.ledger.query_entries(
            LineageQueryFilter(lane_code="SH-GZ-TRUNK-01", utc_bucket="2026-12-03T02:00Z")
        )
        missed = self.ledger.query_entries(LineageQueryFilter(lane_code="ZZ-CD-TRUNK-04"))
        self.assertEqual(len(matched), 1)
        self.assertEqual(len(missed), 0)
