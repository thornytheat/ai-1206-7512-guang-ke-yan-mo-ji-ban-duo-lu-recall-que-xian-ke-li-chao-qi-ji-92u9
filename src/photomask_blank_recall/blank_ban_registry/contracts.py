"""Contracts for pinhole/resist quarantine policy versioning and cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class PolicyRegistryError(ValueError):
    """Raised when policy validation, publishing, or rollback fails."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class PolicyRevisionView:
    """Read-only summary of one stored pinhole/resist policy revision."""

    revision: int
    config_hash: str
    policy_tag: str
    rule_count: int
    operator: str
    note: str
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "config_hash": self.config_hash,
            "policy_tag": self.policy_tag,
            "rule_count": self.rule_count,
            "operator": self.operator,
            "note": self.note,
            "created_utc": self.created_utc,
        }


@dataclass(frozen=True)
class PolicyPublishReceipt:
    """Confirmation of optimistic policy publish or rollback with cache invalidation scope."""

    action: str
    previous_revision: int
    active_revision: int
    previous_config_hash: str
    active_config_hash: str
    invalidated_services: tuple[str, ...]
    storage_mode: str
    degraded_storage: bool
    operator: str
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "previous_revision": self.previous_revision,
            "active_revision": self.active_revision,
            "previous_config_hash": self.previous_config_hash,
            "active_config_hash": self.active_config_hash,
            "invalidated_services": list(self.invalidated_services),
            "storage_mode": self.storage_mode,
            "degraded_storage": self.degraded_storage,
            "operator": self.operator,
            "note": self.note,
        }
