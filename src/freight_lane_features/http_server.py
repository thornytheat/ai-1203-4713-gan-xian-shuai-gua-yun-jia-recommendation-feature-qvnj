from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from freight_lane_features.feature_lineage_log import LineageQueryFilter
from freight_lane_features.pipeline import FreightLanePipeline
from freight_lane_features.round_trip_pairing import (
    PairingQueryFilter,
    ReturnOrderAlreadyLocked,
    ReturnOrderCancelled,
    ReturnOrderNotFound,
    RoundTripError,
)

ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "服务健康检查与 SQLite WAL 状态"},
    {"method": "GET", "path": "/routes", "summary": "列出全部可用 API 路由"},
    {"method": "GET", "path": "/api/v1/contracts", "summary": "查询已注册双版本在线特征契约"},
    {"method": "GET", "path": "/api/v1/contracts/diff", "summary": "对比两个特征契约版本的演进与兼容性"},
    {"method": "POST", "path": "/api/v1/contracts/register", "summary": "注册或升级在线特征契约"},
    {"method": "POST", "path": "/api/v1/rank-carriers", "summary": "执行干线甩挂特征兼容迁移、兜底与报价精排（支持往返配对锁价上下文）"},
    {"method": "GET", "path": "/api/v1/lineage", "summary": "按线路/契约版本/降级状态查询血缘台账"},
    {"method": "POST", "path": "/api/v1/lineage/export", "summary": "原子导出 JSON 血缘审计快照"},
    {"method": "POST", "path": "/api/v1/round-trip/quote", "summary": "为去程单裁定并报出可锁定往返价（两程接驳+发车时限）"},
    {"method": "POST", "path": "/api/v1/round-trip/locks", "summary": "对指定返程单显式锁定往返价（并发互斥）"},
    {"method": "POST", "path": "/api/v1/round-trip/cancellations", "summary": "接收晚到的返程撤单记录"},
    {"method": "POST", "path": "/api/v1/round-trip/settlements", "summary": "按锁定价结算去程配对（返程撤单不改原价）"},
    {"method": "GET", "path": "/api/v1/round-trip/pairings", "summary": "查询往返实际配对台账与回执"},
    {"method": "GET", "path": "/api/v1/round-trip/return-orders", "summary": "查询返程单目录与撤单记录"},
    {"method": "POST", "path": "/api/v1/round-trip/return-orders", "summary": "登记返程单目录"},
)


def _first_present(mapping: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = mapping.get(key)
        if value is not None:
            return value
    return None


def extract_round_trip_context(body: dict[str, Any]) -> dict[str, Any]:
    """从 rank-carriers 请求体中宽容提取往返上下文（兼容常见字段别名）。"""
    nested = body.get("round_trip") if isinstance(body.get("round_trip"), dict) else {}
    return {
        "return_orders": _first_present(
            body, ("return_orders", "return_order_list", "return_cargo_orders", "returns")
        )
        or _first_present(nested, ("return_orders", "return_order_list", "return_cargo_orders", "returns")),
        "cancellations": _first_present(
            body, ("cancellations", "cancel_records", "cancellation_records", "return_cancellations")
        )
        or _first_present(
            nested, ("cancellations", "cancel_records", "cancellation_records", "return_cancellations")
        ),
        "as_of_utc": _first_present(body, ("as_of_utc", "as_of", "quote_time", "now"))
        or _first_present(nested, ("as_of_utc", "as_of", "quote_time", "now")),
        "round_trip": nested or None,
    }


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
        path = path.replace("/api/v1/round_trip/", "/api/v1/round-trip/")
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
            if path == "/api/v1/round-trip/pairings":
                rt_filter = PairingQueryFilter(
                    request_id=(query.get("request_id") or [None])[0],
                    return_order_id=(query.get("return_order_id") or [None])[0],
                    lock_id=(query.get("lock_id") or [None])[0],
                    lock_status=(query.get("lock_status") or [None])[0],
                    limit=int((query.get("limit") or ["100"])[0]),
                )
                self._send_json(
                    HTTPStatus.OK,
                    self.server.pipeline.query_round_trip_pairings(rt_filter),
                )
                return
            if path == "/api/v1/round-trip/return-orders":
                self._send_json(
                    HTTPStatus.OK,
                    self.server.pipeline.list_round_trip_returns(),
                )
                return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": "NOT_FOUND", "path": path},
            )
        except ReturnOrderNotFound as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "RESOURCE_NOT_FOUND", "detail": str(exc)})
        except (ReturnOrderAlreadyLocked, ReturnOrderCancelled) as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": "ROUND_TRIP_CONFLICT", "detail": str(exc)})
        except RoundTripError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "ROUND_TRIP_INVALID", "detail": str(exc)})
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "RESOURCE_NOT_FOUND", "detail": str(exc)})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "BAD_REQUEST", "detail": str(exc)})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        path = path.replace("/api/v1/round_trip/", "/api/v1/round-trip/")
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
                rt_context = extract_round_trip_context(body)
                result = self.server.pipeline.process_request_batch(
                    raw_requests=raw_requests,
                    online_snapshots=body.get("online_snapshots"),
                    historical_settlements=body.get("historical_settlements"),
                    rate_cards=body.get("rate_cards"),
                    timeout_carrier_ids=body.get("timeout_carrier_ids"),
                    record_lineage=bool(body.get("record_lineage", True)),
                    return_orders=rt_context["return_orders"],
                    cancellations=rt_context["cancellations"],
                    as_of_utc=rt_context["as_of_utc"],
                    round_trip=rt_context["round_trip"],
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
            if path == "/api/v1/round-trip/quote":
                result = self.server.pipeline.quote_round_trip_payload(body)
                self._send_json(HTTPStatus.OK, result)
                return
            if path == "/api/v1/round-trip/locks":
                result = self.server.pipeline.lock_round_trip_pairing(body)
                locked = bool(result["decision"].get("locked"))
                self._send_json(
                    HTTPStatus.CREATED if locked else HTTPStatus.UNPROCESSABLE_ENTITY,
                    result,
                )
                return
            if path == "/api/v1/round-trip/cancellations":
                result = self.server.pipeline.ingest_round_trip_cancellation(body)
                self._send_json(HTTPStatus.OK, result)
                return
            if path == "/api/v1/round-trip/settlements":
                result = self.server.pipeline.settle_round_trip_pairing(body)
                self._send_json(HTTPStatus.OK, result)
                return
            if path == "/api/v1/round-trip/return-orders":
                result = self.server.pipeline.register_round_trip_returns(body)
                self._send_json(HTTPStatus.CREATED, result)
                return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": "NOT_FOUND", "path": path},
            )
        except ReturnOrderNotFound as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "RESOURCE_NOT_FOUND", "detail": str(exc)})
        except (ReturnOrderAlreadyLocked, ReturnOrderCancelled) as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": "ROUND_TRIP_CONFLICT", "detail": str(exc)})
        except RoundTripError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "ROUND_TRIP_INVALID", "detail": str(exc)})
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
