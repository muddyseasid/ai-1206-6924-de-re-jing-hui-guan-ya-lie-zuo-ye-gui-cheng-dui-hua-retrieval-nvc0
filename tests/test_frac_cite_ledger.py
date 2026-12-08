"""Unit tests for frac_cite_ledger subpackage."""

import json
import tempfile
import unittest
from pathlib import Path

from geothermal_well_rag.frac_cite_ledger import FracCiteLedgerService
from geothermal_well_rag.frac_cite_ledger.contracts import GENESIS_HASH
from geothermal_well_rag.sqlite_store import SQLiteWalStore


class TestFracCiteLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmpdir.name)
        self.store = SQLiteWalStore(self.tmp_path / "ledger.sqlite3")
        self.ledger = FracCiteLedgerService(self.store, initial_config_hash="cfg-v1")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_sha256_chain_linking_and_verification(self) -> None:
        e1 = self.ledger.append_receipt(
            operator_id="op1",
            well_zone="ZONE-EAST-REINJ",
            config_hash="cfg-v1",
            query_text="东区泵压上限",
            cited_clause_ids=("CL-EAST-REINJ-02",),
            revoked_blocked_ids=("CL-EAST-REINJ-01",),
            verdict="CHECKLIST_ISSUED",
            payload={"max_mpa": 35.5},
        )
        e2 = self.ledger.append_receipt(
            operator_id="op2",
            well_zone="ZONE-NORTH-HDR",
            config_hash="cfg-v1",
            query_text="北区干热岩压裂",
            cited_clause_ids=("CL-NORTH-HDR-02",),
            revoked_blocked_ids=("CL-NORTH-HDR-01",),
            verdict="CHECKLIST_ISSUED",
            payload={"max_mpa": 62.5},
        )
        self.assertEqual(e1.prev_hash, GENESIS_HASH)
        self.assertEqual(e2.prev_hash, e1.entry_hash)
        ver = self.ledger.verify_chain()
        self.assertTrue(ver.valid)
        self.assertEqual(ver.checked_count, 2)
        self.assertIsNone(ver.broken_seq_no)

    def test_tamper_detection_on_modified_payload(self) -> None:
        self.ledger.append_receipt(
            operator_id="op1",
            well_zone="ZONE-EAST-REINJ",
            config_hash="cfg-v1",
            query_text="q1",
            cited_clause_ids=("CL-EAST-REINJ-02",),
            revoked_blocked_ids=(),
            verdict="CHECKLIST_ISSUED",
            payload={"max_mpa": 35.5},
        )
        with self.store.immediate_tx() as conn:
            conn.execute("UPDATE cite_ledger SET payload_json = '{\"max_mpa\":99.0}' WHERE seq_no = 1")
        ver = self.ledger.verify_chain()
        self.assertFalse(ver.valid)
        self.assertEqual(ver.broken_seq_no, 1)

    def test_tamper_detection_on_broken_prev_hash(self) -> None:
        self.ledger.append_receipt("op1", "ZONE-EAST-REINJ", "cfg-v1", "q1", (), (), "ABSTAIN_OOD", {})
        self.ledger.append_receipt("op1", "ZONE-EAST-REINJ", "cfg-v1", "q2", (), (), "ABSTAIN_OOD", {})
        with self.store.immediate_tx() as conn:
            conn.execute("UPDATE cite_ledger SET prev_hash = 'deadbeef' WHERE seq_no = 2")
        ver = self.ledger.verify_chain()
        self.assertFalse(ver.valid)
        self.assertEqual(ver.broken_seq_no, 2)

    def test_atomic_os_replace_export_leaves_no_temp_files(self) -> None:
        self.ledger.append_receipt(
            operator_id="op1",
            well_zone="ZONE-EAST-REINJ",
            config_hash="cfg-v1",
            query_text="export test",
            cited_clause_ids=("CL-EAST-REINJ-02",),
            revoked_blocked_ids=("CL-EAST-REINJ-01",),
            verdict="CHECKLIST_ISSUED",
            payload={"ok": True},
        )
        out_file = self.tmp_path / "exports" / "ledger.json"
        receipt = self.ledger.export_ledger_atomic(out_file)
        self.assertTrue(out_file.is_file())
        self.assertEqual(receipt.entry_count, 1)
        leftover_tmps = list((self.tmp_path / "exports").glob(".ledger_export_*.tmp"))
        self.assertEqual(leftover_tmps, [])
        parsed = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertTrue(parsed["verification"]["valid"])
        self.assertEqual(len(parsed["entries"]), 1)

    def test_empty_ledger_verification_valid(self) -> None:
        ver = self.ledger.verify_chain()
        self.assertTrue(ver.valid)
        self.assertEqual(ver.reason, "EMPTY_LEDGER_VALID")

    def test_summary_cache_invalidates_on_config_hash_change(self) -> None:
        self.ledger.append_receipt("op1", "ZONE-EAST-REINJ", "cfg-v1", "q", (), (), "ABSTAIN_OOD", {})
        self.ledger.list_receipts(limit=10, config_hash="cfg-v1")
        self.assertEqual(self.ledger.cache_stats()["cached_entries"], 1)
        cleared = self.ledger.invalidate_cache("cfg-v2")
        self.assertEqual(cleared, 1)
        self.assertEqual(self.ledger.active_config_hash, "cfg-v2")

    def test_idempotent_fingerprint_replay_does_not_double_record(self) -> None:
        kwargs = dict(
            operator_id="op1",
            well_zone="ZONE-EAST-REINJ",
            config_hash="cfg-v1",
            query_text="东区泵压上限",
            cited_clause_ids=("CL-EAST-REINJ-02",),
            revoked_blocked_ids=(),
            verdict="CHECKLIST_ISSUED",
            payload={"request_fingerprint": "fp-1"},
            request_fingerprint="fp-1",
        )
        e1 = self.ledger.append_receipt(**kwargs)
        e2 = self.ledger.append_receipt(**kwargs)
        self.assertEqual(e1.entry_id, e2.entry_id)
        self.assertEqual(e1.seq_no, e2.seq_no)
        self.assertEqual(e2.request_fingerprint, "fp-1")

        found = self.ledger.find_receipt_by_fingerprint("fp-1", config_hash="cfg-v1")
        self.assertIsNotNone(found)
        self.assertEqual(found.entry_id, e1.entry_id)

        self.assertEqual(len(self.ledger.list_receipts(limit=10)), 1)
        ver = self.ledger.verify_chain()
        self.assertTrue(ver.valid)
        self.assertEqual(ver.checked_count, 1)

        other = dict(kwargs)
        other["request_fingerprint"] = "fp-2"
        other["payload"] = {"request_fingerprint": "fp-2"}
        e3 = self.ledger.append_receipt(**other)
        self.assertNotEqual(e3.entry_id, e1.entry_id)
        self.assertEqual(len(self.ledger.list_receipts(limit=10)), 2)

    def test_legacy_db_without_fingerprint_column_is_migrated(self) -> None:
        import sqlite3

        legacy_path = self.tmp_path / "legacy.sqlite3"
        conn = sqlite3.connect(str(legacy_path))
        conn.execute(
            """
            CREATE TABLE cite_ledger (
                seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id TEXT NOT NULL UNIQUE,
                timestamp_utc TEXT NOT NULL,
                operator_id TEXT NOT NULL,
                well_zone TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                query_digest TEXT NOT NULL,
                cited_clause_ids_json TEXT NOT NULL,
                revoked_blocked_ids_json TEXT NOT NULL,
                verdict TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                prev_hash TEXT NOT NULL,
                entry_hash TEXT NOT NULL
            )
            """
        )
        prev_hash = GENESIS_HASH
        entry_hash = FracCiteLedgerService._compute_entry_hash(
            prev_hash=prev_hash,
            entry_id="CHK-LEGACY01",
            timestamp_utc="2026-01-01T00:00:00Z",
            operator_id="op0",
            well_zone="ZONE-EAST-REINJ",
            config_hash="cfg-v0",
            query_digest="d",
            cited_clause_ids=(),
            revoked_blocked_ids=(),
            verdict="CHECKLIST_ISSUED",
            payload={},
        )
        conn.execute(
            "INSERT INTO cite_ledger VALUES (1, 'CHK-LEGACY01', '2026-01-01T00:00:00Z', "
            "'op0', 'ZONE-EAST-REINJ', 'cfg-v0', 'd', '[]', '[]', 'CHECKLIST_ISSUED', '{}', ?, ?)",
            (prev_hash, entry_hash),
        )
        conn.commit()
        conn.close()

        store = SQLiteWalStore(legacy_path)
        ledger = FracCiteLedgerService(store, initial_config_hash="cfg-v0")
        entry = ledger.append_receipt(
            operator_id="op1",
            well_zone="ZONE-EAST-REINJ",
            config_hash="cfg-v0",
            query_text="q",
            cited_clause_ids=(),
            revoked_blocked_ids=(),
            verdict="ABSTAIN_OOD",
            payload={},
            request_fingerprint="fp-new",
        )
        self.assertEqual(entry.request_fingerprint, "fp-new")
        self.assertIsNotNone(ledger.find_receipt_by_fingerprint("fp-new"))
        self.assertTrue(ledger.verify_chain().valid)
        legacy = ledger.find_receipt_by_fingerprint("")
        self.assertIsNone(legacy)
        rows = ledger.list_receipts(limit=10)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1].request_fingerprint, "")


if __name__ == "__main__":
    unittest.main()
