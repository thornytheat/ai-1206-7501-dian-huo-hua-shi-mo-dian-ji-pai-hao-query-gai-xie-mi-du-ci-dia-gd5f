"""End-to-end canary arbitration tests using real dual-edition recommendation chains."""

import tempfile
import unittest
from pathlib import Path

from graphite_elec_query.canary_release_arbiter import (
    AnnotationSample,
    ELIGIBLE,
    HELD_ON_STABLE,
    QueryProbe,
    REASON_LATE_ANNOTATION_OVERTURN,
    REASON_RECOMMENDATION_DIVERGENCE,
    REASON_RECOMMENDATION_MATCH,
    REASON_ROLLBACK_PREVENTS_REOPEN,
    REASON_SHARED_ALIAS_UNTESTED,
    REVOKED,
)
from graphite_elec_query.pipeline import GraphiteQueryPipeline
from graphite_elec_query.server import GraphiteQueryApp


def _probe(query_id: str, raw_query: str, *, process_mode: str = "MIRROR_EDM", tested=("MIRROR_EDM",)) -> QueryProbe:
    return QueryProbe(
        query_id=query_id,
        routing_key=f"rk-{query_id}",
        process_mode=process_mode,
        raw_query=raw_query,
        spec_text="",
        raw_logits=None,
        tested_process_modes=tuple(tested),
        timestamp_utc="2026-12-16T08:30:00Z",
    )


class TestCanaryArbitrationEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "canary_e2e.sqlite"
        self.pipeline = GraphiteQueryPipeline(db_path=self.db_path)
        self.stable_id = self.pipeline.vault.get_active_state().active_edition_id  # type: ignore[union-attr]
        self.stable_edition = self.pipeline.vault.get_edition(self.stable_id)
        self._publish_canary_edition()

    def tearDown(self) -> None:
        self.pipeline.close()
        self.tmpdir.cleanup()

    def _publish_canary_edition(self) -> None:
        """Publish a staged canary edition that adds a new alias and tweaks an existing one."""
        canary_grades = [dict(g) for g in self.stable_edition.grades]  # type: ignore[union-attr]
        canary_edges = [dict(e) for e in self.stable_edition.alias_edges]  # type: ignore[union-attr]
        # New alias mapping a workshop slang term onto a different canonical grade.
        canary_edges.append(
            {"source": "镜面神料", "target": "ISO-63", "weight": 0.92, "relation": "WORKSHOP_SLANG"}
        )
        self.canary_id = "ed-canary-e2e-v2"
        self.pipeline.vault.publish_edition(
            edition_id=self.canary_id,
            expected_version=1,
            grades=canary_grades,
            alias_edges=canary_edges,
            effective_start_utc="2026-12-15T00:00:00Z",
            effective_end_utc="2027-07-01T00:00:00Z",
            activate=False,
        )

    def test_real_dual_edition_recommendations_drive_eligible_and_held(self) -> None:
        opened = self.pipeline.open_canary_release(
            release_id="rel-e2e-1",
            stable_edition_id=self.stable_id,
            canary_edition_id=self.canary_id,
        )
        self.assertTrue(opened["created"])

        # Query whose recommendation is identical on both editions -> eligible.
        stable_probe = _probe("q-stable", "波科3号 3um")
        # Query hitting the newly added/changed shared alias "镜面神料" whose target moved.
        alias_probe = _probe("q-alias", "镜面神料", tested=("MIRROR_EDM",))

        report = self.pipeline.arbitrate_canary_batch(
            release_id="rel-e2e-1",
            probes=[stable_probe, alias_probe],
        )
        decisions = {d["query_id"]: d for d in report["decisions"]}

        # The stable query's top grade is the same real recommendation on both editions.
        self.assertEqual(decisions["q-stable"]["decision"], ELIGIBLE)
        self.assertEqual(decisions["q-stable"]["reason_code"], REASON_RECOMMENDATION_MATCH)
        self.assertEqual(
            decisions["q-stable"]["stable_recommendation"]["top_grade"],
            decisions["q-stable"]["canary_recommendation"]["top_grade"],
        )

        # The alias query diverges because the canary edition redirects 镜面神料 to ISO-63.
        self.assertEqual(decisions["q-alias"]["decision"], HELD_ON_STABLE)
        self.assertEqual(decisions["q-alias"]["reason_code"], REASON_RECOMMENDATION_DIVERGENCE)
        self.assertNotEqual(
            decisions["q-alias"]["stable_recommendation"]["top_grade"],
            decisions["q-alias"]["canary_recommendation"]["top_grade"],
        )
        self.assertEqual(report["counts"]["eligible"], 1)
        self.assertEqual(report["counts"]["held_on_stable"], 1)

    def test_untested_process_mode_with_shared_alias_change_is_held(self) -> None:
        self.pipeline.open_canary_release(
            release_id="rel-e2e-2",
            stable_edition_id=self.stable_id,
            canary_edition_id=self.canary_id,
        )
        # ROUGHING is not in the tested modes; the changed 镜面神料 alias makes it untested.
        probe = _probe("q-rough", "镜面神料", process_mode="ROUGHING", tested=("MIRROR_EDM",))
        report = self.pipeline.arbitrate_canary_batch(
            release_id="rel-e2e-2",
            probes=[probe],
        )
        decision = report["decisions"][0]
        self.assertEqual(decision["decision"], HELD_ON_STABLE)
        self.assertEqual(decision["reason_code"], REASON_SHARED_ALIAS_UNTESTED)

    def test_late_annotation_fail_falls_back_and_rollback_blocks_reopen(self) -> None:
        self.pipeline.open_canary_release(
            release_id="rel-e2e-3",
            stable_edition_id=self.stable_id,
            canary_edition_id=self.canary_id,
        )
        self.pipeline.arbitrate_canary_batch(
            release_id="rel-e2e-3",
            probes=[_probe("q-late", "波科3号 3um")],
        )
        before = self.pipeline.arbiter.get_decision("rel-e2e-3", "q-late")
        self.assertEqual(before.decision, ELIGIBLE)  # type: ignore[union-attr]

        # Late annotation overturns the verdict -> query falls back to the old edition.
        updated = self.pipeline.submit_canary_annotation(
            release_id="rel-e2e-3",
            annotation=AnnotationSample(
                annotation_id="ann-late",
                query_id="q-late",
                expected_grade="ISO-63",
                verdict="FAIL",
                arrived_at_utc="2026-12-20T00:00:00Z",
            ),
        )
        self.assertEqual(updated["decision"], REVOKED)
        self.assertEqual(updated["reason_code"], REASON_LATE_ANNOTATION_OVERTURN)

        # Live rewrite with this release now routes to the stable (old) edition via override.
        rw = self.pipeline.rewrite_query(
            "波科3号 3um",
            query_id="q-late",
            routing_key="rk-q-late",
            release_id="rel-e2e-3",
        )
        self.assertEqual(rw["route_decision"]["route_lane"], "ARBITRATED_STABLE")
        self.assertEqual(rw["route_decision"]["selected_edition_id"], self.stable_id)
        self.assertEqual(rw["arbitration_override"]["decision"], REVOKED)

        # Rollback then a late PASS together: the approval cannot reopen the withdrawn edition.
        rb = self.pipeline.rollback_canary_release("rel-e2e-3")
        self.assertIn("q-late", rb["revoked_query_ids"])
        after_pass = self.pipeline.submit_canary_annotation(
            release_id="rel-e2e-3",
            annotation=AnnotationSample(
                annotation_id="ann-pass-late",
                query_id="q-late",
                expected_grade="POCO-EDM-3",
                verdict="PASS",
                arrived_at_utc="2026-12-21T00:00:00Z",
            ),
        )
        self.assertEqual(after_pass["decision"], REVOKED)
        self.assertEqual(after_pass["reason_code"], REASON_ROLLBACK_PREVENTS_REOPEN)

    def test_release_retry_is_idempotent_in_pipeline(self) -> None:
        first = self.pipeline.open_canary_release(
            release_id="rel-e2e-4",
            stable_edition_id=self.stable_id,
            canary_edition_id=self.canary_id,
        )
        second = self.pipeline.open_canary_release(
            release_id="rel-e2e-4",
            stable_edition_id=self.stable_id,
            canary_edition_id=self.canary_id,
        )
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(first["receipt"]["receipt_id"], second["receipt"]["receipt_id"])
        self.assertEqual(second["receipt_count"], 1)

    def test_eligible_query_without_override_keeps_canary_lane_when_bucket_routes(self) -> None:
        self.pipeline.open_canary_release(
            release_id="rel-e2e-5",
            stable_edition_id=self.stable_id,
            canary_edition_id=self.canary_id,
        )
        self.pipeline.arbitrate_canary_batch(
            release_id="rel-e2e-5",
            probes=[_probe("q-ok", "波科3号 3um")],
        )
        # An ELIGIBLE decision must not force the stable lane.
        rw = self.pipeline.rewrite_query(
            "波科3号 3um",
            query_id="q-ok",
            routing_key="rk-q-ok",
            release_id="rel-e2e-5",
        )
        self.assertNotIn("arbitration_override", rw)


class TestCanaryArbitrationHttp(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "canary_http.sqlite"
        self.pipeline = GraphiteQueryPipeline(db_path=self.db_path)
        self.app = GraphiteQueryApp(self.pipeline)
        self.stable_id = self.pipeline.vault.get_active_state().active_edition_id  # type: ignore[union-attr]
        se = self.pipeline.vault.get_edition(self.stable_id)
        edges = [dict(e) for e in se.alias_edges]  # type: ignore[union-attr]
        edges.append({"source": "镜面神料", "target": "ISO-63", "weight": 0.92, "relation": "WORKSHOP_SLANG"})
        self.canary_id = "ed-canary-http-v2"
        self.pipeline.vault.publish_edition(
            edition_id=self.canary_id,
            expected_version=1,
            grades=[dict(g) for g in se.grades],  # type: ignore[union-attr]
            alias_edges=edges,
            effective_start_utc="2026-12-15T00:00:00Z",
            effective_end_utc="2027-07-01T00:00:00Z",
            activate=False,
        )

    def tearDown(self) -> None:
        self.pipeline.close()
        self.tmpdir.cleanup()

    def test_full_canary_flow_over_http_with_idempotent_retry(self) -> None:
        # 1. Open release, then retry the identical publish -> same receipt, no duplicate.
        st1, rel1 = self.app.dispatch("POST", "/api/canary/release", {
            "release_id": "rel-http",
            "stable_edition_id": self.stable_id,
            "canary_edition_id": self.canary_id,
        })
        self.assertEqual(st1, 200)
        self.assertTrue(rel1["created"])
        st2, rel2 = self.app.dispatch("POST", "/api/canary/release", {
            "release_id": "rel-http",
            "stable_edition_id": self.stable_id,
            "canary_edition_id": self.canary_id,
        })
        self.assertEqual(st2, 200)
        self.assertFalse(rel2["created"])
        self.assertEqual(rel1["receipt"]["receipt_id"], rel2["receipt"]["receipt_id"])
        self.assertEqual(rel2["receipt_count"], 1)

        # 2. Arbitrate a same-batch dual-edition comparison.
        st3, report = self.app.dispatch("POST", "/api/canary/arbitrate", {
            "release_id": "rel-http",
            "probes": [
                {"query_id": "q-ok", "raw_query": "波科3号 3um", "tested_process_modes": ["MIRROR_EDM"]},
                {"query_id": "q-alias", "raw_query": "镜面神料", "tested_process_modes": ["MIRROR_EDM"]},
            ],
        })
        self.assertEqual(st3, 200)
        decisions = {d["query_id"]: d for d in report["decisions"]}
        self.assertEqual(decisions["q-ok"]["decision"], ELIGIBLE)
        self.assertEqual(decisions["q-alias"]["decision"], HELD_ON_STABLE)

        # 3. Late FAIL annotation revokes the eligible query.
        st4, ann = self.app.dispatch("POST", "/api/canary/annotation", {
            "release_id": "rel-http",
            "annotation": {
                "annotation_id": "ann-http-1",
                "query_id": "q-ok",
                "expected_grade": "ISO-63",
                "verdict": "FAIL",
            },
        })
        self.assertEqual(st4, 200)
        self.assertEqual(ann["decision"], REVOKED)
        self.assertEqual(ann["reason_code"], REASON_LATE_ANNOTATION_OVERTURN)

        # 4. Rewrite with the release now forces the stable old edition.
        st5, rw = self.app.dispatch("POST", "/api/query/rewrite", {
            "raw_query": "波科3号 3um",
            "query_id": "q-ok",
            "routing_key": "rk-q-ok",
            "release_id": "rel-http",
        })
        self.assertEqual(st5, 200)
        self.assertEqual(rw["route_decision"]["selected_edition_id"], self.stable_id)
        self.assertEqual(rw["arbitration_override"]["reason_code"], REASON_LATE_ANNOTATION_OVERTURN)

        # 5. Rollback, then a late PASS cannot reopen the withdrawn edition.
        st6, rb = self.app.dispatch("POST", "/api/canary/rollback", {"release_id": "rel-http"})
        self.assertEqual(st6, 200)
        st7, late_pass = self.app.dispatch("POST", "/api/canary/annotation", {
            "release_id": "rel-http",
            "annotation": {
                "annotation_id": "ann-http-2",
                "query_id": "q-ok",
                "expected_grade": "POCO-EDM-3",
                "verdict": "PASS",
            },
        })
        self.assertEqual(st7, 200)
        self.assertEqual(late_pass["decision"], REVOKED)
        self.assertEqual(late_pass["reason_code"], REASON_ROLLBACK_PREVENTS_REOPEN)

        # 6. Report endpoint reflects the final state.
        st8, final_report = self.app.dispatch("GET", "/api/canary/report?release_id=rel-http")
        self.assertEqual(st8, 200)
        self.assertEqual(final_report["scope"]["status"], "ROLLED_BACK")
        self.assertIn("q-ok", final_report["revoked_query_ids"])

    def test_arbitrate_unknown_release_returns_400(self) -> None:
        status, body = self.app.dispatch("POST", "/api/canary/arbitrate", {
            "release_id": "rel-missing",
            "probes": [{"query_id": "q-x", "raw_query": "波科3号"}],
        })
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "ERR_RELEASE_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
