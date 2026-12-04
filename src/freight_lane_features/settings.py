from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CODE_VERSION = "2.1.0"


def discover_project_root() -> Path:
    current = Path(__file__).resolve()
    for candidate in (current.parent.parent.parent, Path.cwd()):
        if (candidate / "configs" / "feature_contracts.json").is_file():
            return candidate
    return current.parent.parent.parent


def load_json_file(file_path: Path) -> Any:
    with file_path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def compute_runtime_config_hash(
    contract_config: dict[str, Any],
    runtime_config: dict[str, Any],
) -> str:
    combined = {
        "code_version": CODE_VERSION,
        "contracts": contract_config,
        "runtime": runtime_config,
    }
    serialized = json.dumps(combined, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


@dataclass(frozen=True)
class RuntimeSettings:
    project_root: Path
    data_dir: Path
    contract_config_path: Path
    runtime_config_path: Path
    sample_data_dir: Path
    host: str
    port: int
    time_bucket_minutes: int
    contract_config: dict[str, Any]
    runtime_config: dict[str, Any]
    config_hash: str

    @property
    def contracts_db_path(self) -> Path:
        return self.data_dir / "feature_contracts.sqlite3"

    @property
    def lineage_db_path(self) -> Path:
        return self.data_dir / "feature_lineage.sqlite3"


def load_runtime_settings(
    data_dir: str | Path | None = None,
    contract_config_path: str | Path | None = None,
    runtime_config_path: str | Path | None = None,
    host: str | None = None,
    port: int | None = None,
) -> RuntimeSettings:
    root = discover_project_root()
    resolved_data_dir = Path(
        data_dir or os.environ.get("FREIGHT_LANE_DATA_DIR") or (root / "data")
    )
    resolved_contract_path = Path(
        contract_config_path
        or os.environ.get("FREIGHT_LANE_CONTRACT_CONFIG")
        or (root / "configs" / "feature_contracts.json")
    )
    resolved_runtime_path = Path(
        runtime_config_path
        or os.environ.get("FREIGHT_LANE_RUNTIME_CONFIG")
        or (root / "configs" / "ranking_runtime.json")
    )

    contract_config = load_json_file(resolved_contract_path)
    runtime_config = load_json_file(resolved_runtime_path)
    service_cfg = runtime_config.get("service") or {}

    resolved_host = host or os.environ.get("FREIGHT_LANE_HOST") or str(service_cfg.get("host", "0.0.0.0"))
    env_port = os.environ.get("FREIGHT_LANE_PORT")
    resolved_port = (
        int(port)
        if port is not None
        else int(env_port if env_port else service_cfg.get("port", 8000))
    )
    env_bucket = os.environ.get("FREIGHT_LANE_TIME_BUCKET_MINUTES")
    bucket_minutes = int(
        env_bucket
        if env_bucket
        else service_cfg.get(
            "time_bucket_minutes",
            contract_config.get("default_time_bucket_minutes", 30),
        )
    )

    resolved_data_dir.mkdir(parents=True, exist_ok=True)
    config_hash = compute_runtime_config_hash(contract_config, runtime_config)
    return RuntimeSettings(
        project_root=root,
        data_dir=resolved_data_dir,
        contract_config_path=resolved_contract_path,
        runtime_config_path=resolved_runtime_path,
        sample_data_dir=root / "sample_data",
        host=resolved_host,
        port=resolved_port,
        time_bucket_minutes=bucket_minutes,
        contract_config=contract_config,
        runtime_config=runtime_config,
        config_hash=config_hash,
    )
