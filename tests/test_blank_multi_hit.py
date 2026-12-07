"""Unit tests for three-channel quartz blank recall and RRF quantile calibration."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from photomask_blank_recall.blank_multi_hit import (
    BlankLotRecord,
    BlankMultiHitService,
)
from photomask_blank_recall.blank_multi_hit.service import compute_empirical_quantiles
from photomask_blank_recall.mask_intent_lexer import MaskIntentLexerService


def _load_seed_catalog() -> list[BlankLotRecord]:
    cfg = Path(__file__).resolve().parents[1] / "configs" / "quartz_blanks_seed.json"
    doc = json.loads(cfg.read_text(encoding="utf-8"))
    return [BlankLotRecord.from_dict(item) for item in doc["blanks"]]


class TestBlankMultiHit(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = _load_seed_catalog()
        self.service = BlankMultiHitService(self.catalog, rrf_k=40)
        self.lexer = MaskIntentLexerService()

    def test_hundredx_channel_scaling_does_not_change_ranking(self) -> None:
        baseline_channels = {
            "flatness_biref": {
                "QB-6025-MOSI-001": 0.91,
                "QB-6025-MOSI-002": 0.85,
                "QB-6025-CR-004": 0.42,
                "QB-5009-CR-009": 0.10,
            },
            "resist_bm25": {
                "QB-6025-MOSI-001": 1.2,
                "QB-6025-MOSI-002": 3.4,
                "QB-6025-CR-004": 2.9,
                "QB-5009-CR-009": 0.2,
            },
            "shop_yield": {
                "QB-6025-MOSI-001": 0.88,
                "QB-6025-MOSI-002": 0.94,
                "QB-6025-CR-004": 0.91,
                "QB-5009-CR-009": 0.70,
            },
        }
        scaled_channels = {
            "flatness_biref": {k: v * 100.0 for k, v in baseline_channels["flatness_biref"].items()},
            "resist_bm25": dict(baseline_channels["resist_bm25"]),
            "shop_yield": dict(baseline_channels["shop_yield"]),
        }
        pool = [b for b in self.catalog if b.blank_id in baseline_channels["flatness_biref"]]
        base_res = self.service.fuse_precomputed_channels("R-BASE", baseline_channels, top_k=4, blanks_override=pool)
        scaled_res = self.service.fuse_precomputed_channels("R-SCALED", scaled_channels, top_k=4, blanks_override=pool)

        self.assertEqual(
            [c.blank.blank_id for c in base_res.candidates],
            [c.blank.blank_id for c in scaled_res.candidates],
        )
        for a, b in zip(base_res.candidates, scaled_res.candidates):
            self.assertAlmostEqual(a.fused_score, b.fused_score, places=10)
            self.assertAlmostEqual(a.quantile_component, b.quantile_component, places=10)

    def test_euv_recall_ranks_tabn_euv_blanks_at_top(self) -> None:
        intent = self.lexer.normalize(
            {
                "request_id": "REQ-EUV",
                "raw_query": "6025 TaBN EUV 13.5nm CAR_EUV",
                "max_defect_spec": "20nm",
            }
        )
        res = self.service.recall(intent, top_k=5)
        top_ids = [c.blank.blank_id for c in res.candidates[:2]]
        self.assertIn("QB-6025-EUV-006", top_ids)
        self.assertIn("QB-6025-EUV-PART", top_ids)

    def test_arfi_mosi_recall_includes_tail_exposure_gem(self) -> None:
        intent = self.lexer.normalize(
            {
                "request_id": "REQ-ARFI",
                "raw_query": "6025 MoSi ArFi 193i",
                "max_defect_spec": "30nm",
            }
        )
        res = self.service.recall(intent, top_k=6)
        recalled_ids = [c.blank.blank_id for c in res.candidates]
        self.assertIn("QB-6025-MOSI-001", recalled_ids[:4])
        self.assertIn("QB-6025-MOSI-002", recalled_ids[:4])

    def test_empirical_quantile_handles_ties_and_singletons(self) -> None:
        self.assertEqual(compute_empirical_quantiles({}), {})
        self.assertEqual(compute_empirical_quantiles({"ONLY": 5.0}), {"ONLY": 1.0})
        tied = compute_empirical_quantiles({"A": 1.0, "B": 2.0, "C": 2.0, "D": 5.0})
        self.assertAlmostEqual(tied["A"], 0.0, places=6)
        self.assertAlmostEqual(tied["B"], 0.5, places=6)
        self.assertAlmostEqual(tied["C"], 0.5, places=6)
        self.assertAlmostEqual(tied["D"], 1.0, places=6)

    def test_empty_catalog_returns_empty_recall_safely(self) -> None:
        empty_svc = BlankMultiHitService([])
        intent = self.lexer.normalize({"request_id": "REQ-EMPTY", "substrate": "6025"})
        res = empty_svc.recall(intent, top_k=5)
        self.assertEqual(res.total_catalog_size, 0)
        self.assertEqual(res.candidates, ())

    def test_channel_evidence_cards_attached_to_every_candidate(self) -> None:
        intent = self.lexer.normalize({"request_id": "REQ-CARDS", "raw_query": "6025 Cr KrF"})
        res = self.service.recall(intent, top_k=4)
        self.assertEqual(len(res.candidates), 4)
        for cand in res.candidates:
            names = [card.channel_name for card in cand.channel_cards]
            self.assertEqual(names, ["flatness_biref", "resist_bm25", "shop_yield"])
            for card in cand.channel_cards:
                self.assertGreaterEqual(card.quantile_score, 0.0)
                self.assertLessEqual(card.quantile_score, 1.0)
                self.assertGreaterEqual(card.rank, 1)


if __name__ == "__main__":
    unittest.main()
