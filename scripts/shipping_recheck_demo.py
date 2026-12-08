#!/usr/bin/env python3
"""核对一单含近公差候选的基板：平坦度复测前后的发运清单与哈希链台账。

用法（仓库根目录）：

    python3 scripts/shipping_recheck_demo.py
    PYTHONPATH=src python3 -m photomask_blank_recall.cli shipping

脚本默认使用内存 SQLite（每次运行结果确定、可重复），并把完整 JSON 报告与
原子导出的台账快照写到 ``data/``（该目录已被 .gitignore 忽略）。需要落库
复跑时可用 ``--db data/shipping_recheck.sqlite``，但同一数据库重复运行会
命中幂等重放，属预期行为。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from photomask_blank_recall.pipeline import PhotomaskRecallPipeline  # noqa: E402


def _print_manifest(title: str, manifest: dict[str, Any]) -> None:
    print(f"\n【{title}】订单 {manifest['shipping_order_id']} 清单修订 rev{manifest['manifest_revision']}")
    spec = manifest["spec_key"]
    print(
        f"  规格桶: {spec['substrate_code']} / {spec['absorber_family']} / {spec['litho_node']}"
        f"  平坦度信封 TIR<={manifest['flatness_tolerance_nm']:g}nm  需求 {manifest['quantity_requested']} 片"
    )
    print("  发运清单（选中行，按名次）:")
    if not manifest["shipping_lines"]:
        print("    <空>")
    for line in manifest["shipping_lines"]:
        tag = "同规格" if line["spec_match"] == "EXACT_SPEC" else f"跨规格({','.join(line['mismatch_dimensions'])})"
        print(
            f"    #{line['line_no']} rank={line['recall_rank']:>2} specRank={str(line['spec_rank']):>4} "
            f"{line['blank_id']:<26} TIR={line['effective_tir_nm']:>6.1f}nm(读rev{line['flatness_reading_revision']}) "
            f"fused={line['fused_score']:.4f} [{tag}] {line['disposition']}"
        )
    if manifest["exact_backup_ids"]:
        print(f"  同规格备选（未占槽）: {', '.join(manifest['exact_backup_ids'])}")
    if manifest["cross_fallback_ids"]:
        print(f"  跨规格兜底（需人工确认）: {', '.join(manifest['cross_fallback_ids'])}")
    if manifest["shortfall"]:
        print(f"  同规格缺口: {manifest['shortfall']} 个槽位未自动用跨规格填补")
    for note in manifest["notes"]:
        print(f"  备注: {note}")


def _print_ledger(report: dict[str, Any]) -> None:
    print("\n【台账】哈希链发料记录（复测前后各一次确认，重试不新增）:")
    for entry in report["ledger"]["entries"]:
        payload = entry["payload"]
        print(
            f"  seq={entry['seq_no']} {entry['entry_id']} order={entry['request_id']} "
            f"rev={payload.get('manifest_revision')} status={payload.get('meta', {}).get('phase', payload.get('status', ''))}"
        )
        print(f"    确认发料: {payload.get('approved_blanks')}")
        if payload.get("revoked_blanks"):
            print(f"    复测撤销: {payload.get('revoked_blanks')}")
        print(f"    entry_hash={entry['entry_hash'][:16]}… prev={entry['prev_hash'][:16]}…")
    chain = report["ledger"]["chain_integrity"]
    print(f"  哈希链核验: intact={chain['intact']} checked={chain['checked_entries']} ({chain['detail']})")
    print("  幂等确认表:")
    for row in report["ledger"]["shipping_confirmations"]:
        print(
            f"    key={row['idempotency_key']} rev={row['manifest_revision']} "
            f"journal_seq={row['journal_seq_no']} entry={row['entry_id']} status={row['status']}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="平坦度复测前后发运清单与台账核对演示")
    parser.add_argument("--scenario-file", default=str(ROOT / "sample_data" / "shipping_recheck_scenario.json"))
    parser.add_argument("--db", default=":memory:", help="SQLite 路径；默认内存库（每次可重复）")
    parser.add_argument("--report-out", default=str(ROOT / "data" / "shipping_recheck_report.json"))
    parser.add_argument("--journal-out", default=str(ROOT / "data" / "shipping_recheck_journal.json"))
    args = parser.parse_args(argv)

    scenario_path = Path(args.scenario_file)
    scenario = json.loads(scenario_path.read_text(encoding="utf-8"))

    db_path = None if args.db == ":memory:" else args.db
    pipeline = PhotomaskRecallPipeline(db_path=db_path)
    try:
        report = pipeline.run_shipping_recheck_scenario(scenario_doc=scenario)

        report_path = Path(args.report_out)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        journal_path = Path(args.journal_out)
        receipt = pipeline.export_journal(journal_path)

        print("=" * 78)
        print(f"场景: {report['scenario_id']} — {report['title']}")
        print(f"备料截止: {scenario.get('prep_deadline_utc', '未指定')}")
        _print_manifest("复测前清单（首读）", report["before_recheck"]["manifest"])

        recheck = report["replan"]["trigger_reading"]
        tolerance = report["before_recheck"]["manifest"]["flatness_tolerance_nm"]
        verdict = "PASS" if recheck["measured_tir_nm"] <= tolerance + 1e-9 else "FAIL"
        print("\n【平坦度复测】")
        print(
            f"  {recheck['blank_id']}: 首读 {scenario['expect']['baseline_tir_nm']:g}nm "
            f"-> 复测 rev{recheck['reading_revision']} {recheck['measured_tir_nm']:g}nm "
            f"@ {recheck['measured_utc']}（{recheck['operator']}）"
        )
        print(f"  订单 TIR 信封 <= {tolerance:g}nm -> 复测判定 {verdict}；{recheck.get('note', '')}")
        stale = report["concurrent_old_verification"]["release_after_recheck"]
        print(
            f"  并发旧核验 {report['concurrent_old_verification']['token']['token_id']} "
            f"基于读 rev{report['concurrent_old_verification']['token']['based_on_reading_revision']} 放行结果: "
            f"{'拒绝 ' + stale.get('error', '') if stale.get('denied') else '放行(异常!)'}"
        )
        print(f"  保留资格: {report['replan']['retained_blank_ids']}")
        print(f"  撤销资格: {report['replan']['revoked_blank_ids']}")
        print(f"  名次刷新后提拔: {report['replan']['promoted_blank_ids']}（定向重算 TARGETED_RANK_REFRESH）")
        for delta in report["replan"]["rank_deltas"]:
            if delta["rank_delta"] != 0:
                print(
                    f"    名次变动 {delta['blank_id']}: recall_rank {delta['old_recall_rank']}->"
                    f"{delta['new_recall_rank']} (Δ{delta['rank_delta']:+d}), "
                    f"fused {delta['old_fused_score']}->{delta['new_fused_score']}, "
                    f"TIR {delta['old_tir_nm']}->{delta['new_tir_nm']}"
                )

        _print_manifest("复测后清单（刷新名次 + 资格保留裁决）", report["after_recheck"]["manifest"])
        _print_ledger(report)

        print("\n【核对检查项】")
        for check in report["checks"]:
            print(f"  [{'PASS' if check['passed'] else 'FAIL'}] {check['name']}")
        print("\n" + "=" * 78)
        print(
            f"全部检查通过: {report['all_checks_passed']}（{len(report['checks'])} 项）"
        )
        print(f"完整 JSON 报告: {report_path}")
        print(f"台账原子导出: {journal_path}（{receipt.entry_count} 条, chain_intact={receipt.chain_intact}, sha256={receipt.export_sha256[:16]}…）")
        return 0 if report["all_checks_passed"] else 3
    finally:
        pipeline.close()


if __name__ == "__main__":
    sys.exit(main())
