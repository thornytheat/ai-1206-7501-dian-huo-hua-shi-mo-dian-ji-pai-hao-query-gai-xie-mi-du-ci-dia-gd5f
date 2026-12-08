"""Unit tests for edm_rewrite_ledger module."""

import json
import tempfile
import unittest
from pathlib import Path

from graphite_elec_query.edm_rewrite_ledger import (
    EdmRewriteLedgerService,
    GENESIS_HASH,
    LedgerExportError,
)
from graphite_elec_query.wal_vault_db import WalVaultDB


class TestEdmRewriteLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.db = WalVaultDB(":memory:")
        self.ledger = EdmRewriteLedgerService(self.db)

    def tearDown(self) -> None:
        self.db.close()

    def test_hash_chain_links_and_verifies(self) -> None:
        r1 = self.ledger.append_receipt(
            query_id="q1",
            edition_id="ed-v1",
            config_hash="cfg-1",
            route_bucket="PRIMARY",
            payload={"top_grade": "POCO-EDM-3"},
        )
        r2 = self.ledger.append_receipt(
            query_id="q2",
            edition_id="ed-v1",
            config_hash="cfg-1",
            route_bucket="CANARY",
            payload={"top_grade": "ISO-63"},
        )
        self.assertEqual(r1.prev_hash, GENESIS_HASH)
        self.assertEqual(r2.prev_hash, r1.entry_hash)

        verify = self.ledger.verify_chain()
        self.assertTrue(verify.valid)
        self.assertEqual(verify.checked_count, 2)
        self.assertEqual(verify.reason_code, "CHAIN_VALID")

    def test_payload_tampering_detected_by_verify_chain(self) -> None:
        r1 = self.ledger.append_receipt(
            query_id="q1",
            edition_id="ed-v1",
            config_hash="cfg-1",
            route_bucket="PRIMARY",
            payload={"top_grade": "POCO-EDM-3"},
        )
        self.ledger.append_receipt(
            query_id="q2",
            edition_id="ed-v1",
            config_hash="cfg-1",
            route_bucket="PRIMARY",
            payload={"top_grade": "TTK-4"},
        )
        # Tamper directly with row 1 payload in SQLite
        with self.db.begin_immediate() as conn:
            conn.execute(
                "UPDATE rewrite_receipts SET payload_json = ? WHERE seq_no = ?",
                (json.dumps({"top_grade": "G347"}), r1.seq_no),
            )

        verify = self.ledger.verify_chain()
        self.assertFalse(verify.valid)
        self.assertEqual(verify.broken_seq_no, r1.seq_no)
        self.assertEqual(verify.reason_code, "CHAIN_TAMPER_DETECTED")

    def test_prev_hash_tampering_detected(self) -> None:
        self.ledger.append_receipt(
            query_id="q1",
            edition_id="ed-v1",
            config_hash="cfg-1",
            route_bucket="PRIMARY",
            payload={"ok": True},
        )
        with self.db.begin_immediate() as conn:
            conn.execute("UPDATE rewrite_receipts SET prev_hash = ? WHERE seq_no = 1", ("f" * 64,))
        verify = self.ledger.verify_chain()
        self.assertFalse(verify.valid)
        self.assertEqual(verify.reason_code, "CHAIN_PREV_HASH_MISMATCH")

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        self.ledger.append_receipt(
            query_id="q1",
            edition_id="ed-v1",
            config_hash="cfg-cache",
            route_bucket="PRIMARY",
            payload={"top_grade": "ISO-63"},
        )
        rows1, hit1 = self.ledger.list_receipts(config_hash="cfg-cache", limit=10)
        rows2, hit2 = self.ledger.list_receipts(config_hash="cfg-cache", limit=10)
        self.assertFalse(hit1)
        self.assertTrue(hit2)
        self.assertEqual(len(rows1), len(rows2))

        removed = self.ledger.invalidate_cache("cfg-cache")
        self.assertEqual(removed, 1)
        _, hit3 = self.ledger.list_receipts(config_hash="cfg-cache", limit=10)
        self.assertFalse(hit3)

    def test_atomic_export_json_roundtrip(self) -> None:
        self.ledger.append_receipt(
            query_id="q-export",
            edition_id="ed-v1",
            config_hash="cfg-1",
            route_bucket="PRIMARY",
            payload={"top_grade": "S180"},
        )
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "exports" / "receipts.json"
            summary = self.ledger.export_receipts_atomic(out_path)
            self.assertEqual(summary["receipt_count"], 1)
            self.assertTrue(summary["chain_valid"])
            loaded = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["receipts"][0]["query_id"], "q-export")
            leftover_tmps = list((Path(tmp) / "exports").glob(".ledger_*.tmp"))
            self.assertEqual(leftover_tmps, [])

    def test_atomic_export_unwritable_blocker_file_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker_file"
            blocker.write_text("file-not-dir", encoding="utf-8")
            with self.assertRaises(LedgerExportError) as ctx:
                self.ledger.export_receipts_atomic(blocker / "nested_receipts.json")
            self.assertEqual(ctx.exception.code, "ERR_EXPORT_PATH_UNWRITABLE")

    def test_idempotent_retry_reuses_original_receipt_without_duplicate(self) -> None:
        first = self.ledger.append_receipt(
            query_id="q-pub-1",
            edition_id="ed-v1",
            config_hash="cfg-1",
            route_bucket="PRIMARY",
            payload={"top_grade": "POCO-EDM-3", "release_id": "rel-1"},
            idempotent=True,
        )
        # Retrying the same publish (same query_id) must return the original receipt.
        retry = self.ledger.append_receipt(
            query_id="q-pub-1",
            edition_id="ed-v2",
            config_hash="cfg-2",
            route_bucket="CANARY",
            payload={"top_grade": "ISO-63", "release_id": "rel-1"},
            idempotent=True,
        )
        self.assertEqual(first.receipt_id, retry.receipt_id)
        self.assertEqual(first.seq_no, retry.seq_no)
        self.assertEqual(first.entry_hash, retry.entry_hash)
        # The ledger must contain only one row for this publish.
        rows, _ = self.ledger.list_receipts(limit=500)
        self.assertEqual(len([r for r in rows if r.query_id == "q-pub-1"]), 1)
        verify = self.ledger.verify_chain()
        self.assertTrue(verify.valid)
        self.assertEqual(verify.checked_count, 1)

    def test_non_idempotent_append_still_records_distinct_receipts(self) -> None:
        self.ledger.append_receipt(
            query_id="q-pub-2",
            edition_id="ed-v1",
            config_hash="cfg-1",
            route_bucket="PRIMARY",
            payload={"top_grade": "POCO-EDM-3"},
        )
        self.ledger.append_receipt(
            query_id="q-pub-2",
            edition_id="ed-v1",
            config_hash="cfg-1",
            route_bucket="PRIMARY",
            payload={"top_grade": "POCO-EDM-3"},
        )
        rows, _ = self.ledger.list_receipts(limit=500)
        self.assertEqual(len([r for r in rows if r.query_id == "q-pub-2"]), 2)


if __name__ == "__main__":
    unittest.main()
