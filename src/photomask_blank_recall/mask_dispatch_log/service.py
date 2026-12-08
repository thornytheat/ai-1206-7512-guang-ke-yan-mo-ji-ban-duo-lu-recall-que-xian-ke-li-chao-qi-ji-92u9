"""SHA-256 hash-chained dispatch journal, config_hash cache, and atomic fsync export."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

from photomask_blank_recall.blank_wal_store import BlankWalStore, utc_now_iso
from photomask_blank_recall.mask_dispatch_log.contracts import (
    ChainIntegrityReport,
    DispatchExportReceipt,
    DispatchJournalEntry,
    DispatchLogError,
    IdempotentDispatchReceipt,
)


class MaskDispatchLogService:
    """Records tamper-evident blank dispatch decisions and exports atomic JSON snapshots."""

    def __init__(self, wal_store: BlankWalStore, config_hash: str) -> None:
        self._wal_store = wal_store
        self._config_hash = config_hash
        self._summary_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._cache_hits = 0
        self._cache_misses = 0
        self._invalidations = 0

    @property
    def config_hash(self) -> str:
        return self._config_hash

    def invalidate_cache(self, new_config_hash: str) -> None:
        """Clear cached dispatch summary views whenever policy config_hash changes."""
        self._summary_cache.clear()
        self._config_hash = new_config_hash
        self._invalidations += 1

    def cache_stats(self) -> dict[str, Any]:
        return {
            "config_hash": self._config_hash,
            "entries": len(self._summary_cache),
            "hits": self._cache_hits,
            "misses": self._cache_misses,
            "invalidations": self._invalidations,
        }

    def record_dispatch(
        self,
        request_id: str,
        policy_revision: int,
        approved_blanks: list[str],
        blocked_items: list[dict[str, Any]],
        cassette_allocations: list[dict[str, Any]],
        extra_meta: dict[str, Any] | None = None,
    ) -> DispatchJournalEntry:
        """Append one hash-chained dispatch and quarantine interception record."""
        entry_id = f"DSP-{uuid.uuid4().hex[:12].upper()}"
        created_utc = utc_now_iso()
        payload: dict[str, Any] = {
            "approved_blanks": list(approved_blanks),
            "blocked_items": list(blocked_items),
            "cassette_allocations": list(cassette_allocations),
            "storage_mode": self._wal_store.storage_mode,
        }
        if extra_meta:
            payload["meta"] = dict(extra_meta)
        raw = self._wal_store.append_journal_entry(
            entry_id=entry_id,
            request_id=request_id,
            config_hash=self._config_hash,
            policy_revision=policy_revision,
            payload=payload,
            created_utc=created_utc,
        )
        entry = DispatchJournalEntry.from_dict(raw)
        self._summary_cache[(self._config_hash, request_id)] = {
            "entry_id": entry.entry_id,
            "entry_hash": entry.entry_hash,
            "approved_count": len(approved_blanks),
            "blocked_count": len(blocked_items),
            "config_hash": self._config_hash,
            "policy_revision": policy_revision,
        }
        return entry

    def record_shipping_order_confirmation(
        self,
        *,
        idempotency_key: str,
        shipping_order_id: str,
        manifest_revision: int,
        policy_revision: int,
        approved_blanks: list[str],
        blocked_items: list[dict[str, Any]],
        cassette_allocations: list[dict[str, Any]],
        content_fingerprint: str,
        revoked_blanks: list[str] | None = None,
        status: str = "CONFIRMED",
        extra_meta: dict[str, Any] | None = None,
    ) -> IdempotentDispatchReceipt:
        """Confirm a shipping-order manifest exactly once per (order, revision, fingerprint).

        A retried confirmation with the same idempotency key replays the original hash-chain
        entry instead of appending a duplicate dispatch record.
        """
        entry_id = f"DSP-{uuid.uuid4().hex[:12].upper()}"
        created_utc = utc_now_iso()
        payload: dict[str, Any] = {
            "kind": "shipping_order_confirmation",
            "shipping_order_id": shipping_order_id,
            "manifest_revision": int(manifest_revision),
            "idempotency_key": idempotency_key,
            "approved_blanks": list(approved_blanks),
            "revoked_blanks": list(revoked_blanks or []),
            "blocked_items": list(blocked_items),
            "cassette_allocations": list(cassette_allocations),
            "storage_mode": self._wal_store.storage_mode,
        }
        if extra_meta:
            payload["meta"] = dict(extra_meta)

        result = self._wal_store.append_shipping_confirmation_atomic(
            idempotency_key=idempotency_key,
            shipping_order_id=shipping_order_id,
            manifest_revision=int(manifest_revision),
            entry_id=entry_id,
            config_hash=self._config_hash,
            policy_revision=policy_revision,
            payload=payload,
            created_utc=created_utc,
            content_fingerprint=content_fingerprint,
            confirmed_blank_ids=list(approved_blanks),
            revoked_blank_ids=list(revoked_blanks or []),
            status=status,
        )
        confirmation = result["confirmation"]
        if result["replayed"]:
            journal_raw = self._wal_store.get_journal_entry_by_seq(
                int(confirmation["journal_seq_no"])
            )
            journal_entry = DispatchJournalEntry.from_dict(journal_raw) if journal_raw else None
            self._cache_hits += 1
        else:
            journal_entry = DispatchJournalEntry.from_dict(result["journal"])
            self._summary_cache[(self._config_hash, shipping_order_id)] = {
                "entry_id": journal_entry.entry_id,
                "entry_hash": journal_entry.entry_hash,
                "approved_count": len(approved_blanks),
                "blocked_count": len(blocked_items),
                "config_hash": self._config_hash,
                "policy_revision": policy_revision,
                "idempotent": False,
            }
            self._cache_misses += 1

        return IdempotentDispatchReceipt(
            idempotency_key=str(confirmation["idempotency_key"]),
            shipping_order_id=str(confirmation["shipping_order_id"]),
            manifest_revision=int(confirmation["manifest_revision"]),
            replayed=bool(result["replayed"]),
            journal_seq_no=int(confirmation["journal_seq_no"]),
            entry_id=str(confirmation["entry_id"]),
            entry_hash=journal_entry.entry_hash if journal_entry is not None else "",
            content_fingerprint=str(confirmation["content_fingerprint"]),
            confirmed_blank_ids=tuple(confirmation["confirmed_blank_ids"]),
            revoked_blank_ids=tuple(confirmation["revoked_blank_ids"]),
            status=str(confirmation["status"]),
            created_utc=str(confirmation["created_utc"]),
            journal_entry=journal_entry,
        )

    def get_cached_summary(self, request_id: str) -> dict[str, Any] | None:
        """Fetch cached dispatch summary if active config_hash matches."""
        hit = self._summary_cache.get((self._config_hash, request_id))
        if hit is not None:
            self._cache_hits += 1
            return {**hit, "cache_hit": True}
        self._cache_misses += 1
        return None

    def list_entries(self, limit: int = 100) -> list[DispatchJournalEntry]:
        rows = self._wal_store.list_journal_entries(limit=limit)
        return [DispatchJournalEntry.from_dict(r) for r in rows]

    def verify_chain(self, limit: int = 10000) -> ChainIntegrityReport:
        """Recompute SHA-256 linkage across all journal records to detect tampering."""
        entries = self.list_entries(limit=limit)
        if not entries:
            return ChainIntegrityReport(
                intact=True,
                checked_entries=0,
                broken_seq_no=None,
                broken_entry_id=None,
                detail="empty journal verified",
            )
        expected_prev = "0" * 64
        for idx, item in enumerate(entries):
            if item.prev_hash != expected_prev:
                return ChainIntegrityReport(
                    intact=False,
                    checked_entries=idx + 1,
                    broken_seq_no=item.seq_no,
                    broken_entry_id=item.entry_id,
                    detail=f"prev_hash mismatch at seq_no={item.seq_no}",
                )
            payload_json = json.dumps(item.payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            material = (
                f"{item.entry_id}|{item.request_id}|{item.config_hash}|"
                f"{item.policy_revision}|{item.created_utc}|{item.prev_hash}|{payload_json}"
            )
            recomputed = hashlib.sha256(material.encode("utf-8")).hexdigest()
            if recomputed != item.entry_hash:
                return ChainIntegrityReport(
                    intact=False,
                    checked_entries=idx + 1,
                    broken_seq_no=item.seq_no,
                    broken_entry_id=item.entry_id,
                    detail=f"entry_hash mismatch at seq_no={item.seq_no}",
                )
            expected_prev = item.entry_hash
        return ChainIntegrityReport(
            intact=True,
            checked_entries=len(entries),
            broken_seq_no=None,
            broken_entry_id=None,
            detail="all hash-chain links verified",
        )

    def export_atomic(self, target_path: str | Path, limit: int = 1000) -> DispatchExportReceipt:
        """Atomically export verified dispatch journal via temp file + fsync + os.replace."""
        dest = Path(target_path)
        parent = dest.parent
        if parent.exists() and not parent.is_dir():
            raise DispatchLogError("EXPORT_PARENT_NOT_DIR", f"export parent is a file: {parent}")
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DispatchLogError("EXPORT_MKDIR_FAILED", f"cannot create {parent}: {exc}") from exc

        entries = self.list_entries(limit=limit)
        integrity = self.verify_chain(limit=limit)
        document = {
            "exported_utc": utc_now_iso(),
            "active_config_hash": self._config_hash,
            "storage_mode": self._wal_store.storage_mode,
            "chain_integrity": integrity.to_dict(),
            "entries": [entry.to_dict() for entry in entries],
        }
        encoded = (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()

        tmp_name: str | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{dest.name}.",
                suffix=".tmp",
                dir=str(parent),
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
            except Exception:
                raise
            os.replace(tmp_name, dest)
            tmp_name = None
            try:
                dir_fd = os.open(str(parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        except OSError as exc:
            if tmp_name and os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            raise DispatchLogError("EXPORT_WRITE_FAILED", f"atomic export failed for {dest}: {exc}") from exc

        return DispatchExportReceipt(
            export_path=str(dest),
            entry_count=len(entries),
            chain_intact=integrity.intact,
            export_sha256=digest,
            bytes_written=len(encoded),
            config_hash=self._config_hash,
        )
