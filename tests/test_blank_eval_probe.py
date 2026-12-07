"""Unit tests for offline Recall@k, NDCG@k, and MRR evaluation with edge-slice safety."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from photomask_blank_recall.blank_eval_probe import (
    BlankEvalProbeService,
    EvalQuerySlice,
)
from photomask_blank_recall.blank_eval_probe.service import (
    STATUS_ALL_NEGATIVE_BUCKET,
    STATUS_EMPTY_PREDICTIONS,
    STATUS_EMPTY_RELEVANT,
    STATUS_OK,
)


class TestBlankEvalProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.probe = BlankEvalProbeService(default_k=3)

    def test_degenerate_slices_isolated_safely(self) -> None:
        benchmark = Path(__file__).resolve().parents[1] / "sample_data" / "blank_eval_benchmark.json"
        doc = json.loads(benchmark.read_text(encoding="utf-8"))
        report = self.probe.evaluate_batch(doc["slices"], k=int(doc["k"]))

        self.assertEqual(report.total_slices, 5)
        self.assertEqual(report.valid_macro_denominator, 4)
        self.assertEqual(report.status_counts[STATUS_OK], 2)
        self.assertEqual(report.status_counts[STATUS_EMPTY_RELEVANT], 1)
        self.assertEqual(report.status_counts[STATUS_EMPTY_PREDICTIONS], 1)
        self.assertEqual(report.status_counts[STATUS_ALL_NEGATIVE_BUCKET], 1)

        by_qid = {o.query_id: o for o in report.slice_outcomes}
        self.assertFalse(by_qid["EV-EMPTY-REL-03"].included_in_macro)
        self.assertTrue(by_qid["EV-EMPTY-PRED-04"].included_in_macro)
        self.assertEqual(by_qid["EV-ALL-NEG-05"].recall_at_k, 0.0)
        self.assertEqual(by_qid["EV-ALL-NEG-05"].ndcg_at_k, 0.0)
        self.assertEqual(by_qid["EV-ALL-NEG-05"].mrr_at_k, 0.0)

    def test_exact_recall_ndcg_and_mrr_values(self) -> None:
        s = EvalQuerySlice(
            query_id="Q-EXACT",
            bucket="ArFi",
            predicted_ids=("D-MISS", "D-REL1", "D-REL2"),
            relevant_ids=("D-REL1", "D-REL2"),
        )
        out = self.probe.evaluate_slice(s, k=3)
        self.assertEqual(out.status_code, STATUS_OK)
        self.assertAlmostEqual(out.recall_at_k, 1.0, places=6)
        self.assertAlmostEqual(out.mrr_at_k, 0.5, places=6)
        # DCG = 1/log2(3) + 1/log2(4), IDCG = 1/log2(2) + 1/log2(3)
        self.assertGreater(out.ndcg_at_k, 0.65)
        self.assertLess(out.ndcg_at_k, 0.75)

    def test_duplicate_predictions_deduplicated_before_scoring(self) -> None:
        s = EvalQuerySlice(
            query_id="Q-DUP",
            bucket="EUV",
            predicted_ids=("D-REL1", "D-REL1", "D-OTHER"),
            relevant_ids=("D-REL1", "D-REL2"),
        )
        out = self.probe.evaluate_slice(s, k=3)
        self.assertEqual(out.hits_at_k, 1)
        self.assertAlmostEqual(out.recall_at_k, 0.5, places=6)

    def test_all_empty_relevant_batch_returns_zero_without_zero_division(self) -> None:
        report = self.probe.evaluate_batch(
            [
                {"query_id": "E1", "bucket": "B1", "predicted_ids": ["A"], "relevant_ids": []},
                {"query_id": "E2", "bucket": "B1", "predicted_ids": [], "relevant_ids": []},
            ],
            k=3,
        )
        self.assertEqual(report.valid_macro_denominator, 0)
        self.assertEqual(report.macro_recall_at_k, 0.0)
        self.assertEqual(report.macro_ndcg_at_k, 0.0)
        self.assertEqual(report.macro_mrr_at_k, 0.0)

    def test_graded_relevance_ndcg_rewards_higher_grade_at_rank_one(self) -> None:
        high_first = EvalQuerySlice(
            query_id="G1",
            bucket="Graded",
            predicted_ids=("D-3", "D-1"),
            relevant_ids=("D-3", "D-1"),
            relevance_grades={"D-3": 3.0, "D-1": 1.0},
        )
        low_first = EvalQuerySlice(
            query_id="G2",
            bucket="Graded",
            predicted_ids=("D-1", "D-3"),
            relevant_ids=("D-3", "D-1"),
            relevance_grades={"D-3": 3.0, "D-1": 1.0},
        )
        o1 = self.probe.evaluate_slice(high_first, k=2)
        o2 = self.probe.evaluate_slice(low_first, k=2)
        self.assertAlmostEqual(o1.ndcg_at_k, 1.0, places=6)
        self.assertLess(o2.ndcg_at_k, o1.ndcg_at_k)

    def test_bucket_summary_separates_valid_and_all_negative_counts(self) -> None:
        report = self.probe.evaluate_batch(
            [
                {"query_id": "Q1", "bucket": "Alpha", "predicted_ids": ["A"], "relevant_ids": ["A"]},
                {"query_id": "Q2", "bucket": "Beta", "predicted_ids": ["X"], "relevant_ids": ["Y"]},
            ],
            k=2,
        )
        by_b = {b.bucket: b for b in report.bucket_summaries}
        self.assertAlmostEqual(by_b["Alpha"].macro_recall_at_k, 1.0, places=6)
        self.assertEqual(by_b["Beta"].all_negative_slices, 1)
        self.assertAlmostEqual(by_b["Beta"].macro_recall_at_k, 0.0, places=6)


if __name__ == "__main__":
    unittest.main()
