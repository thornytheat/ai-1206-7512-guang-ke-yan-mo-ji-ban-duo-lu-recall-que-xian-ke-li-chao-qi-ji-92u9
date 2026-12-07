"""Public facade for offline retrieval evaluation with empty-set and all-negative safety."""

from photomask_blank_recall.blank_eval_probe.contracts import (
    BucketEvalSummary,
    EvalAggregateReport,
    EvalQuerySlice,
    SliceEvalOutcome,
)
from photomask_blank_recall.blank_eval_probe.service import BlankEvalProbeService

__all__ = [
    "BlankEvalProbeService",
    "BucketEvalSummary",
    "EvalAggregateReport",
    "EvalQuerySlice",
    "SliceEvalOutcome",
]
