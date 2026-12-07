"""Contracts for SMIF/FOUP cassette pod capacity bounds and integer lot allocation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class CassetteQuotaError(ValueError):
    """Raised when cassette reserve/capacity constraints or target lots are infeasible."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class CassettePodSpec:
    """SMIF/FOUP cassette station definition with reserve floor and slot capacity."""

    cassette_id: str
    pod_type: str
    bay: str
    min_reserve: int
    max_capacity: int
    demand_weight: float = 1.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CassettePodSpec:
        cid = str(data["cassette_id"]).strip()
        min_res = int(data.get("min_reserve", 0))
        max_cap = int(data.get("max_capacity", 0))
        weight = float(data.get("demand_weight", 1.0))
        if min_res < 0 or max_cap < 0 or min_res > max_cap:
            raise CassetteQuotaError(
                "INVALID_CASSETTE_BOUNDS",
                f"{cid}: min_reserve={min_res} max_capacity={max_cap}",
            )
        if weight < 0.0:
            raise CassetteQuotaError("NEGATIVE_DEMAND_WEIGHT", f"{cid}: weight={weight}")
        return cls(
            cassette_id=cid,
            pod_type=str(data.get("pod_type", "SMIF")),
            bay=str(data.get("bay", "EBL-BAY-A")),
            min_reserve=min_res,
            max_capacity=max_cap,
            demand_weight=weight,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "cassette_id": self.cassette_id,
            "pod_type": self.pod_type,
            "bay": self.bay,
            "min_reserve": self.min_reserve,
            "max_capacity": self.max_capacity,
            "demand_weight": round(self.demand_weight, 6),
        }


@dataclass(frozen=True)
class CassetteAllocationLine:
    """Exact integer lot allocation for one SMIF/FOUP cassette."""

    cassette_id: str
    pod_type: str
    bay: str
    demand_weight: float
    min_reserve: int
    max_capacity: int
    exact_quota: float
    remainder: float
    allocated_lots: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "cassette_id": self.cassette_id,
            "pod_type": self.pod_type,
            "bay": self.bay,
            "demand_weight": round(self.demand_weight, 6),
            "min_reserve": self.min_reserve,
            "max_capacity": self.max_capacity,
            "exact_quota": round(self.exact_quota, 6),
            "remainder": round(self.remainder, 6),
            "allocated_lots": self.allocated_lots,
        }


@dataclass(frozen=True)
class CassetteAllocationPlan:
    """Complete integer lot allocation plan with conservation verification metadata."""

    requested_lots: int
    effective_target_lots: int
    total_allocated_lots: int
    total_capacity: int
    conservation_verified: bool
    lines: tuple[CassetteAllocationLine, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_lots": self.requested_lots,
            "effective_target_lots": self.effective_target_lots,
            "total_allocated_lots": self.total_allocated_lots,
            "total_capacity": self.total_capacity,
            "conservation_verified": self.conservation_verified,
            "lines": [line.to_dict() for line in self.lines],
        }
