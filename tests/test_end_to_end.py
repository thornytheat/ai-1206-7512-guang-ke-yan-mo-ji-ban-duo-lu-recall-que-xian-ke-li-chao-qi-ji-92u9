"""End-to-end integration tests for pipeline, CLI subcommands, and ThreadingHTTPServer API."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from photomask_blank_recall.cli import main as cli_main
from photomask_blank_recall.pipeline import PhotomaskRecallPipeline
from photomask_blank_recall.server import create_http_server


class TestEndToEndPhotomaskRecall(unittest.TestCase):
    def test_full_pipeline_recall_quarantine_rank_quota_and_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "e2e.sqlite"
            pipe = PhotomaskRecallPipeline(db_path=db_path)
            try:
                outcome = pipe.execute_dispatch_recall(
                    {
                        "request_id": "E2E-ARFI-01",
                        "raw_query": "６０２５ 硅化钼 193i 缺陷<=0.035um",
                        "requested_lots": 7,
                        "eval_time": "2026-12-06T08:00:00Z",
                    }
                )
                self.assertEqual(outcome["policy_revision"], 1)
                self.assertEqual(outcome["cassette_allocation"]["total_allocated_lots"], 7)
                self.assertTrue(outcome["cassette_allocation"]["conservation_verified"])
                blocked_ids = {b["blank_id"] for b in outcome["quarantine_summary"]["blocked_verdicts"]}
                self.assertIn("QB-6025-MOSI-EXP", blocked_ids)
                approved = outcome["quarantine_summary"]["approved_blank_ids"]
                self.assertIn("QB-6025-MOSI-001", approved)
                self.assertTrue(pipe.dispatch_log.verify_chain().intact)
            finally:
                pipe.close()

    def test_cli_subcommands_demo_degraded_recall_rules_eval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "cli.sqlite")
            for argv in (
                ["--db-path", db_path, "demo"],
                ["--db-path", db_path, "degraded"],
                ["--db-path", db_path, "recall", "--lots", "5"],
                ["--db-path", db_path, "rules", "--action", "show"],
                ["--db-path", db_path, "eval", "--k", "3"],
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main(argv)
                self.assertEqual(rc, 0)
                parsed = json.loads(buf.getvalue())
                self.assertIsInstance(parsed, dict)

    def test_http_server_healthz_routes_and_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = create_http_server(host="127.0.0.1", port=0, db_path=Path(tmp) / "http.sqlite")
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base}/healthz", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(health["status"], "ok")

                with urllib.request.urlopen(f"{base}/routes", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    routes = json.loads(resp.read().decode("utf-8"))
                    paths = {r["path"] for r in routes["routes"]}
                    self.assertIn("/api/v1/blanks/recall", paths)
                    self.assertIn("/api/v1/rules/publish", paths)

                req = urllib.request.Request(
                    f"{base}/api/v1/blanks/recall",
                    data=json.dumps({"request_id": "HTTP-01", "raw_query": "6025 EUV TaBN", "requested_lots": 5}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body["cassette_allocation"]["total_allocated_lots"], 5)
            finally:
                server.shutdown()
                server.pipeline.close()  # type: ignore[attr-defined]
                server.server_close()
                thread.join(timeout=2)

    def test_http_server_returns_400_on_invalid_input_and_409_on_stale_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = create_http_server(host="127.0.0.1", port=0, db_path=Path(tmp) / "http_err.sqlite")
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                bad_req = urllib.request.Request(
                    f"{base}/api/v1/blanks/recall",
                    data=json.dumps({"request_id": "BAD-01", "requested_lots": -3}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=3)
                self.assertEqual(ctx.exception.code, 400)

                stale_req = urllib.request.Request(
                    f"{base}/api/v1/rules/publish",
                    data=json.dumps({"expected_revision": 99, "ips_settings": {"temperature": 1.4}}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_stale:
                    urllib.request.urlopen(stale_req, timeout=3)
                self.assertEqual(ctx_stale.exception.code, 409)
            finally:
                server.shutdown()
                server.pipeline.close()  # type: ignore[attr-defined]
                server.server_close()
                thread.join(timeout=2)

    def test_policy_publish_updates_pipeline_and_atomic_export_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = PhotomaskRecallPipeline(db_path=Path(tmp) / "pub_e2e.sqlite")
            try:
                receipt = pipe.publish_rules(
                    expected_revision=1,
                    ips_overrides={"temperature": 1.6},
                    note="e2e bump",
                )
                self.assertEqual(receipt.active_revision, 2)
                out = pipe.execute_dispatch_recall({"request_id": "E2E-V2", "raw_query": "6025 Cr KrF", "requested_lots": 4})
                self.assertEqual(out["policy_revision"], 2)
                export_receipt = pipe.export_journal(Path(tmp) / "export" / "journal.json")
                self.assertTrue(export_receipt.chain_intact)
                self.assertEqual(export_receipt.entry_count, 1)
            finally:
                pipe.close()

    def test_degraded_pipeline_scenario_passes_all_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker"
            blocker.write_text("file", encoding="utf-8")
            pipe = PhotomaskRecallPipeline(db_path=blocker / "nested.sqlite")
            try:
                report = pipe.run_degraded_scenario()
                self.assertTrue(report["degraded_storage"])
                self.assertTrue(report["ood_dispatch_outcome"]["ips_ranking"]["ood_rejected"])
                self.assertTrue(report["unordered_rule_arbitration"]["order_invariant"])
                self.assertEqual(report["eval_degraded_report"]["total_slices"], 5)
            finally:
                pipe.close()


if __name__ == "__main__":
    unittest.main()
