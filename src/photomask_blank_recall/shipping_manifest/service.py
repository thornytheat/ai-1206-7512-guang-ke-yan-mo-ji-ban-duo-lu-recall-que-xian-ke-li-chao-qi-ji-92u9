"""Spec-protected shipping manifest planning with flatness recheck generation gating.

This subsystem sits on top of the existing three-channel multi-hit recall entry
(``BlankMultiHitService.recall``), the pinhole/resist quarantine gate and the
SHA-256 hash-chained dispatch ledger. It adds three shipping-order guarantees:

1. Same-spec cohort protection -- exact ``(substrate_code, absorber_family,
   litho_node)`` candidates fill the manifest first; cross-material or
   cross-node candidates can only occupy residual slots as explicitly flagged
   fallbacks and can never displace a same-spec candidate.
2. Flatness recheck generation control -- every metrology reading is monotonic
   per blank; a verification bound to an older reading revision cannot release a
   blank after a newer recheck (especially a FAIL) has landed.
3. Retention-aware bounded replan -- a recheck overturn does not require a
   human-driven full order rebuild: unaffected lines keep their shipping
   qualification, the fused ranking is refreshed over the effective cohort
   with the corrected reading, and only the revoked slot is refilled by the
   next same-spec candidate. Confirmation is idempotent per order+revision so
   retries never double-write the ledger.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from dataclasses import dataclass, replace
from typing import Any, Callable, Sequence

from photomask_blank_recall.blank_multi_hit.contracts import BlankLotRecord
from photomask_blank_recall.blank_multi_hit.service import BlankMultiHitService
from photomask_blank_recall.blank_wal_store import BlankWalStore, utc_now_iso
from photomask_blank_recall.mask_dispatch_log.contracts import IdempotentDispatchReceipt
from photomask_blank_recall.mask_dispatch_log.service import MaskDispatchLogService
from photomask_blank_recall.mask_intent_lexer.contracts import NormalizedMaskIntent
from photomask_blank_recall.pinhole_shelf_gate.service import PinholeShelfGateService
from photomask_blank_recall.shipping_manifest.contracts import (
    DISP_CROSS_CANDIDATE,
    DISP_EXACT_BACKUP,
    DISP_EXCLUDED_BY_FLATNESS,
    DISP_EXCLUDED_BY_QUARANTINE_GATE,
    DISP_SELECTED_CROSS_FALLBACK,
    DISP_SELECTED_EXACT,
    FlatnessReading,
    FlatnessRecheckFailedError,
    FlatnessVerificationToken,
    LineRetentionDecision,
    ManifestLine,
    ManifestReadingSupersededError,
    ReplanReport,
    ShippingManifest,
    ShippingManifestError,
    SpecKey,
    StaleFlatnessVerificationError,
)


class FlatnessRecheckRegistry:
    """Thread-safe monotonic flatness reading generations and verification gate."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._readings: dict[str, list[FlatnessReading]] = {}
        self._tokens: dict[str, FlatnessVerificationToken] = {}
        self.audit_events: list[dict[str, Any]] = []

    def _audit(self, event: dict[str, Any]) -> None:
        self.audit_events.append(event)

    def seed_baseline_if_absent(
        self,
        blank_id: str,
        measured_tir_nm: float,
        measured_utc: str = "2026-12-08T00:00:00Z",
        operator: str = "initial-metrology",
    ) -> FlatnessReading:
        """Register the catalog's original flatness reading as revision 1."""
        with self._lock:
            history = self._readings.setdefault(blank_id, [])
            if not history:
                reading = FlatnessReading(
                    blank_id=blank_id,
                    reading_revision=1,
                    measured_tir_nm=float(measured_tir_nm),
                    source="baseline-catalog",
                    measured_utc=measured_utc,
                    operator=operator,
                    note="original catalog flatness TIR reading",
                )
                history.append(reading)
                self._audit(
                    {
                        "event": "baseline_reading_seeded",
                        "blank_id": blank_id,
                        "reading_revision": 1,
                        "measured_tir_nm": reading.measured_tir_nm,
                    }
                )
            return history[-1]

    def submit_reading(
        self,
        blank_id: str,
        measured_tir_nm: float,
        *,
        source: str = "recheck",
        measured_utc: str | None = None,
        operator: str = "metrology-recheck",
        note: str = "",
    ) -> FlatnessReading:
        """Append the next monotonic flatness reading generation for a blank."""
        if measured_tir_nm is None or float(measured_tir_nm) < 0.0:
            raise ShippingManifestError(
                "INVALID_FLATNESS_READING",
                f"flatness TIR must be non-negative, got {measured_tir_nm}",
            )
        with self._lock:
            history = self._readings.setdefault(blank_id, [])
            revision = history[-1].reading_revision + 1 if history else 1
            reading = FlatnessReading(
                blank_id=blank_id,
                reading_revision=revision,
                measured_tir_nm=float(measured_tir_nm),
                source=source,
                measured_utc=measured_utc or utc_now_iso(),
                operator=operator,
                note=note,
            )
            history.append(reading)
            self._audit(
                {
                    "event": "flatness_reading_submitted",
                    "blank_id": blank_id,
                    "reading_revision": revision,
                    "measured_tir_nm": reading.measured_tir_nm,
                    "source": source,
                    "operator": operator,
                }
            )
            return reading

    def latest_reading(self, blank_id: str) -> FlatnessReading | None:
        with self._lock:
            history = self._readings.get(blank_id)
            return history[-1] if history else None

    def readings_for(self, blank_id: str) -> tuple[FlatnessReading, ...]:
        with self._lock:
            return tuple(self._readings.get(blank_id, ()))

    def issue_verification(
        self,
        blank_id: str,
        *,
        verifier_id: str,
        token_id: str | None = None,
        verdict: str = "PASS",
        based_on_reading_revision: int | None = None,
        issued_utc: str | None = None,
        note: str = "",
    ) -> FlatnessVerificationToken:
        """Issue a verification token bound to a specific reading revision."""
        with self._lock:
            latest = self.latest_reading(blank_id)
            base_rev = (
                int(based_on_reading_revision)
                if based_on_reading_revision is not None
                else (latest.reading_revision if latest is not None else 1)
            )
            token = FlatnessVerificationToken(
                token_id=token_id or f"VERIFY-{uuid.uuid4().hex[:10].upper()}",
                blank_id=blank_id,
                based_on_reading_revision=base_rev,
                verdict=str(verdict).upper(),
                verifier_id=verifier_id,
                issued_utc=issued_utc or utc_now_iso(),
                note=note,
            )
            self._tokens[token.token_id] = token
            self._audit(
                {
                    "event": "verification_issued",
                    "token_id": token.token_id,
                    "blank_id": blank_id,
                    "based_on_reading_revision": base_rev,
                    "verdict": token.verdict,
                    "verifier_id": verifier_id,
                }
            )
            return token

    def authorize_release(
        self,
        token: FlatnessVerificationToken,
        tolerance_nm: float,
        *,
        context: str = "dispatch release",
    ) -> dict[str, Any]:
        """Gate a release against the newest reading.

        A token bound to an older revision is always rejected once a newer reading
        exists -- this is the guard that prevents a concurrent old PASS verification
        from releasing a blank whose recheck overturned the reading to FAIL.
        """
        with self._lock:
            latest = self.latest_reading(token.blank_id)
            latest_rev = latest.reading_revision if latest is not None else token.based_on_reading_revision
            latest_tir = latest.measured_tir_nm if latest is not None else float("nan")
            latest_conforms = latest.conforms_against(tolerance_nm) if latest is not None else False

            if latest is None or token.based_on_reading_revision < latest.reading_revision:
                denial = {
                    "event": "release_denied_stale_verification",
                    "token_id": token.token_id,
                    "blank_id": token.blank_id,
                    "token_reading_revision": token.based_on_reading_revision,
                    "latest_reading_revision": latest_rev,
                    "latest_tir_nm": latest_tir,
                    "tolerance_nm": tolerance_nm,
                    "latest_conforms": latest_conforms,
                    "reason_code": "STALE_FLATNESS_VERIFICATION",
                }
                self._audit(denial)
                raise StaleFlatnessVerificationError(
                    token.blank_id,
                    token.token_id,
                    token.based_on_reading_revision,
                    latest_rev,
                    latest_tir,
                    float(tolerance_nm),
                    latest_conforms,
                )

            if not latest_conforms:
                denial = {
                    "event": "release_denied_recheck_failed",
                    "token_id": token.token_id,
                    "blank_id": token.blank_id,
                    "reading_revision": latest.reading_revision,
                    "latest_tir_nm": latest_tir,
                    "tolerance_nm": tolerance_nm,
                    "reason_code": "FLATNESS_RECHECK_FAILED",
                }
                self._audit(denial)
                raise FlatnessRecheckFailedError(
                    token.blank_id,
                    latest.measured_tir_nm,
                    float(tolerance_nm),
                    latest.reading_revision,
                    context,
                )

            authorization = {
                "event": "release_authorized",
                "token_id": token.token_id,
                "blank_id": token.blank_id,
                "reading_revision": latest.reading_revision,
                "measured_tir_nm": latest.measured_tir_nm,
                "tolerance_nm": float(tolerance_nm),
                "verifier_id": token.verifier_id,
            }
            self._audit(authorization)
            return authorization


@dataclass
class _OrderSession:
    intent: NormalizedMaskIntent
    quantity: int
    top_k: int
    allow_cross_spec_fallback: bool
    extras: tuple[BlankLotRecord, ...]
    manifest: ShippingManifest


class ShippingManifestService:
    """Builds spec-protected shipping manifests and replans them around rechecks."""

    def __init__(
        self,
        *,
        lexer: Any,
        recall_service: BlankMultiHitService,
        gate: PinholeShelfGateService,
        dispatch_log: MaskDispatchLogService,
        wal_store: BlankWalStore,
        catalog: Sequence[BlankLotRecord],
        recall_factory: Callable[[Sequence[BlankLotRecord]], BlankMultiHitService] | None = None,
    ) -> None:
        self.lexer = lexer
        self.recall_service = recall_service
        self.gate = gate
        self.dispatch_log = dispatch_log
        self.wal_store = wal_store
        self.catalog: tuple[BlankLotRecord, ...] = tuple(catalog)
        self.registry = FlatnessRecheckRegistry()
        self._recall_factory = recall_factory or (
            lambda pool: BlankMultiHitService(
                pool,
                rrf_k=recall_service.rrf_k,
                channel_weights=dict(recall_service.channel_weights),
            )
        )
        self._sessions: dict[str, _OrderSession] = {}

    # ------------------------------------------------------------------ catalog
    def _merge_catalog(self, extra_blanks: Sequence[BlankLotRecord]) -> tuple[BlankLotRecord, ...]:
        """Merge base catalog with scenario/order extras; extras override same ids."""
        merged: dict[str, BlankLotRecord] = {b.blank_id: b for b in self.catalog}
        order: list[str] = [b.blank_id for b in self.catalog]
        for blank in extra_blanks:
            if blank.blank_id not in merged:
                order.append(blank.blank_id)
            merged[blank.blank_id] = blank
        return tuple(merged[bid] for bid in order)

    def _overlay_latest_reading(self, blank: BlankLotRecord) -> BlankLotRecord:
        latest = self.registry.latest_reading(blank.blank_id)
        if latest is not None and abs(latest.measured_tir_nm - blank.flatness_tir_nm) > 1e-9:
            return replace(blank, flatness_tir_nm=latest.measured_tir_nm)
        return blank

    def _recall_for_pool(self, pool: Sequence[BlankLotRecord], has_extras: bool) -> BlankMultiHitService:
        if not has_extras and all(
            overlay is base
            for overlay, base in zip(pool, self.catalog)
        ) and len(pool) == len(self.catalog):
            return self.recall_service
        return self._recall_factory(pool)

    # ------------------------------------------------------------------- build
    def build_manifest(
        self,
        request: Any,
        *,
        shipping_order_id: str | None = None,
        quantity: int | None = None,
        top_k: int = 24,
        allow_cross_spec_fallback: bool = False,
        extra_blanks: Sequence[BlankLotRecord] = (),
        manifest_revision: int | None = None,
        recompute_scope: str = "INITIAL_RECALL",
        generated_utc: str | None = None,
    ) -> ShippingManifest:
        """Run the existing recall+gate entry and select a spec-protected shipping list."""
        intent = (
            request
            if isinstance(request, NormalizedMaskIntent)
            else self.lexer.normalize(request)
        )
        order_id = str(shipping_order_id or intent.request_id)
        q = int(quantity if quantity is not None else intent.requested_lots)
        if q <= 0:
            raise ShippingManifestError(
                "INVALID_SHIP_QUANTITY", f"shipping quantity must be > 0, got {q}"
            )
        if top_k <= 0:
            raise ShippingManifestError("INVALID_TOP_K", f"top_k must be > 0, got {top_k}")

        extras = tuple(extra_blanks)
        effective = self._merge_catalog(extras)
        for blank in effective:
            self.registry.seed_baseline_if_absent(blank.blank_id, blank.flatness_tir_nm)

        # Reflect every already-submitted recheck reading in the ranking pool so the
        # fused ranks are never computed from a superseded flatness value.
        rank_pool = tuple(self._overlay_latest_reading(blank) for blank in effective)
        recall_svc = self._recall_for_pool(rank_pool, has_extras=bool(extras))
        recall_res = recall_svc.recall(intent, top_k=max(int(top_k), len(rank_pool)))

        gate_summary = self.gate.screen_batch([cand.blank for cand in recall_res.candidates], intent)
        verdict_by_id = {v.blank_id: v for v in gate_summary.all_verdicts}

        spec = SpecKey.from_intent(intent)
        tolerance = float(intent.target_flatness_tir_nm)

        @dataclass
        class _Draft:
            cand: Any
            blank: BlankLotRecord
            recall_rank: int
            effective_tir: float
            reading_rev: int
            flat_ok: bool
            gate_allowed: bool
            gate_action: str
            gate_reason: str
            mismatches: tuple[str, ...]
            is_exact: bool
            spec_rank: int | None

        drafts: list[_Draft] = []
        exact_spec_seq = 0
        for rank, cand in enumerate(recall_res.candidates, start=1):
            blank = cand.blank
            latest = self.registry.latest_reading(blank.blank_id)
            effective_tir = latest.measured_tir_nm if latest is not None else blank.flatness_tir_nm
            reading_rev = latest.reading_revision if latest is not None else 1
            flat_ok = effective_tir <= tolerance + 1e-9
            verdict = verdict_by_id.get(blank.blank_id)
            gate_allowed = bool(verdict is not None and verdict.allowed_for_dispatch)
            mismatches = spec.mismatch_dimensions(blank)
            is_exact = not mismatches
            spec_rank: int | None = None
            if is_exact and gate_allowed and flat_ok:
                exact_spec_seq += 1
                spec_rank = exact_spec_seq
            drafts.append(
                _Draft(
                    cand=cand,
                    blank=blank,
                    recall_rank=rank,
                    effective_tir=float(effective_tir),
                    reading_rev=int(reading_rev),
                    flat_ok=flat_ok,
                    gate_allowed=gate_allowed,
                    gate_action=str(verdict.action if verdict else "NO_VERDICT"),
                    gate_reason=str(verdict.reason_code if verdict else "NO_GATE_VERDICT"),
                    mismatches=mismatches,
                    is_exact=is_exact,
                    spec_rank=spec_rank,
                )
            )

        eligible_exact = [d for d in drafts if d.is_exact and d.gate_allowed and d.flat_ok]
        eligible_cross = [d for d in drafts if (not d.is_exact) and d.gate_allowed and d.flat_ok]

        chosen_exact = eligible_exact[:q]
        chosen_cross: list[_Draft] = []
        residual = q - len(chosen_exact)
        if residual > 0 and allow_cross_spec_fallback:
            chosen_cross = eligible_cross[:residual]

        chosen_ids = {id(d) for d in chosen_exact + chosen_cross}
        cross_chosen_ids = {id(d) for d in chosen_cross}
        exact_backups = eligible_exact[len(chosen_exact):]
        cross_backups = eligible_cross[len(chosen_cross):]
        exact_backup_ids = [d.blank.blank_id for d in exact_backups]
        cross_backup_ids = [d.blank.blank_id for d in cross_backups]

        if manifest_revision is None:
            prior = self._sessions.get(order_id)
            manifest_revision = prior.manifest.manifest_revision + 1 if prior else 1
        revision = int(manifest_revision)
        now_utc = generated_utc or utc_now_iso()

        lines: list[ManifestLine] = []
        selected_order: list[_Draft] = list(chosen_exact) + list(chosen_cross)
        selected_ordinal: dict[int, int] = {id(d): idx + 1 for idx, d in enumerate(selected_order)}
        for draft in drafts:
            bid = draft.blank.blank_id
            latest = self.registry.latest_reading(bid)
            if id(draft) in chosen_ids:
                if id(draft) in cross_chosen_ids:
                    disposition = DISP_SELECTED_CROSS_FALLBACK
                else:
                    disposition = DISP_SELECTED_EXACT
                selected = True
                cross_fallback = id(draft) in cross_chosen_ids
                line_no = selected_ordinal[id(draft)]
            elif draft in exact_backups:
                disposition = DISP_EXACT_BACKUP
                selected = False
                cross_fallback = False
                line_no = 0
            elif draft in cross_backups:
                disposition = DISP_CROSS_CANDIDATE
                selected = False
                cross_fallback = False
                line_no = 0
            elif not draft.flat_ok:
                disposition = DISP_EXCLUDED_BY_FLATNESS
                selected = False
                cross_fallback = False
                line_no = 0
            else:
                disposition = DISP_EXCLUDED_BY_QUARANTINE_GATE
                selected = False
                cross_fallback = False
                line_no = 0

            blank = draft.blank
            lines.append(
                ManifestLine(
                    line_no=line_no,
                    blank_id=bid,
                    cassette_id=blank.cassette_id,
                    disposition=disposition,
                    spec_match="EXACT_SPEC" if draft.is_exact else "CROSS_SPEC",
                    spec_key=SpecKey(
                        substrate_code=str(blank.substrate_code),
                        absorber_family=str(blank.absorber_family),
                        litho_node=str(blank.litho_node),
                    ).to_dict(),
                    mismatch_dimensions=draft.mismatches,
                    fused_score=float(draft.cand.fused_score),
                    recall_rank=draft.recall_rank,
                    spec_rank=draft.spec_rank,
                    effective_tir_nm=draft.effective_tir,
                    catalog_tir_nm=float(blank.flatness_tir_nm),
                    flatness_reading_revision=draft.reading_rev,
                    flatness_conforms=draft.flat_ok,
                    flatness_verdict="PASS" if draft.flat_ok else "FAIL",
                    gate_action=draft.gate_action,
                    gate_reason_code=draft.gate_reason,
                    selected=selected,
                    cross_spec_fallback=cross_fallback,
                )
            )

        selected_ids = tuple(d.blank.blank_id for d in selected_order)
        exact_selected_ids = tuple(d.blank.blank_id for d in chosen_exact)
        cross_fallback_ids = tuple(d.blank.blank_id for d in chosen_cross)
        shortfall = max(0, q - len(selected_order))

        readings_applied = tuple(
            f"{bid}#rev{self.registry.latest_reading(bid).reading_revision}"
            for bid in (b.blank_id for b in effective)
            if (latest := self.registry.latest_reading(bid)) is not None
            and latest.reading_revision > 1
        )

        fingerprint = self._fingerprint(
            order_id=order_id,
            revision=revision,
            spec=spec,
            tolerance=tolerance,
            quantity=q,
            selected_lines=[
                (
                    line.blank_id,
                    line.disposition,
                    round(line.effective_tir_nm, 6),
                    line.flatness_reading_revision,
                    round(line.fused_score, 9),
                )
                for line in lines
                if line.selected
            ],
        )

        notes: list[str] = []
        if cross_fallback_ids:
            notes.append(
                "CROSS_SPEC_FALLBACK_USED: exact-spec cohort short; cross-material/node "
                "lines are explicitly flagged and require operator acknowledgement"
            )
        if shortfall > 0 and not cross_fallback_ids:
            notes.append(
                f"SPEC_SHORTFALL: {shortfall} requested slot(s) have no qualified "
                "same-spec candidate; cross-spec candidates were not auto-promoted"
            )
        if readings_applied:
            notes.append("FLATNESS_READINGS_APPLIED: ranking refreshed with recheck readings")

        manifest = ShippingManifest(
            shipping_order_id=order_id,
            request_id=str(intent.request_id),
            manifest_revision=revision,
            spec_key=spec,
            flatness_tolerance_nm=tolerance,
            quantity_requested=q,
            generated_utc=now_utc,
            recompute_scope=recompute_scope,
            allow_cross_spec_fallback=bool(allow_cross_spec_fallback),
            lines=tuple(lines),
            selected_blank_ids=selected_ids,
            exact_selected_ids=exact_selected_ids,
            cross_fallback_ids=cross_fallback_ids,
            exact_backup_ids=tuple(exact_backup_ids),
            shortfall=shortfall,
            readings_applied=readings_applied,
            fingerprint=fingerprint,
            notes=tuple(notes),
        )
        self._sessions[order_id] = _OrderSession(
            intent=intent,
            quantity=q,
            top_k=top_k,
            allow_cross_spec_fallback=bool(allow_cross_spec_fallback),
            extras=extras,
            manifest=manifest,
        )
        return manifest

    @staticmethod
    def _fingerprint(
        *,
        order_id: str,
        revision: int,
        spec: SpecKey,
        tolerance: float,
        quantity: int,
        selected_lines: list[tuple[Any, ...]],
    ) -> str:
        material = json.dumps(
            {
                "order_id": order_id,
                "revision": revision,
                "spec": spec.to_dict(),
                "tolerance_nm": tolerance,
                "quantity": quantity,
                "selected_lines": selected_lines,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]

    # ------------------------------------------------------------------ replan
    def replan_after_recheck(
        self,
        shipping_order_id: str,
        recheck_event: dict[str, Any],
    ) -> ReplanReport:
        """Submit a recheck reading and produce a retention-aware refreshed manifest.

        Unaffected selected lines keep their qualification; the failed blank is
        revoked and the best remaining same-spec backup is promoted after a
        rank refresh that uses the corrected reading for the whole cohort.
        """
        session = self._sessions.get(shipping_order_id)
        if session is None:
            raise ShippingManifestError(
                "UNKNOWN_SHIPPING_ORDER",
                f"no manifest has been built for shipping order {shipping_order_id}; "
                "call build_manifest first",
            )

        blank_id = str(recheck_event["blank_id"])
        reading = self.registry.submit_reading(
            blank_id,
            float(recheck_event["measured_tir_nm"]),
            source=str(recheck_event.get("source", "recheck")),
            measured_utc=recheck_event.get("measured_utc"),
            operator=str(recheck_event.get("operator", "metrology-recheck")),
            note=str(recheck_event.get("note", "")),
        )

        old = session.manifest
        new = self.build_manifest(
            session.intent,
            shipping_order_id=shipping_order_id,
            quantity=session.quantity,
            top_k=session.top_k,
            allow_cross_spec_fallback=session.allow_cross_spec_fallback,
            extra_blanks=session.extras,
            manifest_revision=old.manifest_revision + 1,
            recompute_scope="TARGETED_RANK_REFRESH",
            generated_utc=utc_now_iso(),
        )

        old_selected = list(old.selected_blank_ids)
        new_selected = list(new.selected_blank_ids)
        old_map = {line.blank_id: line for line in old.lines}
        new_map = {line.blank_id: line for line in new.lines}

        revoked = [
            bid
            for bid in old_selected
            if bid not in new_selected
            and new_map.get(bid) is not None
            and new_map[bid].disposition == DISP_EXCLUDED_BY_FLATNESS
        ]
        # Any old selected line that disappeared for another reason is revoked too.
        revoked.extend(bid for bid in old_selected if bid not in new_selected and bid not in revoked)
        promoted = [bid for bid in new_selected if bid not in old_selected]
        retained = [bid for bid in old_selected if bid in new_selected]

        decisions: list[LineRetentionDecision] = []
        enriched_lines: list[ManifestLine] = []
        replacement_map: dict[str, str] = {}
        for idx, promo_id in enumerate(promoted):
            if idx < len(revoked):
                replacement_map[promo_id] = revoked[idx]

        for line in new.lines:
            decision = "PLANNED"
            reason = "NOT_ON_PRIOR_MANIFEST"
            if line.blank_id in retained:
                decision = "RETAIN_QUALIFICATION"
                reason = "UNCHANGED_MEASUREMENT_STILL_QUALIFIED"
            elif line.blank_id in promoted:
                decision = "PROMOTE_TO_LIST"
                reason = (
                    "NEXT_QUALIFIED_SAME_SPEC_AFTER_RANK_REFRESH"
                    if line.spec_match == "EXACT_SPEC"
                    else "CROSS_SPEC_FALLBACK_AFTER_EXACT_SHORTFALL"
                )
            elif line.blank_id in revoked:
                decision = "REVOKE_QUALIFICATION"
                reason = line.gate_reason_code if line.disposition == DISP_EXCLUDED_BY_QUARANTINE_GATE else "FLATNESS_RECHECK_OUT_OF_TOLERANCE"
            enriched_lines.append(
                replace(
                    line,
                    retention_decision=decision,
                    replacement_for=replacement_map.get(line.blank_id),
                )
            )

        for bid in old_selected:
            old_line = old_map[bid]
            new_line = new_map.get(bid)
            if bid in retained:
                decisions.append(
                    LineRetentionDecision(
                        blank_id=bid,
                        decision="RETAIN_QUALIFICATION",
                        reason_code="UNCHANGED_MEASUREMENT_STILL_QUALIFIED",
                        previous_disposition=old_line.disposition,
                        current_disposition=new_line.disposition if new_line else "MISSING",
                        old_recall_rank=old_line.recall_rank,
                        new_recall_rank=new_line.recall_rank if new_line else None,
                        rank_delta=(
                            new_line.recall_rank - old_line.recall_rank if new_line else None
                        ),
                    )
                )
            elif bid in revoked:
                new_line = new_map.get(bid)
                decisions.append(
                    LineRetentionDecision(
                        blank_id=bid,
                        decision="REVOKE_QUALIFICATION",
                        reason_code=(
                            "FLATNESS_RECHECK_OUT_OF_TOLERANCE"
                            if new_line and new_line.disposition == DISP_EXCLUDED_BY_FLATNESS
                            else "QUALIFICATION_LOST_ON_REPLAN"
                        ),
                        previous_disposition=old_line.disposition,
                        current_disposition=new_line.disposition if new_line else "MISSING",
                        old_recall_rank=old_line.recall_rank,
                        new_recall_rank=new_line.recall_rank if new_line else None,
                        rank_delta=(
                            new_line.recall_rank - old_line.recall_rank if new_line else None
                        ),
                    )
                )
        for bid in promoted:
            new_line = new_map[bid]
            decisions.append(
                LineRetentionDecision(
                    blank_id=bid,
                    decision="PROMOTE_TO_LIST",
                    reason_code="NEXT_QUALIFIED_CANDIDATE_AFTER_RANK_REFRESH",
                    previous_disposition=old_map[bid].disposition if bid in old_map else None,
                    current_disposition=new_line.disposition,
                    old_recall_rank=old_map[bid].recall_rank if bid in old_map else None,
                    new_recall_rank=new_line.recall_rank,
                    rank_delta=(
                        new_line.recall_rank - old_map[bid].recall_rank if bid in old_map else None
                    ),
                )
            )

        rank_deltas: list[dict[str, Any]] = []
        for bid, old_line in old_map.items():
            new_line = new_map.get(bid)
            if new_line is None:
                continue
            delta = new_line.recall_rank - old_line.recall_rank
            if delta != 0 or bid in {reading.blank_id}:
                rank_deltas.append(
                    {
                        "blank_id": bid,
                        "old_recall_rank": old_line.recall_rank,
                        "new_recall_rank": new_line.recall_rank,
                        "rank_delta": delta,
                        "old_fused_score": round(old_line.fused_score, 6),
                        "new_fused_score": round(new_line.fused_score, 6),
                        "old_tir_nm": old_line.effective_tir_nm,
                        "new_tir_nm": new_line.effective_tir_nm,
                    }
                )
        rank_deltas.sort(key=lambda item: (abs(item["rank_delta"]), item["blank_id"]), reverse=True)

        refreshed_manifest = replace(new, lines=tuple(enriched_lines))
        session.manifest = refreshed_manifest

        return ReplanReport(
            shipping_order_id=shipping_order_id,
            from_revision=old.manifest_revision,
            to_revision=refreshed_manifest.manifest_revision,
            recompute_strategy="TARGETED_RANK_REFRESH",
            trigger_reading=reading,
            retained_blank_ids=tuple(retained),
            revoked_blank_ids=tuple(revoked),
            promoted_blank_ids=tuple(promoted),
            decisions=tuple(decisions),
            rank_deltas=tuple(rank_deltas),
            manifest=refreshed_manifest,
        )

    # ----------------------------------------------------------------- confirm
    def _assert_manifest_current(self, manifest: ShippingManifest) -> None:
        """Reject confirmation of a plan whose selected blanks have newer readings."""
        superseded: list[str] = []
        for line in manifest.lines:
            if not line.selected:
                continue
            latest = self.registry.latest_reading(line.blank_id)
            if latest is None or latest.reading_revision <= line.flatness_reading_revision:
                continue
            if not latest.conforms_against(manifest.flatness_tolerance_nm):
                raise FlatnessRecheckFailedError(
                    line.blank_id,
                    latest.measured_tir_nm,
                    manifest.flatness_tolerance_nm,
                    latest.reading_revision,
                    "manifest confirmation",
                )
            superseded.append(line.blank_id)
        if superseded:
            raise ManifestReadingSupersededError(
                manifest.shipping_order_id, manifest.manifest_revision, superseded
            )

    def confirm_current(
        self,
        shipping_order_id: str,
        *,
        idempotency_key: str | None = None,
        status: str = "CONFIRMED",
        revoked_blank_ids: Sequence[str] = (),
        extra_meta: dict[str, Any] | None = None,
        policy_revision: int | None = None,
    ) -> IdempotentDispatchReceipt:
        """Confirm the latest manifest stored for an order (HTTP/retry entry point)."""
        session = self._sessions.get(shipping_order_id)
        if session is None:
            raise ShippingManifestError(
                "UNKNOWN_SHIPPING_ORDER",
                f"no manifest has been built for shipping order {shipping_order_id}",
            )
        return self.confirm_manifest(
            session.manifest,
            idempotency_key=idempotency_key,
            status=status,
            revoked_blank_ids=revoked_blank_ids,
            extra_meta=extra_meta,
            policy_revision=policy_revision,
        )

    def confirm_manifest(
        self,
        manifest: ShippingManifest,
        *,
        idempotency_key: str | None = None,
        status: str = "CONFIRMED",
        revoked_blank_ids: Sequence[str] = (),
        extra_meta: dict[str, Any] | None = None,
        policy_revision: int | None = None,
    ) -> IdempotentDispatchReceipt:
        """Append the manifest confirmation to the hash-chain ledger exactly once.

        Retrying with the same order+revision/fingerprint replays the recorded
        receipt and writes no additional ledger row.
        """
        order_id = manifest.shipping_order_id
        key = idempotency_key or (
            f"SHIP-CONF:{order_id}:REV:{manifest.manifest_revision}:{manifest.fingerprint}"
        )

        # A retry of an already recorded confirmation must replay even if a recheck
        # landed between the original confirmation and the retry.
        existing = self.wal_store.get_shipping_confirmation(key)
        if existing is None:
            existing = self.wal_store.get_shipping_confirmation_by_order_revision(
                order_id, manifest.manifest_revision
            )
        if existing is None:
            self._assert_manifest_current(manifest)

        blocked_items = [
            {
                "blank_id": line.blank_id,
                "action": line.gate_action if line.disposition == DISP_EXCLUDED_BY_QUARANTINE_GATE else "BLOCK_DISPATCH",
                "winning_rule_id": line.gate_reason_code,
                "reason_code": line.gate_reason_code,
                "disposition": line.disposition,
                "effective_tir_nm": line.effective_tir_nm,
                "flatness_reading_revision": line.flatness_reading_revision,
            }
            for line in manifest.lines
            if not line.selected
        ]
        cassette_counts: dict[str, list[str]] = {}
        for line in manifest.lines:
            if line.selected:
                cassette_counts.setdefault(line.cassette_id, []).append(line.blank_id)
        cassette_allocations = [
            {
                "cassette_id": cassette_id,
                "allocated_lots": len(blank_ids),
                "blank_ids": blank_ids,
            }
            for cassette_id, blank_ids in sorted(cassette_counts.items())
        ]

        active_snap = self.wal_store.get_active_policy()
        rev = int(policy_revision if policy_revision is not None else (active_snap.revision if active_snap else 1))

        meta = {
            "shipping_order_id": order_id,
            "manifest_revision": manifest.manifest_revision,
            "fingerprint": manifest.fingerprint,
            "spec_key": manifest.spec_key.to_dict(),
            "flatness_tolerance_nm": manifest.flatness_tolerance_nm,
            "recompute_scope": manifest.recompute_scope,
            "cross_fallback_ids": list(manifest.cross_fallback_ids),
            "shortfall": manifest.shortfall,
            "notes": list(manifest.notes),
        }
        if extra_meta:
            meta.update(extra_meta)

        return self.dispatch_log.record_shipping_order_confirmation(
            idempotency_key=key,
            shipping_order_id=order_id,
            manifest_revision=manifest.manifest_revision,
            policy_revision=rev,
            approved_blanks=list(manifest.selected_blank_ids),
            blocked_items=blocked_items,
            cassette_allocations=cassette_allocations,
            content_fingerprint=manifest.fingerprint,
            revoked_blanks=list(revoked_blank_ids),
            status=status,
            extra_meta=meta,
        )

    # ------------------------------------------------------------- scenario run
    def run_recheck_scenario(self, scenario: dict[str, Any]) -> dict[str, Any]:
        """Execute the canonical near-tolerance before/after recheck verification."""
        order_doc = dict(scenario["order"])
        order_id = str(
            order_doc.get("shipping_order_id") or order_doc.get("request_id") or "SHIP-ORDER"
        )
        order_doc["request_id"] = order_id
        quantity = int(order_doc.get("requested_lots", 3))
        extras = tuple(BlankLotRecord.from_dict(item) for item in scenario.get("extra_blanks", []))
        recheck_event = dict(scenario["recheck"])
        near_blank = str(recheck_event["blank_id"])
        stale_spec = dict(scenario.get("stale_verification") or {})

        checks: list[dict[str, Any]] = []

        def check(name: str, passed: bool, detail: Any = None) -> None:
            checks.append({"name": name, "passed": bool(passed), "detail": detail})

        # ---- 1. Before recheck: initial spec-protected manifest + confirmation
        manifest_before = self.build_manifest(
            order_doc,
            shipping_order_id=order_id,
            quantity=quantity,
            top_k=24,
            allow_cross_spec_fallback=bool(order_doc.get("allow_cross_spec_fallback", False)),
            extra_blanks=extras,
        )
        before_line = manifest_before.line_by_id(near_blank)
        check(
            "before_recheck_near_tolerance_blank_is_on_list",
            near_blank in manifest_before.selected_blank_ids,
            {
                "blank_id": near_blank,
                "effective_tir_nm": before_line.effective_tir_nm if before_line else None,
                "tolerance_nm": manifest_before.flatness_tolerance_nm,
                "disposition": before_line.disposition if before_line else None,
                "recall_rank": before_line.recall_rank if before_line else None,
            },
        )
        check(
            "before_recheck_every_selected_line_matches_order_spec",
            all(line.spec_match == "EXACT_SPEC" for line in manifest_before.lines if line.selected),
            {
                "selected": manifest_before.selected_blank_ids,
                "spec_key": manifest_before.spec_key.to_dict(),
            },
        )
        cross_selected_before = list(manifest_before.cross_fallback_ids)
        check(
            "before_recheck_no_cross_material_or_node_crowds_same_spec",
            not cross_selected_before,
            {
                "cross_candidates": [
                    {"blank_id": l.blank_id, "mismatch": list(l.mismatch_dimensions), "rank": l.recall_rank}
                    for l in manifest_before.lines
                    if l.spec_match != "EXACT_SPEC" and l.flatness_conforms and l.gate_action in {"PASS", "CONDITIONAL_ALLOW"}
                ],
            },
        )

        receipt_before = self.confirm_manifest(
            manifest_before,
            status="CONFIRMED",
            extra_meta={"phase": "before-flatness-recheck"},
        )
        receipt_before_retry = self.confirm_manifest(
            manifest_before,
            status="CONFIRMED",
            extra_meta={"phase": "before-flatness-recheck-retry"},
        )
        check(
            "retry_same_order_confirmation_replays_ledger_entry",
            receipt_before_retry.replayed
            and receipt_before_retry.entry_id == receipt_before.entry_id
            and receipt_before_retry.journal_seq_no == receipt_before.journal_seq_no,
            {
                "first_entry_id": receipt_before.entry_id,
                "retry_entry_id": receipt_before_retry.entry_id,
                "replayed": receipt_before_retry.replayed,
            },
        )
        entries_after_before = self.dispatch_log.list_entries(limit=10000)
        check(
            "ledger_has_exactly_one_entry_after_first_confirm_and_retry",
            len(entries_after_before) == 1,
            {"entry_count": len(entries_after_before), "seq": [e.seq_no for e in entries_after_before]},
        )

        # ---- 2. A concurrent old verification is in flight against the old reading
        old_token = self.registry.issue_verification(
            near_blank,
            verifier_id=str(stale_spec.get("verifier_id", "concurrent-mes-verifier")),
            token_id=stale_spec.get("token_id"),
            verdict="PASS",
            based_on_reading_revision=int(stale_spec.get("based_on_reading_revision", 1)),
            issued_utc=stale_spec.get("issued_utc"),
            note=str(stale_spec.get("note", "in-flight verification based on original reading")),
        )
        baseline_release: dict[str, Any] | str
        try:
            baseline_release = self.registry.authorize_release(
                old_token, manifest_before.flatness_tolerance_nm, context="pre-recheck verification"
            )
            baseline_release_status = "AUTHORIZED_AGAINST_BASELINE"
        except ShippingManifestError as exc:  # pragma: no cover - baseline reading passes
            baseline_release = {"error": exc.code, "detail": str(exc)}
            baseline_release_status = f"DENIED_{exc.code}"

        # ---- 3. Recheck overturns the reading -> retention-aware bounded replan
        replan = self.replan_after_recheck(order_id, recheck_event)
        manifest_after = replan.manifest
        check(
            "recheck_failed_blank_revoked_from_shipping_list",
            near_blank in replan.revoked_blank_ids
            and near_blank not in manifest_after.selected_blank_ids
            and (manifest_after.line_by_id(near_blank) is not None)
            and manifest_after.line_by_id(near_blank).disposition == DISP_EXCLUDED_BY_FLATNESS,
            {
                "trigger": replan.trigger_reading.to_dict(),
                "revoked": list(replan.revoked_blank_ids),
                "after_disposition": (
                    manifest_after.line_by_id(near_blank).disposition
                    if manifest_after.line_by_id(near_blank)
                    else None
                ),
            },
        )
        retained_set = set(replan.retained_blank_ids)
        check(
            "unaffected_qualifications_retained",
            retained_set == set(manifest_before.selected_blank_ids) - {near_blank},
            {"retained": list(replan.retained_blank_ids)},
        )
        check(
            "replacement_is_next_qualified_same_spec_candidate",
            len(replan.promoted_blank_ids) == 1
            and manifest_after.line_by_id(*replan.promoted_blank_ids) is not None
            and manifest_after.line_by_id(replan.promoted_blank_ids[0]).spec_match == "EXACT_SPEC"
            and replan.promoted_blank_ids[0] in manifest_after.exact_selected_ids,
            {
                "promoted": list(replan.promoted_blank_ids),
                "exact_backups_before": list(manifest_before.exact_backup_ids),
                "rank_deltas": list(replan.rank_deltas),
            },
        )
        check(
            "after_recheck_list_still_has_quantity_and_all_exact_spec",
            len(manifest_after.selected_blank_ids) == quantity
            and all(line.spec_match == "EXACT_SPEC" for line in manifest_after.lines if line.selected),
            {"selected": manifest_after.selected_blank_ids},
        )

        # ---- 4. The concurrent old verification must NOT release the failed blank
        stale_release: dict[str, Any]
        stale_denied = False
        try:
            authorization = self.registry.authorize_release(
                old_token, manifest_after.flatness_tolerance_nm, context="concurrent old verification"
            )
            stale_release = {"authorized": True, **authorization}
        except StaleFlatnessVerificationError as exc:
            stale_denied = True
            stale_release = {
                "denied": True,
                "error": exc.code,
                "blank_id": exc.blank_id,
                "token_id": exc.token_id,
                "token_reading_revision": exc.token_reading_revision,
                "latest_reading_revision": exc.latest_reading_revision,
                "latest_tir_nm": exc.latest_tir_nm,
                "tolerance_nm": exc.tolerance_nm,
                "latest_conforms": exc.latest_conforms,
                "detail": str(exc),
            }
        except FlatnessRecheckFailedError as exc:
            stale_denied = True
            stale_release = {
                "denied": True,
                "error": exc.code,
                "blank_id": exc.blank_id,
                "measured_tir_nm": exc.measured_tir_nm,
                "tolerance_nm": exc.tolerance_nm,
                "reading_revision": exc.reading_revision,
                "detail": str(exc),
            }
        check(
            "concurrent_old_verification_cannot_release_recheck_failed_blank",
            stale_denied,
            stale_release,
        )

        # ---- 5. Confirm revised manifest + retry; ledger must not duplicate
        receipt_after = self.confirm_manifest(
            manifest_after,
            status="REVISED_CONFIRMED",
            revoked_blank_ids=replan.revoked_blank_ids,
            extra_meta={
                "phase": "after-flatness-recheck",
                "replan_strategy": replan.recompute_strategy,
                "from_revision": replan.from_revision,
                "trigger_reading": replan.trigger_reading.to_dict(),
                "promoted_blank_ids": list(replan.promoted_blank_ids),
            },
        )
        receipt_after_retry = self.confirm_manifest(
            manifest_after,
            status="REVISED_CONFIRMED",
            revoked_blank_ids=replan.revoked_blank_ids,
            extra_meta={"phase": "after-flatness-recheck-retry"},
        )
        check(
            "retry_revised_order_confirmation_replays_without_duplicate",
            receipt_after_retry.replayed
            and receipt_after_retry.entry_id == receipt_after.entry_id,
            {
                "first_entry_id": receipt_after.entry_id,
                "retry_entry_id": receipt_after_retry.entry_id,
                "replayed": receipt_after_retry.replayed,
            },
        )
        entries = self.dispatch_log.list_entries(limit=10000)
        chain = self.dispatch_log.verify_chain(limit=10000)
        confirmations = self.wal_store.list_shipping_confirmations(shipping_order_id=order_id)
        check(
            "ledger_records_exactly_two_confirmations_before_and_after_recheck",
            len(entries) == 2 and len(confirmations) == 2,
            {
                "journal_entries": [
                    {"seq_no": e.seq_no, "entry_id": e.entry_id, "request_id": e.request_id}
                    for e in entries
                ],
                "confirmation_rows": [
                    {
                        "manifest_revision": c["manifest_revision"],
                        "journal_seq_no": c["journal_seq_no"],
                        "entry_id": c["entry_id"],
                        "status": c["status"],
                    }
                    for c in confirmations
                ],
            },
        )
        check("hash_chain_remains_intact_after_all_confirms", chain.intact, chain.to_dict())

        expected = scenario.get("expect") or {}
        if expected.get("expected_before_selected") is not None:
            check(
                "fixture_expectation_before_selection_matches",
                list(manifest_before.selected_blank_ids) == list(expected["expected_before_selected"]),
                {
                    "actual": list(manifest_before.selected_blank_ids),
                    "expected": list(expected["expected_before_selected"]),
                },
            )
        if expected.get("expected_after_selected") is not None:
            check(
                "fixture_expectation_after_selection_matches",
                list(manifest_after.selected_blank_ids) == list(expected["expected_after_selected"]),
                {
                    "actual": list(manifest_after.selected_blank_ids),
                    "expected": list(expected["expected_after_selected"]),
                },
            )
        if expected.get("baseline_tir_nm") is not None:
            before_line = manifest_before.line_by_id(near_blank)
            check(
                "fixture_expectation_baseline_reading_matches",
                before_line is not None
                and abs(before_line.catalog_tir_nm - float(expected["baseline_tir_nm"])) < 1e-9,
                {"catalog_tir_nm": before_line.catalog_tir_nm if before_line else None},
            )
        if expected.get("recheck_tir_nm") is not None:
            check(
                "fixture_expectation_recheck_reading_matches",
                abs(replan.trigger_reading.measured_tir_nm - float(expected["recheck_tir_nm"])) < 1e-9
                and not replan.trigger_reading.conforms_against(manifest_after.flatness_tolerance_nm),
                {
                    "measured_tir_nm": replan.trigger_reading.measured_tir_nm,
                    "tolerance_nm": manifest_after.flatness_tolerance_nm,
                },
            )

        return {
            "scenario_id": scenario.get("scenario_id", "shipping-recheck-scenario"),
            "title": scenario.get("title", ""),
            "shipping_order_id": order_id,
            "all_checks_passed": all(c["passed"] for c in checks),
            "checks": checks,
            "before_recheck": {
                "manifest": manifest_before.to_dict(),
                "confirmation": receipt_before.to_dict(),
                "retry_confirmation": receipt_before_retry.to_dict(),
            },
            "concurrent_old_verification": {
                "token": old_token.to_dict(),
                "release_before_recheck": baseline_release,
                "release_after_recheck": stale_release,
            },
            "replan": replan.to_dict(),
            "after_recheck": {
                "manifest": manifest_after.to_dict(),
                "confirmation": receipt_after.to_dict(),
                "retry_confirmation": receipt_after_retry.to_dict(),
            },
            "ledger": {
                "entries": [entry.to_dict() for entry in entries],
                "chain_integrity": chain.to_dict(),
                "shipping_confirmations": confirmations,
                "registry_audit_events": self.registry.audit_events,
            },
        }
