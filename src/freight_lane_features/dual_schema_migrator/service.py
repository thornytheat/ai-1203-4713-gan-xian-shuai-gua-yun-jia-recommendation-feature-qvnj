from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Sequence

from freight_lane_features.dual_schema_migrator.contracts import (
    CacheInvalidationKey,
    CanonicalCarrierFeature,
    MigratorStats,
    TransformGraphConfig,
    TransformNodeSpec,
    TripMetricPoint,
)
from freight_lane_features.feature_contract_reg import (
    FeatureContractRegistry,
    MigrationViewSpec,
)


def validate_transform_dag(nodes: Sequence[TransformNodeSpec]) -> tuple[str, ...]:
    if not nodes:
        raise ValueError("transform graph must contain at least one node")
    node_map: dict[str, TransformNodeSpec] = {}
    for node in nodes:
        if not node.name:
            raise ValueError("transform node name cannot be empty")
        if node.name in node_map:
            raise ValueError(f"duplicate transform node: {node.name!r}")
        node_map[node.name] = node

    for node in nodes:
        for dep in node.depends_on:
            if dep not in node_map:
                raise ValueError(
                    f"transform node {node.name!r} depends on unknown node {dep!r}"
                )

    visit_state: dict[str, int] = {}
    call_stack: list[str] = []
    topo_order: list[str] = []

    def visit(node_name: str) -> None:
        state = visit_state.get(node_name, 0)
        if state == 1:
            cycle_start = call_stack.index(node_name)
            cycle_path = " -> ".join(call_stack[cycle_start:] + [node_name])
            raise ValueError(f"cyclic feature transform graph detected: {cycle_path}")
        if state == 2:
            return
        visit_state[node_name] = 1
        call_stack.append(node_name)
        for dep_name in node_map[node_name].depends_on:
            visit(dep_name)
        call_stack.pop()
        visit_state[node_name] = 2
        topo_order.append(node_name)

    for node in nodes:
        if visit_state.get(node.name, 0) == 0:
            visit(node.name)
    return tuple(topo_order)


def compute_config_hash(graph_config: TransformGraphConfig) -> str:
    encoded = json.dumps(graph_config.to_dict(), sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_cache_key(
    code_version: str,
    config_hash: str,
    contract_digest: str,
    upstream_payload: dict[str, Any],
) -> CacheInvalidationKey:
    upstream_bytes = json.dumps(upstream_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    upstream_digest = hashlib.sha256(upstream_bytes).hexdigest()
    joined = f"{code_version}|{config_hash}|{contract_digest}|{upstream_digest}"
    composite = hashlib.sha256(joined.encode("utf-8")).hexdigest()
    return CacheInvalidationKey(
        code_version=code_version,
        config_hash=config_hash,
        contract_digest=contract_digest,
        upstream_digest=upstream_digest,
        composite_key=composite,
    )


def _parse_snapshot_utc(raw_ts: Any) -> datetime:
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise ValueError("snapshot timestamp must be a non-empty ISO-8601 string")
    cleaned = raw_ts.strip()
    if cleaned.endswith("Z") or cleaned.endswith("z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"snapshot timestamp missing timezone offset: {raw_ts!r}")
    return parsed.astimezone(timezone.utc)


def _apply_widening_rule(rule_name: str, raw_value: Any) -> Any:
    if rule_name == "int_pct_to_unit_float":
        numeric = float(raw_value)
        return numeric / 100.0 if numeric > 1.0 else numeric
    if rule_name == "fen_to_cny_float":
        numeric = float(raw_value)
        return numeric / 100.0 if numeric >= 10.0 else numeric
    if rule_name == "ton_int_to_kg_float":
        numeric = float(raw_value)
        return numeric * 1000.0 if numeric <= 200.0 else numeric
    if rule_name == "scalar_str_to_list_str":
        if isinstance(raw_value, str):
            parts = [part.strip() for part in raw_value.split(",") if part.strip()]
            return parts or ["standard"]
        if isinstance(raw_value, (list, tuple)):
            return [str(item).strip() for item in raw_value if str(item).strip()] or ["standard"]
        return ["standard"]
    if rule_name == "score_list_to_trip_dicts":
        if not isinstance(raw_value, (list, tuple)):
            return []
        normalized_trips: list[dict[str, float]] = []
        for entry in raw_value:
            if isinstance(entry, dict):
                normalized_trips.append(
                    {
                        "on_time": float(entry.get("on_time", entry.get("score", 0.9))),
                        "delay_hours": float(entry.get("delay_hours", 0.3)),
                        "score": float(entry.get("score", entry.get("on_time", 0.9))),
                    }
                )
            else:
                score_val = float(entry)
                delay_est = max(0.0, (1.0 - score_val) * 4.0)
                normalized_trips.append(
                    {
                        "on_time": min(1.0, max(0.0, score_val)),
                        "delay_hours": round(delay_est, 4),
                        "score": min(1.0, max(0.0, score_val)),
                    }
                )
        return normalized_trips
    return raw_value


def _normalize_trip_points(raw_metrics: Any) -> tuple[TripMetricPoint, ...]:
    if not isinstance(raw_metrics, (list, tuple)):
        return ()
    points: list[TripMetricPoint] = []
    for entry in raw_metrics:
        if isinstance(entry, TripMetricPoint):
            points.append(entry)
        elif isinstance(entry, dict):
            on_time = min(1.0, max(0.0, float(entry.get("on_time", 0.9))))
            delay_hours = max(0.0, float(entry.get("delay_hours", 0.25)))
            score = min(1.0, max(0.0, float(entry.get("score", on_time))))
            points.append(TripMetricPoint(on_time=on_time, delay_hours=delay_hours, score=score))
        else:
            score_val = min(1.0, max(0.0, float(entry)))
            points.append(
                TripMetricPoint(
                    on_time=score_val,
                    delay_hours=round(max(0.0, (1.0 - score_val) * 4.0), 4),
                    score=score_val,
                )
            )
    return tuple(points)


class DualSchemaMigrator:
    def __init__(
        self,
        registry: FeatureContractRegistry,
        graph_config: TransformGraphConfig,
        code_version: str = "2.1.0",
    ) -> None:
        self.registry = registry
        self.code_version = code_version
        self.graph_config = graph_config
        self.execution_order = validate_transform_dag(graph_config.nodes)
        self.config_hash = compute_config_hash(graph_config)
        self._cache: dict[str, CanonicalCarrierFeature] = {}
        self._cache_hits = 0
        self._cache_misses = 0

    def update_graph_config(self, new_config: TransformGraphConfig) -> str:
        self.execution_order = validate_transform_dag(new_config.nodes)
        self.graph_config = new_config
        self.config_hash = compute_config_hash(new_config)
        return self.config_hash

    def update_code_version(self, new_code_version: str) -> None:
        if not new_code_version.strip():
            raise ValueError("code_version cannot be empty")
        self.code_version = new_code_version.strip()

    def detect_source_version(self, payload: dict[str, Any]) -> str:
        explicit = payload.get("schema_version")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()
        v1_markers = {"ontime_pct", "unit_price_fen", "tractor_cap_ton", "snapshot_ts"}
        if any(key in payload for key in v1_markers):
            return "v1"
        return "v2"

    def migrate_record(
        self,
        raw_record: dict[str, Any],
        target_version: str = "v2",
    ) -> CanonicalCarrierFeature:
        if not isinstance(raw_record, dict):
            raise ValueError("raw feature snapshot must be a dictionary")
        source_version = self.detect_source_version(raw_record)
        view: MigrationViewSpec = self.registry.build_migration_view(source_version, target_version)
        key_obj = compute_cache_key(
            code_version=self.code_version,
            config_hash=self.config_hash,
            contract_digest=view.target_digest,
            upstream_payload=raw_record,
        )
        cached = self._cache.get(key_obj.composite_key)
        if cached is not None:
            self._cache_hits += 1
            return replace(cached, cache_hit=True)

        self._cache_misses += 1
        working = dict(raw_record)
        applied: list[str] = []

        if source_version != target_version:
            for old_field, new_field in sorted(view.rename_map.items()):
                if old_field in working and new_field not in working:
                    working[new_field] = working.pop(old_field)
                    applied.append(f"rename:{old_field}->{new_field}")

            for target_field, rule_name in sorted(view.type_widenings.items()):
                if target_field in working:
                    working[target_field] = _apply_widening_rule(rule_name, working[target_field])
                    applied.append(f"widen:{target_field}:{rule_name}")

        for default_field, default_value in sorted(view.default_values.items()):
            if default_field not in working or working[default_field] is None:
                working[default_field] = list(default_value) if isinstance(default_value, list) else default_value
                applied.append(f"default:{default_field}")

        for required_field in view.required_target_fields:
            if required_field not in working or working[required_field] is None:
                raise ValueError(
                    f"migrated feature missing required field {required_field!r} for target {target_version}"
                )

        snapshot_dt = _parse_snapshot_utc(working["snapshot_utc"])
        scale = self.graph_config.scale_params
        min_on_time = float(scale.get("min_on_time_rate", 0.5))
        price_ref = float(scale.get("price_reference_cny_per_ton_km", 0.42))
        price_scale = max(1e-6, float(scale.get("price_scale_cny", 0.18)))
        cap_ref = max(1.0, float(scale.get("capacity_reference_kg", 32000.0)))

        on_time_rate = min(1.0, max(min_on_time, float(working["on_time_rate"])))
        quote_price = max(0.01, float(working["quote_cny_per_ton_km"]))
        tractor_cap = max(1000.0, float(working["tractor_capacity_kg"]))
        empty_return = min(1.0, max(0.0, float(working.get("empty_return_ratio", 0.22))))
        turns_7d = max(0.0, float(working.get("drop_hook_turns_7d", 4.0)))

        raw_tags = working.get("fleet_tags", ["standard"])
        if isinstance(raw_tags, str):
            fleet_tags = (raw_tags.strip() or "standard",)
        else:
            fleet_tags = tuple(str(tag).strip() for tag in raw_tags if str(tag).strip()) or ("standard",)

        trip_points = _normalize_trip_points(working.get("recent_trip_metrics", []))
        scaled_price_z = (quote_price - price_ref) / price_scale
        capacity_index = tractor_cap / cap_ref

        feature = CanonicalCarrierFeature(
            carrier_id=str(working["carrier_id"]).strip(),
            lane_code=str(working["lane_code"]).strip(),
            source_schema_version=source_version,
            target_schema_version=target_version,
            snapshot_utc=snapshot_dt,
            snapshot_utc_iso=snapshot_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            on_time_rate=on_time_rate,
            quote_cny_per_ton_km=quote_price,
            tractor_capacity_kg=tractor_cap,
            empty_return_ratio=empty_return,
            fleet_tags=fleet_tags,
            drop_hook_turns_7d=turns_7d,
            recent_trip_metrics=trip_points,
            scaled_price_z=scaled_price_z,
            capacity_index=capacity_index,
            cache_key=key_obj.composite_key,
            cache_hit=False,
            applied_migrations=tuple(applied),
        )
        self._cache[key_obj.composite_key] = feature
        return feature

    def migrate_batch(
        self,
        records: Sequence[dict[str, Any]],
        target_version: str = "v2",
    ) -> list[CanonicalCarrierFeature]:
        return [self.migrate_record(record, target_version=target_version) for record in records]

    def stats(self) -> MigratorStats:
        return MigratorStats(
            cache_hits=self._cache_hits,
            cache_misses=self._cache_misses,
            cache_entries=len(self._cache),
            active_config_hash=self.config_hash,
            execution_order=self.execution_order,
        )
