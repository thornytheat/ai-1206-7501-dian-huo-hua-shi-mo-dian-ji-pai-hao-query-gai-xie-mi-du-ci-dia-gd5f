"""End-to-end integration tests across pipeline, CLI, and HTTP JSON server."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from graphite_elec_query.cli import main as cli_main
from graphite_elec_query.pipeline import GraphiteQueryPipeline
from graphite_elec_query.server import GraphiteQueryApp


class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "e2e_vault.sqlite"
        self.pipeline = GraphiteQueryPipeline(db_path=self.db_path)
        self.app = GraphiteQueryApp(self.pipeline)

    def tearDown(self) -> None:
        self.pipeline.close()
        self.tmpdir.cleanup()

    def test_sample_data_demo_and_coarse_block_ticket(self) -> None:
        demo = self.pipeline.run_demo()
        self.assertEqual(demo["processed_count"], 5)
        self.assertTrue(demo["chain_verification"]["valid"])

        by_id = {item["query_id"]: item for item in demo["results"]}
        # Dirty BOM/emoji query preserves aligned span & extreme ±500 logits stay finite
        dirty = by_id["q-dirty-bom-emoji-02"]
        self.assertTrue(dirty["lexed"]["stripped_bom"])
        self.assertEqual(dirty["calibration"]["top_grade"], "ISO-63")
        self.assertIn("IG-43", dirty["blocked_logit_grades"])
        self.assertIn("G347", dirty["blocked_logit_grades"])

        # Coarse-grain trap blocked in FINE_FINISHING
        trap = by_id["q-coarse-trap-03"]
        self.assertIn("G347", trap["blocked_logit_grades"])
        self.assertEqual(by_id["q-ood-noise-05"]["calibration"]["action"], "REJECT_OOD")

    def test_http_dispatch_healthz_routes_rewrite_and_400(self) -> None:
        st_health, health = self.app.dispatch("GET", "/healthz")
        self.assertEqual(st_health, 200)
        self.assertEqual(health["status"], "ok")

        st_routes, routes = self.app.dispatch("GET", "/routes")
        self.assertEqual(st_routes, 200)
        self.assertGreaterEqual(len(routes["routes"]), 8)

        st_bad, err = self.app.dispatch("POST", "/api/query/rewrite", {"raw_query": "   "})
        self.assertEqual(st_bad, 400)
        self.assertEqual(err["code"], "INVALID_PAYLOAD")

        st_ok, rw = self.app.dispatch(
            "POST",
            "/api/query/rewrite",
            {"raw_query": "波科3号 3um", "process_mode": "MIRROR_EDM"},
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(rw["calibration"]["top_grade"], "POCO-EDM-3")

    def test_http_publish_stale_conflict_and_rollback(self) -> None:
        st_stale, conflict = self.app.dispatch(
            "POST",
            "/api/editions/publish",
            {
                "edition_id": "ed-bad-ver",
                "expected_version": 0,
                "grades": [{"grade_code": "POCO-EDM-3", "grain_size_um": 3.0}],
            },
        )
        self.assertEqual(st_stale, 409)
        self.assertEqual(conflict["code"], "STALE_VERSION_CONFLICT")

        st_pub, pub = self.app.dispatch(
            "POST",
            "/api/editions/publish",
            {
                "edition_id": "ed-v2-http",
                "expected_version": 1,
                "grades": [
                    {
                        "grade_code": "ISO-63",
                        "grain_size_um": 3.5,
                        "bulk_density_g_cm3": 1.82,
                        "resistivity_uohm_m": 14.7,
                        "shore_hsd": 78.0,
                    }
                ],
            },
        )
        self.assertEqual(st_pub, 200)
        self.assertEqual(pub["edition"]["version_seq"], 2)

        st_rb, rb = self.app.dispatch(
            "POST",
            "/api/editions/rollback",
            {"target_edition_id": "ed-20261201-v1", "expected_version": 2},
        )
        self.assertEqual(st_rb, 200)
        self.assertEqual(rb["active_state"]["active_edition_id"], "ed-20261201-v1")

    def test_cli_demo_degraded_rewrite_edition_eval_subcommands(self) -> None:
        for argv in (
            ["--db", str(self.db_path), "demo"],
            ["--db", str(self.db_path), "degraded"],
            ["--db", str(self.db_path), "rewrite", "--query", "东洋TTK4", "--mode", "MIRROR_EDM"],
            ["--db", str(self.db_path), "edition", "active"],
            [
                "--db",
                str(self.db_path),
                "eval",
                "--input",
                str(Path(__file__).resolve().parents[1] / "sample_data" / "electrode_eval_bench.json"),
                "--k",
                "5",
            ],
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main(argv)
            self.assertEqual(code, 0)
            parsed = json.loads(buf.getvalue())
            self.assertIsInstance(parsed, dict)

    def test_degraded_pipeline_reports_unwritable_blocker_and_stale_lock(self) -> None:
        degraded = self.pipeline.run_degraded()
        self.assertEqual(degraded["stale_lock_rejection"]["code"], "STALE_VERSION_CONFLICT")
        self.assertTrue(degraded["unwritable_storage_fallback"]["degraded"])
        self.assertEqual(
            degraded["unwritable_storage_fallback"]["degraded_code"],
            "VAULT_STORAGE_UNWRITABLE",
        )
        self.assertEqual(degraded["eval_all_negative"]["bucket_status"], "ALL_NEGATIVE_BUCKET")

    def test_http_compat_check_and_ledger_receipts(self) -> None:
        self.app.dispatch(
            "POST",
            "/api/query/rewrite",
            {"raw_query": "ISO-63", "process_mode": "MIRROR_EDM"},
        )
        st_compat, compat = self.app.dispatch(
            "POST",
            "/api/compat/check",
            {"candidate_grades": ["ISO-63", "G347"], "process_mode": "MIRROR_EDM"},
        )
        self.assertEqual(st_compat, 200)
        self.assertEqual(compat["allowed_grades"], ["ISO-63"])

        st_led, led = self.app.dispatch("GET", "/api/ledger/receipts?limit=10")
        self.assertEqual(st_led, 200)
        self.assertTrue(led["verification"]["valid"])
        self.assertGreaterEqual(len(led["receipts"]), 1)


if __name__ == "__main__":
    unittest.main()
