"""Bounded Hamilton largest-remainder allocation across SMIF and FOUP cassettes."""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Sequence

from photomask_blank_recall.cassette_quota_divider.contracts import (
    CassetteAllocationLine,
    CassetteAllocationPlan,
    CassettePodSpec,
    CassetteQuotaError,
)


class CassetteQuotaDividerService:
    """Allocates integer quartz blank lots across SMIF/FOUP pods with exact conservation."""

    def __init__(self, pods: Sequence[CassettePodSpec]) -> None:
        self._pods: tuple[CassettePodSpec, ...] = self._validate_pods(pods)

    @property
    def pods(self) -> tuple[CassettePodSpec, ...]:
        return self._pods

    @staticmethod
    def _validate_pods(pods: Sequence[CassettePodSpec]) -> tuple[CassettePodSpec, ...]:
        if not pods:
            raise CassetteQuotaError("EMPTY_CASSETTE_POOL", "at least one SMIF/FOUP cassette is required")
        seen: set[str] = set()
        validated: list[CassettePodSpec] = []
        for pod in pods:
            if pod.cassette_id in seen:
                raise CassetteQuotaError("DUPLICATE_CASSETTE_ID", f"duplicate cassette_id: {pod.cassette_id}")
            if pod.min_reserve < 0 or pod.max_capacity < 0 or pod.min_reserve > pod.max_capacity:
                raise CassetteQuotaError(
                    "INVALID_CASSETTE_BOUNDS",
                    f"{pod.cassette_id}: min_reserve={pod.min_reserve} > max_capacity={pod.max_capacity}",
                )
            if pod.demand_weight < 0.0 or not math.isfinite(pod.demand_weight):
                raise CassetteQuotaError("INVALID_DEMAND_WEIGHT", f"{pod.cassette_id}: {pod.demand_weight}")
            seen.add(pod.cassette_id)
            validated.append(pod)
        return tuple(validated)

    def update_pods(self, pods: Sequence[CassettePodSpec]) -> None:
        self._pods = self._validate_pods(pods)

    def allocate(
        self,
        requested_lots: int,
        weights_by_cassette: dict[str, float] | None = None,
        pods_override: Sequence[CassettePodSpec] | None = None,
    ) -> CassetteAllocationPlan:
        """Allocate integer lots using water-filling bounds + Hamilton largest remainder."""
        if requested_lots < 0:
            raise CassetteQuotaError("NEGATIVE_LOT_REQUEST", f"requested_lots must be >= 0, got {requested_lots}")

        active_pods = self._validate_pods(pods_override) if pods_override is not None else self._pods
        total_min = sum(p.min_reserve for p in active_pods)
        total_cap = sum(p.max_capacity for p in active_pods)
        if total_min > total_cap:
            raise CassetteQuotaError("INFEASIBLE_RESERVE_SUM", f"sum(min_reserve)={total_min} > sum(max_capacity)={total_cap}")

        effective_target = min(max(int(requested_lots), total_min), total_cap)
        alloc: dict[str, int] = {p.cassette_id: p.min_reserve for p in active_pods}
        remaining = effective_target - total_min

        # Resolve effective non-negative demand weights with uniform fallback when all are zero.
        raw_weights: dict[str, float] = {}
        for p in active_pods:
            w = float(weights_by_cassette.get(p.cassette_id, p.demand_weight)) if weights_by_cassette else p.demand_weight
            if w < 0.0 or not math.isfinite(w):
                raise CassetteQuotaError("INVALID_DEMAND_WEIGHT", f"{p.cassette_id}: {w}")
            raw_weights[p.cassette_id] = w

        exact_quotas: dict[str, float] = {p.cassette_id: float(p.min_reserve) for p in active_pods}
        remainders: dict[str, float] = {p.cassette_id: 0.0 for p in active_pods}

        # Iteratively water-fill headroom so saturated pods spill excess cleanly to open pods.
        open_ids = [p.cassette_id for p in active_pods if alloc[p.cassette_id] < p.max_capacity]
        headroom = {p.cassette_id: p.max_capacity - alloc[p.cassette_id] for p in active_pods}

        while remaining > 0 and open_ids:
            weight_sum = sum(raw_weights[cid] for cid in open_ids)
            if weight_sum <= 0.0:
                effective_w = {cid: 1.0 for cid in open_ids}
                weight_sum = float(len(open_ids))
            else:
                effective_w = {cid: raw_weights[cid] for cid in open_ids}

            dec_rem = Decimal(remaining)
            dec_wsum = Decimal(str(weight_sum))
            provisional_exact: dict[str, Decimal] = {}
            saturated_now: list[str] = []

            for cid in open_ids:
                share = (dec_rem * Decimal(str(effective_w[cid]))) / dec_wsum
                provisional_exact[cid] = share
                if share >= Decimal(headroom[cid]):
                    saturated_now.append(cid)

            if saturated_now:
                # Cap saturated cassettes at max_capacity and carry leftover remainder to next pass.
                for cid in saturated_now:
                    cap_add = headroom[cid]
                    alloc[cid] += cap_add
                    exact_quotas[cid] = float(alloc[cid])
                    remainders[cid] = 0.0
                    remaining -= cap_add
                    headroom[cid] = 0
                open_ids = [cid for cid in open_ids if headroom[cid] > 0]
                continue

            # No open cassette exceeds its remaining headroom: apply floor + largest remainder.
            floors: dict[str, int] = {}
            rems: dict[str, Decimal] = {}
            for cid in open_ids:
                share = provisional_exact[cid]
                fl = int(share)
                floors[cid] = fl
                rems[cid] = share - Decimal(fl)
                alloc[cid] += fl
                exact_quotas[cid] = float(Decimal(alloc[cid]) + rems[cid])
                remainders[cid] = float(rems[cid])

            shortfall = remaining - sum(floors.values())
            if shortfall > 0:
                ranked_for_extra = sorted(
                    open_ids,
                    key=lambda cid: (-rems[cid], -effective_w[cid], cid),
                )
                for cid in ranked_for_extra[:shortfall]:
                    alloc[cid] += 1
            remaining = 0

        lines: list[CassetteAllocationLine] = []
        for p in active_pods:
            cid = p.cassette_id
            lines.append(
                CassetteAllocationLine(
                    cassette_id=cid,
                    pod_type=p.pod_type,
                    bay=p.bay,
                    demand_weight=raw_weights[cid],
                    min_reserve=p.min_reserve,
                    max_capacity=p.max_capacity,
                    exact_quota=exact_quotas[cid],
                    remainder=remainders[cid],
                    allocated_lots=alloc[cid],
                )
            )

        total_allocated = sum(line.allocated_lots for line in lines)
        bounds_ok = all(line.min_reserve <= line.allocated_lots <= line.max_capacity for line in lines)
        conservation_ok = (total_allocated == effective_target) and bounds_ok
        if not conservation_ok:
            raise CassetteQuotaError(
                "CONSERVATION_INVARIANT_FAILED",
                f"allocated={total_allocated} != target={effective_target}",
            )

        return CassetteAllocationPlan(
            requested_lots=int(requested_lots),
            effective_target_lots=effective_target,
            total_allocated_lots=total_allocated,
            total_capacity=total_cap,
            conservation_verified=conservation_ok,
            lines=tuple(lines),
        )
