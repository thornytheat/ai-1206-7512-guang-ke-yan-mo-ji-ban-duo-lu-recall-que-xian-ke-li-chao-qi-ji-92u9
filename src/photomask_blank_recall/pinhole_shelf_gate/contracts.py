"""Contracts for pinhole defect grading and resist shelf-life arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

ACTION_SEVERITY: dict[str, int] = {
    "BLOCK_DISPATCH": 4,
    "QUARANTINE_HOLD": 3,
    "REWORK_RECLEAN": 2,
    "CONDITIONAL_ALLOW": 1,
    "PASS": 0,
}


@dataclass(frozen=True)
class GateRule:
    """Declarative pinhole, particle, or resist shelf-life quarantine rule."""

    rule_id: str
    action: str
    priority: int
    severity_weight: float
    reason_code: str
    effective_from_utc: str
    effective_until_utc: str
    condition: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GateRule:
        action = str(data.get("action", "BLOCK_DISPATCH")).upper()
        if action not in ACTION_SEVERITY:
            raise ValueError(f"unsupported gate rule action: {action}")
        return cls(
            rule_id=str(data["rule_id"]),
            action=action,
            priority=int(data.get("priority", 50)),
            severity_weight=float(data.get("severity_weight", 0.5)),
            reason_code=str(data.get("reason_code", "POLICY_RULE_HIT")),
            effective_from_utc=str(data.get("effective_from_utc", "2026-01-01T00:00:00Z")),
            effective_until_utc=str(data.get("effective_until_utc", "2027-01-01T00:00:00Z")),
            condition=dict(data.get("condition") or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "action": self.action,
            "priority": self.priority,
            "severity_weight": self.severity_weight,
            "reason_code": self.reason_code,
            "effective_from_utc": self.effective_from_utc,
            "effective_until_utc": self.effective_until_utc,
            "condition": dict(self.condition),
        }


@dataclass(frozen=True)
class GateVerdict:
    """Arbitration verdict for a single photomask blank lot."""

    blank_id: str
    action: str
    allowed_for_dispatch: bool
    winning_rule_id: str
    reason_code: str
    resist_age_hours: float | None
    remaining_shelf_hours: float | None
    matched_rule_ids: tuple[str, ...]
    conflict_trace: tuple[str, ...]
    config_hash: str
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "blank_id": self.blank_id,
            "action": self.action,
            "allowed_for_dispatch": self.allowed_for_dispatch,
            "winning_rule_id": self.winning_rule_id,
            "reason_code": self.reason_code,
            "resist_age_hours": None if self.resist_age_hours is None else round(self.resist_age_hours, 4),
            "remaining_shelf_hours": None if self.remaining_shelf_hours is None else round(self.remaining_shelf_hours, 4),
            "matched_rule_ids": list(self.matched_rule_ids),
            "conflict_trace": list(self.conflict_trace),
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
        }


@dataclass(frozen=True)
class GateScreeningSummary:
    """Batch arbitration result separating approved blanks from blocked lots."""

    request_id: str
    eval_time_utc: str
    config_hash: str
    approved_blank_ids: tuple[str, ...]
    blocked_verdicts: tuple[GateVerdict, ...]
    all_verdicts: tuple[GateVerdict, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "eval_time_utc": self.eval_time_utc,
            "config_hash": self.config_hash,
            "approved_blank_ids": list(self.approved_blank_ids),
            "blocked_verdicts": [v.to_dict() for v in self.blocked_verdicts],
            "all_verdicts": [v.to_dict() for v in self.all_verdicts],
        }
