from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from freight_lane_features.carrier_linear_ranker import RankingResult
from freight_lane_features.feature_contract_reg import ContractSchema
from freight_lane_features.feature_lineage_log.contracts import (
    AuditExportReceipt,
    LineageEntry,
    LineageQueryFilter,
    LineageSummary,
)
from freight_lane_features.lane_request_schema import NormalizedLaneRequest


def compute_lineage_hash(
    request_id: str,
    utc_bucket: str,
    contract_version: str,
    contract_digest: str,
    config_hash: str,
    ranking_digest: str,
    degradation_reasons: tuple[str, ...],
) -> str:
    payload = {
        "request_id": request_id,
        "utc_bucket": utc_bucket,
        "contract_version": contract_version,
        "contract_digest": contract_digest,
        "config_hash": config_hash,
        "ranking_digest": ranking_digest,
        "degradation_reasons": list(degradation_reasons),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class FeatureLineageLedger:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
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
                CREATE TABLE IF NOT EXISTS feature_lineage_entries (
                    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL,
                    lane_code TEXT NOT NULL,
                    utc_bucket TEXT NOT NULL,
                    contract_version TEXT NOT NULL,
                    contract_digest TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    status_code TEXT NOT NULL,
                    top_carrier_id TEXT NOT NULL,
                    top_calibrated_prob REAL,
                    degraded_count INTEGER NOT NULL,
                    degradation_reasons_json TEXT NOT NULL,
                    ood_rejected_count INTEGER NOT NULL,
                    feature_cache_keys_json TEXT NOT NULL,
                    lineage_hash TEXT NOT NULL,
                    recorded_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_lineage_lane_bucket
                ON feature_lineage_entries (lane_code, utc_bucket)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_lineage_contract
                ON feature_lineage_entries (contract_version, status_code)
                """
            )
            conn.commit()

    def get_journal_mode(self) -> str:
        with self._session() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def record_decision(
        self,
        request: NormalizedLaneRequest,
        contract_schema: ContractSchema,
        config_hash: str,
        ranking_result: RankingResult,
    ) -> LineageEntry:
        all_offers = list(ranking_result.ranked_offers) + list(ranking_result.rejected_ood_offers)
        reasons = tuple(
            sorted(
                {
                    offer.degradation_reason
                    for offer in all_offers
                    if offer.is_degraded
                }
            )
        )
        cache_keys = tuple(sorted({offer.feature_cache_key for offer in all_offers if offer.feature_cache_key}))
        top_carrier_id = ranking_result.ranked_offers[0].carrier_id if ranking_result.ranked_offers else ""
        top_prob = (
            ranking_result.ranked_offers[0].calibrated_prob
            if ranking_result.ranked_offers
            else None
        )
        lineage_hash = compute_lineage_hash(
            request_id=request.request_id,
            utc_bucket=request.utc_bucket,
            contract_version=contract_schema.version,
            contract_digest=contract_schema.digest,
            config_hash=config_hash,
            ranking_digest=ranking_result.ranking_digest,
            degradation_reasons=reasons,
        )
        recorded_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        with self._session() as conn:
            cursor = conn.execute(
                """
                INSERT INTO feature_lineage_entries (
                    request_id, lane_code, utc_bucket, contract_version, contract_digest,
                    config_hash, status_code, top_carrier_id, top_calibrated_prob,
                    degraded_count, degradation_reasons_json, ood_rejected_count,
                    feature_cache_keys_json, lineage_hash, recorded_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request.request_id,
                    request.lane_code,
                    request.utc_bucket,
                    contract_schema.version,
                    contract_schema.digest,
                    config_hash,
                    ranking_result.status_code,
                    top_carrier_id,
                    top_prob,
                    ranking_result.degraded_count,
                    json.dumps(list(reasons), ensure_ascii=False),
                    ranking_result.ood_rejected_count,
                    json.dumps(list(cache_keys), ensure_ascii=False),
                    lineage_hash,
                    recorded_utc,
                ),
            )
            entry_id = int(cursor.lastrowid or 0)
            conn.commit()

        return LineageEntry(
            entry_id=entry_id,
            request_id=request.request_id,
            lane_code=request.lane_code,
            utc_bucket=request.utc_bucket,
            contract_version=contract_schema.version,
            contract_digest=contract_schema.digest,
            config_hash=config_hash,
            status_code=ranking_result.status_code,
            top_carrier_id=top_carrier_id,
            top_calibrated_prob=top_prob,
            degraded_count=ranking_result.degraded_count,
            degradation_reasons=reasons,
            ood_rejected_count=ranking_result.ood_rejected_count,
            feature_cache_keys=cache_keys,
            lineage_hash=lineage_hash,
            recorded_utc=recorded_utc,
        )

    def _row_to_entry(self, row: sqlite3.Row) -> LineageEntry:
        return LineageEntry(
            entry_id=int(row["entry_id"]),
            request_id=str(row["request_id"]),
            lane_code=str(row["lane_code"]),
            utc_bucket=str(row["utc_bucket"]),
            contract_version=str(row["contract_version"]),
            contract_digest=str(row["contract_digest"]),
            config_hash=str(row["config_hash"]),
            status_code=str(row["status_code"]),
            top_carrier_id=str(row["top_carrier_id"]),
            top_calibrated_prob=(
                float(row["top_calibrated_prob"])
                if row["top_calibrated_prob"] is not None
                else None
            ),
            degraded_count=int(row["degraded_count"]),
            degradation_reasons=tuple(json.loads(row["degradation_reasons_json"])),
            ood_rejected_count=int(row["ood_rejected_count"]),
            feature_cache_keys=tuple(json.loads(row["feature_cache_keys_json"])),
            lineage_hash=str(row["lineage_hash"]),
            recorded_utc=str(row["recorded_utc"]),
        )

    def query_entries(self, query_filter: LineageQueryFilter | None = None) -> list[LineageEntry]:
        active_filter = query_filter or LineageQueryFilter()
        clauses: list[str] = []
        params: list[Any] = []
        if active_filter.lane_code:
            clauses.append("lane_code = ?")
            params.append(active_filter.lane_code)
        if active_filter.contract_version:
            clauses.append("contract_version = ?")
            params.append(active_filter.contract_version)
        if active_filter.utc_bucket:
            clauses.append("utc_bucket = ?")
            params.append(active_filter.utc_bucket)
        if active_filter.only_degraded:
            clauses.append("degraded_count > 0")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_val = max(1, min(1000, active_filter.limit))
        sql = (
            f"SELECT * FROM feature_lineage_entries {where_sql} "
            "ORDER BY entry_id DESC LIMIT ?"
        )
        params.append(limit_val)
        with self._session() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [self._row_to_entry(row) for row in rows]

    def get_by_request_id(self, request_id: str) -> LineageEntry | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM feature_lineage_entries WHERE request_id = ? ORDER BY entry_id DESC LIMIT 1",
                (request_id,),
            ).fetchone()
        return self._row_to_entry(row) if row else None

    def summarize(self) -> LineageSummary:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT contract_version, status_code, degraded_count, ood_rejected_count FROM feature_lineage_entries"
            ).fetchall()
        by_contract: dict[str, int] = {}
        by_status: dict[str, int] = {}
        degraded_entries = 0
        ood_total = 0
        for row in rows:
            ver = str(row["contract_version"])
            status = str(row["status_code"])
            by_contract[ver] = by_contract.get(ver, 0) + 1
            by_status[status] = by_status.get(status, 0) + 1
            if int(row["degraded_count"]) > 0:
                degraded_entries += 1
            ood_total += int(row["ood_rejected_count"])
        return LineageSummary(
            total_entries=len(rows),
            degraded_entries=degraded_entries,
            ood_rejected_total=ood_total,
            by_contract_version=dict(sorted(by_contract.items())),
            by_status_code=dict(sorted(by_status.items())),
        )

    def export_atomic_json(
        self,
        target_path: str | Path,
        query_filter: LineageQueryFilter | None = None,
    ) -> AuditExportReceipt:
        destination = Path(target_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        entries = self.query_entries(query_filter)
        exported_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        document = {
            "exported_utc": exported_utc,
            "record_count": len(entries),
            "summary": self.summarize().to_dict(),
            "entries": [entry.to_dict() for entry in entries],
        }
        payload_bytes = json.dumps(document, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8")
        expected_sha256 = hashlib.sha256(payload_bytes).hexdigest()

        fd, temp_name = tempfile.mkstemp(
            prefix=".lineage_export_",
            suffix=".tmp",
            dir=str(destination.parent),
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, destination)
        except Exception:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
            raise

        verified_sha = hashlib.sha256(destination.read_bytes()).hexdigest()
        return AuditExportReceipt(
            export_path=str(destination),
            record_count=len(entries),
            export_sha256=verified_sha,
            exported_utc=exported_utc,
            atomic_verified=(verified_sha == expected_sha256),
        )
