from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freight_lane_features.feature_contract_reg import (
    ContractSchema,
    FeatureContractRegistry,
    FieldSpec,
    compute_contract_digest,
)

CONFIG_PATH = Path(__file__).resolve().parent.parent / "configs" / "feature_contracts.json"


class TestFeatureContractReg(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "contracts.sqlite3"
        self.registry = FeatureContractRegistry(self.db_path)
        self.raw_config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        self.registry.bootstrap_from_config(self.raw_config)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_wal_journal_mode_and_bootstrap(self) -> None:
        self.assertEqual(self.registry.get_journal_mode(), "wal")
        contracts = self.registry.list_contracts()
        self.assertEqual([item.version for item in contracts], ["v1", "v2"])
        self.assertEqual(self.registry.get_active_contract().version, "v2")

    def test_trap17_v1_to_v2_diff_is_backward_compatible(self) -> None:
        """TRAP-17: 契约演进支持列改名与类型放宽，v1 -> v2 判定向后兼容并生成映射视图。"""
        diff = self.registry.diff_versions("v1", "v2")
        self.assertTrue(diff.backward_compatible)
        kinds = {entry.change_kind for entry in diff.entries}
        self.assertIn("rename_and_widen", kinds)
        self.assertIn("field_renamed", kinds)
        self.assertIn("added_optional_field", kinds)

    def test_trap17_migration_view_contains_renames_and_defaults(self) -> None:
        """TRAP-17: 迁移视图完整映射旧列名、类型放宽规则与可选新字段默认值。"""
        view = self.registry.build_migration_view("v1", "v2")
        self.assertEqual(view.rename_map["ontime_pct"], "on_time_rate")
        self.assertEqual(view.rename_map["unit_price_fen"], "quote_cny_per_ton_km")
        self.assertEqual(view.rename_map["tractor_cap_ton"], "tractor_capacity_kg")
        self.assertEqual(view.rename_map["fleet_tag"], "fleet_tags")
        self.assertIn("drop_hook_turns_7d", view.default_values)
        self.assertTrue(view.source_digest)
        self.assertTrue(view.target_digest)

    def test_detect_breaking_schema_evolution(self) -> None:
        breaking_v3 = ContractSchema(
            version="v3",
            status="draft",
            description="breaking contract missing required rename",
            fields={
                "carrier_id": FieldSpec("carrier_id", "str", required=True),
                "lane_code": FieldSpec("lane_code", "str", required=True),
                "on_time_rate": FieldSpec("on_time_rate", "int", required=True),
                "mandatory_new_col": FieldSpec("mandatory_new_col", "str", required=True),
            },
        )
        self.registry.register_contract(breaking_v3, activate=False)
        diff = self.registry.diff_versions("v2", "v3")
        self.assertFalse(diff.backward_compatible)
        incompatible = [entry for entry in diff.entries if not entry.compatible]
        self.assertGreaterEqual(len(incompatible), 2)

    def test_contract_digest_is_deterministic(self) -> None:
        v2_schema = self.registry.get_contract("v2")
        digest_a = compute_contract_digest(v2_schema)
        digest_b = compute_contract_digest(v2_schema)
        self.assertEqual(digest_a, digest_b)
        self.assertEqual(digest_a, v2_schema.digest)

    def test_switch_active_version_persists_across_instances(self) -> None:
        self.registry.set_active_version("v1")
        reopened = FeatureContractRegistry(self.db_path)
        self.assertEqual(reopened.get_active_contract().version, "v1")

    def test_reject_invalid_rename_target_on_register(self) -> None:
        invalid = ContractSchema(
            version="v9",
            status="draft",
            description="bad rename target",
            fields={"carrier_id": FieldSpec("carrier_id", "str", required=True)},
            rename_map={"old_col": "nonexistent_target"},
        )
        with self.assertRaises(ValueError):
            self.registry.register_contract(invalid)
