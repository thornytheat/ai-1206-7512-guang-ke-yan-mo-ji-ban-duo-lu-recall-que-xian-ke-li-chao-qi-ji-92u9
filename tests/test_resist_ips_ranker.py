"""Unit tests for IPS debiasing, shifted Softmax +/-500 stability, and batch invariance."""

from __future__ import annotations

import json
import math
import unittest
from pathlib import Path

from photomask_blank_recall.blank_multi_hit import (
    BlankLotRecord,
    BlankMultiHitService,
    FusedBlankCandidate,
)
from photomask_blank_recall.mask_intent_lexer import MaskIntentLexerService
from photomask_blank_recall.resist_ips_ranker import (
    IpsRankerConfig,
    ResistIpsRankerService,
    decimal_reference_logsumexp,
    decimal_reference_softmax,
    shifted_logsumexp,
    shifted_softmax,
)


def _load_catalog() -> list[BlankLotRecord]:
    cfg = Path(__file__).resolve().parents[1] / "configs" / "quartz_blanks_seed.json"
    doc = json.loads(cfg.read_text(encoding="utf-8"))
    return [BlankLotRecord.from_dict(item) for item in doc["blanks"]]


class TestResistIpsRanker(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = _load_catalog()
        self.multi_hit = BlankMultiHitService(self.catalog)
        self.lexer = MaskIntentLexerService()
        self.config = IpsRankerConfig(min_propensity=0.05, temperature=1.25, ood_energy_ceiling=-1.10)
        self.ranker = ResistIpsRankerService(self.config, config_hash="rank-v1")

    def test_extreme_logits_match_decimal_oracle(self) -> None:
        extreme = [500.0, 499.4, -500.0, 0.0, 498.1]
        for temp in (0.8, 1.25, 2.5):
            lse = shifted_logsumexp(extreme, temperature=temp)
            ref_lse = decimal_reference_logsumexp(extreme, temperature=temp, prec=60)
            self.assertTrue(math.isfinite(lse))
            self.assertLess(abs(lse - ref_lse), 1e-6)

            probs = shifted_softmax(extreme, temperature=temp)
            ref_probs = decimal_reference_softmax(extreme, temperature=temp, prec=60)
            self.assertAlmostEqual(sum(probs), 1.0, places=9)
            for p, rp in zip(probs, ref_probs):
                self.assertTrue(math.isfinite(p))
                self.assertLess(abs(p - rp), 1e-6)

    def test_batch_invariance_padded_eight_vs_single(self) -> None:
        intent_a = self.lexer.normalize({"request_id": "REQ-B1", "raw_query": "6025 MoSi ArFi"})
        intent_b = self.lexer.normalize({"request_id": "REQ-B2", "raw_query": "6025 Cr KrF"})
        cands_a = list(self.multi_hit.recall(intent_a, top_k=3).candidates)
        cands_b = list(self.multi_hit.recall(intent_b, top_k=7).candidates)

        single_res = self.ranker.rank_candidates("REQ-B1", cands_a, is_out_of_domain=False)
        batch_res = self.ranker.rank_batch(
            [
                ("REQ-B1", cands_a, False),
                ("REQ-B2", cands_b, False),
                ("REQ-B3", cands_a[:1], False),
                ("REQ-B4", cands_b[:2], False),
                ("REQ-B5", cands_a[:2], False),
                ("REQ-B6", cands_b[:4], False),
                ("REQ-B7", cands_a, False),
                ("REQ-B8", cands_b[:5], False),
            ],
            pad_to=8,
        )
        self.assertEqual(len(batch_res), 8)
        padded_a = batch_res[0]
        self.assertEqual(
            [x.blank_id for x in single_res.ranked_candidates],
            [x.blank_id for x in padded_a.ranked_candidates],
        )
        self.assertLess(abs(single_res.helmholtz_free_energy - padded_a.helmholtz_free_energy), 1e-9)
        for s_item, p_item in zip(single_res.ranked_candidates, padded_a.ranked_candidates):
            self.assertLess(abs(s_item.debiased_logit - p_item.debiased_logit), 1e-9)
            self.assertLess(abs(s_item.calibrated_prob - p_item.calibrated_prob), 1e-9)

    def test_ips_debiasing_lifts_low_propensity_high_relevance_blank(self) -> None:
        # Two blanks with identical fused relevance; tail blank has lower propensity (0.12 vs 0.85).
        base = self.catalog[0]
        head_blank = BlankLotRecord.from_dict({**base.to_dict(), "blank_id": "QB-HEAD", "propensity": 0.85, "exposure_position": 1})
        tail_blank = BlankLotRecord.from_dict({**base.to_dict(), "blank_id": "QB-TAIL", "propensity": 0.12, "exposure_position": 7})
        fused_cands = [
            FusedBlankCandidate(blank=head_blank, fused_score=0.82, rrf_component=0.82, quantile_component=0.82, channel_cards=()),
            FusedBlankCandidate(blank=tail_blank, fused_score=0.82, rrf_component=0.82, quantile_component=0.82, channel_cards=()),
        ]
        ranked = self.ranker.rank_candidates("REQ-IPS", fused_cands)
        self.assertEqual(ranked.ranked_candidates[0].blank_id, "QB-TAIL")
        self.assertGreater(ranked.ranked_candidates[0].ips_weight, ranked.ranked_candidates[1].ips_weight)

    def test_propensity_clipped_at_min_propensity(self) -> None:
        base = self.catalog[0]
        tiny_prop = BlankLotRecord.from_dict({**base.to_dict(), "blank_id": "QB-TINY-P", "propensity": 0.0001})
        fused = [FusedBlankCandidate(blank=tiny_prop, fused_score=0.75, rrf_component=0.75, quantile_component=0.75, channel_cards=())]
        ranked = self.ranker.rank_candidates("REQ-CLIP", fused)
        item = ranked.ranked_candidates[0]
        self.assertAlmostEqual(item.effective_propensity, 0.05, places=6)
        self.assertAlmostEqual(item.ips_weight, 20.0, places=6)

    def test_helmholtz_energy_and_domain_ood_rejection(self) -> None:
        base = self.catalog[0]
        weak = FusedBlankCandidate(
            blank=BlankLotRecord.from_dict({**base.to_dict(), "blank_id": "QB-WEAK", "propensity": 0.9, "particle_per_cm2": 0.15}),
            fused_score=0.05,
            rrf_component=0.05,
            quantile_component=0.05,
            channel_cards=(),
        )
        energy_ood = self.ranker.rank_candidates("REQ-OOD-E", [weak], is_out_of_domain=False)
        self.assertTrue(energy_ood.ood_rejected)
        self.assertEqual(energy_ood.ood_reason, "HELMHOLTZ_ENERGY_ABOVE_CEILING")

        domain_ood = self.ranker.rank_candidates("REQ-OOD-D", [weak], is_out_of_domain=True)
        self.assertTrue(domain_ood.ood_rejected)
        self.assertEqual(domain_ood.ood_reason, "NO_PHOTOMASK_DOMAIN_SIGNAL")

    def test_config_hash_cache_clears_on_invalidate(self) -> None:
        intent = self.lexer.normalize({"request_id": "REQ-RC", "raw_query": "6025 MoSi ArFi"})
        cands = list(self.multi_hit.recall(intent, top_k=4).candidates)
        first = self.ranker.rank_candidates("REQ-RC", cands)
        second = self.ranker.rank_candidates("REQ-RC", cands)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        self.ranker.invalidate_cache("rank-v2", IpsRankerConfig(temperature=2.0))
        third = self.ranker.rank_candidates("REQ-RC", cands)
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.config_hash, "rank-v2")


if __name__ == "__main__":
    unittest.main()
