"""SQLite WAL storage layer with BEGIN IMMEDIATE optimistic revision locking."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class WalStorageError(RuntimeError):
    """Raised when SQLite WAL storage encounters a structural error."""


class StalePolicyRevisionError(WalStorageError):
    """Raised when an optimistic revision expectation does not match active state."""

    def __init__(self, expected_revision: int, current_revision: int) -> None:
        self.code = "STALE_REVISION_CONFLICT"
        self.expected_revision = expected_revision
        self.current_revision = current_revision
        super().__init__(
            f"STALE_REVISION_CONFLICT: expected revision {expected_revision}, "
            f"but active revision is {current_revision}"
        )


@dataclass(frozen=True)
class PolicySnapshotRow:
    """Immutable view of a stored blank quarantine and ranking policy revision."""

    revision: int
    config_hash: str
    policy_payload: dict[str, Any]
    operator: str
    note: str
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "config_hash": self.config_hash,
            "policy_payload": self.policy_payload,
            "operator": self.operator,
            "note": self.note,
            "created_utc": self.created_utc,
        }


def compute_policy_digest(policy_payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical policy JSON."""
    canonical = json.dumps(policy_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def utc_now_iso() -> str:
    """Return canonical ISO-8601 UTC timestamp with Z suffix."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class BlankWalStore:
    """Thread-safe SQLite WAL persistence with graceful unwritable-path fallback."""

    def __init__(self, db_path: str | Path) -> None:
        self.requested_path = str(db_path)
        self._lock = threading.RLock()
        self.degraded_storage = False
        self.storage_mode = "SQLITE_WAL"
        self.fallback_reason = ""
        self._conn = self._open_connection(Path(db_path))
        self._init_schema()

    def _open_connection(self, target: Path) -> sqlite3.Connection:
        try:
            if str(target) == ":memory:":
                self.degraded_storage = True
                self.storage_mode = "MEMORY_DIRECT"
                conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
                conn.row_factory = sqlite3.Row
                return conn
            parent = target.parent
            if parent.exists() and not parent.is_dir():
                raise OSError(f"parent path is not a directory: {parent}")
            parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and target.is_dir():
                raise OSError(f"database path points to a directory: {target}")
            conn = sqlite3.connect(str(target), check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            return conn
        except (OSError, sqlite3.Error) as exc:
            self.degraded_storage = True
            self.storage_mode = "MEMORY_FALLBACK"
            self.fallback_reason = f"{type(exc).__name__}: {exc}"
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS policy_revisions (
                    revision INTEGER PRIMARY KEY,
                    config_hash TEXT NOT NULL,
                    policy_json TEXT NOT NULL,
                    operator TEXT NOT NULL,
                    note TEXT NOT NULL,
                    created_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS policy_head (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    active_revision INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    updated_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dispatch_journal (
                    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT NOT NULL UNIQUE,
                    request_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    policy_revision INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    created_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shipping_order_confirmations (
                    idempotency_key TEXT PRIMARY KEY,
                    shipping_order_id TEXT NOT NULL,
                    manifest_revision INTEGER NOT NULL,
                    journal_seq_no INTEGER NOT NULL,
                    entry_id TEXT NOT NULL UNIQUE,
                    content_fingerprint TEXT NOT NULL,
                    confirmed_blank_ids_json TEXT NOT NULL,
                    revoked_blank_ids_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_utc TEXT NOT NULL,
                    UNIQUE (shipping_order_id, manifest_revision)
                );
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def seed_policy_if_empty(
        self,
        policy_payload: dict[str, Any],
        operator: str = "bootstrap",
        note: str = "initial seed policy",
    ) -> PolicySnapshotRow:
        """Insert revision 1 only when no policy revision exists yet."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                head = self._conn.execute(
                    "SELECT active_revision FROM policy_head WHERE singleton_id = 1"
                ).fetchone()
                if head is not None:
                    row = self._read_revision_unlocked(int(head["active_revision"]))
                    self._conn.execute("COMMIT")
                    assert row is not None
                    return row
                digest = compute_policy_digest(policy_payload)
                now = utc_now_iso()
                raw_json = json.dumps(policy_payload, sort_keys=True, ensure_ascii=False)
                self._conn.execute(
                    """
                    INSERT INTO policy_revisions (revision, config_hash, policy_json, operator, note, created_utc)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (1, digest, raw_json, operator, note, now),
                )
                self._conn.execute(
                    """
                    INSERT INTO policy_head (singleton_id, active_revision, config_hash, updated_utc)
                    VALUES (1, ?, ?, ?)
                    """,
                    (1, digest, now),
                )
                self._conn.execute("COMMIT")
                return PolicySnapshotRow(
                    revision=1,
                    config_hash=digest,
                    policy_payload=policy_payload,
                    operator=operator,
                    note=note,
                    created_utc=now,
                )
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def _read_revision_unlocked(self, revision: int) -> PolicySnapshotRow | None:
        row = self._conn.execute(
            """
            SELECT revision, config_hash, policy_json, operator, note, created_utc
            FROM policy_revisions
            WHERE revision = ?
            """,
            (revision,),
        ).fetchone()
        if row is None:
            return None
        return PolicySnapshotRow(
            revision=int(row["revision"]),
            config_hash=str(row["config_hash"]),
            policy_payload=json.loads(str(row["policy_json"])),
            operator=str(row["operator"]),
            note=str(row["note"]),
            created_utc=str(row["created_utc"]),
        )

    def get_active_policy(self) -> PolicySnapshotRow | None:
        with self._lock:
            head = self._conn.execute(
                "SELECT active_revision FROM policy_head WHERE singleton_id = 1"
            ).fetchone()
            if head is None:
                return None
            return self._read_revision_unlocked(int(head["active_revision"]))

    def get_revision(self, revision: int) -> PolicySnapshotRow | None:
        with self._lock:
            return self._read_revision_unlocked(revision)

    def list_revisions(self) -> list[PolicySnapshotRow]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT revision, config_hash, policy_json, operator, note, created_utc
                FROM policy_revisions
                ORDER BY revision ASC
                """
            ).fetchall()
            return [
                PolicySnapshotRow(
                    revision=int(r["revision"]),
                    config_hash=str(r["config_hash"]),
                    policy_payload=json.loads(str(r["policy_json"])),
                    operator=str(r["operator"]),
                    note=str(r["note"]),
                    created_utc=str(r["created_utc"]),
                )
                for r in rows
            ]

    def publish_policy_optimistic(
        self,
        policy_payload: dict[str, Any],
        expected_revision: int,
        operator: str = "maskshop-ops",
        note: str = "policy update",
    ) -> PolicySnapshotRow:
        """Atomically publish expected_revision + 1 under SQLite BEGIN IMMEDIATE."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                head = self._conn.execute(
                    "SELECT active_revision FROM policy_head WHERE singleton_id = 1"
                ).fetchone()
                current_rev = int(head["active_revision"]) if head is not None else 0
                if current_rev != expected_revision:
                    raise StalePolicyRevisionError(expected_revision, current_rev)
                max_row = self._conn.execute(
                    "SELECT COALESCE(MAX(revision), 0) AS max_rev FROM policy_revisions"
                ).fetchone()
                next_rev = max(current_rev, int(max_row["max_rev"])) + 1
                digest = compute_policy_digest(policy_payload)
                now = utc_now_iso()
                raw_json = json.dumps(policy_payload, sort_keys=True, ensure_ascii=False)
                self._conn.execute(
                    """
                    INSERT INTO policy_revisions (revision, config_hash, policy_json, operator, note, created_utc)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (next_rev, digest, raw_json, operator, note, now),
                )
                if head is None:
                    self._conn.execute(
                        """
                        INSERT INTO policy_head (singleton_id, active_revision, config_hash, updated_utc)
                        VALUES (1, ?, ?, ?)
                        """,
                        (next_rev, digest, now),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE policy_head
                        SET active_revision = ?, config_hash = ?, updated_utc = ?
                        WHERE singleton_id = 1
                        """,
                        (next_rev, digest, now),
                    )
                self._conn.execute("COMMIT")
                return PolicySnapshotRow(
                    revision=next_rev,
                    config_hash=digest,
                    policy_payload=policy_payload,
                    operator=operator,
                    note=note,
                    created_utc=now,
                )
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def append_journal_entry(
        self,
        entry_id: str,
        request_id: str,
        config_hash: str,
        policy_revision: int,
        payload: dict[str, Any],
        created_utc: str,
    ) -> dict[str, Any]:
        """Append a SHA-256 hash-chained dispatch/quarantine journal record."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                last = self._conn.execute(
                    "SELECT entry_hash FROM dispatch_journal ORDER BY seq_no DESC LIMIT 1"
                ).fetchone()
                prev_hash = str(last["entry_hash"]) if last is not None else ("0" * 64)
                payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                chain_material = (
                    f"{entry_id}|{request_id}|{config_hash}|{policy_revision}|"
                    f"{created_utc}|{prev_hash}|{payload_json}"
                )
                entry_hash = hashlib.sha256(chain_material.encode("utf-8")).hexdigest()
                cur = self._conn.execute(
                    """
                    INSERT INTO dispatch_journal (
                        entry_id, request_id, config_hash, policy_revision,
                        payload_json, prev_hash, entry_hash, created_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry_id,
                        request_id,
                        config_hash,
                        policy_revision,
                        payload_json,
                        prev_hash,
                        entry_hash,
                        created_utc,
                    ),
                )
                seq_no = int(cur.lastrowid or 0)
                self._conn.execute("COMMIT")
                return {
                    "seq_no": seq_no,
                    "entry_id": entry_id,
                    "request_id": request_id,
                    "config_hash": config_hash,
                    "policy_revision": policy_revision,
                    "payload": payload,
                    "prev_hash": prev_hash,
                    "entry_hash": entry_hash,
                    "created_utc": created_utc,
                }
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _confirmation_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "idempotency_key": str(row["idempotency_key"]),
            "shipping_order_id": str(row["shipping_order_id"]),
            "manifest_revision": int(row["manifest_revision"]),
            "journal_seq_no": int(row["journal_seq_no"]),
            "entry_id": str(row["entry_id"]),
            "content_fingerprint": str(row["content_fingerprint"]),
            "confirmed_blank_ids": json.loads(str(row["confirmed_blank_ids_json"])),
            "revoked_blank_ids": json.loads(str(row["revoked_blank_ids_json"])),
            "status": str(row["status"]),
            "created_utc": str(row["created_utc"]),
        }

    def get_shipping_confirmation(self, idempotency_key: str) -> dict[str, Any] | None:
        """Fetch a recorded shipping-order confirmation by its idempotency key."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM shipping_order_confirmations WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return self._confirmation_row_to_dict(row) if row is not None else None

    def get_shipping_confirmation_by_order_revision(
        self, shipping_order_id: str, manifest_revision: int
    ) -> dict[str, Any] | None:
        """Fetch a confirmation for an order+manifest revision (retry replay path)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM shipping_order_confirmations
                WHERE shipping_order_id = ? AND manifest_revision = ?
                """,
                (shipping_order_id, int(manifest_revision)),
            ).fetchone()
            return self._confirmation_row_to_dict(row) if row is not None else None

    def list_shipping_confirmations(self, shipping_order_id: str | None = None) -> list[dict[str, Any]]:
        """List shipping confirmations, optionally filtered to one order, oldest first."""
        with self._lock:
            if shipping_order_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM shipping_order_confirmations ORDER BY manifest_revision ASC, rowid ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM shipping_order_confirmations
                    WHERE shipping_order_id = ?
                    ORDER BY manifest_revision ASC, rowid ASC
                    """,
                    (shipping_order_id,),
                ).fetchall()
            return [self._confirmation_row_to_dict(r) for r in rows]

    def get_journal_entry_by_seq(self, seq_no: int) -> dict[str, Any] | None:
        """Read one hash-chained journal entry by its sequence number."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT seq_no, entry_id, request_id, config_hash, policy_revision,
                       payload_json, prev_hash, entry_hash, created_utc
                FROM dispatch_journal WHERE seq_no = ?
                """,
                (int(seq_no),),
            ).fetchone()
            if row is None:
                return None
            return {
                "seq_no": int(row["seq_no"]),
                "entry_id": str(row["entry_id"]),
                "request_id": str(row["request_id"]),
                "config_hash": str(row["config_hash"]),
                "policy_revision": int(row["policy_revision"]),
                "payload": json.loads(str(row["payload_json"])),
                "prev_hash": str(row["prev_hash"]),
                "entry_hash": str(row["entry_hash"]),
                "created_utc": str(row["created_utc"]),
            }

    def append_shipping_confirmation_atomic(
        self,
        *,
        idempotency_key: str,
        shipping_order_id: str,
        manifest_revision: int,
        entry_id: str,
        config_hash: str,
        policy_revision: int,
        payload: dict[str, Any],
        created_utc: str,
        content_fingerprint: str,
        confirmed_blank_ids: list[str],
        revoked_blank_ids: list[str],
        status: str,
    ) -> dict[str, Any]:
        """Atomically record an idempotent shipping confirmation + hash-chain journal entry.

        A retry with the same idempotency key (or same order+manifest revision) replays the
        original confirmation without appending a second journal row.
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM shipping_order_confirmations WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is None:
                    existing = self._conn.execute(
                        """
                        SELECT * FROM shipping_order_confirmations
                        WHERE shipping_order_id = ? AND manifest_revision = ?
                        """,
                        (shipping_order_id, int(manifest_revision)),
                    ).fetchone()
                if existing is not None:
                    self._conn.execute("COMMIT")
                    return {
                        "replayed": True,
                        "confirmation": self._confirmation_row_to_dict(existing),
                        "journal": None,
                    }

                last = self._conn.execute(
                    "SELECT entry_hash FROM dispatch_journal ORDER BY seq_no DESC LIMIT 1"
                ).fetchone()
                prev_hash = str(last["entry_hash"]) if last is not None else ("0" * 64)
                payload_json = json.dumps(
                    payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                )
                chain_material = (
                    f"{entry_id}|{shipping_order_id}|{config_hash}|{policy_revision}|"
                    f"{created_utc}|{prev_hash}|{payload_json}"
                )
                entry_hash = hashlib.sha256(chain_material.encode("utf-8")).hexdigest()
                cur = self._conn.execute(
                    """
                    INSERT INTO dispatch_journal (
                        entry_id, request_id, config_hash, policy_revision,
                        payload_json, prev_hash, entry_hash, created_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry_id,
                        shipping_order_id,
                        config_hash,
                        policy_revision,
                        payload_json,
                        prev_hash,
                        entry_hash,
                        created_utc,
                    ),
                )
                seq_no = int(cur.lastrowid or 0)
                confirmed_json = json.dumps(list(confirmed_blank_ids), ensure_ascii=False)
                revoked_json = json.dumps(list(revoked_blank_ids), ensure_ascii=False)
                self._conn.execute(
                    """
                    INSERT INTO shipping_order_confirmations (
                        idempotency_key, shipping_order_id, manifest_revision, journal_seq_no,
                        entry_id, content_fingerprint, confirmed_blank_ids_json,
                        revoked_blank_ids_json, status, created_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        idempotency_key,
                        shipping_order_id,
                        int(manifest_revision),
                        seq_no,
                        entry_id,
                        content_fingerprint,
                        confirmed_json,
                        revoked_json,
                        status,
                        created_utc,
                    ),
                )
                self._conn.execute("COMMIT")
                journal_raw = {
                    "seq_no": seq_no,
                    "entry_id": entry_id,
                    "request_id": shipping_order_id,
                    "config_hash": config_hash,
                    "policy_revision": policy_revision,
                    "payload": payload,
                    "prev_hash": prev_hash,
                    "entry_hash": entry_hash,
                    "created_utc": created_utc,
                }
                confirmation = {
                    "idempotency_key": idempotency_key,
                    "shipping_order_id": shipping_order_id,
                    "manifest_revision": int(manifest_revision),
                    "journal_seq_no": seq_no,
                    "entry_id": entry_id,
                    "content_fingerprint": content_fingerprint,
                    "confirmed_blank_ids": list(confirmed_blank_ids),
                    "revoked_blank_ids": list(revoked_blank_ids),
                    "status": status,
                    "created_utc": created_utc,
                }
                return {"replayed": False, "confirmation": confirmation, "journal": journal_raw}
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_journal_entries(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT seq_no, entry_id, request_id, config_hash, policy_revision,
                       payload_json, prev_hash, entry_hash, created_utc
                FROM dispatch_journal
                ORDER BY seq_no ASC
                LIMIT ?
                """,
                (max(1, limit),),
            ).fetchall()
            return [
                {
                    "seq_no": int(r["seq_no"]),
                    "entry_id": str(r["entry_id"]),
                    "request_id": str(r["request_id"]),
                    "config_hash": str(r["config_hash"]),
                    "policy_revision": int(r["policy_revision"]),
                    "payload": json.loads(str(r["payload_json"])),
                    "prev_hash": str(r["prev_hash"]),
                    "entry_hash": str(r["entry_hash"]),
                    "created_utc": str(r["created_utc"]),
                }
                for r in rows
            ]

    def tamper_entry_for_audit_test(self, seq_no: int, forged_payload: dict[str, Any]) -> None:
        """Mutate payload_json directly to simulate tampering in integrity tests."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                raw = json.dumps(forged_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                self._conn.execute(
                    "UPDATE dispatch_journal SET payload_json = ? WHERE seq_no = ?",
                    (raw, seq_no),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
