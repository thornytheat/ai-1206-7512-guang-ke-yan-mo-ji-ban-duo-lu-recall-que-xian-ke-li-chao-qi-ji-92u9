"""Contracts for hash-chained photomask blank dispatch and quarantine logs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class DispatchLogError(RuntimeError):
    """Raised when dispatch journal export or integrity verification fails."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class DispatchJournalEntry:
    """Single immutable SHA-256 hash-chained dispatch and quarantine record."""

    seq_no: int
    entry_id: str
    request_id: str
    config_hash: str
    policy_revision: int
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str
    created_utc: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DispatchJournalEntry:
        return cls(
            seq_no=int(data["seq_no"]),
            entry_id=str(data["entry_id"]),
            request_id=str(data["request_id"]),
            config_hash=str(data["config_hash"]),
            policy_revision=int(data["policy_revision"]),
            payload=dict(data["payload"]),
            prev_hash=str(data["prev_hash"]),
            entry_hash=str(data["entry_hash"]),
            created_utc=str(data["created_utc"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "entry_id": self.entry_id,
            "request_id": self.request_id,
            "config_hash": self.config_hash,
            "policy_revision": self.policy_revision,
            "payload": dict(self.payload),
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "created_utc": self.created_utc,
        }


@dataclass(frozen=True)
class ChainIntegrityReport:
    """Audit result of SHA-256 hash-chain continuity across the dispatch journal."""

    intact: bool
    checked_entries: int
    broken_seq_no: int | None
    broken_entry_id: str | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "intact": self.intact,
            "checked_entries": self.checked_entries,
            "broken_seq_no": self.broken_seq_no,
            "broken_entry_id": self.broken_entry_id,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class DispatchExportReceipt:
    """Receipt returned after atomic temp-file fsync + os.replace JSON export."""

    export_path: str
    entry_count: int
    chain_intact: bool
    export_sha256: str
    bytes_written: int
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "export_path": self.export_path,
            "entry_count": self.entry_count,
            "chain_intact": self.chain_intact,
            "export_sha256": self.export_sha256,
            "bytes_written": self.bytes_written,
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True)
class IdempotentDispatchReceipt:
    """Result of a shipping-order confirmation: either a new chain entry or a replay."""

    idempotency_key: str
    shipping_order_id: str
    manifest_revision: int
    replayed: bool
    journal_seq_no: int
    entry_id: str
    entry_hash: str
    content_fingerprint: str
    confirmed_blank_ids: tuple[str, ...]
    revoked_blank_ids: tuple[str, ...]
    status: str
    created_utc: str
    journal_entry: DispatchJournalEntry | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "idempotency_key": self.idempotency_key,
            "shipping_order_id": self.shipping_order_id,
            "manifest_revision": self.manifest_revision,
            "replayed": self.replayed,
            "journal_seq_no": self.journal_seq_no,
            "entry_id": self.entry_id,
            "entry_hash": self.entry_hash,
            "content_fingerprint": self.content_fingerprint,
            "confirmed_blank_ids": list(self.confirmed_blank_ids),
            "revoked_blank_ids": list(self.revoked_blank_ids),
            "status": self.status,
            "created_utc": self.created_utc,
            "journal_entry": self.journal_entry.to_dict() if self.journal_entry is not None else None,
        }
