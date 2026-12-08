"""Contracts for spec-protected shipping manifests and flatness recheck arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence


class ShippingManifestError(RuntimeError):
    """Base class for shipping manifest planning and confirmation failures."""

    def __init__(self, code: str, message: str, *, http_status: int = 400) -> None:
        self.code = code
        self.http_status = http_status
        super().__init__(f"{code}: {message}")


class StaleFlatnessVerificationError(ShippingManifestError):
    """An in-flight verification was evaluated against a superseded flatness reading."""

    def __init__(
        self,
        blank_id: str,
        token_id: str,
        token_reading_revision: int,
        latest_reading_revision: int,
        latest_tir_nm: float,
        tolerance_nm: float,
        latest_conforms: bool,
    ) -> None:
        self.blank_id = blank_id
        self.token_id = token_id
        self.token_reading_revision = token_reading_revision
        self.latest_reading_revision = latest_reading_revision
        self.latest_tir_nm = latest_tir_nm
        self.tolerance_nm = tolerance_nm
        self.latest_conforms = latest_conforms
        super().__init__(
            "STALE_FLATNESS_VERIFICATION",
            f"verification {token_id} for {blank_id} was based on reading revision "
            f"{token_reading_revision}; latest reading revision is {latest_reading_revision} "
            f"(TIR={latest_tir_nm}nm vs envelope {tolerance_nm}nm, conforms={latest_conforms})",
            http_status=409,
        )


class FlatnessRecheckFailedError(ShippingManifestError):
    """A blank's latest flatness re-measurement fails the active tolerance envelope."""

    def __init__(
        self,
        blank_id: str,
        measured_tir_nm: float,
        tolerance_nm: float,
        reading_revision: int,
        context: str = "release",
    ) -> None:
        self.blank_id = blank_id
        self.measured_tir_nm = measured_tir_nm
        self.tolerance_nm = tolerance_nm
        self.reading_revision = reading_revision
        super().__init__(
            "FLATNESS_RECHECK_FAILED",
            f"{blank_id} flatness recheck revision {reading_revision} measured "
            f"{measured_tir_nm}nm exceeding envelope {tolerance_nm}nm; "
            f"cannot be {context} by any older verification or stale plan",
            http_status=409,
        )


class ManifestReadingSupersededError(ShippingManifestError):
    """A manifest being confirmed was planned against a reading that has since been re-measured."""

    def __init__(self, order_id: str, manifest_revision: int, blank_ids: Sequence[str]) -> None:
        self.order_id = order_id
        self.manifest_revision = manifest_revision
        self.blank_ids = tuple(blank_ids)
        super().__init__(
            "MANIFEST_READING_SUPERSEDED",
            f"manifest {order_id} rev{manifest_revision} references stale flatness readings for "
            f"{list(blank_ids)}; replan after the recheck before confirming",
            http_status=409,
        )


@dataclass(frozen=True)
class SpecKey:
    """Order specification dimensions that define a same-spec substrate cohort."""

    substrate_code: str
    absorber_family: str
    litho_node: str

    @classmethod
    def from_intent(cls, intent: Any) -> "SpecKey":
        return cls(
            substrate_code=str(intent.substrate_code),
            absorber_family=str(intent.absorber_family),
            litho_node=str(intent.litho_node),
        )

    def mismatch_dimensions(self, blank: Any) -> tuple[str, ...]:
        mismatches: list[str] = []
        if str(blank.substrate_code) != self.substrate_code:
            mismatches.append("substrate_code")
        if str(blank.absorber_family) != self.absorber_family:
            mismatches.append("absorber_family")
        if str(blank.litho_node) != self.litho_node:
            mismatches.append("litho_node")
        return tuple(mismatches)

    def matches(self, blank: Any) -> bool:
        return not self.mismatch_dimensions(blank)

    def to_dict(self) -> dict[str, str]:
        return {
            "substrate_code": self.substrate_code,
            "absorber_family": self.absorber_family,
            "litho_node": self.litho_node,
        }


@dataclass(frozen=True)
class FlatnessReading:
    """One monotonic flatness TIR metrology generation for a blank."""

    blank_id: str
    reading_revision: int
    measured_tir_nm: float
    source: str
    measured_utc: str
    operator: str = "metrology"
    note: str = ""

    def conforms_against(self, tolerance_nm: float) -> bool:
        return self.measured_tir_nm <= float(tolerance_nm) + 1e-9

    def verdict(self, tolerance_nm: float) -> str:
        return "PASS" if self.conforms_against(tolerance_nm) else "FAIL"

    def to_dict(self) -> dict[str, Any]:
        return {
            "blank_id": self.blank_id,
            "reading_revision": self.reading_revision,
            "measured_tir_nm": self.measured_tir_nm,
            "source": self.source,
            "measured_utc": self.measured_utc,
            "operator": self.operator,
            "note": self.note,
        }


@dataclass(frozen=True)
class FlatnessVerificationToken:
    """An in-flight (or recorded) verification verdict bound to one reading revision."""

    token_id: str
    blank_id: str
    based_on_reading_revision: int
    verdict: str
    verifier_id: str
    issued_utc: str
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "token_id": self.token_id,
            "blank_id": self.blank_id,
            "based_on_reading_revision": self.based_on_reading_revision,
            "verdict": self.verdict,
            "verifier_id": self.verifier_id,
            "issued_utc": self.issued_utc,
            "note": self.note,
        }


# Manifest line dispositions.
DISP_SELECTED_EXACT = "SELECTED_EXACT"
DISP_SELECTED_CROSS_FALLBACK = "SELECTED_CROSS_SPEC_FALLBACK"
DISP_EXACT_BACKUP = "EXACT_SPEC_BACKUP"
DISP_CROSS_CANDIDATE = "CROSS_SPEC_CANDIDATE"
DISP_EXCLUDED_BY_QUARANTINE_GATE = "EXCLUDED_BY_QUARANTINE_GATE"
DISP_EXCLUDED_BY_FLATNESS = "EXCLUDED_BY_FLATNESS_RECHECK"

SELECTED_DISPOSITIONS = frozenset({DISP_SELECTED_EXACT, DISP_SELECTED_CROSS_FALLBACK})


@dataclass(frozen=True)
class ManifestLine:
    """One candidate row in a shipping manifest audit view."""

    line_no: int
    blank_id: str
    cassette_id: str
    disposition: str
    spec_match: str
    spec_key: dict[str, str]
    mismatch_dimensions: tuple[str, ...]
    fused_score: float
    recall_rank: int
    spec_rank: int | None
    effective_tir_nm: float
    catalog_tir_nm: float
    flatness_reading_revision: int
    flatness_conforms: bool
    flatness_verdict: str
    gate_action: str
    gate_reason_code: str
    selected: bool
    cross_spec_fallback: bool
    retention_decision: str = "PLANNED"
    replacement_for: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_no": self.line_no,
            "blank_id": self.blank_id,
            "cassette_id": self.cassette_id,
            "disposition": self.disposition,
            "spec_match": self.spec_match,
            "spec_key": dict(self.spec_key),
            "mismatch_dimensions": list(self.mismatch_dimensions),
            "fused_score": round(self.fused_score, 6),
            "recall_rank": self.recall_rank,
            "spec_rank": self.spec_rank,
            "effective_tir_nm": self.effective_tir_nm,
            "catalog_tir_nm": self.catalog_tir_nm,
            "flatness_reading_revision": self.flatness_reading_revision,
            "flatness_conforms": self.flatness_conforms,
            "flatness_verdict": self.flatness_verdict,
            "gate_action": self.gate_action,
            "gate_reason_code": self.gate_reason_code,
            "selected": self.selected,
            "cross_spec_fallback": self.cross_spec_fallback,
            "retention_decision": self.retention_decision,
            "replacement_for": self.replacement_for,
        }


@dataclass(frozen=True)
class ShippingManifest:
    """Versioned spec-protected shipping list for one shipping order."""

    shipping_order_id: str
    request_id: str
    manifest_revision: int
    spec_key: SpecKey
    flatness_tolerance_nm: float
    quantity_requested: int
    generated_utc: str
    recompute_scope: str
    allow_cross_spec_fallback: bool
    lines: tuple[ManifestLine, ...]
    selected_blank_ids: tuple[str, ...]
    exact_selected_ids: tuple[str, ...]
    cross_fallback_ids: tuple[str, ...]
    exact_backup_ids: tuple[str, ...]
    shortfall: int
    readings_applied: tuple[str, ...]
    fingerprint: str
    notes: tuple[str, ...] = field(default_factory=tuple)

    def line_by_id(self, blank_id: str) -> ManifestLine | None:
        for line in self.lines:
            if line.blank_id == blank_id:
                return line
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "shipping_order_id": self.shipping_order_id,
            "request_id": self.request_id,
            "manifest_revision": self.manifest_revision,
            "spec_key": self.spec_key.to_dict(),
            "flatness_tolerance_nm": self.flatness_tolerance_nm,
            "quantity_requested": self.quantity_requested,
            "generated_utc": self.generated_utc,
            "recompute_scope": self.recompute_scope,
            "allow_cross_spec_fallback": self.allow_cross_spec_fallback,
            "selected_blank_ids": list(self.selected_blank_ids),
            "exact_selected_ids": list(self.exact_selected_ids),
            "cross_fallback_ids": list(self.cross_fallback_ids),
            "exact_backup_ids": list(self.exact_backup_ids),
            "shortfall": self.shortfall,
            "readings_applied": list(self.readings_applied),
            "fingerprint": self.fingerprint,
            "notes": list(self.notes),
            "shipping_lines": [
                line.to_dict() for line in self.lines if line.disposition in SELECTED_DISPOSITIONS
            ],
            "candidate_audit": [line.to_dict() for line in self.lines if line.disposition not in SELECTED_DISPOSITIONS],
            "lines": [line.to_dict() for line in self.lines],
        }


@dataclass(frozen=True)
class LineRetentionDecision:
    """Per-line qualification retention verdict when a recheck triggers replan."""

    blank_id: str
    decision: str
    reason_code: str
    previous_disposition: str | None
    current_disposition: str
    old_recall_rank: int | None
    new_recall_rank: int | None
    rank_delta: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "blank_id": self.blank_id,
            "decision": self.decision,
            "reason_code": self.reason_code,
            "previous_disposition": self.previous_disposition,
            "current_disposition": self.current_disposition,
            "old_recall_rank": self.old_recall_rank,
            "new_recall_rank": self.new_recall_rank,
            "rank_delta": self.rank_delta,
        }


@dataclass(frozen=True)
class ReplanReport:
    """Result of a deadline-bounded recheck-driven replan with retention decisions."""

    shipping_order_id: str
    from_revision: int
    to_revision: int
    recompute_strategy: str
    trigger_reading: FlatnessReading
    retained_blank_ids: tuple[str, ...]
    revoked_blank_ids: tuple[str, ...]
    promoted_blank_ids: tuple[str, ...]
    decisions: tuple[LineRetentionDecision, ...]
    rank_deltas: tuple[dict[str, Any], ...]
    manifest: ShippingManifest
    stale_verification_denials: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "shipping_order_id": self.shipping_order_id,
            "from_revision": self.from_revision,
            "to_revision": self.to_revision,
            "recompute_strategy": self.recompute_strategy,
            "trigger_reading": self.trigger_reading.to_dict(),
            "retained_blank_ids": list(self.retained_blank_ids),
            "revoked_blank_ids": list(self.revoked_blank_ids),
            "promoted_blank_ids": list(self.promoted_blank_ids),
            "decisions": [d.to_dict() for d in self.decisions],
            "rank_deltas": list(self.rank_deltas),
            "manifest": self.manifest.to_dict(),
            "stale_verification_denials": list(self.stale_verification_denials),
        }
