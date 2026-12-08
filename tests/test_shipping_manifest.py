"""Tests for spec-protected shipping manifests, flatness recheck gating, and idempotent ledger."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from photomask_blank_recall.blank_multi_hit.contracts import BlankLotRecord
from photomask_blank_recall.blank_multi_hit.service import BlankMultiHitService
from photomask_blank_recall.blank_wal_store import BlankWalStore
from photomask_blank_recall.cli import main as cli_main
from photomask_blank_recall.mask_dispatch_log.service import MaskDispatchLogService
from photomask_blank_recall.mask_intent_lexer.service import MaskIntentLexerService
from photomask_blank_recall.pipeline import PhotomaskRecallPipeline
from photomask_blank_recall.pinhole_shelf_gate.service import PinholeShelfGateService
from photomask_blank_recall.server import create_http_server
from photomask_blank_recall.shipping_manifest import (
    DISP_CROSS_CANDIDATE,
    DISP_EXACT_BACKUP,
    DISP_SELECTED_CROSS_FALLBACK,
    FlatnessRecheckFailedError,
    FlatnessRecheckRegistry,
    ManifestReadingSupersededError,
    ShippingManifestError,
    ShippingManifestService,
    StaleFlatnessVerificationError,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCENARIO_FILE = REPO_ROOT / "sample_data" / "shipping_recheck_scenario.json"
SCENARIO_ORDER_ID = "SHIP-ORDER-20261208-NT01"
NEAR_BLANK = "QB-6025-MOSI-002"


def make_blank(**over: object) -> BlankLotRecord:
    base: dict[str, object] = {
        "blank_id": "QB-DEFAULT",
        "substrate_code": "6025",
        "absorber_family": "MOSI_ATT_PSM",
        "litho_node": "ArFi",
        "resist_grade": "CAR_ARF",
        "coating_vendor": "HOYA",
        "quartz_grade": "SYNTHETIC_LOW_OH",
        "pellicle_grade": "DUV_193I",
        "flatness_tir_nm": 190.0,
        "birefringence_nm_cm": 0.9,
        "transmission_pct": 6.0,
        "defect_floor_nm": 30.0,
        "pinhole_count": 0,
        "max_pinhole_nm": 0.0,
        "particle_per_cm2": 0.02,
        "resist_coated_utc": "",
        "resist_shelf_hours": 0.0,
        "hist_writes": 100,
        "hist_passes": 98,
        "exposure_position": 1,
        "propensity": 0.5,
        "cassette_id": "SMIF-6025-N1",
        "tags": ("6025", "MoSi", "ArFi"),
    }
    base.update(over)
    return BlankLotRecord.from_dict(base)


def build_standalone_service(catalog, tmp_dir: Path) -> tuple[ShippingManifestService, BlankWalStore, MaskDispatchLogService]:
    store = BlankWalStore(tmp_dir / "shipping_unit.sqlite")
    dispatch_log = MaskDispatchLogService(store, config_hash="unit-cfg")
    gate = PinholeShelfGateService((), config_hash="unit-gate")
    lexer = MaskIntentLexerService()
    recall = BlankMultiHitService(tuple(catalog), rrf_k=40)
    service = ShippingManifestService(
        lexer=lexer,
        recall_service=recall,
        gate=gate,
        dispatch_log=dispatch_log,
        wal_store=store,
        catalog=catalog,
    )
    return service, store, dispatch_log


SPEC_ORDER = {
    "request_id": "SPEC-ORDER-1",
    "raw_query": "6025 硅化钼 ArFi 193i 缺陷<=50nm TIR<=200nm",
    "requested_lots": 2,
    "eval_time": "2026-12-08T02:00:00Z",
}


class TestSpecGroupProtection(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.catalog = [
            make_blank(blank_id="EXACT-A", flatness_tir_nm=180.0, defect_floor_nm=30.0, hist_writes=200, hist_passes=198),
            make_blank(blank_id="EXACT-B", flatness_tir_nm=195.0, defect_floor_nm=45.0, hist_writes=80, hist_passes=76),
            # Cross litho node (MoSi / KrF) with stronger physical metrics and yield.
            make_blank(
                blank_id="CROSS-KRF",
                litho_node="KrF",
                resist_grade="CA_KRF",
                pellicle_grade="DUV_248",
                flatness_tir_nm=120.0,
                birefringence_nm_cm=0.5,
                defect_floor_nm=10.0,
                hist_writes=300,
                hist_passes=300,
                cassette_id="SMIF-DUV-D4",
                tags=("6025", "MoSi", "KrF", "248nm"),
            ),
            # Cross absorber/material (Cr binary / ArFi).
            make_blank(
                blank_id="CROSS-CR-ARFI",
                absorber_family="CR_BINARY",
                resist_grade="CAR_ARF",
                flatness_tir_nm=150.0,
                defect_floor_nm=20.0,
                hist_writes=250,
                hist_passes=248,
                cassette_id="SMIF-6025-N2",
                tags=("6025", "Cr", "ArFi", "193i"),
            ),
        ]
        self.service, self.store, self.log = build_standalone_service(self.catalog, self.tmp)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_cross_material_or_node_never_displaces_same_spec(self) -> None:
        manifest = self.service.build_manifest(SPEC_ORDER, shipping_order_id="SPEC-1", quantity=2)
        self.assertEqual(set(manifest.selected_blank_ids), {"EXACT-A", "EXACT-B"})
        self.assertTrue(all(line.spec_match == "EXACT_SPEC" for line in manifest.lines if line.selected))
        for cross_id in ("CROSS-KRF", "CROSS-CR-ARFI"):
            line = manifest.line_by_id(cross_id)
            assert line is not None
            self.assertFalse(line.selected)
            self.assertEqual(line.disposition, DISP_CROSS_CANDIDATE)
            self.assertIn("absorber_family" if cross_id == "CROSS-CR-ARFI" else "litho_node", line.mismatch_dimensions)

    def test_cross_spec_only_fills_residual_slots_as_flagged_fallback(self) -> None:
        # Exact cohort has only 2 qualified blanks; demand 3 with explicit fallback.
        manifest = self.service.build_manifest(
            SPEC_ORDER,
            shipping_order_id="SPEC-FB",
            quantity=3,
            allow_cross_spec_fallback=True,
        )
        self.assertEqual(len(manifest.selected_blank_ids), 3)
        self.assertEqual(set(manifest.exact_selected_ids), {"EXACT-A", "EXACT-B"})
        self.assertEqual(len(manifest.cross_fallback_ids), 1)
        fallback_line = manifest.line_by_id(manifest.cross_fallback_ids[0])
        assert fallback_line is not None
        self.assertEqual(fallback_line.disposition, DISP_SELECTED_CROSS_FALLBACK)
        self.assertTrue(fallback_line.cross_spec_fallback)
        self.assertEqual(fallback_line.line_no, 3)

        # Without the flag the residual slot stays a shortfall, cross candidates stay backup.
        strict = self.service.build_manifest(
            SPEC_ORDER,
            shipping_order_id="SPEC-STRICT",
            quantity=3,
            allow_cross_spec_fallback=False,
        )
        self.assertEqual(list(strict.selected_blank_ids), ["EXACT-A", "EXACT-B"])
        self.assertEqual(strict.shortfall, 1)
        self.assertEqual(strict.cross_fallback_ids, ())
        self.assertTrue(any(l.disposition == DISP_CROSS_CANDIDATE for l in strict.lines))

    def test_exact_backup_ranked_before_cross_consideration(self) -> None:
        # Add a third exact standby; quantity 2 must leave it as EXACT_SPEC_BACKUP
        # while a high-scoring cross candidate is still not selected.
        catalog = self.catalog + [
            make_blank(blank_id="EXACT-C", flatness_tir_nm=198.0, defect_floor_nm=48.0, hist_writes=60, hist_passes=55)
        ]
        service, store, log = build_standalone_service(catalog, self.tmp)
        try:
            manifest = service.build_manifest(SPEC_ORDER, shipping_order_id="SPEC-BACKUP", quantity=2)
            self.assertEqual(set(manifest.selected_blank_ids), {"EXACT-A", "EXACT-B"})
            backup = manifest.line_by_id("EXACT-C")
            assert backup is not None
            self.assertEqual(backup.disposition, DISP_EXACT_BACKUP)
            self.assertIn("EXACT-C", manifest.exact_backup_ids)
            self.assertNotIn("CROSS-KRF", manifest.selected_blank_ids)
        finally:
            store.close()


class TestFlatnessRecheckGate(unittest.TestCase):
    def test_reading_revisions_monotonic_and_verdict_against_envelope(self) -> None:
        registry = FlatnessRecheckRegistry()
        baseline = registry.seed_baseline_if_absent(NEAR_BLANK, 195.0)
        self.assertEqual(baseline.reading_revision, 1)
        recheck = registry.submit_reading(NEAR_BLANK, 201.0, measured_utc="2026-12-08T03:20:00Z")
        self.assertEqual(recheck.reading_revision, 2)
        self.assertFalse(recheck.conforms_against(196.0))
        self.assertTrue(registry.latest_reading(NEAR_BLANK) is recheck)

        token = registry.issue_verification(
            NEAR_BLANK, verifier_id="old-mes", token_id="T-OLD", based_on_reading_revision=1
        )
        self.assertEqual(token.based_on_reading_revision, 1)
        with self.assertRaises(StaleFlatnessVerificationError) as ctx:
            registry.authorize_release(token, 196.0)
        self.assertEqual(ctx.exception.code, "STALE_FLATNESS_VERIFICATION")
        self.assertEqual(ctx.exception.latest_reading_revision, 2)
        self.assertFalse(ctx.exception.latest_conforms)

        # A fresh token against the failed revision is still refused (not just stale).
        fresh = registry.issue_verification(
            NEAR_BLANK, verifier_id="new-mes", token_id="T-NEW", based_on_reading_revision=2
        )
        with self.assertRaises(FlatnessRecheckFailedError) as ctx2:
            registry.authorize_release(fresh, 196.0)
        self.assertEqual(ctx2.exception.code, "FLATNESS_RECHECK_FAILED")

    def test_current_pass_reading_authorizes_release(self) -> None:
        registry = FlatnessRecheckRegistry()
        registry.seed_baseline_if_absent("B-PASS", 180.0)
        token = registry.issue_verification("B-PASS", verifier_id="mes")
        auth = registry.authorize_release(token, 200.0)
        self.assertEqual(auth["event"], "release_authorized")
        self.assertEqual(auth["reading_revision"], 1)

    def test_concurrent_inflight_old_verification_denied_after_recheck(self) -> None:
        """A verification already in flight against rev1 must lose to the rev2 FAIL."""
        registry = FlatnessRecheckRegistry()
        registry.seed_baseline_if_absent(NEAR_BLANK, 195.0)
        old_token = registry.issue_verification(
            NEAR_BLANK, verifier_id="concurrent-mes", token_id="T-RACE", based_on_reading_revision=1
        )
        ready = threading.Event()
        release_gate = threading.Event()
        outcome: dict[str, str] = {}

        def in_flight_release() -> None:
            ready.set()
            release_gate.wait(timeout=5)
            try:
                registry.authorize_release(old_token, 196.0)
                outcome["code"] = "AUTHORIZED"
            except ShippingManifestError as exc:
                outcome["code"] = exc.code

        thread = threading.Thread(target=in_flight_release, daemon=True)
        thread.start()
        self.assertTrue(ready.wait(timeout=5))
        # Recheck FAIL lands while the old verification release is still in flight.
        registry.submit_reading(NEAR_BLANK, 201.0, measured_utc="2026-12-08T03:20:00Z")
        release_gate.set()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcome.get("code"), "STALE_FLATNESS_VERIFICATION")


class TestScenarioBeforeAfterLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.pipe = PhotomaskRecallPipeline(db_path=self.tmp / "scenario.sqlite")
        self.scenario = json.loads(SCENARIO_FILE.read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        self.pipe.close()
        self._tmp.cleanup()

    def test_canonical_scenario_checks_and_lists(self) -> None:
        report = self.pipe.run_shipping_recheck_scenario(self.scenario)
        failures = [c for c in report["checks"] if not c["passed"]]
        self.assertTrue(report["all_checks_passed"], json.dumps(failures, ensure_ascii=False, indent=2))
        self.assertEqual(
            report["before_recheck"]["manifest"]["selected_blank_ids"],
            ["QB-6025-MOSI-001", NEAR_BLANK, "QB-6025-MOSI-UNCOAT"],
        )
        self.assertEqual(
            report["after_recheck"]["manifest"]["selected_blank_ids"],
            ["QB-6025-MOSI-001", "QB-6025-MOSI-UNCOAT", "QB-6025-MOSI-STBY-012"],
        )
        self.assertEqual(report["replan"]["revoked_blank_ids"], [NEAR_BLANK])
        self.assertEqual(report["replan"]["promoted_blank_ids"], ["QB-6025-MOSI-STBY-012"])
        self.assertEqual(
            set(report["replan"]["retained_blank_ids"]),
            {"QB-6025-MOSI-001", "QB-6025-MOSI-UNCOAT"},
        )
        # The stale concurrent token was denied with the generation conflict code.
        stale = report["concurrent_old_verification"]["release_after_recheck"]
        self.assertTrue(stale["denied"])
        self.assertEqual(stale["error"], "STALE_FLATNESS_VERIFICATION")
        # Ledger: exactly two hash-chained confirmations; retries wrote nothing.
        entries = self.pipe.dispatch_log.list_entries(limit=1000)
        self.assertEqual([e.request_id for e in entries], [SCENARIO_ORDER_ID, SCENARIO_ORDER_ID])
        self.assertEqual(len(entries), 2)
        self.assertTrue(self.pipe.dispatch_log.verify_chain().intact)
        confirmations = self.pipe.wal_store.list_shipping_confirmations(SCENARIO_ORDER_ID)
        self.assertEqual([c["manifest_revision"] for c in confirmations], [1, 2])
        self.assertEqual([c["journal_seq_no"] for c in confirmations], [1, 2])

    def test_confirmation_retry_is_idempotent(self) -> None:
        order_doc = dict(self.scenario["order"])
        order_doc["request_id"] = SCENARIO_ORDER_ID
        extras = tuple(BlankLotRecord.from_dict(d) for d in self.scenario["extra_blanks"])
        manifest = self.pipe.shipping.build_manifest(
            order_doc,
            shipping_order_id=SCENARIO_ORDER_ID,
            quantity=3,
            extra_blanks=extras,
        )
        first = self.pipe.confirm_shipping_manifest(manifest)
        retry = self.pipe.confirm_shipping_manifest(manifest)
        self.assertFalse(first.replayed)
        self.assertTrue(retry.replayed)
        self.assertEqual(first.entry_id, retry.entry_id)
        self.assertEqual(first.journal_seq_no, retry.journal_seq_no)
        self.assertEqual(len(self.pipe.dispatch_log.list_entries(limit=1000)), 1)

        # A second retry with an explicit client idempotency key still replays.
        retry_key = self.pipe.confirm_shipping_manifest(
            manifest, idempotency_key="client-retry-key-001"
        )
        # The explicit key differs from the fingerprint key, so it records under the
        # client key path via the order+revision replay fallback.
        self.assertTrue(retry_key.replayed)
        self.assertEqual(len(self.pipe.dispatch_log.list_entries(limit=1000)), 1)

    def test_confirming_stale_manifest_after_fail_recheck_is_blocked(self) -> None:
        order_doc = dict(self.scenario["order"])
        order_doc["request_id"] = SCENARIO_ORDER_ID
        extras = tuple(BlankLotRecord.from_dict(d) for d in self.scenario["extra_blanks"])
        manifest = self.pipe.shipping.build_manifest(
            order_doc, shipping_order_id=SCENARIO_ORDER_ID, quantity=3, extra_blanks=extras
        )
        self.pipe.shipping.registry.submit_reading(
            NEAR_BLANK, 201.0, measured_utc="2026-12-08T03:20:00Z", operator="lab"
        )
        with self.assertRaises(FlatnessRecheckFailedError) as ctx:
            self.pipe.confirm_shipping_manifest(manifest)
        self.assertEqual(ctx.exception.code, "FLATNESS_RECHECK_FAILED")
        self.assertEqual(len(self.pipe.dispatch_log.list_entries(limit=1000)), 0)

    def test_newer_pass_reading_requires_replan_before_confirm(self) -> None:
        order_doc = dict(self.scenario["order"])
        order_doc["request_id"] = SCENARIO_ORDER_ID
        extras = tuple(BlankLotRecord.from_dict(d) for d in self.scenario["extra_blanks"])
        manifest = self.pipe.shipping.build_manifest(
            order_doc, shipping_order_id=SCENARIO_ORDER_ID, quantity=3, extra_blanks=extras
        )
        self.pipe.shipping.registry.submit_reading(NEAR_BLANK, 194.0)  # still inside 196nm
        with self.assertRaises(ManifestReadingSupersededError):
            self.pipe.confirm_shipping_manifest(manifest)

    def test_pass_recheck_retains_qualification_and_refreshes_ranks(self) -> None:
        order_doc = dict(self.scenario["order"])
        order_doc["request_id"] = SCENARIO_ORDER_ID
        extras = tuple(BlankLotRecord.from_dict(d) for d in self.scenario["extra_blanks"])
        manifest_before = self.pipe.shipping.build_manifest(
            order_doc, shipping_order_id=SCENARIO_ORDER_ID, quantity=3, extra_blanks=extras
        )
        report = self.pipe.shipping.replan_after_recheck(
            SCENARIO_ORDER_ID,
            {"blank_id": NEAR_BLANK, "measured_tir_nm": 194.0, "measured_utc": "2026-12-08T03:20:00Z"},
        )
        self.assertEqual(report.revoked_blank_ids, ())
        self.assertEqual(report.to_revision, 2)
        self.assertIn(NEAR_BLANK, report.manifest.selected_blank_ids)
        self.assertEqual(
            set(report.manifest.selected_blank_ids), set(manifest_before.selected_blank_ids)
        )
        decision = next(d for d in report.decisions if d.blank_id == NEAR_BLANK)
        self.assertEqual(decision.decision, "RETAIN_QUALIFICATION")
        near_line = report.manifest.line_by_id(NEAR_BLANK)
        assert near_line is not None
        self.assertEqual(near_line.retention_decision, "RETAIN_QUALIFICATION")
        self.assertEqual(near_line.flatness_reading_revision, 2)


class TestShippingCliAndHttp(unittest.TestCase):
    def test_cli_shipping_command_writes_report_and_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "cli_shipping.sqlite")
            report_out = str(Path(tmp) / "report.json")
            journal_out = str(Path(tmp) / "journal.json")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "--db-path", db_path,
                        "shipping",
                        "--scenario-file", str(SCENARIO_FILE),
                        "--report-out", report_out,
                        "--export-journal", journal_out,
                    ]
                )
            self.assertEqual(rc, 0, buf.getvalue()[:2000])
            parsed = json.loads(buf.getvalue())
            self.assertTrue(parsed["all_checks_passed"])
            report_doc = json.loads(Path(report_out).read_text(encoding="utf-8"))
            self.assertEqual(len(report_doc["checks"]), len(parsed["checks"]))
            journal_doc = json.loads(Path(journal_out).read_text(encoding="utf-8"))
            self.assertEqual(len(journal_doc["entries"]), 2)
            self.assertTrue(journal_doc["chain_integrity"]["intact"])

    def test_http_shipping_manifest_recheck_confirm_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = create_http_server(
                host="127.0.0.1", port=0, db_path=Path(tmp) / "http_shipping.sqlite"
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"

                def post(path: str, payload: dict) -> tuple[int, dict]:
                    req = urllib.request.Request(
                        f"{base}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))

                order = {
                    "request_id": "HTTP-SHIP-1",
                    "shipping_order_id": "HTTP-SHIP-ORDER-1",
                    "raw_query": "6025 硅化钼 ArFi 193i 缺陷<=35nm TIR<=196nm",
                    "max_defect_spec": "35nm",
                    "max_flatness_tir_nm": "196 nm",
                    "requested_lots": 3,
                    "eval_time": "2026-12-08T02:00:00Z",
                }
                status, manifest = post("/api/v1/shipping/manifest", order)
                self.assertEqual(status, 200)
                self.assertEqual(
                    manifest["selected_blank_ids"],
                    ["QB-6025-MOSI-001", NEAR_BLANK, "QB-6025-MOSI-UNCOAT"],
                )
                status, confirm1 = post(
                    "/api/v1/shipping/confirm", {"shipping_order_id": "HTTP-SHIP-ORDER-1"}
                )
                self.assertEqual(status, 200)
                self.assertFalse(confirm1["replayed"])
                status, confirm2 = post(
                    "/api/v1/shipping/confirm", {"shipping_order_id": "HTTP-SHIP-ORDER-1"}
                )
                self.assertEqual(status, 200)
                self.assertTrue(confirm2["replayed"])
                self.assertEqual(confirm1["entry_id"], confirm2["entry_id"])

                status, replan = post(
                    "/api/v1/shipping/recheck",
                    {
                        "shipping_order_id": "HTTP-SHIP-ORDER-1",
                        "blank_id": NEAR_BLANK,
                        "measured_tir_nm": 201.0,
                        "measured_utc": "2026-12-08T03:20:00Z",
                    },
                )
                self.assertEqual(status, 200)
                self.assertIn(NEAR_BLANK, replan["revoked_blank_ids"])
                self.assertNotIn(NEAR_BLANK, replan["manifest"]["selected_blank_ids"])
                # Base catalog has no extra same-spec standby, so one slot is short.
                self.assertEqual(replan["manifest"]["shortfall"], 1)

                status, confirm_rev2 = post(
                    "/api/v1/shipping/confirm",
                    {"shipping_order_id": "HTTP-SHIP-ORDER-1", "status": "REVISED_CONFIRMED"},
                )
                self.assertEqual(status, 200)
                self.assertFalse(confirm_rev2["replayed"])
                status, confirm_rev2_retry = post(
                    "/api/v1/shipping/confirm",
                    {"shipping_order_id": "HTTP-SHIP-ORDER-1", "status": "REVISED_CONFIRMED"},
                )
                self.assertTrue(confirm_rev2_retry["replayed"])

                with urllib.request.urlopen(f"{base}/api/v1/dispatch/journal?limit=100", timeout=5) as resp:
                    journal = json.loads(resp.read().decode("utf-8"))
                order_entries = [e for e in journal["entries"] if e["request_id"] == "HTTP-SHIP-ORDER-1"]
                self.assertEqual(len(order_entries), 2)
                self.assertTrue(journal["chain_integrity"]["intact"])
            finally:
                server.shutdown()
                server.pipeline.close()  # type: ignore[attr-defined]
                server.server_close()
                thread.join(timeout=2)

    def test_http_run_scenario_endpoint_on_fresh_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = create_http_server(
                host="127.0.0.1", port=0, db_path=Path(tmp) / "http_scenario.sqlite"
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/v1/shipping/run-scenario",
                    data=json.dumps({}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    self.assertEqual(resp.status, 200)
                    report = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(report["all_checks_passed"])
                self.assertEqual(len(report["ledger"]["entries"]), 2)
            finally:
                server.shutdown()
                server.pipeline.close()  # type: ignore[attr-defined]
                server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
