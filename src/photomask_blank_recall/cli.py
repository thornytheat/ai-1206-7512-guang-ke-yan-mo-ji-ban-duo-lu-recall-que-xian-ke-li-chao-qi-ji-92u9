"""Structured JSON CLI for photomask blank recall, quarantine rules, and evaluation."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from photomask_blank_recall.blank_wal_store import StalePolicyRevisionError
from photomask_blank_recall.cassette_quota_divider import CassetteQuotaError
from photomask_blank_recall.mask_intent_lexer import MaskIntentError
from photomask_blank_recall.pipeline import (
    PhotomaskRecallPipeline,
    default_sample_root,
    load_json_file,
)
from photomask_blank_recall.shipping_manifest import ShippingManifestError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="photomask_blank_recall.cli",
        description="Quartz photomask blank multi-channel recall, pinhole/resist gate, and quota CLI",
    )
    parser.add_argument("--db-path", default="", help="Optional SQLite WAL database file path")
    parser.add_argument("--config-dir", default="", help="Optional configuration directory override")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run baseline multi-request recall and hash-chained dispatch demo")
    sub.add_parser("degraded", help="Run OOD rejection, rule conflict order, and edge eval demo")

    recall_p = sub.add_parser("recall", help="Execute recall + quarantine + IPS rank + cassette quota")
    recall_p.add_argument("--request-id", default="CLI-REQ-001")
    recall_p.add_argument("--query", default="6025 MoSi ArFi 193i 缺陷<=35nm TIR<=210nm")
    recall_p.add_argument("--substrate", default="")
    recall_p.add_argument("--absorber", default="")
    recall_p.add_argument("--litho", default="")
    recall_p.add_argument("--defect-spec", default="")
    recall_p.add_argument("--lots", type=int, default=7)
    recall_p.add_argument("--eval-time", default="2026-12-06T08:00:00Z")
    recall_p.add_argument("--top-k", type=int, default=10)

    rules_p = sub.add_parser("rules", help="Inspect, publish, or rollback quarantine policy revisions")
    rules_p.add_argument("--action", choices=["show", "history", "publish", "rollback"], default="show")
    rules_p.add_argument("--expected-revision", type=int, default=None)
    rules_p.add_argument("--target-revision", type=int, default=1)
    rules_p.add_argument("--temperature", type=float, default=None)
    rules_p.add_argument("--note", default="cli policy update")

    eval_p = sub.add_parser("eval", help="Run offline Recall@k, NDCG@k, and MRR evaluation")
    eval_p.add_argument(
        "--benchmark-file",
        default=str(default_sample_root() / "blank_eval_benchmark.json"),
        help="Path to offline evaluation benchmark JSON",
    )
    eval_p.add_argument("--k", type=int, default=None, help="Cutoff k override")

    shipping_p = sub.add_parser(
        "shipping",
        help="Spec-protected shipping manifest before/after flatness recheck and ledger idempotency check",
    )
    shipping_p.add_argument(
        "--scenario-file",
        default=str(default_sample_root() / "shipping_recheck_scenario.json"),
        help="Shipping recheck scenario JSON (order, extra blanks, recheck event)",
    )
    shipping_p.add_argument("--report-out", default="", help="Optional path to write the full JSON report")
    shipping_p.add_argument(
        "--export-journal",
        default="",
        help="Optional path to atomically export the verified hash-chained ledger",
    )
    return parser


def dispatch_cli_command(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    pipeline = PhotomaskRecallPipeline(
        db_path=args.db_path or None,
        config_root=args.config_dir or None,
    )
    try:
        if args.command == "demo":
            return 0, pipeline.run_demo_scenario()
        if args.command == "degraded":
            return 0, pipeline.run_degraded_scenario()
        if args.command == "recall":
            payload = {
                "request_id": args.request_id,
                "raw_query": args.query,
                "substrate": args.substrate,
                "absorber": args.absorber,
                "litho_node": args.litho,
                "max_defect_spec": args.defect_spec or None,
                "requested_lots": args.lots,
                "eval_time": args.eval_time,
            }
            return 0, pipeline.execute_dispatch_recall(payload, top_k=args.top_k, record_journal=True)
        if args.command == "rules":
            if args.action == "show":
                snap = pipeline.ban_registry.active_snapshot()
                return 0, {
                    "action": "show",
                    "active_policy": snap.to_dict(),
                    "storage_mode": pipeline.wal_store.storage_mode,
                }
            if args.action == "history":
                views = [v.to_dict() for v in pipeline.ban_registry.list_revision_views()]
                return 0, {"action": "history", "revisions": views}
            if args.action == "publish":
                overrides = {"temperature": args.temperature} if args.temperature is not None else None
                receipt = pipeline.publish_rules(
                    ips_overrides=overrides,
                    expected_revision=args.expected_revision,
                    note=args.note,
                )
                return 0, receipt.to_dict()
            if args.action == "rollback":
                receipt = pipeline.rollback_rules(
                    target_revision=args.target_revision,
                    expected_revision=args.expected_revision,
                    reason=args.note,
                )
                return 0, receipt.to_dict()
        if args.command == "eval":
            doc = load_json_file(Path(args.benchmark_file))
            cutoff = int(args.k if args.k is not None else doc.get("k", 3))
            report = pipeline.evaluate_slices(doc.get("slices", []), k=cutoff)
            return 0, report.to_dict()
        if args.command == "shipping":
            report = pipeline.run_shipping_recheck_scenario(scenario_path=args.scenario_file)
            if args.report_out:
                out_path = Path(args.report_out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(
                    json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
            if args.export_journal:
                pipeline.export_journal(Path(args.export_journal))
            return (0 if report.get("all_checks_passed") else 3), report
        return 2, {"error": "UNKNOWN_COMMAND", "command": str(args.command)}
    except (MaskIntentError, CassetteQuotaError, StalePolicyRevisionError, ShippingManifestError, ValueError, OSError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        return 1, {"error": code, "detail": str(exc)}
    finally:
        pipeline.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    exit_code, output = dispatch_cli_command(args)
    print(json.dumps(output, indent=2, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
