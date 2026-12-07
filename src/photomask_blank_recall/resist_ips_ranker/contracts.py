"""Contracts for IPS debiasing, temperature-scaled calibration, and batch ranking."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from photomask_blank_recall.blank_multi_hit.contracts import FusedBlankCandidate


@dataclass(frozen=True)
class IpsRankerConfig:
    """Hyperparameters governing IPS clipping, Softmax temperature, and OOD free-energy cutoff."""

    min_propensity: float = 0.05
    temperature: float = 1.25
    ood_energy_ceiling: float = -1.10
    position_decay: float = 0.18
    ips_boost_alpha: float = 0.42
    relevance_gain: float = 2.6

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> IpsRankerConfig:
        return cls(
            min_propensity=max(1e-4, float(data.get("min_propensity", 0.05))),
            temperature=max(1e-3, float(data.get("temperature", 1.25))),
            ood_energy_ceiling=float(data.get("ood_energy_ceiling", -1.10)),
            position_decay=max(0.0, float(data.get("position_decay", 0.18))),
            ips_boost_alpha=float(data.get("ips_boost_alpha", 0.42)),
            relevance_gain=float(data.get("relevance_gain", 2.6)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_propensity": self.min_propensity,
            "temperature": self.temperature,
            "ood_energy_ceiling": self.ood_energy_ceiling,
            "position_decay": self.position_decay,
            "ips_boost_alpha": self.ips_boost_alpha,
            "relevance_gain": self.relevance_gain,
        }


@dataclass(frozen=True)
class BatchRankSlot:
    """Single slot inside a padded ranking batch (is_pad=True marks masked padding)."""

    candidate: FusedBlankCandidate | None
    is_pad: bool = False


@dataclass(frozen=True)
class RankedBlankCandidate:
    """IPS-debiased and calibrated blank lot candidate."""

    blank_id: str
    cassette_id: str
    raw_fused_score: float
    effective_propensity: float
    ips_weight: float
    debiased_logit: float
    calibrated_prob: float
    exposure_position: int
    rank: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "blank_id": self.blank_id,
            "cassette_id": self.cassette_id,
            "raw_fused_score": round(self.raw_fused_score, 6),
            "effective_propensity": round(self.effective_propensity, 6),
            "ips_weight": round(self.ips_weight, 6),
            "debiased_logit": round(self.debiased_logit, 9),
            "calibrated_prob": round(self.calibrated_prob, 9),
            "exposure_position": self.exposure_position,
            "rank": self.rank,
        }


@dataclass(frozen=True)
class IpsRankingResult:
    """Calibrated ranking output with Helmholtz free-energy OOD verdict and cache metadata."""

    request_id: str
    config_hash: str
    helmholtz_free_energy: float
    ood_rejected: bool
    ood_reason: str
    ranked_candidates: tuple[RankedBlankCandidate, ...]
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "config_hash": self.config_hash,
            "helmholtz_free_energy": round(self.helmholtz_free_energy, 9),
            "ood_rejected": self.ood_rejected,
            "ood_reason": self.ood_reason,
            "cache_hit": self.cache_hit,
            "ranked_candidates": [item.to_dict() for item in self.ranked_candidates],
        }
