from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from freight_lane_features.feature_lineage_log import LineageQueryFilter
from freight_lane_features.http_server import create_http_server
from freight_lane_features.pipeline import FreightLanePipeline
from freight_lane_features.round_trip_pairing import PairingQueryFilter
from freight_lane_features.settings import load_json_file, load_runtime_settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="freight-lane-features",
        description="干线甩挂运价推荐特征版本兼容与兜底服务 CLI",
    )
    parser.add_argument("--data-dir", default=None, help="SQLite 与导出数据目录")
    parser.add_argument("--contract-config", default=None, help="特征契约配置 JSON 路径")
    parser.add_argument("--runtime-config", default=None, help="精排运行时配置 JSON 路径")

    subparsers = parser.add_subparsers(dest="command", required=True)

    serve_cmd = subparsers.add_parser("serve", help="启动纯标准库 HTTP API 服务")
    serve_cmd.add_argument("--host", default=None, help="监听主机地址")
    serve_cmd.add_argument("--port", type=int, default=None, help="监听端口")

    rank_cmd = subparsers.add_parser("rank", help="对车货匹配请求 JSON 执行特征兼容与运力报价排序")
    rank_cmd.add_argument("--requests", required=True, help="车货匹配请求 JSON 文件路径")
    rank_cmd.add_argument("--snapshots", default=None, help="可选在线快照与历史结算 JSON 路径")
    rank_cmd.add_argument("--rate-cards", default=None, help="可选线路运价卡 JSON 路径")
    rank_cmd.add_argument("--timeout-carriers", default="", help="模拟上游超时的车队 ID 逗号列表")
    rank_cmd.add_argument("--return-orders", default=None, help="可选返程单 JSON 文件（数组或含 return_orders）")
    rank_cmd.add_argument("--cancellations", default=None, help="可选返程撤单记录 JSON 文件（数组或含 cancellations）")
    rank_cmd.add_argument("--as-of", default=None, help="报价裁定时刻（ISO-8601 带时区，默认当前 UTC）")
    rank_cmd.add_argument("--export-lineage", default=None, help="可选血缘审计原子 JSON 导出路径")
    rank_cmd.add_argument("--export-pairings", default=None, help="可选往返配对台账原子 JSON 导出路径")

    diff_cmd = subparsers.add_parser("contract-diff", help="对比两个在线特征契约版本的演进差异")
    diff_cmd.add_argument("--source", default="v1", help="源契约版本")
    diff_cmd.add_argument("--target", default="v2", help="目标契约版本")

    lineage_cmd = subparsers.add_parser("inspect-lineage", help="查询或导出 SQLite WAL 血缘审计台账")
    lineage_cmd.add_argument("--lane-code", default=None, help="按线路编码过滤")
    lineage_cmd.add_argument("--contract-version", default=None, help="按契约版本过滤")
    lineage_cmd.add_argument("--only-degraded", action="store_true", help="仅查看发生降级的记录")
    lineage_cmd.add_argument("--limit", type=int, default=50, help="最大返回条数")
    lineage_cmd.add_argument("--export", default=None, help="原子导出 JSON 快照到指定路径")

    rt_quote_cmd = subparsers.add_parser(
        "rt-quote", help="为去程单裁定并报出可锁定的往返价（两程接驳+发车时限）"
    )
    rt_quote_cmd.add_argument("--payload", default=None, help="往返报价载荷 JSON 文件（含 request/return_orders/cancellations/as_of_utc）")
    rt_quote_cmd.add_argument("--request", default=None, help="去程单 JSON 文件路径（无 --payload 时使用）")
    rt_quote_cmd.add_argument("--return-orders", default=None, help="返程单 JSON 文件路径")
    rt_quote_cmd.add_argument("--cancellations", default=None, help="撤单记录 JSON 文件路径")
    rt_quote_cmd.add_argument("--as-of", default=None, help="报价裁定时刻（ISO-8601 带时区）")
    rt_quote_cmd.add_argument("--export-pairings", default=None, help="可选往返配对台账原子 JSON 导出路径")

    rt_cancel_cmd = subparsers.add_parser("rt-cancel", help="接收返程单晚到撤单记录")
    rt_cancel_cmd.add_argument("--return-order-id", required=True, help="返程单 ID")
    rt_cancel_cmd.add_argument("--cancelled-at", default=None, help="撤单事件时间（ISO-8601）")
    rt_cancel_cmd.add_argument("--received-at", default=None, help="台账接收时间（ISO-8601）")
    rt_cancel_cmd.add_argument("--reason", default="", help="撤单原因")

    rt_query_cmd = subparsers.add_parser("rt-pairings", help="查询往返实际配对台账/回执")
    rt_query_cmd.add_argument("--request-id", default=None, help="按去程请求 ID 过滤")
    rt_query_cmd.add_argument("--return-order-id", default=None, help="按返程单 ID 过滤")
    rt_query_cmd.add_argument("--lock-id", default=None, help="按配对锁/回执 ID 过滤")
    rt_query_cmd.add_argument("--limit", type=int, default=100, help="最大返回条数")
    rt_query_cmd.add_argument("--export", default=None, help="原子导出配对台账 JSON 到指定路径")

    return parser


def _load_requests_payload(path: Path) -> list[dict]:
    raw = load_json_file(path)
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("requests"), list):
        return raw["requests"]
    raise ValueError(f"requests file must contain a JSON array or 'requests' list: {path}")


def _load_list_or_bundle(path: str | None, bundle_key: str) -> list[dict] | None:
    if not path:
        return None
    raw = load_json_file(Path(path))
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get(bundle_key), list):
        return raw[bundle_key]
    raise ValueError(f"{path} must contain a JSON array or a '{bundle_key}' list")


def run_cli(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    settings = load_runtime_settings(
        data_dir=args.data_dir,
        contract_config_path=args.contract_config,
        runtime_config_path=args.runtime_config,
        host=getattr(args, "host", None),
        port=getattr(args, "port", None),
    )
    pipeline = FreightLanePipeline(settings)

    if args.command == "serve":
        server = create_http_server(pipeline, host=settings.host, port=settings.port)
        banner = {
            "event": "server_started",
            "host": settings.host,
            "port": settings.port,
            "active_contract": pipeline.registry.get_active_contract().version,
            "config_hash": pipeline.migrator.config_hash,
        }
        print(json.dumps(banner, ensure_ascii=False), flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    if args.command == "rank":
        requests_list = _load_requests_payload(Path(args.requests))
        online_snapshots = None
        historical_settlements = None
        if args.snapshots:
            bundle = load_json_file(Path(args.snapshots))
            online_snapshots = bundle.get("online_snapshots")
            historical_settlements = bundle.get("historical_settlements")
        rate_cards = load_json_file(Path(args.rate_cards)) if args.rate_cards else None
        timeout_ids = [item.strip() for item in args.timeout_carriers.split(",") if item.strip()]
        return_orders = _load_list_or_bundle(args.return_orders, "return_orders")
        cancellations = _load_list_or_bundle(args.cancellations, "cancellations")

        output = pipeline.process_request_batch(
            raw_requests=requests_list,
            online_snapshots=online_snapshots,
            historical_settlements=historical_settlements,
            rate_cards=rate_cards,
            timeout_carrier_ids=timeout_ids,
            record_lineage=True,
            return_orders=return_orders,
            cancellations=cancellations,
            as_of_utc=args.as_of,
        )
        if args.export_lineage:
            receipt = pipeline.export_lineage(Path(args.export_lineage))
            output["lineage_export"] = receipt.to_dict()
        if args.export_pairings:
            output["pairing_export"] = pipeline.round_trip.export_pairings(
                Path(args.export_pairings)
            )
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "contract-diff":
        diff = pipeline.diff_contracts(args.source, args.target)
        view = pipeline.registry.build_migration_view(args.source, args.target)
        payload = {
            "diff": diff.to_dict(),
            "migration_view": view.to_dict(),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "inspect-lineage":
        query_filter = LineageQueryFilter(
            lane_code=args.lane_code,
            contract_version=args.contract_version,
            only_degraded=args.only_degraded,
            limit=args.limit,
        )
        result = pipeline.query_lineage(query_filter)
        if args.export:
            receipt = pipeline.export_lineage(Path(args.export), query_filter=query_filter)
            result["export_receipt"] = receipt.to_dict()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "rt-quote":
        if args.payload:
            payload = load_json_file(Path(args.payload))
            if not isinstance(payload, dict):
                raise ValueError("rt-quote payload must be a JSON object")
            if args.as_of:
                payload["as_of_utc"] = args.as_of
        else:
            if not args.request:
                parser.error("rt-quote requires --payload or --request")
            request_payload = load_json_file(Path(args.request))
            payload = {
                "request": request_payload,
                "return_orders": _load_list_or_bundle(args.return_orders, "return_orders"),
                "cancellations": _load_list_or_bundle(args.cancellations, "cancellations") or [],
                "as_of_utc": args.as_of,
            }
        result = pipeline.quote_round_trip_payload(payload)
        if args.export_pairings:
            result["pairing_export"] = pipeline.round_trip.export_pairings(
                Path(args.export_pairings)
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "rt-cancel":
        record = {
            "return_order_id": args.return_order_id,
            "cancelled_utc": args.cancelled_at,
            "received_utc": args.received_at,
            "reason": args.reason,
        }
        result = pipeline.ingest_round_trip_cancellation({"cancellations": [record]})
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "rt-pairings":
        query_filter = PairingQueryFilter(
            request_id=args.request_id,
            return_order_id=args.return_order_id,
            lock_id=args.lock_id,
            limit=args.limit,
        )
        result = pipeline.query_round_trip_pairings(query_filter)
        if args.export:
            result["pairing_export"] = pipeline.round_trip.export_pairings(Path(args.export), query_filter)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    parser.error(f"unknown command: {args.command}")
    return 2


def main() -> None:
    sys.exit(run_cli())


if __name__ == "__main__":
    main()
