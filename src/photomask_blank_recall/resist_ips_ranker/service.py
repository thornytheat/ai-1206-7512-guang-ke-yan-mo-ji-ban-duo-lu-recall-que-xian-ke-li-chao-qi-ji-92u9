"""IPS exposure debiasing, shifted Softmax/LogSumExp stability, and batch-invariant ranker."""

from __future__ import annotations

import hashlib
import json
import math
from decimal import Decimal, localcontext
from typing import Any, Sequence

from photomask_blank_recall.blank_multi_hit.contracts import FusedBlankCandidate
from photomask_blank_recall.resist_ips_ranker.contracts import (
    BatchRankSlot,
    IpsRankerConfig,
    IpsRankingResult,
    RankedBlankCandidate,
)


def shifted_logsumexp(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute T * log(sum(exp(z_i / T))) safely via max-shift to prevent +/-500 overflow."""
    if not logits:
        raise ValueError("shifted_logsumexp requires at least one logit")
    temp = max(1e-6, float(temperature))
    scaled = [float(z) / temp for z in logits]
    m_max = max(scaled)
    if not math.isfinite(m_max):
        raise ValueError("non-finite logit encountered in shifted_logsumexp")
    acc = sum(math.exp(val - m_max) for val in scaled)
    return temp * (m_max + math.log(acc))


def shifted_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
    """Compute temperature-scaled Softmax probabilities invariant to constant shifts."""
    if not logits:
        return []
    temp = max(1e-6, float(temperature))
    scaled = [float(z) / temp for z in logits]
    m_max = max(scaled)
    exps = [math.exp(val - m_max) for val in scaled]
    denom = sum(exps)
    return [val / denom for val in exps]


def decimal_reference_logsumexp(logits: Sequence[float], temperature: float = 1.0, prec: int = 60) -> float:
    """High-precision Decimal reference for T * log(sum(exp(z_i / T)))."""
    if not logits:
        raise ValueError("decimal_reference_logsumexp requires at least one logit")
    with localcontext() as ctx:
        ctx.prec = max(50, prec)
        d_temp = Decimal(str(max(1e-6, float(temperature))))
        scaled = [Decimal(str(float(z))) / d_temp for z in logits]
        m_max = max(scaled)
        total = sum((val - m_max).exp() for val in scaled)
        res = d_temp * (m_max + total.ln())
        return float(res)


def decimal_reference_softmax(logits: Sequence[float], temperature: float = 1.0, prec: int = 60) -> list[float]:
    """High-precision Decimal reference for shifted Softmax."""
    if not logits:
        return []
    with localcontext() as ctx:
        ctx.prec = max(50, prec)
        d_temp = Decimal(str(max(1e-6, float(temperature))))
        scaled = [Decimal(str(float(z))) / d_temp for z in logits]
        m_max = max(scaled)
        exps = [(val - m_max).exp() for val in scaled]
        denom = sum(exps)
        return [float(val / denom) for val in exps]


class ResistIpsRankerService:
    """Ranks approved quartz blanks with IPS debiasing, OOD energy gating, and batch invariance."""

    def __init__(self, config: IpsRankerConfig, config_hash: str) -> None:
        self._config = config
        self._config_hash = config_hash
        self._cache: dict[tuple[str, str, bool], IpsRankingResult] = {}
        self._cache_hits = 0
        self._cache_misses = 0
        self._invalidations = 0

    @property
    def config_hash(self) -> str:
        return self._config_hash

    @property
    def config(self) -> IpsRankerConfig:
        return self._config

    def invalidate_cache(
        self,
        new_config_hash: str,
        config: IpsRankerConfig | None = None,
    ) -> None:
        """Clear ranking cache whenever policy revision or IPS parameters update."""
        self._cache.clear()
        self._config_hash = new_config_hash
        if config is not None:
            self._config = config
        self._invalidations += 1

    def cache_stats(self) -> dict[str, Any]:
        return {
            "config_hash": self._config_hash,
            "entries": len(self._cache),
            "hits": self._cache_hits,
            "misses": self._cache_misses,
            "invalidations": self._invalidations,
        }

    def _effective_propensity(self, candidate: FusedBlankCandidate) -> float:
        raw_p = candidate.blank.propensity
        if raw_p <= 0.0:
            pos = max(1, candidate.blank.exposure_position)
            raw_p = 1.0 / (1.0 + self._config.position_decay * (pos - 1))
        return max(self._config.min_propensity, min(1.0, raw_p))

    def _debiased_logit_for_slot(self, candidate: FusedBlankCandidate) -> tuple[float, float, float]:
        """Compute per-candidate IPS weight and debiased logit using zero cross-batch statistics."""
        eff_prop = self._effective_propensity(candidate)
        ips_weight = 1.0 / eff_prop
        # Bounded log-IPS debiasing rewards high-relevance items suppressed at lower positions.
        log_ips = math.log(ips_weight)
        relevance = max(0.0, candidate.fused_score)
        defect_penalty = 0.12 * (candidate.blank.particle_per_cm2 / 0.05)
        logit = (
            self._config.relevance_gain * relevance
            + self._config.ips_boost_alpha * relevance * log_ips
            - defect_penalty
        )
        return eff_prop, ips_weight, logit

    @staticmethod
    def _request_signature(request_id: str, candidates: Sequence[FusedBlankCandidate]) -> str:
        compact = [
            (
                c.blank.blank_id,
                round(c.fused_score, 8),
                round(c.blank.propensity, 6),
                c.blank.exposure_position,
                round(c.blank.particle_per_cm2, 6),
            )
            for c in candidates
        ]
        raw = json.dumps({"req": request_id, "cands": compact}, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]

    def _rank_slots_isolated(
        self,
        request_id: str,
        slots: Sequence[BatchRankSlot],
        is_out_of_domain: bool,
    ) -> IpsRankingResult:
        """Score one sequence of slots while strictly masking padded positions (is_pad=True)."""
        valid_candidates: list[FusedBlankCandidate] = [
            slot.candidate for slot in slots if (not slot.is_pad and slot.candidate is not None)
        ]
        if not valid_candidates:
            return IpsRankingResult(
                request_id=request_id,
                config_hash=self._config_hash,
                helmholtz_free_energy=0.0,
                ood_rejected=True,
                ood_reason="EMPTY_APPROVED_POOL" if not is_out_of_domain else "DOMAIN_OOD_AND_EMPTY_POOL",
                ranked_candidates=(),
                cache_hit=False,
            )

        per_item: list[tuple[FusedBlankCandidate, float, float, float]] = []
        logits: list[float] = []
        for cand in valid_candidates:
            eff_p, ips_w, logit = self._debiased_logit_for_slot(cand)
            per_item.append((cand, eff_p, ips_w, logit))
            logits.append(logit)

        # Helmholtz free energy F(x) = -T * LogSumExp(z / T)
        lse = shifted_logsumexp(logits, self._config.temperature)
        free_energy = -lse
        probs = shifted_softmax(logits, self._config.temperature)

        ood_rejected = False
        ood_reason = "IN_DOMAIN_CALIBRATED"
        if is_out_of_domain:
            ood_rejected = True
            ood_reason = "NO_PHOTOMASK_DOMAIN_SIGNAL"
        elif free_energy > self._config.ood_energy_ceiling:
            ood_rejected = True
            ood_reason = "HELMHOLTZ_ENERGY_ABOVE_CEILING"

        sortable = [
            (cand, eff_p, ips_w, logit, prob)
            for (cand, eff_p, ips_w, logit), prob in zip(per_item, probs)
        ]
        sortable.sort(key=lambda item: (-item[3], -item[4], item[0].blank.blank_id))

        ranked = tuple(
            RankedBlankCandidate(
                blank_id=cand.blank.blank_id,
                cassette_id=cand.blank.cassette_id,
                raw_fused_score=cand.fused_score,
                effective_propensity=eff_p,
                ips_weight=ips_w,
                debiased_logit=logit,
                calibrated_prob=prob,
                exposure_position=cand.blank.exposure_position,
                rank=idx,
            )
            for idx, (cand, eff_p, ips_w, logit, prob) in enumerate(sortable, start=1)
        )
        return IpsRankingResult(
            request_id=request_id,
            config_hash=self._config_hash,
            helmholtz_free_energy=free_energy,
            ood_rejected=ood_rejected,
            ood_reason=ood_reason,
            ranked_candidates=ranked,
            cache_hit=False,
        )

    def rank_candidates(
        self,
        request_id: str,
        candidates: Sequence[FusedBlankCandidate],
        is_out_of_domain: bool = False,
    ) -> IpsRankingResult:
        """Rank unpadded candidate list for a single request with config_hash caching."""
        sig = self._request_signature(request_id, candidates)
        cache_key = (self._config_hash, sig, bool(is_out_of_domain))
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._cache_hits += 1
            return IpsRankingResult(
                request_id=cached.request_id,
                config_hash=cached.config_hash,
                helmholtz_free_energy=cached.helmholtz_free_energy,
                ood_rejected=cached.ood_rejected,
                ood_reason=cached.ood_reason,
                ranked_candidates=cached.ranked_candidates,
                cache_hit=True,
            )
        self._cache_misses += 1
        slots = [BatchRankSlot(candidate=c, is_pad=False) for c in candidates]
        result = self._rank_slots_isolated(request_id, slots, is_out_of_domain)
        self._cache[cache_key] = result
        return result

    def rank_batch(
        self,
        batch_items: Sequence[tuple[str, Sequence[FusedBlankCandidate], bool]],
        pad_to: int | None = None,
    ) -> list[IpsRankingResult]:
        """Execute batch-invariant ranking across heterogeneous sequence lengths with padding masks."""
        if not batch_items:
            return []
        max_len = max((len(cands) for _, cands, _ in batch_items), default=0)
        target_width = max(max_len, int(pad_to)) if pad_to is not None else max_len

        padded_matrix: list[tuple[str, list[BatchRankSlot], bool]] = []
        for req_id, cands, is_ood in batch_items:
            row_slots = [BatchRankSlot(candidate=c, is_pad=False) for c in cands]
            while len(row_slots) < target_width:
                row_slots.append(BatchRankSlot(candidate=None, is_pad=True))
            padded_matrix.append((req_id, row_slots, is_ood))

        return [
            self._rank_slots_isolated(req_id, row_slots, is_ood)
            for req_id, row_slots, is_ood in padded_matrix
        ]
