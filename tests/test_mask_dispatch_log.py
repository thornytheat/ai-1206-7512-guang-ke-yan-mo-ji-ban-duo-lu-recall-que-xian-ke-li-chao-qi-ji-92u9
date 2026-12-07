"""Unit tests for SHA-256 hash-chained dispatch journal and atomic export."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from photomask_blank_recall.blank_wal_store import BlankWalStore
from photomask_blank_recall.mask_dispatch_log import (
    DispatchLogError,
    MaskDispatchLogService,
)


class TestMaskDispatchLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "journal.sqlite"
        self.store = BlankWalStore(self.db_path)
        self.log = MaskDispatchLogService(self.store, config_hash="cfg-hash-1")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_hash_chain_linkage_verified_across_multiple_entries(self) -> None:
        e1 = self.log.record_dispatch("REQ-1", 1, ["QB-1"], [], [{"cassette_id": "SMIF-A", "allocated_lots": 2}])
        e2 = self.log.record_dispatch("REQ-2", 1, [], [{"blank_id": "QB-PIN"}], [])
        e3 = self.log.record_dispatch("REQ-3", 1, ["QB-2"], [], [{"cassette_id": "SMIF-B", "allocated_lots": 1}])

        self.assertEqual(e1.prev_hash, "0" * 64)
        self.assertEqual(e2.prev_hash, e1.entry_hash)
        self.assertEqual(e3.prev_hash, e2.entry_hash)
        integrity = self.log.verify_chain()
        self.assertTrue(integrity.intact)
        self.assertEqual(integrity.checked_entries, 3)

    def test_tampering_payload_breaks_hash_chain_detection(self) -> None:
        self.log.record_dispatch("REQ-T1", 1, ["QB-1"], [], [])
        e2 = self.log.record_dispatch("REQ-T2", 1, ["QB-2"], [], [])
        self.store.tamper_entry_for_audit_test(e2.seq_no, {"approved_blanks": ["QB-FORGED"]})

        integrity = self.log.verify_chain()
        self.assertFalse(integrity.intact)
        self.assertEqual(integrity.broken_seq_no, e2.seq_no)
        self.assertEqual(integrity.broken_entry_id, e2.entry_id)

    def test_atomic_export_writes_verified_json_with_zero_temp_leftovers(self) -> None:
        self.log.record_dispatch("REQ-EX1", 1, ["QB-1", "QB-2"], [], [])
        export_dir = Path(self._tmp.name) / "exports"
        target = export_dir / "dispatch_snapshot.json"
        receipt = self.log.export_atomic(target)

        self.assertTrue(target.is_file())
        self.assertTrue(receipt.chain_intact)
        self.assertEqual(receipt.entry_count, 1)
        leftovers = [p for p in export_dir.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])
        doc = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(len(doc["entries"]), 1)
        self.assertTrue(doc["chain_integrity"]["intact"])

    def test_atomic_export_rejects_blocker_regular_file_parent(self) -> None:
        blocker = Path(self._tmp.name) / "blocker_file"
        blocker.write_text("file not dir", encoding="utf-8")
        with self.assertRaises(DispatchLogError) as ctx:
            self.log.export_atomic(blocker / "out.json")
        self.assertEqual(ctx.exception.code, "EXPORT_PARENT_NOT_DIR")

    def test_config_hash_cache_invalidated_on_policy_update(self) -> None:
        self.log.record_dispatch("REQ-C1", 1, ["QB-1"], [], [])
        hit = self.log.get_cached_summary("REQ-C1")
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertTrue(hit["cache_hit"])

        self.log.invalidate_cache("cfg-hash-2")
        self.assertIsNone(self.log.get_cached_summary("REQ-C1"))
        self.assertEqual(self.log.cache_stats()["invalidations"], 1)

    def test_empty_journal_verifies_cleanly(self) -> None:
        integrity = self.log.verify_chain()
        self.assertTrue(integrity.intact)
        self.assertEqual(integrity.checked_entries, 0)


if __name__ == "__main__":
    unittest.main()
