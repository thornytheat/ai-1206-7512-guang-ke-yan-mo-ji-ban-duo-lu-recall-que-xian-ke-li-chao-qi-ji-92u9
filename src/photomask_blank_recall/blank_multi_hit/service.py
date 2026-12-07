"""Three-channel quartz blank recall with RRF and empirical quantile calibration."""

from __future__ import annotations

import math
from collections import Counter
from typing import Iterable, Sequence

from photomask_blank_recall.blank_multi_hit.contracts import (
    BlankLotRecord,
    ChannelScoreCard,
    FusedBlankCandidate,
    MultiHitRecallResult,
)
from photomask_blank_recall.mask_intent_lexer.contracts import NormalizedMaskIntent

CHANNEL_ORDER = ("flatness_biref", "resist_bm25", "shop_yield")
DEFAULT_CHANNEL_WEIGHTS: dict[str, float] = {
    "flatness_biref": 0.38,
    "resist_bm25": 0.34,
    "shop_yield": 0.28,
}


def compute_empirical_quantiles(raw_by_id: dict[str, float]) -> dict[str, float]:
    """Map raw scores to mid-rank empirical CDF quantiles in [0, 1].

    Positively scaling all raw scores in a channel by any constant c > 0 preserves
    exact ordering and ties, leaving every empirical quantile unchanged.
    """
    n = len(raw_by_id)
    if n == 0:
        return {}
    if n == 1:
        only_id = next(iter(raw_by_id))
        return {only_id: 1.0}
    sorted_items = sorted(raw_by_id.items(), key=lambda kv: (kv[1], kv[0]))
    quantiles: dict[str, float] = {}
    idx = 0
    while idx < n:
        end = idx + 1
        val = sorted_items[idx][1]
        while end < n and sorted_items[end][1] == val:
            end += 1
        avg_pos = 0.5 * (idx + (end - 1))
        q = avg_pos / (n - 1)
        for pos in range(idx, end):
            quantiles[sorted_items[pos][0]] = q
        idx = end
    return quantiles


def compute_channel_ranks(raw_by_id: dict[str, float]) -> dict[str, int]:
    """Assign 1-based deterministic ranks sorted by descending score then ascending blank_id."""
    ordered = sorted(raw_by_id.items(), key=lambda kv: (-kv[1], kv[0]))
    return {item_id: rank for rank, (item_id, _) in enumerate(ordered, start=1)}


class BlankMultiHitService:
    """Executes dense flatness/birefringence, sparse resist BM25, and shop-yield recall."""

    def __init__(
        self,
        catalog: Sequence[BlankLotRecord],
        rrf_k: int = 40,
        channel_weights: dict[str, float] | None = None,
    ) -> None:
        self.catalog: tuple[BlankLotRecord, ...] = tuple(catalog)
        self.rrf_k = max(1, int(rrf_k))
        weights = dict(DEFAULT_CHANNEL_WEIGHTS)
        if channel_weights:
            for key in CHANNEL_ORDER:
                if key in channel_weights:
                    weights[key] = max(0.0, float(channel_weights[key]))
        total_w = sum(weights.values())
        if total_w <= 0.0:
            weights = dict(DEFAULT_CHANNEL_WEIGHTS)
            total_w = sum(weights.values())
        self.channel_weights = {k: v / total_w for k, v in weights.items()}
        self._doc_tokens: dict[str, Counter[str]] = {}
        self._doc_lengths: dict[str, int] = {}
        self._df: Counter[str] = Counter()
        self._avg_dl: float = 1.0
        self._build_sparse_index()

    @staticmethod
    def _tokenize_blank(blank: BlankLotRecord) -> list[str]:
        parts = [
            blank.substrate_code,
            blank.absorber_family,
            blank.litho_node,
            blank.resist_grade,
            blank.coating_vendor,
            blank.quartz_grade,
            blank.pellicle_grade,
            *blank.tags,
        ]
        tokens: list[str] = []
        for item in parts:
            cleaned = item.strip().lower()
            if cleaned:
                tokens.append(cleaned)
                for sub in cleaned.replace("-", "_").split("_"):
                    if len(sub) >= 2 and sub != cleaned:
                        tokens.append(sub)
        return tokens

    def _build_sparse_index(self) -> None:
        total_len = 0
        for blank in self.catalog:
            toks = self._tokenize_blank(blank)
            counts = Counter(toks)
            self._doc_tokens[blank.blank_id] = counts
            doc_len = sum(counts.values())
            self._doc_lengths[blank.blank_id] = max(1, doc_len)
            total_len += doc_len
            for term in counts:
                self._df[term] += 1
        self._avg_dl = (total_len / len(self.catalog)) if self.catalog else 1.0

    def _score_flatness_birefringence(self, intent: NormalizedMaskIntent) -> dict[str, float]:
        """Channel A: optical flatness TIR, birefringence, and defect-floor dense proximity."""
        target_vec = (
            1.0,
            1.0,
            1.0,
            1.0 if intent.substrate_code == "6025" else 0.7,
        )
        t_norm = math.sqrt(sum(v * v for v in target_vec))
        scores: dict[str, float] = {}
        for blank in self.catalog:
            tir_ratio = blank.flatness_tir_nm / max(intent.target_flatness_tir_nm, 1.0)
            biref_ratio = blank.birefringence_nm_cm / max(intent.max_birefringence_nm_cm, 0.05)
            def_ratio = blank.defect_floor_nm / max(intent.max_defect_nm, 1.0)

            tir_fit = math.exp(-0.75 * max(0.0, tir_ratio - 1.0) ** 2) * (1.05 if tir_ratio <= 1.0 else 0.65)
            biref_fit = math.exp(-0.75 * max(0.0, biref_ratio - 1.0) ** 2) * (1.05 if biref_ratio <= 1.0 else 0.65)
            def_fit = math.exp(-0.90 * max(0.0, def_ratio - 1.0) ** 2) * (1.08 if def_ratio <= 1.0 else 0.55)
            size_fit = 1.0 if blank.substrate_code == intent.substrate_code else 0.15

            cand_vec = (tir_fit, biref_fit, def_fit, size_fit)
            c_norm = math.sqrt(sum(v * v for v in cand_vec))
            cosine = sum(a * b for a, b in zip(target_vec, cand_vec)) / max(t_norm * c_norm, 1e-12)
            # Combine directional cosine with compliance magnitude so tight-TIR blanks outrank loose blanks.
            magnitude = (tir_fit + biref_fit + def_fit + size_fit) / 4.0
            scores[blank.blank_id] = 0.45 * cosine + 0.55 * magnitude
        return scores

    def _score_resist_bm25(self, intent: NormalizedMaskIntent) -> dict[str, float]:
        """Channel B: sparse BM25 match over EUV/DUV resist grade, absorber, and substrate tokens."""
        n_docs = len(self.catalog)
        if n_docs == 0:
            return {}
        k1 = 1.4
        b = 0.75
        q_terms = list(intent.query_tokens)
        if not q_terms:
            q_terms = [
                intent.substrate_code.lower(),
                intent.absorber_family.lower(),
                intent.litho_node.lower(),
                intent.resist_grade.lower(),
            ]
        scores: dict[str, float] = {}
        for blank in self.catalog:
            counts = self._doc_tokens.get(blank.blank_id, Counter())
            dl = self._doc_lengths.get(blank.blank_id, 1)
            bm25_sum = 0.0
            for term in q_terms:
                tf = counts.get(term, 0)
                if tf <= 0:
                    continue
                df = self._df.get(term, 0)
                idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                denom = tf + k1 * (1.0 - b + b * (dl / max(self._avg_dl, 1e-9)))
                bm25_sum += idf * ((tf * (k1 + 1.0)) / max(denom, 1e-9))
            # Exact absorber + litho node + resist alignment bonus
            if blank.absorber_family == intent.absorber_family:
                bm25_sum += 0.85
            if blank.litho_node == intent.litho_node:
                bm25_sum += 0.75
            if blank.resist_grade == intent.resist_grade:
                bm25_sum += 0.45
            scores[blank.blank_id] = bm25_sum
        return scores

    def _score_shop_yield(self, intent: NormalizedMaskIntent) -> dict[str, float]:
        """Channel C: Empirical-Bayes mask-shop write yield and substrate compatibility."""
        prior_alpha = 8.0
        prior_yield = 0.92
        scores: dict[str, float] = {}
        for blank in self.catalog:
            writes = max(0, blank.hist_writes)
            passes = min(writes, max(0, blank.hist_passes))
            smoothed_yield = (passes + prior_alpha * prior_yield) / (writes + prior_alpha)
            volume_conf = 1.0 - math.exp(-writes / 60.0)
            domain_compat = 1.0
            if blank.substrate_code != intent.substrate_code:
                domain_compat *= 0.55
            if blank.absorber_family != intent.absorber_family:
                domain_compat *= 0.80
            defect_margin = max(0.25, 1.0 - max(0.0, blank.defect_floor_nm - intent.max_defect_nm) / 100.0)
            scores[blank.blank_id] = (0.75 * smoothed_yield + 0.25 * volume_conf) * domain_compat * defect_margin
        return scores

    def fuse_precomputed_channels(
        self,
        request_id: str,
        raw_channels: dict[str, dict[str, float]],
        top_k: int = 12,
        blanks_override: Iterable[BlankLotRecord] | None = None,
    ) -> MultiHitRecallResult:
        """Fuse heterogeneous channel scores via RRF + empirical quantile calibration."""
        pool = tuple(blanks_override) if blanks_override is not None else self.catalog
        if not pool:
            return MultiHitRecallResult(
                request_id=request_id,
                total_catalog_size=0,
                candidates=(),
                weights_used=dict(self.channel_weights),
                rrf_k=self.rrf_k,
            )
        quantiles_by_ch: dict[str, dict[str, float]] = {}
        ranks_by_ch: dict[str, dict[str, int]] = {}
        for ch_name in CHANNEL_ORDER:
            ch_scores = {b.blank_id: float(raw_channels.get(ch_name, {}).get(b.blank_id, 0.0)) for b in pool}
            quantiles_by_ch[ch_name] = compute_empirical_quantiles(ch_scores)
            ranks_by_ch[ch_name] = compute_channel_ranks(ch_scores)

        fused_list: list[FusedBlankCandidate] = []
        max_rrf = sum(self.channel_weights[ch] / (self.rrf_k + 1.0) for ch in CHANNEL_ORDER)
        for blank in pool:
            bid = blank.blank_id
            rrf_val = 0.0
            q_val = 0.0
            cards: list[ChannelScoreCard] = []
            for ch_name in CHANNEL_ORDER:
                w = self.channel_weights[ch_name]
                rk = ranks_by_ch[ch_name][bid]
                qt = quantiles_by_ch[ch_name][bid]
                raw_s = float(raw_channels.get(ch_name, {}).get(bid, 0.0))
                rrf_val += w / (self.rrf_k + rk)
                q_val += w * qt
                cards.append(
                    ChannelScoreCard(
                        channel_name=ch_name,
                        raw_score=raw_s,
                        quantile_score=qt,
                        rank=rk,
                    )
                )
            rrf_norm = rrf_val / max(max_rrf, 1e-12)
            fused_score = 0.55 * rrf_norm + 0.45 * q_val
            fused_list.append(
                FusedBlankCandidate(
                    blank=blank,
                    fused_score=fused_score,
                    rrf_component=rrf_norm,
                    quantile_component=q_val,
                    channel_cards=tuple(cards),
                )
            )
        fused_list.sort(key=lambda c: (-c.fused_score, c.blank.blank_id))
        limit = max(1, int(top_k))
        return MultiHitRecallResult(
            request_id=request_id,
            total_catalog_size=len(pool),
            candidates=tuple(fused_list[:limit]),
            weights_used=dict(self.channel_weights),
            rrf_k=self.rrf_k,
        )

    def recall(self, intent: NormalizedMaskIntent, top_k: int = 12) -> MultiHitRecallResult:
        """Run all three heterogeneous recall channels and return fused candidates."""
        raw_channels = {
            "flatness_biref": self._score_flatness_birefringence(intent),
            "resist_bm25": self._score_resist_bm25(intent),
            "shop_yield": self._score_shop_yield(intent),
        }
        return self.fuse_precomputed_channels(intent.request_id, raw_channels, top_k=top_k)
