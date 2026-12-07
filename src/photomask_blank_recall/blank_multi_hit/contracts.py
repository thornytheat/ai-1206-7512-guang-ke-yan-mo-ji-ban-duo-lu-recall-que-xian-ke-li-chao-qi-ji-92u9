"""Contracts for quartz blank catalog records and multi-channel recall fusion."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class BlankLotRecord:
    """Physical metrology, resist coating, and historical yield record for one quartz blank lot."""

    blank_id: str
    substrate_code: str
    absorber_family: str
    litho_node: str
    resist_grade: str
    coating_vendor: str
    quartz_grade: str
    pellicle_grade: str
    flatness_tir_nm: float
    birefringence_nm_cm: float
    transmission_pct: float
    defect_floor_nm: float
    pinhole_count: int
    max_pinhole_nm: float
    particle_per_cm2: float
    resist_coated_utc: str
    resist_shelf_hours: float
    hist_writes: int
    hist_passes: int
    exposure_position: int
    propensity: float
    cassette_id: str
    tags: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BlankLotRecord:
        return cls(
            blank_id=str(data["blank_id"]),
            substrate_code=str(data.get("substrate_code", "6025")),
            absorber_family=str(data.get("absorber_family", "CR_BINARY")),
            litho_node=str(data.get("litho_node", "ArF")),
            resist_grade=str(data.get("resist_grade", "CAR_ARF")),
            coating_vendor=str(data.get("coating_vendor", "GENERIC")),
            quartz_grade=str(data.get("quartz_grade", "SYNTHETIC_STD")),
            pellicle_grade=str(data.get("pellicle_grade", "DUV_193")),
            flatness_tir_nm=float(data.get("flatness_tir_nm", 250.0)),
            birefringence_nm_cm=float(data.get("birefringence_nm_cm", 1.5)),
            transmission_pct=float(data.get("transmission_pct", 0.05)),
            defect_floor_nm=float(data.get("defect_floor_nm", 40.0)),
            pinhole_count=int(data.get("pinhole_count", 0)),
            max_pinhole_nm=float(data.get("max_pinhole_nm", 0.0)),
            particle_per_cm2=float(data.get("particle_per_cm2", 0.02)),
            resist_coated_utc=str(data.get("resist_coated_utc", "")),
            resist_shelf_hours=float(data.get("resist_shelf_hours", 0.0)),
            hist_writes=int(data.get("hist_writes", 0)),
            hist_passes=int(data.get("hist_passes", 0)),
            exposure_position=int(data.get("exposure_position", 1)),
            propensity=float(data.get("propensity", 0.5)),
            cassette_id=str(data.get("cassette_id", "SMIF-6025-N1")),
            tags=tuple(str(t) for t in (data.get("tags") or ())),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "blank_id": self.blank_id,
            "substrate_code": self.substrate_code,
            "absorber_family": self.absorber_family,
            "litho_node": self.litho_node,
            "resist_grade": self.resist_grade,
            "coating_vendor": self.coating_vendor,
            "quartz_grade": self.quartz_grade,
            "pellicle_grade": self.pellicle_grade,
            "flatness_tir_nm": self.flatness_tir_nm,
            "birefringence_nm_cm": self.birefringence_nm_cm,
            "transmission_pct": self.transmission_pct,
            "defect_floor_nm": self.defect_floor_nm,
            "pinhole_count": self.pinhole_count,
            "max_pinhole_nm": self.max_pinhole_nm,
            "particle_per_cm2": self.particle_per_cm2,
            "resist_coated_utc": self.resist_coated_utc,
            "resist_shelf_hours": self.resist_shelf_hours,
            "hist_writes": self.hist_writes,
            "hist_passes": self.hist_passes,
            "exposure_position": self.exposure_position,
            "propensity": self.propensity,
            "cassette_id": self.cassette_id,
            "tags": list(self.tags),
        }


@dataclass(frozen=True)
class ChannelScoreCard:
    """Raw, calibrated quantile, and rank evidence for one retrieval channel."""

    channel_name: str
    raw_score: float
    quantile_score: float
    rank: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel_name": self.channel_name,
            "raw_score": round(self.raw_score, 6),
            "quantile_score": round(self.quantile_score, 6),
            "rank": self.rank,
        }


@dataclass(frozen=True)
class FusedBlankCandidate:
    """Multi-channel fused recall candidate ready for quarantine arbitration and IPS ranking."""

    blank: BlankLotRecord
    fused_score: float
    rrf_component: float
    quantile_component: float
    channel_cards: tuple[ChannelScoreCard, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "blank_id": self.blank.blank_id,
            "substrate_code": self.blank.substrate_code,
            "absorber_family": self.blank.absorber_family,
            "litho_node": self.blank.litho_node,
            "resist_grade": self.blank.resist_grade,
            "cassette_id": self.blank.cassette_id,
            "fused_score": round(self.fused_score, 6),
            "rrf_component": round(self.rrf_component, 6),
            "quantile_component": round(self.quantile_component, 6),
            "channels": [card.to_dict() for card in self.channel_cards],
        }


@dataclass(frozen=True)
class MultiHitRecallResult:
    """Complete output of three-channel recall and RRF + quantile fusion."""

    request_id: str
    total_catalog_size: int
    candidates: tuple[FusedBlankCandidate, ...]
    weights_used: dict[str, float]
    rrf_k: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "total_catalog_size": self.total_catalog_size,
            "weights_used": dict(self.weights_used),
            "rrf_k": self.rrf_k,
            "candidates": [cand.to_dict() for cand in self.candidates],
        }
