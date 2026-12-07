"""Unit tests for SQLite WAL optimistic rule registry and downstream cache invalidation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from photomask_blank_recall.blank_ban_registry import (
    BlankBanRegistryService,
    PolicyRegistryError,
)
from photomask_blank_recall.blank_multi_hit import BlankLotRecord
from photomask_blank_recall.blank_wal_store import (
    BlankWalStore,
    StalePolicyRevisionError,
)
from photomask_blank_recall.mask_dispatch_log import MaskDispatchLogService
from photomask_blank_recall.mask_intent_lexer import MaskIntentLexerService
from photomask_blank_recall.pinhole_shelf_gate import GateRule, PinholeShelfGateService
from photomask_blank_recall.resist_ips_ranker import (
    IpsRankerConfig,
    ResistIpsRankerService,
)


def _load_seed_policy() -> dict:
    cfg = Path(__file__).resolve().parents[1] / "configs" / "blank_policy.json"
    return json.loads(cfg.read_text(encoding="utf-8"))


def _load_one_blank() -> BlankLotRecord:
    cfg = Path(__file__).resolve().parents[1] / "configs" / "quartz_blanks_seed.json"
    doc = json.loads(cfg.read_text(encoding="utf-8"))
    return BlankLotRecord.from_dict(doc["blanks"][0])


class TestBlankBanRegistry(unittest.TestCase):
    def test_stale_revision_rejected_with_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BlankWalStore(Path(tmp) / "policy_wal.sqlite")
            try:
                policy = _load_seed_policy()
                registry = BlankBanRegistryService(store, policy)
                r2 = registry.publish_policy(expected_revision=1, ips_overrides={"temperature": 1.5}, note="rev2")
                self.assertEqual(r2.active_revision, 2)

                with self.assertRaises(StalePolicyRevisionError) as ctx:
                    registry.publish_policy(expected_revision=1, ips_overrides={"temperature": 2.0}, note="stale")
                self.assertEqual(ctx.exception.code, "STALE_REVISION_CONFLICT")
                self.assertEqual(registry.active_snapshot().revision, 2)
            finally:
                store.close()

    def test_publish_and_rollback_invalidate_downstream_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BlankWalStore(Path(tmp) / "cache_wal.sqlite")
            try:
                policy = _load_seed_policy()
                rules = [GateRule.from_dict(r) for r in policy["quarantine_rules"]]
                gate = PinholeShelfGateService(rules, config_hash="init")
                ranker = ResistIpsRankerService(IpsRankerConfig.from_dict(policy["ips_settings"]), config_hash="init")
                dlog = MaskDispatchLogService(store, config_hash="init")
                registry = BlankBanRegistryService(
                    store,
                    policy,
                    gate_service=gate,
                    ranker_service=ranker,
                    dispatch_log_service=dlog,
                )

                # Warm caches on revision 1
                lexer = MaskIntentLexerService()
                intent = lexer.normalize({"request_id": "REQ-INV", "substrate": "6025", "absorber": "MoSi", "litho_node": "ArFi"})
                blank = _load_one_blank()
                self.assertFalse(gate.screen_blank(blank, intent).cache_hit)
                self.assertTrue(gate.screen_blank(blank, intent).cache_hit)
                dlog.record_dispatch("REQ-INV", 1, [blank.blank_id], [], [])
                self.assertIsNotNone(dlog.get_cached_summary("REQ-INV"))

                # Publish revision 2 -> config_hash updates & caches clear
                pub_receipt = registry.publish_policy(
                    expected_revision=1,
                    ips_overrides={"temperature": 1.8},
                    note="tighten temperature",
                )
                self.assertEqual(
                    set(pub_receipt.invalidated_services),
                    {"pinhole_shelf_gate", "resist_ips_ranker", "mask_dispatch_log"},
                )
                self.assertNotEqual(pub_receipt.previous_config_hash, pub_receipt.active_config_hash)
                self.assertEqual(gate.cache_stats()["entries"], 0)
                self.assertEqual(ranker.cache_stats()["entries"], 0)
                self.assertIsNone(dlog.get_cached_summary("REQ-INV"))
                self.assertFalse(gate.screen_blank(blank, intent).cache_hit)

                # Rollback to revision 1 creates monotonic revision 3 and invalidates caches again
                rb_receipt = registry.rollback_policy(target_revision=1, expected_revision=2, reason="revert temp")
                self.assertEqual(rb_receipt.active_revision, 3)
                self.assertEqual(gate.cache_stats()["entries"], 0)
            finally:
                store.close()

    def test_unwritable_path_falls_back_gracefully_with_blocker_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker_file"
            blocker.write_text("not a directory", encoding="utf-8")
            nested_db = blocker / "nested.sqlite"
            store = BlankWalStore(nested_db)
            try:
                self.assertTrue(store.degraded_storage)
                self.assertEqual(store.storage_mode, "MEMORY_FALLBACK")
                registry = BlankBanRegistryService(store, _load_seed_policy())
                receipt = registry.publish_policy(expected_revision=1, ips_overrides={"temperature": 1.4})
                self.assertTrue(receipt.degraded_storage)
                self.assertEqual(receipt.active_revision, 2)
            finally:
                store.close()

    def test_restart_persists_active_revision_in_wal_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "persist.sqlite"
            policy = _load_seed_policy()
            s1 = BlankWalStore(db_file)
            reg1 = BlankBanRegistryService(s1, policy)
            reg1.publish_policy(expected_revision=1, ips_overrides={"min_propensity": 0.08}, note="persist v2")
            expected_hash = reg1.active_snapshot().config_hash
            s1.close()

            s2 = BlankWalStore(db_file)
            try:
                reg2 = BlankBanRegistryService(s2, policy)
                snap = reg2.active_snapshot()
                self.assertEqual(snap.revision, 2)
                self.assertEqual(snap.config_hash, expected_hash)
            finally:
                s2.close()

    def test_rollback_missing_revision_and_duplicate_rules_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BlankWalStore(Path(tmp) / "err.sqlite")
            try:
                policy = _load_seed_policy()
                reg = BlankBanRegistryService(store, policy)
                with self.assertRaises(PolicyRegistryError):
                    reg.rollback_policy(target_revision=99, expected_revision=1)
                dup_rule = policy["quarantine_rules"][0]
                with self.assertRaises(PolicyRegistryError):
                    reg.publish_policy(new_rules=[dup_rule, dup_rule], expected_revision=1)
            finally:
                store.close()

    def test_revision_history_preserves_monotonic_audit_trail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BlankWalStore(Path(tmp) / "hist.sqlite")
            try:
                reg = BlankBanRegistryService(store, _load_seed_policy())
                reg.publish_policy(expected_revision=1, ips_overrides={"temperature": 1.6}, note="step2")
                reg.rollback_policy(target_revision=1, expected_revision=2, reason="step3")
                views = reg.list_revision_views()
                self.assertEqual([v.revision for v in views], [1, 2, 3])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
