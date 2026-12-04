from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from farm_machinery_rerank.config_loader import load_runtime_settings
from farm_machinery_rerank.pipeline import FarmMachineryDispatchPipeline
from farm_machinery_rerank.server import create_http_server


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="farm-machinery-rerank",
        description="县域农忙跨区农机作业精排重排与配额守恒调度工具",
    )
    parser.add_argument("--policy", help="调度策略配置 JSON 路径")
    parser.add_argument("--catalog", help="机型与乡镇目录 JSON 路径")
    parser.add_argument("--db", help="SQLite WAL 台账文件路径")
    parser.add_argument("--history", help="历史农机履约 CSV 文件路径")
    parser.add_argument("--export-dir", help="原子 JSON 导出目录")

    subparsers = parser.add_subparsers(dest="command", required=True)

    ingest_cmd = subparsers.add_parser("ingest", help="校验候选派单并输出脏单隔离报告")
    ingest_cmd.add_argument("--input", required=True, help="候选派单 JSON 路径")

    rank_cmd = subparsers.add_parser("rank", help="运行全链路精排重排、配额守恒并写入台账")
    rank_cmd.add_argument("--input", required=True, help="候选派单 JSON 路径")
    rank_cmd.add_argument("--quota", help="县域乡镇配额 JSON 路径")
    rank_cmd.add_argument("--no-persist", action="store_true", help="跳过 SQLite 持久化")
    rank_cmd.add_argument("--export-json", help="顺便原子导出本次快照至指定 JSON 路径")

    cal_cmd = subparsers.add_parser("calibrate", help="按历史数据拟合爽约校准温度")
    cal_cmd.add_argument("--calibration-version", help="新的校准版本号")
    cal_cmd.add_argument("--temperature", type=float, help="可选手工温度覆盖值")

    policy_cmd = subparsers.add_parser("update-policy", help="更新成熟窗或策略参数并持久化版本")
    policy_cmd.add_argument("--window-version", help="新的成熟窗版本号")
    policy_cmd.add_argument("--calibration-version", help="新的校准版本号")
    policy_cmd.add_argument("--temperature", type=float, help="覆盖校准温度")
    policy_cmd.add_argument("--diversity-lambda", type=float, help="覆盖多样性重排权重")
    policy_cmd.add_argument("--total-slots", type=int, help="覆盖县域总台次预算")

    barrier_cmd = subparsers.add_parser("barrier", help="登记高危爽约禁入通知（幂等）")
    barrier_cmd.add_argument("--notification-id", required=True, help="禁入通知唯一编号")
    barrier_cmd.add_argument("--crew-id", required=True, help="被禁入机队编号")
    barrier_cmd.add_argument("--reason", help="禁入原因")
    barrier_cmd.add_argument("--effective-at", help="禁人生效时间（ISO-8601，默认当前 UTC）")
    barrier_cmd.add_argument("--source-order-id", help="触发禁入的来源派单号")

    reinstate_cmd = subparsers.add_parser("reinstate", help="登记解封记录并裁决资格恢复")
    reinstate_cmd.add_argument("--reinstatement-id", required=True, help="解封记录唯一编号")
    reinstate_cmd.add_argument("--crew-id", required=True, help="被解封机队编号")
    reinstate_cmd.add_argument("--reason", help="解封原因")
    reinstate_cmd.add_argument("--effective-at", help="解封生效时间（ISO-8601，默认当前 UTC）")

    export_cmd = subparsers.add_parser("export", help="原子导出指定台账批次快照")
    export_cmd.add_argument("--run-id", type=int, required=True, help="台账运行编号")
    export_cmd.add_argument("--output", required=True, help="输出 JSON 文件路径")

    ledger_cmd = subparsers.add_parser("ledger", help="查看最近派单台账记录")
    ledger_cmd.add_argument("--limit", type=int, default=10, help="返回条数上限")

    serve_cmd = subparsers.add_parser("serve", help="启动纯标准库 HTTP API 服务")
    serve_cmd.add_argument("--host", default="127.0.0.1", help="监听地址")
    serve_cmd.add_argument("--port", type=int, default=8000, help="监听端口")

    return parser


def build_pipeline_from_args(args: argparse.Namespace) -> FarmMachineryDispatchPipeline:
    settings = load_runtime_settings(
        policy_path=args.policy,
        catalog_path=args.catalog,
        db_path=args.db,
        history_csv_path=args.history,
        export_dir=args.export_dir,
    )
    return FarmMachineryDispatchPipeline(settings=settings)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_argument_parser()
    args = parser.parse_args(argv)
    pipeline = build_pipeline_from_args(args)

    if args.command == "ingest":
        payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
        output = pipeline.intake_only(payload)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "rank":
        persist = not bool(args.no_persist)
        result = pipeline.run_dispatch_file(
            input_path=args.input,
            quota_path=args.quota,
            persist=persist,
        )
        if args.export_json and persist and "ledger_entry" in result:
            run_id = int(result["ledger_entry"]["run_id"])
            receipt = pipeline.ledger.export_run_atomic_json(
                run_id=run_id,
                output_path=args.export_json,
            )
            result["export_receipt"] = receipt.to_dict()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "calibrate":
        result = pipeline.recalibrate(
            calibration_version=args.calibration_version,
            temperature_override=args.temperature,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "update-policy":
        result = pipeline.update_policy_state(
            window_version=args.window_version,
            calibration_version=args.calibration_version,
            temperature_override=args.temperature,
            diversity_lambda=args.diversity_lambda,
            total_machine_slots=args.total_slots,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "barrier":
        result = pipeline.submit_barrier_notice(
            {
                "notification_id": args.notification_id,
                "crew_id": args.crew_id,
                "reason": args.reason,
                "effective_at": args.effective_at,
                "source_order_id": args.source_order_id,
            }
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "reinstate":
        result = pipeline.submit_reinstatement(
            {
                "reinstatement_id": args.reinstatement_id,
                "crew_id": args.crew_id,
                "reason": args.reason,
                "effective_at": args.effective_at,
            }
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "export":
        receipt = pipeline.ledger.export_run_atomic_json(
            run_id=args.run_id,
            output_path=args.output,
        )
        print(json.dumps(receipt.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "ledger":
        summary = pipeline.ledger.list_runs(limit=args.limit)
        print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "serve":
        server = create_http_server(host=args.host, port=args.port, pipeline=pipeline)
        try:
            print(
                json.dumps(
                    {
                        "event": "server_started",
                        "host": args.host,
                        "port": args.port,
                        "window_version": pipeline.settings.window_version,
                        "calibration_hash": pipeline.calibration_artifacts.parameter_hash,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
