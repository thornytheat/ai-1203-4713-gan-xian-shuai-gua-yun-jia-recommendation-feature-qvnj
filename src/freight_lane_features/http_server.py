from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from freight_lane_features.feature_lineage_log import LineageQueryFilter
from freight_lane_features.pipeline import FreightLanePipeline

ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "服务健康检查与 SQLite WAL 状态"},
    {"method": "GET", "path": "/routes", "summary": "列出全部可用 API 路由"},
    {"method": "GET", "path": "/api/v1/contracts", "summary": "查询已注册双版本在线特征契约"},
    {"method": "GET", "path": "/api/v1/contracts/diff", "summary": "对比两个特征契约版本的演进与兼容性"},
    {"method": "POST", "path": "/api/v1/contracts/register", "summary": "注册或升级在线特征契约"},
    {"method": "POST", "path": "/api/v1/rank-carriers", "summary": "执行干线甩挂特征兼容迁移、兜底与报价精排"},
    {"method": "GET", "path": "/api/v1/lineage", "summary": "按线路/契约版本/降级状态查询血缘台账"},
    {"method": "POST", "path": "/api/v1/lineage/export", "summary": "原子导出 JSON 血缘审计快照"},
)


class FreightLaneHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        pipeline: FreightLanePipeline,
    ) -> None:
        self.pipeline = pipeline
        super().__init__(server_address, FreightLaneRequestHandler)


class FreightLaneRequestHandler(BaseHTTPRequestHandler):
    server: FreightLaneHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length_header = self.headers.get("Content-Length", "0")
        try:
            content_length = int(length_header)
        except ValueError as exc:
            raise ValueError("invalid Content-Length header") from exc
        if content_length <= 0:
            return {}
        if content_length > 5 * 1024 * 1024:
            raise ValueError("request body exceeds 5MB limit")
        raw_bytes = self.rfile.read(content_length)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"malformed JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        try:
            if path == "/healthz":
                self._send_json(HTTPStatus.OK, self.server.pipeline.health_status())
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": list(ROUTE_CATALOG)})
                return
            if path == "/api/v1/contracts":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "active_version": self.server.pipeline.registry.get_active_contract().version,
                        "contracts": self.server.pipeline.list_contracts(),
                    },
                )
                return
            if path == "/api/v1/contracts/diff":
                source_ver = (query.get("source") or ["v1"])[0]
                target_ver = (query.get("target") or ["v2"])[0]
                diff = self.server.pipeline.diff_contracts(source_ver, target_ver)
                self._send_json(HTTPStatus.OK, diff.to_dict())
                return
            if path == "/api/v1/lineage":
                lane_code = (query.get("lane_code") or [None])[0]
                contract_ver = (query.get("contract_version") or [None])[0]
                utc_bucket = (query.get("utc_bucket") or [None])[0]
                only_degraded = ((query.get("only_degraded") or ["false"])[0]).lower() in {
                    "1",
                    "true",
                    "yes",
                }
                limit_raw = (query.get("limit") or ["100"])[0]
                limit = int(limit_raw)
                query_filter = LineageQueryFilter(
                    lane_code=lane_code,
                    contract_version=contract_ver,
                    utc_bucket=utc_bucket,
                    only_degraded=only_degraded,
                    limit=limit,
                )
                self._send_json(HTTPStatus.OK, self.server.pipeline.query_lineage(query_filter))
                return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": "NOT_FOUND", "path": path},
            )
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "RESOURCE_NOT_FOUND", "detail": str(exc)})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "BAD_REQUEST", "detail": str(exc)})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        try:
            body = self._read_json_body()
            if path == "/api/v1/contracts/register":
                contract_body = body.get("contract") if "contract" in body else body
                activate = bool(body.get("activate", False))
                receipt = self.server.pipeline.register_contract_payload(
                    contract_body,
                    activate=activate,
                )
                self._send_json(HTTPStatus.CREATED, receipt.to_dict())
                return
            if path == "/api/v1/rank-carriers":
                raw_requests = body.get("requests")
                if raw_requests is None and "request" in body:
                    raw_requests = [body["request"]]
                if not isinstance(raw_requests, list):
                    raise ValueError("body must include 'requests' list or 'request' object")
                result = self.server.pipeline.process_request_batch(
                    raw_requests=raw_requests,
                    online_snapshots=body.get("online_snapshots"),
                    historical_settlements=body.get("historical_settlements"),
                    rate_cards=body.get("rate_cards"),
                    timeout_carrier_ids=body.get("timeout_carrier_ids"),
                    record_lineage=bool(body.get("record_lineage", True)),
                )
                self._send_json(HTTPStatus.OK, result)
                return
            if path == "/api/v1/lineage/export":
                filename = str(body.get("filename") or "lineage_audit_snapshot.json").strip()
                safe_name = Path(filename).name or "lineage_audit_snapshot.json"
                output_path = self.server.pipeline.settings.data_dir / "exports" / safe_name
                receipt = self.server.pipeline.export_lineage(output_path)
                self._send_json(HTTPStatus.OK, receipt.to_dict())
                return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": "NOT_FOUND", "path": path},
            )
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "RESOURCE_NOT_FOUND", "detail": str(exc)})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "BAD_REQUEST", "detail": str(exc)})


def create_http_server(
    pipeline: FreightLanePipeline,
    host: str | None = None,
    port: int | None = None,
) -> FreightLaneHTTPServer:
    bind_host = host or pipeline.settings.host
    bind_port = pipeline.settings.port if port is None else int(port)
    return FreightLaneHTTPServer((bind_host, bind_port), pipeline)
