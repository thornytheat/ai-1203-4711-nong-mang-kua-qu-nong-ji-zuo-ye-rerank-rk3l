from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from farm_machinery_rerank.pipeline import FarmMachineryDispatchPipeline

ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "服务健康检查与 SQLite WAL 状态"},
    {"method": "GET", "path": "/routes", "summary": "列出全部可用 HTTP API 路由"},
    {"method": "POST", "path": "/api/v1/intake", "summary": "农机作业候选单接入、半开窗校验与脏单隔离"},
    {"method": "POST", "path": "/api/v1/dispatch/rank", "summary": "执行全链路精排、机型多样性重排、配额守恒与台账落库"},
    {"method": "POST", "path": "/api/v1/dispatch/calibrate", "summary": "按历史窗口重新拟合爽约校准温度并写入版本表"},
    {"method": "POST", "path": "/api/v1/policy/update", "summary": "更新成熟窗/校准/策略版本并触发下游缓存失效"},
    {"method": "POST", "path": "/api/v1/barrier/notice", "summary": "登记高危爽约禁入通知（notification_id 幂等）"},
    {"method": "POST", "path": "/api/v1/barrier/reinstate", "summary": "登记解封记录并按生效时间裁决是否恢复资格"},
    {"method": "GET", "path": "/api/v1/dispatch/ledger", "summary": "查询 SQLite WAL 派单台账与激活版本状态"},
    {"method": "POST", "path": "/api/v1/dispatch/export", "summary": "原子导出指定派单批次 JSON 快照"},
)


class DispatchHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        pipeline: FarmMachineryDispatchPipeline,
    ) -> None:
        self.pipeline = pipeline
        super().__init__(server_address, DispatchRequestHandler)


class DispatchRequestHandler(BaseHTTPRequestHandler):
    server: DispatchHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        if not raw_length:
            return {}
        content_length = int(raw_length)
        if content_length <= 0:
            return {}
        raw_bytes = self.rfile.read(content_length)
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON request body must be an object")
        return parsed

    def do_GET(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        query = parse_qs(parsed_url.query)
        pipeline = self.server.pipeline

        if path == "/healthz":
            active = pipeline.ledger.get_active_policy()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "farm_machinery_rerank",
                    "sqlite_journal_mode": pipeline.ledger.journal_mode,
                    "window_version": pipeline.settings.window_version,
                    "calibration_hash": pipeline.calibration_artifacts.parameter_hash,
                    "active_policy_id": active.version_id if active else None,
                },
            )
            return

        if path == "/routes":
            self._send_json(
                HTTPStatus.OK,
                {"service": "farm_machinery_rerank", "routes": list(ROUTE_CATALOG)},
            )
            return

        if path == "/api/v1/dispatch/ledger":
            raw_limit = query.get("limit", ["20"])[0]
            try:
                limit = max(1, min(100, int(raw_limit)))
            except ValueError:
                limit = 20
            summary = pipeline.ledger.list_runs(limit=limit)
            self._send_json(HTTPStatus.OK, summary.to_dict())
            return

        self._send_json(
            HTTPStatus.NOT_FOUND,
            {"error": "route_not_found", "path": path},
        )

    def do_POST(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        pipeline = self.server.pipeline

        try:
            payload = self._read_json_body()
        except (json.JSONDecodeError, ValueError) as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "invalid_json_body", "detail": str(exc)},
            )
            return

        try:
            if path == "/api/v1/intake":
                result = pipeline.intake_only(payload)
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/v1/dispatch/rank":
                persist = bool(payload.get("persist", True))
                result = pipeline.run_dispatch(payload=payload, persist=persist)
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/v1/dispatch/calibrate":
                cal_ver = payload.get("calibration_version")
                temp_override = payload.get("temperature_override")
                result = pipeline.recalibrate(
                    calibration_version=str(cal_ver) if cal_ver else None,
                    temperature_override=(
                        float(temp_override) if temp_override is not None else None
                    ),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/v1/policy/update":
                result = pipeline.update_policy_state(
                    window_version=payload.get("window_version"),
                    calibration_version=payload.get("calibration_version"),
                    temperature_override=(
                        float(payload["temperature_override"])
                        if payload.get("temperature_override") is not None
                        else None
                    ),
                    diversity_lambda=(
                        float(payload["diversity_lambda"])
                        if payload.get("diversity_lambda") is not None
                        else None
                    ),
                    total_machine_slots=(
                        int(payload["total_machine_slots"])
                        if payload.get("total_machine_slots") is not None
                        else None
                    ),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/v1/barrier/notice":
                result = pipeline.submit_barrier_notice(payload)
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/v1/barrier/reinstate":
                result = pipeline.submit_reinstatement(payload)
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/v1/dispatch/export":
                if "run_id" not in payload:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "missing_run_id", "detail": "run_id is required"},
                    )
                    return
                run_id = int(payload["run_id"])
                file_name = str(payload.get("file_name") or f"dispatch_run_{run_id}.json")
                safe_name = Path(file_name).name
                export_path = pipeline.settings.export_dir / safe_name
                receipt = pipeline.ledger.export_run_atomic_json(
                    run_id=run_id,
                    output_path=export_path,
                )
                self._send_json(HTTPStatus.OK, receipt.to_dict())
                return
        except KeyError as exc:
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": "resource_not_found", "detail": str(exc)},
            )
            return
        except ValueError as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "validation_error", "detail": str(exc)},
            )
            return

        self._send_json(
            HTTPStatus.NOT_FOUND,
            {"error": "route_not_found", "path": path},
        )


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    pipeline: FarmMachineryDispatchPipeline | None = None,
) -> DispatchHTTPServer:
    active_pipeline = pipeline or FarmMachineryDispatchPipeline()
    return DispatchHTTPServer((host, port), active_pipeline)
