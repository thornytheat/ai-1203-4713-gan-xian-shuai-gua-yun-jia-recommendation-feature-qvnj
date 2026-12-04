from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from urllib.request import Request, urlopen

from freight_lane_features import FreightLanePipeline, load_runtime_settings
from freight_lane_features.cli import run_cli
from freight_lane_features.http_server import create_http_server

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


class TestE2EWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.settings = load_runtime_settings(data_dir=Path(self.tmp_dir.name) / "data")
        self.pipeline = FreightLanePipeline(self.settings)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_e2e_normal_sample_batch_with_v1_v2_and_stale_fallback(self) -> None:
        raw_requests = json.loads(
            (SAMPLE_DIR / "lane_requests_normal.json").read_text(encoding="utf-8")
        )
        result = self.pipeline.process_request_batch(raw_requests)
        self.assertEqual(result["valid_count"], 4)
        self.assertEqual(result["quarantined_count"], 0)
        buckets = result["batch_summary"]["bucket_counts"]
        self.assertEqual(buckets, {"2026-12-03T02:00Z": 4})

        first_decision = result["decisions"][0]
        self.assertEqual(first_decision["ranking"]["status_code"], "OK_WITH_FALLBACK")
        self.assertEqual(first_decision["ranking"]["degraded_count"], 1)
        top_carrier = first_decision["ranking"]["ranked_offers"][0]["carrier_id"]
        self.assertEqual(top_carrier, "CAR-HUADONG-01")
        self.assertIsNotNone(first_decision["lineage"]["lineage_hash"])

    def test_e2e_dirty_sample_batch_quarantines_bad_rows_and_guards_ood_and_empty(self) -> None:
        raw_dirty = json.loads(
            (SAMPLE_DIR / "lane_requests_dirty.json").read_text(encoding="utf-8")
        )
        result = self.pipeline.process_request_batch(raw_dirty)
        self.assertEqual(result["quarantined_count"], 3)
        self.assertEqual(result["valid_count"], 2)

        by_id = {item["request"]["request_id"]: item for item in result["decisions"]}
        ood_decision = by_id["REQ-DIRTY-OOD-AND-STALE"]["ranking"]
        self.assertEqual(ood_decision["ood_rejected_count"], 1)
        self.assertEqual(ood_decision["rejected_ood_offers"][0]["carrier_id"], "CAR-OOD-99")
        self.assertEqual(ood_decision["degraded_count"], 2)

        empty_decision = by_id["REQ-DIRTY-EMPTY-CANDIDATES"]["ranking"]
        self.assertEqual(empty_decision["status_code"], "EMPTY_CANDIDATES")
        self.assertTrue(empty_decision["empty_candidate_flag"])

    def test_e2e_http_server_health_routes_rank_and_lineage_export(self) -> None:
        server = create_http_server(self.pipeline, host="127.0.0.1", port=0)
        bind_port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{bind_port}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["contracts_db_journal"], "wal")
            self.assertEqual(health["lineage_db_journal"], "wal")

            with urlopen(f"http://127.0.0.1:{bind_port}/routes", timeout=3) as resp:
                routes_body = json.loads(resp.read().decode("utf-8"))
            paths = {item["path"] for item in routes_body["routes"]}
            self.assertIn("/healthz", paths)
            self.assertIn("/api/v1/rank-carriers", paths)
            self.assertIn("/api/v1/lineage/export", paths)

            normal_reqs = json.loads(
                (SAMPLE_DIR / "lane_requests_normal.json").read_text(encoding="utf-8")
            )
            rank_req = Request(
                f"http://127.0.0.1:{bind_port}/api/v1/rank-carriers",
                data=json.dumps({"requests": normal_reqs[:2]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(rank_req, timeout=3) as resp:
                rank_out = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(rank_out["valid_count"], 2)

            export_req = Request(
                f"http://127.0.0.1:{bind_port}/api/v1/lineage/export",
                data=json.dumps({"filename": "http_audit.json"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(export_req, timeout=3) as resp:
                export_out = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(export_out["atomic_verified"])
            self.assertEqual(export_out["record_count"], 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_e2e_cli_rank_and_contract_diff_commands(self) -> None:
        export_path = Path(self.tmp_dir.name) / "cli_lineage.json"
        stdout_buf = io.StringIO()
        with redirect_stdout(stdout_buf):
            exit_code = run_cli(
                [
                    "--data-dir",
                    str(Path(self.tmp_dir.name) / "cli_data"),
                    "rank",
                    "--requests",
                    str(SAMPLE_DIR / "lane_requests_normal.json"),
                    "--export-lineage",
                    str(export_path),
                ]
            )
        self.assertEqual(exit_code, 0)
        cli_payload = json.loads(stdout_buf.getvalue())
        self.assertEqual(cli_payload["valid_count"], 4)
        self.assertTrue(cli_payload["lineage_export"]["atomic_verified"])
        self.assertTrue(export_path.is_file())

        diff_buf = io.StringIO()
        with redirect_stdout(diff_buf):
            diff_code = run_cli(
                [
                    "--data-dir",
                    str(Path(self.tmp_dir.name) / "cli_data"),
                    "contract-diff",
                    "--source",
                    "v1",
                    "--target",
                    "v2",
                ]
            )
        self.assertEqual(diff_code, 0)
        diff_payload = json.loads(diff_buf.getvalue())
        self.assertTrue(diff_payload["diff"]["backward_compatible"])

    def test_e2e_http_contract_register_and_diff(self) -> None:
        server = create_http_server(self.pipeline, host="127.0.0.1", port=0)
        bind_port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{bind_port}/api/v1/contracts", timeout=3) as resp:
                contracts_resp = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(contracts_resp["active_version"], "v2")

            with urlopen(
                f"http://127.0.0.1:{bind_port}/api/v1/contracts/diff?source=v1&target=v2",
                timeout=3,
            ) as resp:
                diff_resp = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(diff_resp["backward_compatible"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_e2e_timeout_carrier_simulation_triggers_causal_fallback(self) -> None:
        raw_requests = json.loads(
            (SAMPLE_DIR / "lane_requests_normal.json").read_text(encoding="utf-8")
        )
        result = self.pipeline.process_request_batch(
            raw_requests[:1],
            timeout_carrier_ids=["CAR-HUADONG-01"],
        )
        offers = result["decisions"][0]["ranking"]["ranked_offers"]
        by_carrier = {item["carrier_id"]: item for item in offers}
        self.assertTrue(by_carrier["CAR-HUADONG-01"]["is_degraded"])
        self.assertEqual(by_carrier["CAR-HUADONG-01"]["degradation_reason"], "UPSTREAM_TIMEOUT")
