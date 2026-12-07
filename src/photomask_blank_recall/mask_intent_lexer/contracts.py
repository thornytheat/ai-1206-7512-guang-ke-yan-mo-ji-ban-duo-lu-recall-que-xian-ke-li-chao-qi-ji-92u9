"""Typed contracts for photomask blank dispatch request normalization."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class MaskIntentError(ValueError):
    """Raised when a mask-shop request cannot be parsed into valid specifications."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class TokenSpan:
    """Character-level span mapping a normalized token back to raw request text."""

    surface: str
    canonical: str
    category: str
    start_char: int
    end_char: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface": self.surface,
            "canonical": self.canonical,
            "category": self.category,
            "start_char": self.start_char,
            "end_char": self.end_char,
        }


@dataclass(frozen=True)
class RawMaskRequest:
    """Inbound mask-shop blank retrieval request before unit/alias normalization."""

    request_id: str
    raw_query: str = ""
    substrate: str = ""
    absorber: str = ""
    litho_node: str = ""
    resist_grade: str = ""
    max_defect_spec: str | float | int | None = None
    max_flatness_tir_nm: str | float | int | None = None
    max_birefringence_nm_cm: str | float | int | None = None
    max_pinhole_count: int = 0
    requested_lots: int = 4
    eval_time: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RawMaskRequest:
        if not isinstance(data, dict):
            raise MaskIntentError("INVALID_REQUEST_PAYLOAD", "request payload must be a JSON object")
        req_id = str(data.get("request_id") or "").strip() or "REQ-ADHOC"
        raw_lots = data.get("requested_lots", 4)
        try:
            lots = int(raw_lots)
        except (TypeError, ValueError) as exc:
            raise MaskIntentError("INVALID_LOT_COUNT", f"requested_lots must be integer: {raw_lots}") from exc
        raw_pinhole = data.get("max_pinhole_count", 0)
        try:
            pinhole_cap = int(raw_pinhole)
        except (TypeError, ValueError) as exc:
            raise MaskIntentError("INVALID_PINHOLE_CAP", f"max_pinhole_count must be integer: {raw_pinhole}") from exc
        return cls(
            request_id=req_id,
            raw_query=str(data.get("raw_query") or ""),
            substrate=str(data.get("substrate") or ""),
            absorber=str(data.get("absorber") or ""),
            litho_node=str(data.get("litho_node") or ""),
            resist_grade=str(data.get("resist_grade") or ""),
            max_defect_spec=data.get("max_defect_spec"),
            max_flatness_tir_nm=data.get("max_flatness_tir_nm"),
            max_birefringence_nm_cm=data.get("max_birefringence_nm_cm"),
            max_pinhole_count=pinhole_cap,
            requested_lots=lots,
            eval_time=str(data.get("eval_time") or ""),
        )


@dataclass(frozen=True)
class NormalizedMaskIntent:
    """Canonical photomask retrieval intent used across recall, gate, and ranking."""

    request_id: str
    substrate_code: str
    absorber_family: str
    litho_node: str
    resist_grade: str
    max_defect_nm: float
    target_flatness_tir_nm: float
    max_birefringence_nm_cm: float
    max_pinhole_count: int
    requested_lots: int
    eval_time_utc: str
    eval_epoch_sec: float
    query_tokens: tuple[str, ...]
    token_spans: tuple[TokenSpan, ...] = field(default_factory=tuple)
    is_out_of_domain: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "substrate_code": self.substrate_code,
            "absorber_family": self.absorber_family,
            "litho_node": self.litho_node,
            "resist_grade": self.resist_grade,
            "max_defect_nm": self.max_defect_nm,
            "target_flatness_tir_nm": self.target_flatness_tir_nm,
            "max_birefringence_nm_cm": self.max_birefringence_nm_cm,
            "max_pinhole_count": self.max_pinhole_count,
            "requested_lots": self.requested_lots,
            "eval_time_utc": self.eval_time_utc,
            "eval_epoch_sec": self.eval_epoch_sec,
            "query_tokens": list(self.query_tokens),
            "token_spans": [span.to_dict() for span in self.token_spans],
            "is_out_of_domain": self.is_out_of_domain,
            "warnings": list(self.warnings),
        }
