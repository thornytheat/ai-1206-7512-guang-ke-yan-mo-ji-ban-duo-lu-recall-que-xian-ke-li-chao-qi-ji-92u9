"""Unit tests for pinhole defect grade and resist shelf-life quarantine arbitration."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from photomask_blank_recall.blank_multi_hit import BlankLotRecord
from photomask_blank_recall.mask_intent_lexer import MaskIntentLexerService
from photomask_blank_recall.pinhole_shelf_gate import (
    GateRule,
    PinholeShelfGateService,
)


def _load_blanks() -> dict[str, BlankLotRecord]:
    cfg = Path(__file__).resolve().parents[1] / "configs" / "quartz_blanks_seed.json"
    doc = json.loads(cfg.read_text(encoding="utf-8"))
    return {item["blank_id"]: BlankLotRecord.from_dict(item) for item in doc["blanks"]}


def _load_unordered_rules() -> list[GateRule]:
    sample = Path(__file__).resolve().parents[1] / "sample_data" / "pinhole_resist_rules_unordered.json"
    doc = json.loads(sample.read_text(encoding="utf-8"))
    return [GateRule.from_dict(r) for r in doc["unordered_rules"]]


class TestPinholeShelfGate(unittest.TestCase):
    def setUp(self) -> None:
        self.blanks = _load_blanks()
        self.rules = _load_unordered_rules()
        self.lexer = MaskIntentLexerService()

    def test_rule_arbitration_order_independent(self) -> None:
        intent = self.lexer.normalize(
            {
                "request_id": "REQ-ORDER",
                "substrate": "6025",
                "absorber": "Cr",
                "litho_node": "KrF",
                "max_defect_spec": "60nm",
                "eval_time": "2026-12-06T08:00:00Z",
            }
        )
        # Construct a synthetic blank hitting multiple conflicting rules simultaneously:
        # pinhole_count=2 (BLOCK_DISPATCH), particle=0.05 (REWORK_RECLEAN), near expiry (CONDITIONAL_ALLOW)
        multi_hit_blank = BlankLotRecord(
            blank_id="QB-SYNTH-CONFLICT",
            substrate_code="6025",
            absorber_family="CR_BINARY",
            litho_node="KrF",
            resist_grade="CA_KRF",
            coating_vendor="ULCOAT",
            quartz_grade="SYNTHETIC_STD",
            pellicle_grade="DUV_248",
            flatness_tir_nm=280.0,
            birefringence_nm_cm=1.4,
            transmission_pct=0.05,
            defect_floor_nm=45.0,
            pinhole_count=2,
            max_pinhole_nm=32.0,
            particle_per_cm2=0.05,
            resist_coated_utc="2026-11-27T00:00:00Z",
            resist_shelf_hours=240.0,
            hist_writes=50,
            hist_passes=48,
            exposure_position=1,
            propensity=0.5,
            cassette_id="SMIF-DUV-D4",
        )
        # Allow pinhole cap=5 on request so policy rules (not request synthetic cap) arbitrate
        relaxed_intent = self.lexer.normalize(
            {
                "request_id": "REQ-ORDER-RELAX",
                "substrate": "6025",
                "absorber": "Cr",
                "litho_node": "KrF",
                "max_defect_spec": "60nm",
                "max_pinhole_count": 5,
                "eval_time": "2026-12-06T08:00:00Z",
            }
        )
        gate_fwd = PinholeShelfGateService(self.rules, config_hash="hash-fwd")
        gate_rev = PinholeShelfGateService(list(reversed(self.rules)), config_hash="hash-rev")

        v_fwd = gate_fwd.screen_blank(multi_hit_blank, relaxed_intent)
        v_rev = gate_rev.screen_blank(multi_hit_blank, relaxed_intent)
        self.assertEqual(v_fwd.winning_rule_id, "RULE-PINHOLE-TOP-BLK")
        self.assertEqual(v_fwd.action, "BLOCK_DISPATCH")
        self.assertEqual(v_fwd.winning_rule_id, v_rev.winning_rule_id)
        self.assertEqual(v_fwd.action, v_rev.action)
        self.assertFalse(v_fwd.allowed_for_dispatch)
        self.assertGreaterEqual(len(v_fwd.matched_rule_ids), 3)
        self.assertEqual(intent.max_pinhole_count, 0)

    def test_resist_shelf_life_half_open_boundary_blocks_at_exact_expiry(self) -> None:
        gate = PinholeShelfGateService(self.rules, config_hash="hash-shelf")
        # Coated 2026-11-29T08:00:00Z with 168h shelf life -> expires at 2026-12-06T08:00:00Z
        boundary_blank = BlankLotRecord.from_dict(
            {
                **self.blanks["QB-6025-MOSI-001"].to_dict(),
                "blank_id": "QB-EXP-BOUNDARY",
                "resist_coated_utc": "2026-11-29T08:00:00Z",
                "resist_shelf_hours": 168.0,
            }
        )
        before_expiry = self.lexer.normalize(
            {
                "request_id": "REQ-BEFORE",
                "substrate": "6025",
                "absorber": "MoSi",
                "litho_node": "ArFi",
                "max_defect_spec": "40nm",
                "eval_time": "2026-12-06T07:59:59Z",
            }
        )
        at_expiry = self.lexer.normalize(
            {
                "request_id": "REQ-AT",
                "substrate": "6025",
                "absorber": "MoSi",
                "litho_node": "ArFi",
                "max_defect_spec": "40nm",
                "eval_time": "2026-12-06T08:00:00Z",
            }
        )
        v_before = gate.screen_blank(boundary_blank, before_expiry)
        v_at = gate.screen_blank(boundary_blank, at_expiry)
        self.assertTrue(v_before.allowed_for_dispatch)
        self.assertFalse(v_at.allowed_for_dispatch)
        self.assertEqual(v_at.reason_code, "RESIST_SHELF_LIFE_EXPIRED")

    def test_uncoated_blank_bypasses_resist_expiry_check(self) -> None:
        gate = PinholeShelfGateService(self.rules, config_hash="hash-uncoat")
        intent = self.lexer.normalize(
            {
                "request_id": "REQ-UNCOAT",
                "substrate": "6025",
                "absorber": "MoSi",
                "litho_node": "ArFi",
                "max_defect_spec": "40nm",
                "eval_time": "2026-12-06T08:00:00Z",
            }
        )
        verdict = gate.screen_blank(self.blanks["QB-6025-MOSI-UNCOAT"], intent)
        self.assertTrue(verdict.allowed_for_dispatch)
        self.assertIsNone(verdict.resist_age_hours)

    def test_config_hash_cache_hits_and_clears_on_invalidation(self) -> None:
        gate = PinholeShelfGateService(self.rules, config_hash="hash-v1")
        intent = self.lexer.normalize(
            {
                "request_id": "REQ-CACHE",
                "substrate": "6025",
                "absorber": "MoSi",
                "litho_node": "ArFi",
                "max_defect_spec": "40nm",
            }
        )
        blank = self.blanks["QB-6025-MOSI-001"]
        first = gate.screen_blank(blank, intent)
        second = gate.screen_blank(blank, intent)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        gate.invalidate_cache("hash-v2")
        third = gate.screen_blank(blank, intent)
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.config_hash, "hash-v2")
        self.assertEqual(gate.cache_stats()["invalidations"], 1)

    def test_effective_time_half_open_interval_ignores_expired_rule(self) -> None:
        expired_rule = GateRule.from_dict(
            {
                "rule_id": "RULE-OLD-WINDOW",
                "action": "BLOCK_DISPATCH",
                "priority": 200,
                "severity_weight": 1.0,
                "reason_code": "OLD_BAN",
                "effective_from_utc": "2026-01-01T00:00:00Z",
                "effective_until_utc": "2026-12-06T08:00:00Z",
                "condition": {"max_particle_per_cm2": 0.001},
            }
        )
        gate = PinholeShelfGateService([expired_rule], config_hash="hash-win")
        intent = self.lexer.normalize(
            {
                "request_id": "REQ-WIN",
                "substrate": "6025",
                "absorber": "MoSi",
                "litho_node": "ArFi",
                "max_defect_spec": "40nm",
                "eval_time": "2026-12-06T08:00:00Z",
            }
        )
        verdict = gate.screen_blank(self.blanks["QB-6025-MOSI-001"], intent)
        self.assertTrue(verdict.allowed_for_dispatch)
        self.assertEqual(verdict.winning_rule_id, "DEFAULT_PASS")

    def test_batch_screening_separates_approved_and_blocked_lots(self) -> None:
        gate = PinholeShelfGateService(self.rules, config_hash="hash-batch")
        intent = self.lexer.normalize(
            {
                "request_id": "REQ-BATCH",
                "substrate": "6025",
                "absorber": "MoSi",
                "litho_node": "ArFi",
                "max_defect_spec": "60nm",
                "eval_time": "2026-12-06T08:00:00Z",
            }
        )
        subset = [
            self.blanks["QB-6025-MOSI-001"],
            self.blanks["QB-6025-MOSI-EXP"],
            self.blanks["QB-6025-CR-PIN"],
        ]
        summary = gate.screen_batch(subset, intent)
        self.assertEqual(summary.approved_blank_ids, ("QB-6025-MOSI-001",))
        blocked_ids = {v.blank_id for v in summary.blocked_verdicts}
        self.assertEqual(blocked_ids, {"QB-6025-MOSI-EXP", "QB-6025-CR-PIN"})


if __name__ == "__main__":
    unittest.main()
