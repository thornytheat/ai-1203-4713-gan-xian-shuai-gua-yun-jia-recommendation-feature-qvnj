from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from freight_lane_features.feature_contract_reg.contracts import (
    ALLOWED_TYPE_WIDENINGS,
    SUPPORTED_FIELD_TYPES,
    ContractRegistrationReceipt,
    ContractSchema,
    MigrationViewSpec,
    SchemaDiffEntry,
    SchemaEvolutionDiff,
)


def compute_contract_digest(schema: ContractSchema) -> str:
    canonical_payload = {
        "version": schema.version,
        "fields": {name: spec.to_dict() for name, spec in sorted(schema.fields.items())},
        "rename_map": dict(sorted(schema.rename_map.items())),
        "type_widenings": dict(sorted(schema.type_widenings.items())),
    }
    serialized = json.dumps(canonical_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def validate_contract_schema(schema: ContractSchema) -> None:
    if not schema.version:
        raise ValueError("contract version must be non-empty")
    if not schema.fields:
        raise ValueError(f"contract {schema.version} must declare at least one field")
    for field_name, spec in schema.fields.items():
        if spec.field_type not in SUPPORTED_FIELD_TYPES:
            raise ValueError(
                f"unsupported field type {spec.field_type!r} for field {field_name!r}"
            )
        if spec.min_value is not None and spec.max_value is not None and spec.min_value > spec.max_value:
            raise ValueError(f"invalid range for field {field_name!r}: min > max")
    for legacy_name, target_name in schema.rename_map.items():
        if not legacy_name.strip():
            raise ValueError("rename_map contains empty legacy field name")
        if target_name not in schema.fields:
            raise ValueError(
                f"rename_map target {target_name!r} does not exist in contract {schema.version}"
            )


class FeatureContractRegistry:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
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
                CREATE TABLE IF NOT EXISTS feature_contracts (
                    version TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    description TEXT NOT NULL,
                    schema_json TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    updated_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS contract_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    version TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    created_utc TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def get_journal_mode(self) -> str:
        with self._session() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def register_contract(
        self,
        schema: ContractSchema,
        activate: bool = False,
    ) -> ContractRegistrationReceipt:
        validate_contract_schema(schema)
        digest = compute_contract_digest(schema)
        stamped = ContractSchema(
            version=schema.version,
            status="active" if activate else schema.status,
            description=schema.description,
            fields=schema.fields,
            rename_map=schema.rename_map,
            type_widenings=schema.type_widenings,
            digest=digest,
        )
        serialized = json.dumps(stamped.to_dict(), sort_keys=True, ensure_ascii=False)
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        with self._session() as conn:
            existing = conn.execute(
                "SELECT version, digest, is_active FROM feature_contracts WHERE version = ?",
                (stamped.version,),
            ).fetchone()
            created = existing is None
            if activate:
                conn.execute("UPDATE feature_contracts SET is_active = 0")
            active_flag = 1 if activate else (int(existing["is_active"]) if existing else 0)
            conn.execute(
                """
                INSERT INTO feature_contracts (
                    version, status, description, schema_json, digest, is_active, updated_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(version) DO UPDATE SET
                    status = excluded.status,
                    description = excluded.description,
                    schema_json = excluded.schema_json,
                    digest = excluded.digest,
                    is_active = excluded.is_active,
                    updated_utc = excluded.updated_utc
                """,
                (
                    stamped.version,
                    stamped.status,
                    stamped.description,
                    serialized,
                    digest,
                    active_flag,
                    now_utc,
                ),
            )
            event_type = "REGISTER" if created else "UPDATE"
            conn.execute(
                """
                INSERT INTO contract_events (version, event_type, digest, created_utc)
                VALUES (?, ?, ?, ?)
                """,
                (stamped.version, event_type, digest, now_utc),
            )
            active_row = conn.execute(
                "SELECT version FROM feature_contracts WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            active_version = str(active_row["version"]) if active_row else stamped.version
            if active_row is None:
                conn.execute(
                    "UPDATE feature_contracts SET is_active = 1 WHERE version = ?",
                    (stamped.version,),
                )
            conn.commit()

        return ContractRegistrationReceipt(
            version=stamped.version,
            digest=digest,
            status=stamped.status,
            created=created,
            active_version=active_version,
        )

    def bootstrap_from_config(self, config_payload: dict[str, Any]) -> list[ContractRegistrationReceipt]:
        target_active = str(config_payload.get("active_version", "v2")).strip()
        receipts: list[ContractRegistrationReceipt] = []
        for raw_contract in config_payload.get("contracts", []):
            schema = ContractSchema.from_dict(raw_contract)
            receipt = self.register_contract(
                schema,
                activate=(schema.version == target_active),
            )
            receipts.append(receipt)
        return receipts

    def get_contract(self, version: str) -> ContractSchema:
        with self._session() as conn:
            row = conn.execute(
                "SELECT schema_json FROM feature_contracts WHERE version = ?",
                (version,),
            ).fetchone()
        if row is None:
            raise KeyError(f"feature contract version not found: {version!r}")
        return ContractSchema.from_dict(json.loads(row["schema_json"]))

    def get_active_contract(self) -> ContractSchema:
        with self._session() as conn:
            row = conn.execute(
                "SELECT schema_json FROM feature_contracts WHERE is_active = 1 LIMIT 1"
            ).fetchone()
        if row is None:
            raise KeyError("no active feature contract registered")
        return ContractSchema.from_dict(json.loads(row["schema_json"]))

    def set_active_version(self, version: str) -> ContractSchema:
        schema = self.get_contract(version)
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._session() as conn:
            conn.execute("UPDATE feature_contracts SET is_active = 0")
            conn.execute(
                "UPDATE feature_contracts SET is_active = 1, updated_utc = ? WHERE version = ?",
                (now_utc, version),
            )
            conn.execute(
                """
                INSERT INTO contract_events (version, event_type, digest, created_utc)
                VALUES (?, 'ACTIVATE', ?, ?)
                """,
                (version, schema.digest, now_utc),
            )
            conn.commit()
        return schema

    def list_contracts(self) -> list[ContractSchema]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT schema_json FROM feature_contracts ORDER BY version ASC"
            ).fetchall()
        return [ContractSchema.from_dict(json.loads(row["schema_json"])) for row in rows]

    def diff_versions(self, source_version: str, target_version: str) -> SchemaEvolutionDiff:
        source = self.get_contract(source_version)
        target = self.get_contract(target_version)
        entries: list[SchemaDiffEntry] = []
        backward_compatible = True
        consumed_targets: set[str] = set()

        for source_name, source_spec in sorted(source.fields.items()):
            mapped_target = target.rename_map.get(source_name, source_name)
            if mapped_target not in target.fields:
                backward_compatible = False
                entries.append(
                    SchemaDiffEntry(
                        change_kind="removed_field",
                        source_field=source_name,
                        target_field="",
                        source_type=source_spec.field_type,
                        target_type="",
                        compatible=False,
                        detail=f"field {source_name} removed without alias mapping",
                    )
                )
                continue
            consumed_targets.add(mapped_target)
            target_spec = target.fields[mapped_target]
            is_renamed = mapped_target != source_name
            if source_spec.field_type != target_spec.field_type:
                pair = (source_spec.field_type, target_spec.field_type)
                widen_rule = ALLOWED_TYPE_WIDENINGS.get(pair)
                if widen_rule is None:
                    backward_compatible = False
                    entries.append(
                        SchemaDiffEntry(
                            change_kind="incompatible_type_change",
                            source_field=source_name,
                            target_field=mapped_target,
                            source_type=source_spec.field_type,
                            target_type=target_spec.field_type,
                            compatible=False,
                            detail=f"type change {source_spec.field_type} -> {target_spec.field_type} is not safe",
                        )
                    )
                else:
                    entries.append(
                        SchemaDiffEntry(
                            change_kind="rename_and_widen" if is_renamed else "type_widening",
                            source_field=source_name,
                            target_field=mapped_target,
                            source_type=source_spec.field_type,
                            target_type=target_spec.field_type,
                            compatible=True,
                            detail=f"widening rule: {widen_rule}",
                        )
                    )
            elif is_renamed:
                entries.append(
                    SchemaDiffEntry(
                        change_kind="field_renamed",
                        source_field=source_name,
                        target_field=mapped_target,
                        source_type=source_spec.field_type,
                        target_type=target_spec.field_type,
                        compatible=True,
                        detail=f"renamed via contract mapping {source_name} -> {mapped_target}",
                    )
                )

        for target_name, target_spec in sorted(target.fields.items()):
            if target_name in consumed_targets:
                continue
            is_safe_addition = (not target_spec.required) or (target_spec.default is not None)
            if not is_safe_addition:
                backward_compatible = False
            entries.append(
                SchemaDiffEntry(
                    change_kind="added_optional_field" if is_safe_addition else "added_required_field",
                    source_field="",
                    target_field=target_name,
                    source_type="",
                    target_type=target_spec.field_type,
                    compatible=is_safe_addition,
                    detail="safe optional addition with default" if is_safe_addition else "breaking required addition",
                )
            )

        return SchemaEvolutionDiff(
            source_version=source_version,
            target_version=target_version,
            backward_compatible=backward_compatible,
            entries=tuple(entries),
        )

    def build_migration_view(self, source_version: str, target_version: str) -> MigrationViewSpec:
        source = self.get_contract(source_version)
        target = self.get_contract(target_version)
        defaults: dict[str, Any] = {}
        required_fields: list[str] = []
        for field_name, spec in sorted(target.fields.items()):
            if spec.default is not None:
                defaults[field_name] = spec.default
            if spec.required:
                required_fields.append(field_name)

        effective_renames: dict[str, str] = {}
        if source_version != target_version:
            for old_name, new_name in target.rename_map.items():
                if old_name in source.fields or old_name not in target.fields:
                    effective_renames[old_name] = new_name

        return MigrationViewSpec(
            source_version=source.version,
            target_version=target.version,
            source_digest=source.digest,
            target_digest=target.digest,
            rename_map=effective_renames,
            type_widenings=dict(target.type_widenings),
            default_values=defaults,
            required_target_fields=tuple(required_fields),
        )
