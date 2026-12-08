"""End-to-end orchestration pipeline connecting all eight photomask recall subsystems."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from photomask_blank_recall.blank_ban_registry import (
    BlankBanRegistryService,
    PolicyPublishReceipt,
)
from photomask_blank_recall.blank_eval_probe import (
    BlankEvalProbeService,
    EvalAggregateReport,
)
from photomask_blank_recall.blank_multi_hit import (
    BlankLotRecord,
    BlankMultiHitService,
    FusedBlankCandidate,
)
from photomask_blank_recall.blank_wal_store import BlankWalStore
from photomask_blank_recall.cassette_quota_divider import (
    CassettePodSpec,
    CassetteQuotaDividerService,
)
from photomask_blank_recall.mask_dispatch_log import (
    DispatchExportReceipt,
    MaskDispatchLogService,
)
from photomask_blank_recall.mask_intent_lexer import (
    MaskIntentLexerService,
    RawMaskRequest,
)
from photomask_blank_recall.pinhole_shelf_gate import (
    GateRule,
    PinholeShelfGateService,
)
from photomask_blank_recall.resist_ips_ranker import (
    IpsRankerConfig,
    ResistIpsRankerService,
)
from photomask_blank_recall.shipping_manifest import ShippingManifestService


def default_config_root() -> Path:
    env_dir = os.environ.get("PHOTOMASK_CFG_ROOT", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path(__file__).resolve().parents[2] / "configs"


def default_sample_root() -> Path:
    return Path(__file__).resolve().parents[2] / "sample_data"


def load_json_file(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class PhotomaskRecallPipeline:
    """Coordinates lexing, three-channel recall, quarantine arbitration, IPS ranking, and quota."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        config_root: str | Path | None = None,
    ) -> None:
        cfg_dir = Path(config_root) if config_root else default_config_root()
        resolved_db = db_path or os.environ.get("PHOTOMASK_WAL_DB", ":memory:")

        self.policy_seed = load_json_file(cfg_dir / "blank_policy.json")
        catalog_doc = load_json_file(cfg_dir / "quartz_blanks_seed.json")
        self.catalog: tuple[BlankLotRecord, ...] = tuple(
            BlankLotRecord.from_dict(item) for item in catalog_doc.get("blanks", [])
        )
        self.catalog_by_id: dict[str, BlankLotRecord] = {b.blank_id: b for b in self.catalog}

        self.wal_store = BlankWalStore(resolved_db)
        self.lexer = MaskIntentLexerService()

        ips_cfg = IpsRankerConfig.from_dict(self.policy_seed.get("ips_settings") or {})
        rrf_k = int((self.policy_seed.get("ips_settings") or {}).get("rrf_k", 40))
        ch_weights = (self.policy_seed.get("ips_settings") or {}).get("channel_weights")

        self.multi_hit = BlankMultiHitService(
            self.catalog,
            rrf_k=rrf_k,
            channel_weights=ch_weights,
        )
        initial_rules = tuple(
            GateRule.from_dict(r) for r in self.policy_seed.get("quarantine_rules", [])
        )
        self.gate = PinholeShelfGateService(initial_rules, config_hash="bootstrap")
        self.ranker = ResistIpsRankerService(ips_cfg, config_hash="bootstrap")
        self.dispatch_log = MaskDispatchLogService(self.wal_store, config_hash="bootstrap")
        self.ban_registry = BlankBanRegistryService(
            wal_store=self.wal_store,
            initial_policy=self.policy_seed,
            gate_service=self.gate,
            ranker_service=self.ranker,
            dispatch_log_service=self.dispatch_log,
        )

        pods = [CassettePodSpec.from_dict(p) for p in self.policy_seed.get("cassette_pods", [])]
        self.quota_divider = CassetteQuotaDividerService(pods)
        self.eval_probe = BlankEvalProbeService(default_k=3)

        self.shipping = ShippingManifestService(
            lexer=self.lexer,
            recall_service=self.multi_hit,
            gate=self.gate,
            dispatch_log=self.dispatch_log,
            wal_store=self.wal_store,
            catalog=self.catalog,
        )

    def close(self) -> None:
        self.wal_store.close()

    def execute_dispatch_recall(
        self,
        raw_request: RawMaskRequest | dict[str, Any],
        top_k: int = 12,
        record_journal: bool = True,
    ) -> dict[str, Any]:
        """Run full recall -> quarantine gate -> IPS ranker -> Hamilton cassette allocation -> log."""
        intent = self.lexer.normalize(raw_request)
        recall_res = self.multi_hit.recall(intent, top_k=top_k)

        recalled_blanks = [cand.blank for cand in recall_res.candidates]
        gate_summary = self.gate.screen_batch(recalled_blanks, intent)

        approved_set = set(gate_summary.approved_blank_ids)
        approved_fused: list[FusedBlankCandidate] = [
            cand for cand in recall_res.candidates if cand.blank.blank_id in approved_set
        ]

        ranking_res = self.ranker.rank_candidates(
            request_id=intent.request_id,
            candidates=approved_fused,
            is_out_of_domain=intent.is_out_of_domain,
        )

        # Build cassette demand weights from calibrated probabilities of approved blanks.
        cassette_weights: dict[str, float] = {p.cassette_id: 0.0 for p in self.quota_divider.pods}
        if not ranking_res.ood_rejected:
            for ranked in ranking_res.ranked_candidates:
                if ranked.cassette_id in cassette_weights:
                    cassette_weights[ranked.cassette_id] += ranked.calibrated_prob

        effective_request_lots = 0 if ranking_res.ood_rejected else intent.requested_lots
        quota_plan = self.quota_divider.allocate(
            requested_lots=effective_request_lots,
            weights_by_cassette=cassette_weights,
        )

        active_snap = self.ban_registry.active_snapshot()
        blocked_payload = [
            {
                "blank_id": v.blank_id,
                "action": v.action,
                "winning_rule_id": v.winning_rule_id,
                "reason_code": v.reason_code,
            }
            for v in gate_summary.blocked_verdicts
        ]
        approved_ids = (
            []
            if ranking_res.ood_rejected
            else [item.blank_id for item in ranking_res.ranked_candidates]
        )
        alloc_payload = [
            {"cassette_id": line.cassette_id, "allocated_lots": line.allocated_lots}
            for line in quota_plan.lines
        ]

        journal_entry = None
        if record_journal:
            journal_entry = self.dispatch_log.record_dispatch(
                request_id=intent.request_id,
                policy_revision=active_snap.revision,
                approved_blanks=approved_ids,
                blocked_items=blocked_payload,
                cassette_allocations=alloc_payload,
                extra_meta={
                    "ood_rejected": ranking_res.ood_rejected,
                    "ood_reason": ranking_res.ood_reason,
                },
            ).to_dict()

        return {
            "request_id": intent.request_id,
            "policy_revision": active_snap.revision,
            "config_hash": active_snap.config_hash,
            "storage_mode": self.wal_store.storage_mode,
            "degraded_storage": self.wal_store.degraded_storage,
            "normalized_intent": intent.to_dict(),
            "recall_summary": recall_res.to_dict(),
            "quarantine_summary": gate_summary.to_dict(),
            "ips_ranking": ranking_res.to_dict(),
            "cassette_allocation": quota_plan.to_dict(),
            "dispatch_journal_entry": journal_entry,
        }

    def run_demo_scenario(self) -> dict[str, Any]:
        """Run realistic mixed-unit mask-shop requests against the baseline policy."""
        sample_file = default_sample_root() / "mask_shop_requests_mixed.json"
        sample_doc = load_json_file(sample_file)
        requests = sample_doc.get("requests", [])[:3]
        outcomes = [self.execute_dispatch_recall(req, top_k=12, record_journal=True) for req in requests]
        integrity = self.dispatch_log.verify_chain()
        return {
            "mode": "demo",
            "processed_requests": len(outcomes),
            "chain_integrity": integrity.to_dict(),
            "outcomes": outcomes,
        }

    def run_degraded_scenario(self) -> dict[str, Any]:
        """Demonstrate OOD rejection, unordered rule conflict resolution, and degenerate eval slices."""
        mixed_doc = load_json_file(default_sample_root() / "mask_shop_requests_mixed.json")
        ood_req = mixed_doc["requests"][-1]
        ood_outcome = self.execute_dispatch_recall(ood_req, top_k=12, record_journal=True)

        eval_doc = load_json_file(default_sample_root() / "blank_eval_benchmark.json")
        eval_report = self.eval_probe.evaluate_batch(eval_doc["slices"], k=int(eval_doc.get("k", 3)))

        rules_doc = load_json_file(default_sample_root() / "pinhole_resist_rules_unordered.json")
        unordered = [GateRule.from_dict(r) for r in rules_doc["unordered_rules"]]
        forward_gate = PinholeShelfGateService(unordered, config_hash="degraded-fwd")
        reverse_gate = PinholeShelfGateService(list(reversed(unordered)), config_hash="degraded-rev")
        probe_intent = self.lexer.normalize(mixed_doc["requests"][0])
        pinhole_blank = self.catalog_by_id["QB-6025-CR-PIN"]
        v_fwd = forward_gate.screen_blank(pinhole_blank, probe_intent)
        v_rev = reverse_gate.screen_blank(pinhole_blank, probe_intent)

        return {
            "mode": "degraded",
            "storage_mode": self.wal_store.storage_mode,
            "degraded_storage": self.wal_store.degraded_storage,
            "ood_dispatch_outcome": ood_outcome,
            "unordered_rule_arbitration": {
                "forward_winner": v_fwd.winning_rule_id,
                "reverse_winner": v_rev.winning_rule_id,
                "order_invariant": v_fwd.winning_rule_id == v_rev.winning_rule_id and v_fwd.action == v_rev.action,
            },
            "eval_degraded_report": eval_report.to_dict(),
        }

    def publish_rules(
        self,
        new_rules: list[dict[str, Any]] | None = None,
        ips_overrides: dict[str, Any] | None = None,
        expected_revision: int | None = None,
        operator: str = "maskshop-ops",
        note: str = "policy update",
    ) -> PolicyPublishReceipt:
        return self.ban_registry.publish_policy(
            new_rules=new_rules,
            ips_overrides=ips_overrides,
            expected_revision=expected_revision,
            operator=operator,
            note=note,
        )

    def rollback_rules(
        self,
        target_revision: int,
        expected_revision: int | None = None,
        operator: str = "maskshop-ops",
        reason: str = "rollback policy",
    ) -> PolicyPublishReceipt:
        return self.ban_registry.rollback_policy(
            target_revision=target_revision,
            expected_revision=expected_revision,
            operator=operator,
            reason=reason,
        )

    def evaluate_slices(self, slices: list[dict[str, Any]], k: int = 3) -> EvalAggregateReport:
        return self.eval_probe.evaluate_batch(slices, k=k)

    def export_journal(self, output_path: str | Path) -> DispatchExportReceipt:
        return self.dispatch_log.export_atomic(output_path)

    def build_shipping_manifest(
        self,
        raw_request: RawMaskRequest | dict[str, Any],
        *,
        shipping_order_id: str | None = None,
        quantity: int | None = None,
        top_k: int = 24,
        allow_cross_spec_fallback: bool = False,
        extra_blanks: list[dict[str, Any]] | tuple[BlankLotRecord, ...] = (),
    ):
        """Build a spec-protected shipping manifest from the existing recall entry."""
        extras: tuple[BlankLotRecord, ...]
        if extra_blanks and isinstance(extra_blanks[0], BlankLotRecord):
            extras = tuple(extra_blanks)  # type: ignore[arg-type]
        else:
            extras = tuple(BlankLotRecord.from_dict(item) for item in extra_blanks)  # type: ignore[arg-type]
        return self.shipping.build_manifest(
            raw_request,
            shipping_order_id=shipping_order_id,
            quantity=quantity,
            top_k=top_k,
            allow_cross_spec_fallback=allow_cross_spec_fallback,
            extra_blanks=extras,
        )

    def confirm_shipping_manifest(
        self,
        manifest,
        *,
        idempotency_key: str | None = None,
        status: str = "CONFIRMED",
        revoked_blank_ids: list[str] | tuple[str, ...] = (),
        extra_meta: dict[str, Any] | None = None,
    ):
        """Confirm a shipping manifest to the hash-chain ledger with retry idempotency."""
        snap = self.ban_registry.active_snapshot()
        return self.shipping.confirm_manifest(
            manifest,
            idempotency_key=idempotency_key,
            status=status,
            revoked_blank_ids=revoked_blank_ids,
            extra_meta=extra_meta,
            policy_revision=snap.revision,
        )

    def run_shipping_recheck_scenario(
        self,
        scenario_doc: dict[str, Any] | None = None,
        scenario_path: str | Path | None = None,
    ) -> dict[str, Any]:
        """Run the near-tolerance flatness recheck before/after manifest+ledger scenario."""
        if scenario_doc is None:
            path = Path(scenario_path) if scenario_path else (
                default_sample_root() / "shipping_recheck_scenario.json"
            )
            scenario_doc = load_json_file(path)
        return self.shipping.run_recheck_scenario(scenario_doc)

    def status_snapshot(self) -> dict[str, Any]:
        snap = self.ban_registry.active_snapshot()
        return {
            "status": "ok",
            "service": "photomask-blank-recall",
            "catalog_size": len(self.catalog),
            "active_revision": snap.revision,
            "config_hash": snap.config_hash,
            "storage_mode": self.wal_store.storage_mode,
            "degraded_storage": self.wal_store.degraded_storage,
            "caches": {
                "pinhole_shelf_gate": self.gate.cache_stats(),
                "resist_ips_ranker": self.ranker.cache_stats(),
                "mask_dispatch_log": self.dispatch_log.cache_stats(),
            },
        }
