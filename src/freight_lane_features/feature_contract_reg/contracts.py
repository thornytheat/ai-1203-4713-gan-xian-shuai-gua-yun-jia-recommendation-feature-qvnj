from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SUPPORTED_FIELD_TYPES: tuple[str, ...] = (
    "str",
    "int",
    "float",
    "bool",
    "list_str",
    "list_float",
    "list_dict",
)

ALLOWED_TYPE_WIDENINGS: dict[tuple[str, str], str] = {
    ("int", "float"): "numeric_widening",
    ("str", "list_str"): "scalar_to_list_widening",
    ("list_float", "list_dict"): "score_list_to_structured_metrics",
    ("int", "str"): "numeric_to_string_widening",
}


@dataclass(frozen=True)
class FieldSpec:
    name: str
    field_type: str
    required: bool = False
    default: Any = None
    min_value: float | None = None
    max_value: float | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "type": self.field_type,
            "required": self.required,
        }
        if self.default is not None:
            payload["default"] = self.default
        if self.min_value is not None:
            payload["min"] = self.min_value
        if self.max_value is not None:
            payload["max"] = self.max_value
        return payload

    @classmethod
    def from_dict(cls, name: str, raw: dict[str, Any]) -> "FieldSpec":
        return cls(
            name=name,
            field_type=str(raw["type"]),
            required=bool(raw.get("required", False)),
            default=raw.get("default"),
            min_value=float(raw["min"]) if raw.get("min") is not None else None,
            max_value=float(raw["max"]) if raw.get("max") is not None else None,
        )


@dataclass(frozen=True)
class ContractSchema:
    version: str
    status: str
    description: str
    fields: dict[str, FieldSpec]
    rename_map: dict[str, str] = field(default_factory=dict)
    type_widenings: dict[str, str] = field(default_factory=dict)
    digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "status": self.status,
            "description": self.description,
            "fields": {key: spec.to_dict() for key, spec in sorted(self.fields.items())},
            "rename_map": dict(sorted(self.rename_map.items())),
            "type_widenings": dict(sorted(self.type_widenings.items())),
            "digest": self.digest,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ContractSchema":
        raw_fields = raw.get("fields", {})
        parsed_fields = {
            field_name: FieldSpec.from_dict(field_name, field_body)
            for field_name, field_body in raw_fields.items()
        }
        return cls(
            version=str(raw["version"]).strip(),
            status=str(raw.get("status", "active")).strip(),
            description=str(raw.get("description", "")).strip(),
            fields=parsed_fields,
            rename_map={str(k): str(v) for k, v in (raw.get("rename_map") or {}).items()},
            type_widenings={str(k): str(v) for k, v in (raw.get("type_widenings") or {}).items()},
            digest=str(raw.get("digest", "")),
        )


@dataclass(frozen=True)
class SchemaDiffEntry:
    change_kind: str
    source_field: str
    target_field: str
    source_type: str
    target_type: str
    compatible: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_kind": self.change_kind,
            "source_field": self.source_field,
            "target_field": self.target_field,
            "source_type": self.source_type,
            "target_type": self.target_type,
            "compatible": self.compatible,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class SchemaEvolutionDiff:
    source_version: str
    target_version: str
    backward_compatible: bool
    entries: tuple[SchemaDiffEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_version": self.source_version,
            "target_version": self.target_version,
            "backward_compatible": self.backward_compatible,
            "entries": [entry.to_dict() for entry in self.entries],
        }


@dataclass(frozen=True)
class MigrationViewSpec:
    source_version: str
    target_version: str
    source_digest: str
    target_digest: str
    rename_map: dict[str, str]
    type_widenings: dict[str, str]
    default_values: dict[str, Any]
    required_target_fields: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_version": self.source_version,
            "target_version": self.target_version,
            "source_digest": self.source_digest,
            "target_digest": self.target_digest,
            "rename_map": dict(self.rename_map),
            "type_widenings": dict(self.type_widenings),
            "default_values": dict(self.default_values),
            "required_target_fields": list(self.required_target_fields),
        }


@dataclass(frozen=True)
class ContractRegistrationReceipt:
    version: str
    digest: str
    status: str
    created: bool
    active_version: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "digest": self.digest,
            "status": self.status,
            "created": self.created,
            "active_version": self.active_version,
        }
