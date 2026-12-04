from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from farm_machinery_rerank import FarmMachineryDispatchPipeline, load_runtime_settings
from farm_machinery_rerank.cli import main as cli_main
from farm_machinery_rerank.server import create_http_server


class TestHttpAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp_dir.name)
        self.project_root = Path(__file__).resolve().parents[1]
        settings = load_runtime_settings(
            policy_path=self.project_root / "configs" / "dispatch_policy.json",
            catalog_path=self.project_root / "configs" / "machinery_catalog.json",
            db_path=self.tmp_path / "http_ledger.sqlite3",
            history_csv_path=self.project_root / "sample_data" / "machinery_crews_history.csv",
            export_dir=self.tmp_path / "exports",
        )
        self.pipeline = FarmMachineryDispatchPipeline(settings=settings)
        self.server = create_http_server(host="127.0.0.1", port=0, pipeline=self.pipeline)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3.0)
        self._tmp_dir.cleanup()

    def _request_json(
        self,
        method: str,
        path: str,
        body: dict[str, object] | None = None,
    ) -> tuple[int, dict[str, object]]:
        url = f"http://127.0.0.1:{self.port}{path}"
        raw_data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if raw_data is not None else {}
        req = urllib.request.Request(url, data=raw_data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_http_healthz_and_routes_endpoints(self) -> None:
        status_h, health = self._request_json("GET", "/healthz")
        self.assertEqual(status_h, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["sqlite_journal_mode"], "wal")

        status_r, routes = self._request_json("GET", "/routes")
        self.assertEqual(status_r, 200)
        route_paths = {item["path"] for item in routes["routes"]}
        self.assertIn("/api/v1/dispatch/rank", route_paths)
        self.assertIn("/api/v1/policy/update", route_paths)

    def test_http_rank_policy_update_ledger_and_export_flow(self) -> None:
        payload = json.loads(
            (self.project_root / "sample_data" / "wheat_harvest_requests.json").read_text(encoding="utf-8")
        )
        status_rank, rank_resp = self._request_json("POST", "/api/v1/dispatch/rank", payload)
        self.assertEqual(status_rank, 200)
        self.assertEqual(rank_resp["status_code"], "OK")
        run_id = rank_resp["ledger_entry"]["run_id"]

        status_upd, upd_resp = self._request_json(
            "POST",
            "/api/v1/policy/update",
            {"window_version": "wheat-maturation-2026-w25", "temperature_override": 2.1},
        )
        self.assertEqual(status_upd, 200)
        self.assertEqual(upd_resp["policy_version"]["window_version"], "wheat-maturation-2026-w25")

        status_exp, exp_resp = self._request_json(
            "POST",
            "/api/v1/dispatch/export",
            {"run_id": run_id, "file_name": "api_export.json"},
        )
        self.assertEqual(status_exp, 200)
        self.assertTrue(Path(str(exp_resp["export_path"])).is_file())

        status_led, led_resp = self._request_json("GET", "/api/v1/dispatch/ledger?limit=5")
        self.assertEqual(status_led, 200)
        self.assertEqual(led_resp["total_runs"], 1)

    def test_http_returns_404_for_unknown_route(self) -> None:
        status_code, body = self._request_json("GET", "/api/v1/not-exist")
        self.assertEqual(status_code, 404)
        self.assertEqual(body["error"], "route_not_found")

    def test_http_barrier_notice_idempotent_and_reinstate_flow(self) -> None:
        routes_status, routes = self._request_json("GET", "/routes")
        self.assertEqual(routes_status, 200)
        route_paths = {item["path"] for item in routes["routes"]}
        self.assertIn("/api/v1/barrier/notice", route_paths)
        self.assertIn("/api/v1/barrier/reinstate", route_paths)

        notice_body = {
            "notification_id": "HTTP-NOTICE-1",
            "crew_id": "CREW-DR-202",
            "reason": "HTTP 人工禁入",
            "effective_at": "2026-06-05T06:00:00+08:00",
        }
        status_first, first = self._request_json("POST", "/api/v1/barrier/notice", notice_body)
        status_retry, retry = self._request_json("POST", "/api/v1/barrier/notice", notice_body)
        self.assertEqual(status_first, 200)
        self.assertEqual(status_retry, 200)
        self.assertFalse(first["duplicated"])
        self.assertTrue(retry["duplicated"])

        # 旧解封不恢复资格
        stale_status, stale = self._request_json(
            "POST",
            "/api/v1/barrier/reinstate",
            {
                "reinstatement_id": "HTTP-REINSTATE-OLD",
                "crew_id": "CREW-DR-202",
                "effective_at": "2026-06-04T06:00:00+08:00",
            },
        )
        self.assertEqual(stale_status, 200)
        self.assertFalse(stale["restored_eligibility"])

    def test_http_barrier_notice_requires_crew_id(self) -> None:
        status_code, body = self._request_json(
            "POST",
            "/api/v1/barrier/notice",
            {"notification_id": "HTTP-BAD-1"},
        )
        self.assertEqual(status_code, 400)
        self.assertEqual(body["error"], "validation_error")

    def test_cli_rank_normal_and_dirty_data_commands(self) -> None:
        cli_db = self.tmp_path / "cli_ledger.sqlite3"
        export_json = self.tmp_path / "cli_export.json"
        buf_normal = io.StringIO()
        with redirect_stdout(buf_normal):
            exit_code = cli_main(
                [
                    "--db",
                    str(cli_db),
                    "rank",
                    "--input",
                    str(self.project_root / "sample_data" / "wheat_harvest_requests.json"),
                    "--quota",
                    str(self.project_root / "sample_data" / "county_township_quotas.json"),
                    "--export-json",
                    str(export_json),
                ]
            )
        self.assertEqual(exit_code, 0)
        parsed_normal = json.loads(buf_normal.getvalue())
        self.assertEqual(parsed_normal["status_code"], "OK")
        self.assertTrue(export_json.is_file())

        buf_dirty = io.StringIO()
        with redirect_stdout(buf_dirty):
            dirty_code = cli_main(
                [
                    "--db",
                    str(cli_db),
                    "rank",
                    "--input",
                    str(self.project_root / "sample_data" / "dirty_dispatch_batch.json"),
                ]
            )
        self.assertEqual(dirty_code, 0)
        parsed_dirty = json.loads(buf_dirty.getvalue())
        self.assertEqual(parsed_dirty["intake"]["quarantined_count"], 3)
        self.assertEqual(parsed_dirty["ood_rejected_order_ids"], ["DIRTY-004-OOD"])

    def test_cli_ingest_and_update_policy_commands(self) -> None:
        cli_db = self.tmp_path / "cli_policy.sqlite3"
        buf_ingest = io.StringIO()
        with redirect_stdout(buf_ingest):
            code_1 = cli_main(
                [
                    "--db",
                    str(cli_db),
                    "ingest",
                    "--input",
                    str(self.project_root / "sample_data" / "dirty_dispatch_batch.json"),
                ]
            )
        self.assertEqual(code_1, 0)
        self.assertEqual(json.loads(buf_ingest.getvalue())["summary"]["quarantined_count"], 3)

        buf_pol = io.StringIO()
        with redirect_stdout(buf_pol):
            code_2 = cli_main(
                [
                    "--db",
                    str(cli_db),
                    "update-policy",
                    "--window-version",
                    "wheat-maturation-2026-w26",
                    "--temperature",
                    "2.2",
                ]
            )
        self.assertEqual(code_2, 0)
        self.assertEqual(
            json.loads(buf_pol.getvalue())["policy_version"]["window_version"],
            "wheat-maturation-2026-w26",
        )


if __name__ == "__main__":
    unittest.main()
