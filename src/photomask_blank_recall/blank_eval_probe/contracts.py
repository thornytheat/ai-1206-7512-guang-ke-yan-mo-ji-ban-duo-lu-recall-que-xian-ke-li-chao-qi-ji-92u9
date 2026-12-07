"""Contracts for offline photomask blank retrieval Recall@k, NDCG@k, and MRR evaluation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class EvalQuerySlice:
    """Single offline evaluation query with predicted ranking and ground-truth relevance."""

    query_id: str
    bucket: str
    predicted_ids: tuple[str, ...]
    relevant_ids: tuple[str, ...]
    relevance_grades: dict[str, float] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EvalQuerySlice:
        qid = str(data.get("query_id") or "").strip() or "Q-UNNAMED"
        bucket = str(data.get("bucket") or "default").strip() or "default"
        preds = tuple(str(x) for x in (data.get("predicted_ids") or ()))
        rels = tuple(str(x) for x in (data.get("relevant_ids") or ()))
        raw_grades = data.get("relevance_grades") or {}
        grades: dict[str, float] = {}
        for k, v in raw_grades.items():
            grades[str(k)] = max(0.0, float(v))
        if not grades:
            for r in rels:
                grades[r] = 1.0
        return cls(
            query_id=qid,
            bucket=bucket,
            predicted_ids=preds,
            relevant_ids=rels,
            relevance_grades=grades,
        )


@dataclass(frozen=True)
class SliceEvalOutcome:
    """Per-query metric outcome with explicit degenerate state classification."""

    query_id: str
    bucket: str
    status_code: str
    recall_at_k: float
    ndcg_at_k: float
    mrr_at_k: float
    hits_at_k: int
    relevant_count: int
    predicted_count: int
    included_in_macro: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "bucket": self.bucket,
            "status_code": self.status_code,
            "recall_at_k": round(self.recall_at_k, 6),
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "mrr_at_k": round(self.mrr_at_k, 6),
            "hits_at_k": self.hits_at_k,
            "relevant_count": self.relevant_count,
            "predicted_count": self.predicted_count,
            "included_in_macro": self.included_in_macro,
        }


@dataclass(frozen=True)
class BucketEvalSummary:
    """Per-bucket aggregated offline retrieval metrics and slice status counts."""

    bucket: str
    total_slices: int
    valid_slices: int
    empty_relevant_slices: int
    empty_prediction_slices: int
    all_negative_slices: int
    macro_recall_at_k: float
    macro_ndcg_at_k: float
    macro_mrr_at_k: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "total_slices": self.total_slices,
            "valid_slices": self.valid_slices,
            "empty_relevant_slices": self.empty_relevant_slices,
            "empty_prediction_slices": self.empty_prediction_slices,
            "all_negative_slices": self.all_negative_slices,
            "macro_recall_at_k": round(self.macro_recall_at_k, 6),
            "macro_ndcg_at_k": round(self.macro_ndcg_at_k, 6),
            "macro_mrr_at_k": round(self.macro_mrr_at_k, 6),
        }


@dataclass(frozen=True)
class EvalAggregateReport:
    """Top-level offline evaluation report across all slices and edge buckets."""

    k: int
    total_slices: int
    valid_macro_denominator: int
    status_counts: dict[str, int]
    macro_recall_at_k: float
    macro_ndcg_at_k: float
    macro_mrr_at_k: float
    bucket_summaries: tuple[BucketEvalSummary, ...]
    slice_outcomes: tuple[SliceEvalOutcome, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "total_slices": self.total_slices,
            "valid_macro_denominator": self.valid_macro_denominator,
            "status_counts": dict(self.status_counts),
            "macro_recall_at_k": round(self.macro_recall_at_k, 6),
            "macro_ndcg_at_k": round(self.macro_ndcg_at_k, 6),
            "macro_mrr_at_k": round(self.macro_mrr_at_k, 6),
            "bucket_summaries": [b.to_dict() for b in self.bucket_summaries],
            "slice_outcomes": [s.to_dict() for s in self.slice_outcomes],
        }
