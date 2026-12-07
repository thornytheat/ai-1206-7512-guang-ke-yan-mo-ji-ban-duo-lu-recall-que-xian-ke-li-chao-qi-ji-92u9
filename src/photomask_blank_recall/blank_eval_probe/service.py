"""Offline Recall@k, NDCG@k, and MRR evaluator with safe degenerate slice handling."""

from __future__ import annotations

import math
from typing import Any, Sequence

from photomask_blank_recall.blank_eval_probe.contracts import (
    BucketEvalSummary,
    EvalAggregateReport,
    EvalQuerySlice,
    SliceEvalOutcome,
)

STATUS_OK = "OK"
STATUS_EMPTY_RELEVANT = "EMPTY_RELEVANT_SET"
STATUS_EMPTY_PREDICTIONS = "EMPTY_PREDICTIONS"
STATUS_ALL_NEGATIVE_BUCKET = "ALL_NEGATIVE_BUCKET"


def _dedup_preserve_order(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


class BlankEvalProbeService:
    """Computes Recall@k, NDCG@k, and MRR without zero-division or bucket contamination."""

    def __init__(self, default_k: int = 3) -> None:
        self.default_k = max(1, int(default_k))

    @staticmethod
    def _dcg_at_k(relevances: Sequence[float]) -> float:
        total = 0.0
        for rank, rel in enumerate(relevances, start=1):
            if rel > 0.0:
                total += (math.pow(2.0, rel) - 1.0) / math.log2(rank + 1.0)
        return total

    def evaluate_slice(self, query_slice: EvalQuerySlice, k: int | None = None) -> SliceEvalOutcome:
        """Evaluate one query slice and classify empty-relevant, empty-pred, or all-negative states."""
        cutoff = max(1, int(k if k is not None else self.default_k))
        positive_rel = {doc_id: grade for doc_id, grade in query_slice.relevance_grades.items() if grade > 0.0}
        if not positive_rel:
            for doc_id in query_slice.relevant_ids:
                positive_rel[doc_id] = 1.0

        rel_count = len(positive_rel)
        preds_dedup = _dedup_preserve_order(query_slice.predicted_ids)
        pred_count = len(preds_dedup)

        if rel_count == 0:
            return SliceEvalOutcome(
                query_id=query_slice.query_id,
                bucket=query_slice.bucket,
                status_code=STATUS_EMPTY_RELEVANT,
                recall_at_k=0.0,
                ndcg_at_k=0.0,
                mrr_at_k=0.0,
                hits_at_k=0,
                relevant_count=0,
                predicted_count=pred_count,
                included_in_macro=False,
            )

        if pred_count == 0:
            return SliceEvalOutcome(
                query_id=query_slice.query_id,
                bucket=query_slice.bucket,
                status_code=STATUS_EMPTY_PREDICTIONS,
                recall_at_k=0.0,
                ndcg_at_k=0.0,
                mrr_at_k=0.0,
                hits_at_k=0,
                relevant_count=rel_count,
                predicted_count=0,
                included_in_macro=True,
            )

        top_preds = preds_dedup[:cutoff]
        gains = [positive_rel.get(doc_id, 0.0) for doc_id in top_preds]
        hits = sum(1 for g in gains if g > 0.0)

        if hits == 0:
            return SliceEvalOutcome(
                query_id=query_slice.query_id,
                bucket=query_slice.bucket,
                status_code=STATUS_ALL_NEGATIVE_BUCKET,
                recall_at_k=0.0,
                ndcg_at_k=0.0,
                mrr_at_k=0.0,
                hits_at_k=0,
                relevant_count=rel_count,
                predicted_count=pred_count,
                included_in_macro=True,
            )

        recall = hits / float(rel_count)
        dcg = self._dcg_at_k(gains)
        ideal_gains = sorted(positive_rel.values(), reverse=True)[:cutoff]
        idcg = self._dcg_at_k(ideal_gains)
        ndcg = (dcg / idcg) if idcg > 0.0 else 0.0

        mrr = 0.0
        for rank, g in enumerate(gains, start=1):
            if g > 0.0:
                mrr = 1.0 / float(rank)
                break

        return SliceEvalOutcome(
            query_id=query_slice.query_id,
            bucket=query_slice.bucket,
            status_code=STATUS_OK,
            recall_at_k=recall,
            ndcg_at_k=ndcg,
            mrr_at_k=mrr,
            hits_at_k=hits,
            relevant_count=rel_count,
            predicted_count=pred_count,
            included_in_macro=True,
        )

    def evaluate_batch(
        self,
        slices: Sequence[EvalQuerySlice | dict[str, Any]],
        k: int | None = None,
    ) -> EvalAggregateReport:
        """Evaluate all slices, aggregate valid macro means, and summarize edge buckets."""
        cutoff = max(1, int(k if k is not None else self.default_k))
        parsed = [
            s if isinstance(s, EvalQuerySlice) else EvalQuerySlice.from_dict(s)
            for s in slices
        ]
        outcomes = [self.evaluate_slice(s, k=cutoff) for s in parsed]

        status_counts: dict[str, int] = {
            STATUS_OK: 0,
            STATUS_EMPTY_RELEVANT: 0,
            STATUS_EMPTY_PREDICTIONS: 0,
            STATUS_ALL_NEGATIVE_BUCKET: 0,
        }
        by_bucket: dict[str, list[SliceEvalOutcome]] = {}
        for out in outcomes:
            status_counts[out.status_code] = status_counts.get(out.status_code, 0) + 1
            by_bucket.setdefault(out.bucket, []).append(out)

        valid_global = [o for o in outcomes if o.included_in_macro]
        denom = len(valid_global)
        macro_recall = (sum(o.recall_at_k for o in valid_global) / denom) if denom > 0 else 0.0
        macro_ndcg = (sum(o.ndcg_at_k for o in valid_global) / denom) if denom > 0 else 0.0
        macro_mrr = (sum(o.mrr_at_k for o in valid_global) / denom) if denom > 0 else 0.0

        bucket_summaries: list[BucketEvalSummary] = []
        for bucket_name in sorted(by_bucket):
            items = by_bucket[bucket_name]
            b_valid = [o for o in items if o.included_in_macro]
            b_denom = len(b_valid)
            bucket_summaries.append(
                BucketEvalSummary(
                    bucket=bucket_name,
                    total_slices=len(items),
                    valid_slices=b_denom,
                    empty_relevant_slices=sum(1 for o in items if o.status_code == STATUS_EMPTY_RELEVANT),
                    empty_prediction_slices=sum(1 for o in items if o.status_code == STATUS_EMPTY_PREDICTIONS),
                    all_negative_slices=sum(1 for o in items if o.status_code == STATUS_ALL_NEGATIVE_BUCKET),
                    macro_recall_at_k=(sum(o.recall_at_k for o in b_valid) / b_denom) if b_denom > 0 else 0.0,
                    macro_ndcg_at_k=(sum(o.ndcg_at_k for o in b_valid) / b_denom) if b_denom > 0 else 0.0,
                    macro_mrr_at_k=(sum(o.mrr_at_k for o in b_valid) / b_denom) if b_denom > 0 else 0.0,
                )
            )

        return EvalAggregateReport(
            k=cutoff,
            total_slices=len(outcomes),
            valid_macro_denominator=denom,
            status_counts=status_counts,
            macro_recall_at_k=macro_recall,
            macro_ndcg_at_k=macro_ndcg,
            macro_mrr_at_k=macro_mrr,
            bucket_summaries=tuple(bucket_summaries),
            slice_outcomes=tuple(outcomes),
        )
