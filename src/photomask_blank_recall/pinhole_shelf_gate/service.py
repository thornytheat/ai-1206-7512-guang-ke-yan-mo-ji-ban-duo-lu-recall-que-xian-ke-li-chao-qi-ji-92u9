"""Pinhole defect grading and resist shelf-life arbitration with priority total order."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Sequence

from photomask_blank_recall.blank_multi_hit.contracts import BlankLotRecord
from photomask_blank_recall.mask_intent_lexer.contracts import NormalizedMaskIntent
from photomask_blank_recall.pinhole_shelf_gate.contracts import (
    ACTION_SEVERITY,
    GateRule,
    GateScreeningSummary,
    GateVerdict,
)


def _parse_iso_epoch(ts: str) -> float:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).timestamp()


def _rule_sort_key(rule: GateRule) -> tuple[int, int, float, str, str]:
    """Total order ensuring rule-list permutation never flips the winning verdict."""
    return (
        -ACTION_SEVERITY.get(rule.action, 0),
        -rule.priority,
        -rule.severity_weight,
        rule.effective_from_utc,
        rule.rule_id,
    )


class PinholeShelfGateService:
    """Screens quartz mask blanks against pinhole, particle, and resist shelf-life rules."""

    def __init__(self, rules: Sequence[GateRule], config_hash: str) -> None:
        self._rules: tuple[GateRule, ...] = tuple(rules)
        self._config_hash: str = config_hash
        self._cache: dict[tuple[str, str, str, int, float], GateVerdict] = {}
        self._cache_hits = 0
        self._cache_misses = 0
        self._invalidations = 0

    @property
    def config_hash(self) -> str:
        return self._config_hash

    @property
    def rules(self) -> tuple[GateRule, ...]:
        return self._rules

    def invalidate_cache(
        self,
        new_config_hash: str,
        rules: Sequence[GateRule] | None = None,
    ) -> None:
        """Drop all cached verdicts when policy revision or rules change."""
        self._cache.clear()
        self._config_hash = new_config_hash
        if rules is not None:
            self._rules = tuple(rules)
        self._invalidations += 1

    def cache_stats(self) -> dict[str, Any]:
        return {
            "config_hash": self._config_hash,
            "entries": len(self._cache),
            "hits": self._cache_hits,
            "misses": self._cache_misses,
            "invalidations": self._invalidations,
        }

    @staticmethod
    def _compute_resist_shelf(
        blank: BlankLotRecord,
        eval_epoch_sec: float,
    ) -> tuple[float | None, float | None]:
        if blank.resist_grade.upper() == "UNCOATED" or not blank.resist_coated_utc.strip():
            return None, None
        coated_epoch = _parse_iso_epoch(blank.resist_coated_utc)
        age_hours = (eval_epoch_sec - coated_epoch) / 3600.0
        remaining_hours = blank.resist_shelf_hours - age_hours
        return age_hours, remaining_hours

    @staticmethod
    def _rule_matches(
        rule: GateRule,
        blank: BlankLotRecord,
        eval_epoch_sec: float,
        remaining_hours: float | None,
    ) -> bool:
        start_epoch = _parse_iso_epoch(rule.effective_from_utc)
        end_epoch = _parse_iso_epoch(rule.effective_until_utc)
        # Half-open effective interval [effective_from_utc, effective_until_utc)
        if not (start_epoch <= eval_epoch_sec < end_epoch):
            return False
        cond = rule.condition

        absorbers = cond.get("absorber_families")
        if absorbers and blank.absorber_family not in absorbers:
            return False
        lithos = cond.get("litho_nodes")
        if lithos and blank.litho_node not in lithos:
            return False

        if cond.get("check_resist_expiry"):
            if remaining_hours is None:
                return False
            grace = float(cond.get("grace_hours", 0.0))
            # Half-open shelf life: at remaining_hours <= -grace, expired.
            if remaining_hours <= -grace:
                return True
            return False

        if "max_pinhole_count" in cond:
            max_ph = int(cond["max_pinhole_count"])
            min_nm = float(cond.get("min_pinhole_nm", 0.0))
            if blank.pinhole_count > max_ph and blank.max_pinhole_nm >= min_nm:
                return True
            return False

        if "max_particle_per_cm2" in cond:
            max_part = float(cond["max_particle_per_cm2"])
            if blank.particle_per_cm2 > max_part:
                return True
            return False

        if "min_remaining_shelf_hours" in cond or "max_remaining_shelf_hours" in cond:
            if remaining_hours is None:
                return False
            lo = float(cond.get("min_remaining_shelf_hours", -1e9))
            hi = float(cond.get("max_remaining_shelf_hours", 1e9))
            return lo <= remaining_hours < hi

        return False

    @staticmethod
    def _blank_fingerprint(blank: BlankLotRecord) -> str:
        payload = json.dumps(blank.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def screen_blank(
        self,
        blank: BlankLotRecord,
        intent: NormalizedMaskIntent,
    ) -> GateVerdict:
        """Arbitrate pinhole, particle, resist shelf-life, and request defect bounds."""
        fp = self._blank_fingerprint(blank)
        cache_key = (
            self._config_hash,
            fp,
            intent.eval_time_utc,
            intent.max_pinhole_count,
            round(intent.max_defect_nm, 4),
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._cache_hits += 1
            return GateVerdict(
                blank_id=cached.blank_id,
                action=cached.action,
                allowed_for_dispatch=cached.allowed_for_dispatch,
                winning_rule_id=cached.winning_rule_id,
                reason_code=cached.reason_code,
                resist_age_hours=cached.resist_age_hours,
                remaining_shelf_hours=cached.remaining_shelf_hours,
                matched_rule_ids=cached.matched_rule_ids,
                conflict_trace=cached.conflict_trace,
                config_hash=cached.config_hash,
                cache_hit=True,
            )

        self._cache_misses += 1
        age_hours, remaining_hours = self._compute_resist_shelf(blank, intent.eval_epoch_sec)

        matched: list[GateRule] = []
        for rule in self._rules:
            if self._rule_matches(rule, blank, intent.eval_epoch_sec, remaining_hours):
                matched.append(rule)

        # Synthetic request-level defect / pinhole compliance rule
        if blank.pinhole_count > intent.max_pinhole_count:
            matched.append(
                GateRule(
                    rule_id="REQ-PINHOLE-SPEC",
                    action="BLOCK_DISPATCH",
                    priority=110,
                    severity_weight=1.0,
                    reason_code="REQUEST_PINHOLE_SPEC_VIOLATION",
                    effective_from_utc="2000-01-01T00:00:00Z",
                    effective_until_utc="2099-01-01T00:00:00Z",
                )
            )
        elif blank.defect_floor_nm > intent.max_defect_nm:
            matched.append(
                GateRule(
                    rule_id="REQ-DEFECT-FLOOR-SPEC",
                    action="QUARANTINE_HOLD",
                    priority=80,
                    severity_weight=0.82,
                    reason_code="DEFECT_FLOOR_EXCEEDS_INTENT",
                    effective_from_utc="2000-01-01T00:00:00Z",
                    effective_until_utc="2099-01-01T00:00:00Z",
                )
            )

        if not matched:
            verdict = GateVerdict(
                blank_id=blank.blank_id,
                action="PASS",
                allowed_for_dispatch=True,
                winning_rule_id="DEFAULT_PASS",
                reason_code="CLEAN_BLANK_APPROVED",
                resist_age_hours=age_hours,
                remaining_shelf_hours=remaining_hours,
                matched_rule_ids=(),
                conflict_trace=("no quarantine rule triggered",),
                config_hash=self._config_hash,
                cache_hit=False,
            )
        else:
            ordered = sorted(matched, key=_rule_sort_key)
            winner = ordered[0]
            allowed = winner.action in {"PASS", "CONDITIONAL_ALLOW"}
            trace = tuple(
                f"{r.rule_id}[{r.action}:prio={r.priority}:w={r.severity_weight:.2f}]"
                for r in ordered
            )
            verdict = GateVerdict(
                blank_id=blank.blank_id,
                action=winner.action,
                allowed_for_dispatch=allowed,
                winning_rule_id=winner.rule_id,
                reason_code=winner.reason_code,
                resist_age_hours=age_hours,
                remaining_shelf_hours=remaining_hours,
                matched_rule_ids=tuple(r.rule_id for r in ordered),
                conflict_trace=trace,
                config_hash=self._config_hash,
                cache_hit=False,
            )

        self._cache[cache_key] = verdict
        return verdict

    def screen_batch(
        self,
        blanks: Sequence[BlankLotRecord],
        intent: NormalizedMaskIntent,
    ) -> GateScreeningSummary:
        """Screen a candidate list and partition into approved and blocked lots."""
        verdicts: list[GateVerdict] = []
        approved: list[str] = []
        blocked: list[GateVerdict] = []
        for blank in blanks:
            v = self.screen_blank(blank, intent)
            verdicts.append(v)
            if v.allowed_for_dispatch:
                approved.append(blank.blank_id)
            else:
                blocked.append(v)
        return GateScreeningSummary(
            request_id=intent.request_id,
            eval_time_utc=intent.eval_time_utc,
            config_hash=self._config_hash,
            approved_blank_ids=tuple(approved),
            blocked_verdicts=tuple(blocked),
            all_verdicts=tuple(verdicts),
        )
