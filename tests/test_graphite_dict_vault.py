"""Unit tests for graphite_dict_vault module."""

import tempfile
import unittest
from pathlib import Path

from graphite_elec_query.discharge_compat_gate import DischargeCompatGateService
from graphite_elec_query.edm_rewrite_ledger import EdmRewriteLedgerService
from graphite_elec_query.grain_spec_norm import GrainSpecNormService
from graphite_elec_query.graphite_alias_dag import AliasEdge, GraphiteAliasDagService
from graphite_elec_query.graphite_dict_vault import (
    EditionValidationError,
    GraphiteDictVaultService,
    deterministic_canary_bucket,
)
from graphite_elec_query.wal_vault_db import StaleEditionError, VaultStorageError, WalVaultDB


def _seed_payload() -> dict[str, object]:
    return {
        "edition_id": "ed-v1",
        "effective_start_utc": "2026-12-01T00:00:00Z",
        "effective_end_utc": "2027-06-01T00:00:00Z",
        "grades": [
            {
                "grade_code": "POCO-EDM-3",
                "grain_size_um": 3.0,
                "bulk_density_g_cm3": 1.81,
                "resistivity_uohm_m": 14.5,
                "shore_hsd": 73.0,
                "priority": 100,
            }
        ],
        "alias_edges": [
            {"source": "EDM-3", "target": "POCO-EDM-3", "weight": 0.96, "relation": "EQUIV_GRADE"}
        ],
    }


class TestGraphiteDictVault(unittest.TestCase):
    def setUp(self) -> None:
        self.db = WalVaultDB(":memory:")
        self.alias_dag = GraphiteAliasDagService()
        self.compat_gate = DischargeCompatGateService()
        self.ledger = EdmRewriteLedgerService(self.db)
        self.vault = GraphiteDictVaultService(
            self.db,
            alias_dag=self.alias_dag,
            compat_gate=self.compat_gate,
            rewrite_ledger=self.ledger,
        )
        self.seed = self.vault.seed_if_empty(_seed_payload())
        self.spec_norm = GrainSpecNormService()

    def tearDown(self) -> None:
        self.db.close()

    def test_stale_expected_version_rejected(self) -> None:
        with self.assertRaises(StaleEditionError) as ctx:
            self.vault.publish_edition(
                edition_id="ed-v2-stale",
                expected_version=0,
                grades=list(self.seed.grades),
                alias_edges=list(self.seed.alias_edges),
                effective_start_utc="2026-12-10T00:00:00Z",
                effective_end_utc="2027-06-01T00:00:00Z",
            )
        self.assertEqual(ctx.exception.code, "STALE_VERSION_CONFLICT")
        self.assertEqual(self.vault.get_active_state().version_seq, 1)  # type: ignore[union-attr]

    def test_publish_and_rollback_broadcast_cache_invalidation(self) -> None:
        h1 = self.seed.config_hash
        specs = {"POCO-EDM-3": self.spec_norm.normalize_record(dict(self.seed.grades[0]))}
        edges = [AliasEdge("EDM-3", "POCO-EDM-3", 0.96)]

        # Warm caches in all 3 downstream subscriber modules under h1
        self.alias_dag.build_rewrite_tree(["EDM-3"], edges, {"POCO-EDM-3": 100}, config_hash=h1)
        self.compat_gate.gate_candidates(["POCO-EDM-3"], specs, "MIRROR_EDM", config_hash=h1)
        self.ledger.append_receipt(
            query_id="q-1",
            edition_id="ed-v1",
            config_hash=h1,
            route_bucket="PRIMARY",
            payload={"ok": True},
        )
        self.ledger.list_receipts(config_hash=h1)
        self.assertEqual(self.alias_dag.cache_size(), 1)
        self.assertEqual(self.compat_gate.cache_size(), 1)
        self.assertEqual(self.ledger.cache_size(), 1)

        # Publish v2 -> triggers broadcast invalidating h1 across all 3 downstream modules
        ed2, bcast = self.vault.publish_edition(
            edition_id="ed-v2",
            expected_version=1,
            grades=[
                {
                    "grade_code": "POCO-EDM-3",
                    "grain_size_um": 3.0,
                    "bulk_density_g_cm3": 1.82,
                    "resistivity_uohm_m": 14.0,
                    "shore_hsd": 74.0,
                    "priority": 100,
                }
            ],
            alias_edges=list(self.seed.alias_edges),
            effective_start_utc="2026-12-15T00:00:00Z",
            effective_end_utc="2027-07-01T00:00:00Z",
        )
        self.assertIsNotNone(bcast)
        self.assertEqual(bcast.purged_counts["graphite_alias_dag"], 1)  # type: ignore[union-attr]
        self.assertEqual(bcast.purged_counts["discharge_compat_gate"], 1)  # type: ignore[union-attr]
        self.assertEqual(bcast.purged_counts["edm_rewrite_ledger"], 1)  # type: ignore[union-attr]
        self.assertEqual(self.alias_dag.cache_size(), 0)
        self.assertEqual(self.compat_gate.cache_size(), 0)
        self.assertEqual(self.ledger.cache_size(), 0)

        # Warm v2 cache and verify rollback invalidates v2 cache back to ed-v1
        self.alias_dag.build_rewrite_tree(["EDM-3"], edges, {"POCO-EDM-3": 100}, config_hash=ed2.config_hash)
        state, rb_bcast = self.vault.rollback_edition(target_edition_id="ed-v1", expected_version=2)
        self.assertEqual(state.active_edition_id, "ed-v1")
        self.assertEqual(state.version_seq, 3)
        self.assertEqual(rb_bcast.purged_counts["graphite_alias_dag"], 1)

    def test_deterministic_canary_hash_routing(self) -> None:
        self.vault.publish_edition(
            edition_id="ed-canary",
            expected_version=1,
            grades=list(self.seed.grades),
            alias_edges=list(self.seed.alias_edges),
            effective_start_utc="2026-12-12T00:00:00Z",
            effective_end_utc="2027-06-01T00:00:00Z",
            activate=False,
        )
        self.vault.set_canary(canary_edition_id="ed-canary", canary_percent=50, expected_version=1)

        # Same routing key always routes identically
        d1 = self.vault.route_request("mold-operator-alpha")
        d2 = self.vault.route_request("mold-operator-alpha")
        self.assertEqual(d1, d2)
        bucket = deterministic_canary_bucket("mold-operator-alpha")
        self.assertEqual(d1.bucket_0_to_99, bucket)
        self.assertEqual(d1.route_lane, "CANARY" if bucket < 50 else "PRIMARY")

    def test_non_overlapping_window_enforcement(self) -> None:
        with self.assertRaises(EditionValidationError) as ctx:
            self.vault.publish_edition(
                edition_id="ed-overlap",
                expected_version=1,
                grades=list(self.seed.grades),
                alias_edges=[],
                effective_start_utc="2026-12-10T00:00:00Z",
                effective_end_utc="2026-12-20T00:00:00Z",
                allow_window_overlap=False,
            )
        self.assertEqual(ctx.exception.code, "ERR_EDITION_WINDOW_OVERLAP")

    def test_sqlite_wal_file_mode_and_unwritable_blocker_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wal_path = Path(tmp) / "vault.sqlite"
            disk_db = WalVaultDB(wal_path)
            status = disk_db.storage_status()
            self.assertEqual(status["journal_mode"].lower(), "wal")  # type: ignore[union-attr]
            disk_db.close()

            blocker = Path(tmp) / "blocker_file"
            blocker.write_text("cannot-be-dir", encoding="utf-8")
            with self.assertRaises(VaultStorageError) as err_ctx:
                WalVaultDB(blocker / "nested.sqlite", fallback_to_memory=False)
            self.assertEqual(err_ctx.exception.code, "VAULT_STORAGE_UNWRITABLE")

            degraded_db = WalVaultDB(blocker / "nested.sqlite", fallback_to_memory=True)
            self.assertTrue(degraded_db.degraded)
            self.assertEqual(degraded_db.degraded_code, "VAULT_STORAGE_UNWRITABLE")
            degraded_db.close()

    def test_canary_percent_bounds_and_missing_target_rejected(self) -> None:
        with self.assertRaises(EditionValidationError):
            self.vault.set_canary(canary_edition_id="ed-v1", canary_percent=120, expected_version=1)
        with self.assertRaises(EditionValidationError):
            self.vault.rollback_edition(target_edition_id="ed-nonexistent", expected_version=1)


if __name__ == "__main__":
    unittest.main()
