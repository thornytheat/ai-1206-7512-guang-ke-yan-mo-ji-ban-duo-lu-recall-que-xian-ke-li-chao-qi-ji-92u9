"""Optimistic policy registry publishing pinhole/resist bans and invalidating caches."""

from __future__ import annotations

from typing import Any, Sequence

from photomask_blank_recall.blank_ban_registry.contracts import (
    PolicyPublishReceipt,
    PolicyRegistryError,
    PolicyRevisionView,
)
from photomask_blank_recall.blank_wal_store import (
    BlankWalStore,
    PolicySnapshotRow,
)
from photomask_blank_recall.mask_dispatch_log.service import MaskDispatchLogService
from photomask_blank_recall.pinhole_shelf_gate.contracts import GateRule
from photomask_blank_recall.pinhole_shelf_gate.service import PinholeShelfGateService
from photomask_blank_recall.resist_ips_ranker.contracts import IpsRankerConfig
from photomask_blank_recall.resist_ips_ranker.service import ResistIpsRankerService


class BlankBanRegistryService:
    """Manages versioned quarantine/IPS policies under SQLite WAL optimistic locking."""

    def __init__(
        self,
        wal_store: BlankWalStore,
        initial_policy: dict[str, Any],
        gate_service: PinholeShelfGateService | None = None,
        ranker_service: ResistIpsRankerService | None = None,
        dispatch_log_service: MaskDispatchLogService | None = None,
    ) -> None:
        self._wal_store = wal_store
        self._gate_service = gate_service
        self._ranker_service = ranker_service
        self._dispatch_log_service = dispatch_log_service
        self._validate_policy_payload(initial_policy)
        self._active_snapshot = self._wal_store.seed_policy_if_empty(
            initial_policy,
            operator="system-seed",
            note="initial photomask blank policy",
        )
        self._sync_downstream(self._active_snapshot)

    def attach_downstream(
        self,
        gate_service: PinholeShelfGateService | None = None,
        ranker_service: ResistIpsRankerService | None = None,
        dispatch_log_service: MaskDispatchLogService | None = None,
    ) -> None:
        """Register or replace downstream services notified on policy version change."""
        if gate_service is not None:
            self._gate_service = gate_service
        if ranker_service is not None:
            self._ranker_service = ranker_service
        if dispatch_log_service is not None:
            self._dispatch_log_service = dispatch_log_service
        self._sync_downstream(self._active_snapshot)

    @staticmethod
    def _validate_policy_payload(payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            raise PolicyRegistryError("INVALID_POLICY_PAYLOAD", "policy must be a JSON object")
        raw_rules = payload.get("quarantine_rules")
        if not isinstance(raw_rules, list) or not raw_rules:
            raise PolicyRegistryError("EMPTY_QUARANTINE_RULES", "policy must define non-empty quarantine_rules")
        seen_ids: set[str] = set()
        for entry in raw_rules:
            if not isinstance(entry, dict):
                raise PolicyRegistryError("INVALID_RULE_ENTRY", "each rule must be a JSON object")
            rule = GateRule.from_dict(entry)
            if rule.rule_id in seen_ids:
                raise PolicyRegistryError("DUPLICATE_RULE_ID", f"duplicate rule_id: {rule.rule_id}")
            seen_ids.add(rule.rule_id)
        ips_raw = payload.get("ips_settings") or {}
        if not isinstance(ips_raw, dict):
            raise PolicyRegistryError("INVALID_IPS_SETTINGS", "ips_settings must be an object")
        IpsRankerConfig.from_dict(ips_raw)

    @staticmethod
    def _extract_rules(payload: dict[str, Any]) -> tuple[GateRule, ...]:
        return tuple(GateRule.from_dict(item) for item in payload.get("quarantine_rules", []))

    @staticmethod
    def _extract_ips_config(payload: dict[str, Any]) -> IpsRankerConfig:
        return IpsRankerConfig.from_dict(dict(payload.get("ips_settings") or {}))

    def _sync_downstream(self, snapshot: PolicySnapshotRow) -> tuple[str, ...]:
        invalidated: list[str] = []
        rules = self._extract_rules(snapshot.policy_payload)
        ips_cfg = self._extract_ips_config(snapshot.policy_payload)
        if self._gate_service is not None:
            self._gate_service.invalidate_cache(snapshot.config_hash, rules=rules)
            invalidated.append("pinhole_shelf_gate")
        if self._ranker_service is not None:
            self._ranker_service.invalidate_cache(snapshot.config_hash, config=ips_cfg)
            invalidated.append("resist_ips_ranker")
        if self._dispatch_log_service is not None:
            self._dispatch_log_service.invalidate_cache(snapshot.config_hash)
            invalidated.append("mask_dispatch_log")
        return tuple(invalidated)

    def active_snapshot(self) -> PolicySnapshotRow:
        snap = self._wal_store.get_active_policy()
        if snap is None:
            raise PolicyRegistryError("NO_ACTIVE_POLICY", "policy_head is uninitialized")
        self._active_snapshot = snap
        return snap

    def list_revision_views(self) -> list[PolicyRevisionView]:
        rows = self._wal_store.list_revisions()
        return [
            PolicyRevisionView(
                revision=r.revision,
                config_hash=r.config_hash,
                policy_tag=str(r.policy_payload.get("policy_tag", "untagged")),
                rule_count=len(r.policy_payload.get("quarantine_rules", [])),
                operator=r.operator,
                note=r.note,
                created_utc=r.created_utc,
            )
            for r in rows
        ]

    def publish_policy(
        self,
        new_rules: Sequence[GateRule | dict[str, Any]] | None = None,
        ips_overrides: dict[str, Any] | None = None,
        expected_revision: int | None = None,
        operator: str = "maskshop-engineer",
        note: str = "publish updated pinhole/resist policy",
        policy_tag: str | None = None,
    ) -> PolicyPublishReceipt:
        """Atomically publish a new policy revision with BEGIN IMMEDIATE optimistic lock."""
        current = self.active_snapshot()
        exp_rev = current.revision if expected_revision is None else int(expected_revision)

        next_payload = dict(current.policy_payload)
        if policy_tag:
            next_payload["policy_tag"] = policy_tag
        if new_rules is not None:
            serialized_rules = [
                r.to_dict() if isinstance(r, GateRule) else GateRule.from_dict(r).to_dict()
                for r in new_rules
            ]
            next_payload["quarantine_rules"] = serialized_rules
        if ips_overrides:
            merged_ips = dict(next_payload.get("ips_settings") or {})
            merged_ips.update(ips_overrides)
            next_payload["ips_settings"] = merged_ips

        next_payload["policy_version"] = exp_rev + 1
        self._validate_policy_payload(next_payload)

        published = self._wal_store.publish_policy_optimistic(
            policy_payload=next_payload,
            expected_revision=exp_rev,
            operator=operator,
            note=note,
        )
        self._active_snapshot = published
        invalidated = self._sync_downstream(published)
        return PolicyPublishReceipt(
            action="PUBLISH",
            previous_revision=current.revision,
            active_revision=published.revision,
            previous_config_hash=current.config_hash,
            active_config_hash=published.config_hash,
            invalidated_services=invalidated,
            storage_mode=self._wal_store.storage_mode,
            degraded_storage=self._wal_store.degraded_storage,
            operator=operator,
            note=note,
        )

    def rollback_policy(
        self,
        target_revision: int,
        expected_revision: int | None = None,
        operator: str = "maskshop-engineer",
        reason: str = "rollback to prior baseline",
    ) -> PolicyPublishReceipt:
        """Roll back to target_revision as a new monotonic revision and invalidate caches."""
        current = self.active_snapshot()
        exp_rev = current.revision if expected_revision is None else int(expected_revision)
        target = self._wal_store.get_revision(int(target_revision))
        if target is None:
            raise PolicyRegistryError("TARGET_REVISION_NOT_FOUND", f"revision {target_revision} does not exist")

        restored_payload = dict(target.policy_payload)
        restored_payload["policy_version"] = exp_rev + 1
        restored_payload["rollback_from_revision"] = current.revision
        restored_payload["rollback_to_revision"] = target.revision
        self._validate_policy_payload(restored_payload)

        published = self._wal_store.publish_policy_optimistic(
            policy_payload=restored_payload,
            expected_revision=exp_rev,
            operator=operator,
            note=f"rollback->{target.revision}: {reason}",
        )
        self._active_snapshot = published
        invalidated = self._sync_downstream(published)
        return PolicyPublishReceipt(
            action="ROLLBACK",
            previous_revision=current.revision,
            active_revision=published.revision,
            previous_config_hash=current.config_hash,
            active_config_hash=published.config_hash,
            invalidated_services=invalidated,
            storage_mode=self._wal_store.storage_mode,
            degraded_storage=self._wal_store.degraded_storage,
            operator=operator,
            note=reason,
        )
