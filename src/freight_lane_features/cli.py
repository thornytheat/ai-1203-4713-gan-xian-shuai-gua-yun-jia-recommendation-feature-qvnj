from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from freight_lane_features.feature_lineage_log import LineageQueryFilter
from freight_lane_features.http_server import create_http_server
from freight_lane_features.pipeline import FreightLanePipeline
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
    rank_cmd.add_argument("--export-lineage", default=None, help="可选血缘审计原子 JSON 导出路径")

    diff_cmd = subparsers.add_parser("contract-diff", help="对比两个在线特征契约版本的演进差异")
    diff_cmd.add_argument("--source", default="v1", help="源契约版本")
    diff_cmd.add_argument("--target", default="v2", help="目标契约版本")

    lineage_cmd = subparsers.add_parser("inspect-lineage", help="查询或导出 SQLite WAL 血缘审计台账")
    lineage_cmd.add_argument("--lane-code", default=None, help="按线路编码过滤")
    lineage_cmd.add_argument("--contract-version", default=None, help="按契约版本过滤")
    lineage_cmd.add_argument("--only-degraded", action="store_true", help="仅查看发生降级的记录")
    lineage_cmd.add_argument("--limit", type=int, default=50, help="最大返回条数")
    lineage_cmd.add_argument("--export", default=None, help="原子导出 JSON 快照到指定路径")

    return parser


def _load_requests_payload(path: Path) -> list[dict]:
    raw = load_json_file(path)
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("requests"), list):
        return raw["requests"]
    raise ValueError(f"requests file must contain a JSON array or 'requests' list: {path}")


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

        output = pipeline.process_request_batch(
            raw_requests=requests_list,
            online_snapshots=online_snapshots,
            historical_settlements=historical_settlements,
            rate_cards=rate_cards,
            timeout_carrier_ids=timeout_ids,
            record_lineage=True,
        )
        if args.export_lineage:
            receipt = pipeline.export_lineage(Path(args.export_lineage))
            output["lineage_export"] = receipt.to_dict()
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

    parser.error(f"unknown command: {args.command}")
    return 2


def main() -> None:
    sys.exit(run_cli())


if __name__ == "__main__":
    main()
