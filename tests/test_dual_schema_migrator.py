from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freight_lane_features.dual_schema_migrator import (
    DualSchemaMigrator,
    TransformGraphConfig,
    TransformNodeSpec,
    validate_transform_dag,
)
from freight_lane_features.feature_contract_reg import FeatureContractRegistry

CONFIG_PATH = Path(__file__).resolve().parent.parent / "configs" / "feature_contracts.json"


class TestDualSchemaMigrator(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.registry = FeatureContractRegistry(Path(self.tmp_dir.name) / "contracts.sqlite3")
        self.raw_config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        self.registry.bootstrap_from_config(self.raw_config)
        self.graph_cfg = TransformGraphConfig.from_dict(self.raw_config["transform_graph"])
        self.migrator = DualSchemaMigrator(self.registry, self.graph_cfg, code_version="2.1.0")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_trap17_v1_record_migrates_to_v2_without_keyerror(self) -> None:
        """TRAP-17: v1 旧字段与窄类型在线记录平滑迁移到 v2 规范特征，无 KeyError。"""
        v1_record = {
            "schema_version": "v1",
            "carrier_id": "CAR-LEGACY-1",
            "lane_code": "SH-GZ-TRUNK-01",
            "snapshot_ts": "2026-12-03T09:50:00+08:00",
            "ontime_pct": 94,
            "unit_price_fen": 41,
            "tractor_cap_ton": 32,
            "empty_return_pct": 18,
            "fleet_tag": "drop_hook",
            "trip_history_scores": [0.95, 0.90],
        }
        migrated = self.migrator.migrate_record(v1_record, target_version="v2")
        self.assertEqual(migrated.source_schema_version, "v1")
        self.assertEqual(migrated.target_schema_version, "v2")
        self.assertEqual(migrated.snapshot_utc_iso, "2026-12-03T01:50:00Z")
        self.assertAlmostEqual(migrated.on_time_rate, 0.94, places=6)
        self.assertAlmostEqual(migrated.quote_cny_per_ton_km, 0.41, places=6)
        self.assertAlmostEqual(migrated.tractor_capacity_kg, 32000.0, places=2)
        self.assertEqual(migrated.fleet_tags, ("drop_hook",))
        self.assertEqual(len(migrated.recent_trip_metrics), 2)
        self.assertAlmostEqual(migrated.drop_hook_turns_7d, 4.0)

    def test_trap54_cycle_in_transform_graph_is_rejected(self) -> None:
        """TRAP-54: 特征变换 DAG 存在环依赖时自动阻断并抛出 ValueError。"""
        cyclic_nodes = (
            TransformNodeSpec("raw_ingest", ()),
            TransformNodeSpec("price_scale", ("capacity_ratio",)),
            TransformNodeSpec("capacity_ratio", ("price_scale",)),
        )
        with self.assertRaisesRegex(ValueError, "cyclic feature transform graph"):
            validate_transform_dag(cyclic_nodes)

    def test_trap54_cache_invalidates_when_scale_param_changes(self) -> None:
        """TRAP-54: 改动上游缩放超参后缓存键变化，拒绝陈旧缓存并重新计算派生特征。"""
        v2_record = {
            "schema_version": "v2",
            "carrier_id": "CAR-CACHE-1",
            "lane_code": "SH-GZ-TRUNK-01",
            "snapshot_utc": "2026-12-03T01:55:00Z",
            "on_time_rate": 0.96,
            "quote_cny_per_ton_km": 0.48,
            "tractor_capacity_kg": 33000.0,
            "empty_return_ratio": 0.15,
            "fleet_tags": ["drop_hook"],
            "drop_hook_turns_7d": 7.0,
        }
        first = self.migrator.migrate_record(v2_record, target_version="v2")
        second = self.migrator.migrate_record(v2_record, target_version="v2")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(first.cache_key, second.cache_key)

        new_scales = dict(self.graph_cfg.scale_params)
        new_scales["price_reference_cny_per_ton_km"] = 0.36
        new_cfg = TransformGraphConfig(nodes=self.graph_cfg.nodes, scale_params=new_scales)
        self.migrator.update_graph_config(new_cfg)

        recomputed = self.migrator.migrate_record(v2_record, target_version="v2")
        self.assertFalse(recomputed.cache_hit)
        self.assertNotEqual(recomputed.cache_key, first.cache_key)
        self.assertNotAlmostEqual(recomputed.scaled_price_z, first.scaled_price_z)

    def test_trap54_cache_invalidates_when_code_version_changes(self) -> None:
        """TRAP-54: 代码版本升级后即使配置与输入相同也不复用旧缓存。"""
        payload = {
            "schema_version": "v2",
            "carrier_id": "CAR-VER-1",
            "lane_code": "SZ-WH-TRUNK-02",
            "snapshot_utc": "2026-12-03T01:58:00Z",
            "on_time_rate": 0.95,
            "quote_cny_per_ton_km": 0.42,
            "tractor_capacity_kg": 31000.0,
        }
        before = self.migrator.migrate_record(payload)
        self.migrator.update_code_version("2.2.0")
        after = self.migrator.migrate_record(payload)
        self.assertFalse(after.cache_hit)
        self.assertNotEqual(before.cache_key, after.cache_key)

    def test_auto_detect_v1_without_explicit_schema_version(self) -> None:
        implicit_v1 = {
            "carrier_id": "CAR-IMPLICIT-V1",
            "lane_code": "TJ-HZ-TRUNK-03",
            "snapshot_ts": "2026-12-03T01:40:00Z",
            "ontime_pct": 92,
            "unit_price_fen": 43,
            "tractor_cap_ton": 30,
        }
        migrated = self.migrator.migrate_record(implicit_v1)
        self.assertEqual(migrated.source_schema_version, "v1")
        self.assertAlmostEqual(migrated.quote_cny_per_ton_km, 0.43)

    def test_unknown_dependency_in_transform_graph_raises(self) -> None:
        bad_nodes = (TransformNodeSpec("scale_step", ("missing_node",)),)
        with self.assertRaises(ValueError):
            validate_transform_dag(bad_nodes)

    def test_missing_required_field_raises_clear_error(self) -> None:
        incomplete = {
            "schema_version": "v2",
            "carrier_id": "CAR-BAD",
            "lane_code": "SH-GZ-TRUNK-01",
            "snapshot_utc": "2026-12-03T01:55:00Z",
        }
        with self.assertRaises(ValueError):
            self.migrator.migrate_record(incomplete)
