"""Unit tests for canary_release_arbiter module.

Covers:
- same-batch dual-edition recommendation comparison (eligible vs held)
- shared-alias changes on untested process modes pinning queries to the stable edition
- late annotation FAIL overturning an ELIGIBLE verdict (fallback to old edition)
- review PASS arriving after rollback cannot reopen a withdrawn edition
- idempotent release retries reusing the original receipt without duplicate ledger rows
"""

import unittest

from graphite_elec_query.canary_release_arbiter import (
    AnnotationSample,
    CanaryArbitrationError,
    CanaryReleaseArbiterService,
    EditionRecommendation,
    ELIGIBLE,
    FINALIZED,
    HELD_ON_STABLE,
    QueryProbe,
    REASON_LATE_ANNOTATION_OVERTURN,
    REASON_RECOMMENDATION_DIVERGENCE,
    REASON_RECOMMENDATION_MATCH,
    REASON_ROLLBACK_PREVENTS_REOPEN,
    REASON_SHARED_ALIAS_UNTESTED,
    REVOKED,
    ROLLED_BACK,
    diff_alias_edges,
)
from graphite_elec_query.wal_vault_db import WalVaultDB


STABLE_ED = "ed-stable-v1"
CANARY_ED = "ed-canary-v2"


def _reco(edition_id: str, top_grade: str | None, *, action: str = "ACCEPT") -> EditionRecommendation:
    grade = top_grade or ""
    return EditionRecommendation(
        edition_id=edition_id,
        config_hash=f"hash-{edition_id}",
        top_grade=top_grade,
        canonical_grades=(grade,) if grade else (),
        allowed_grades=(grade,) if grade else (),
        blocked_grades=(),
        calibration_action=action,
    )


def _probe(
    query_id: str,
    *,
    raw_query: str = "EDM-3 镜面料",
    process_mode: str = "MIRROR_EDM",
    tested_modes: tuple[str, ...] = ("MIRROR_EDM",),
    routing_key: str | None = None,
) -> QueryProbe:
    return QueryProbe(
        query_id=query_id,
        routing_key=routing_key or f"rk-{query_id}",
        process_mode=process_mode,
        raw_query=raw_query,
        spec_text="3.0um 1.81g/cm3",
        raw_logits=None,
        tested_process_modes=tested_modes,
        timestamp_utc="2026-12-10T08:30:00Z",
    )


class FakeRunner:
    """Deterministic recommendation runner keyed by (edition_id, query_id)."""

    def __init__(self, table: dict[tuple[str, str], EditionRecommendation]) -> None:
        self.table = table
        self.calls: list[tuple[str, str]] = []

    def __call__(self, edition_id: str, probe: QueryProbe) -> EditionRecommendation:
        self.calls.append((edition_id, probe.query_id))
        return self.table[(edition_id, probe.query_id)]


class TestAliasDiff(unittest.TestCase):
    def test_detects_added_removed_and_weight_changed_edges(self) -> None:
        stable = (
            {"source": "EDM-3", "target": "POCO-EDM-3", "weight": 0.96, "relation": "EQUIV_GRADE"},
            {"source": "ISO63", "target": "ISO-63", "weight": 0.95, "relation": "SHORT_CODE"},
        )
        canary = (
            {"source": "EDM-3", "target": "POCO-EDM-3", "weight": 0.80, "relation": "EQUIV_GRADE"},
            {"source": "TTK4", "target": "TTK-4", "weight": 0.95, "relation": "SHORT_CODE"},
        )
        added, removed, changed = diff_alias_edges(stable, canary)
        self.assertIn("TTK4->TTK-4(SHORT_CODE)", added)
        self.assertIn("ISO63->ISO-63(SHORT_CODE)", removed)
        self.assertIn("EDM-3->POCO-EDM-3(EQUIV_GRADE)", changed)


class TestCanaryReleaseArbiter(unittest.TestCase):
    def setUp(self) -> None:
        self.db = WalVaultDB(":memory:")
        self.arbiter = CanaryReleaseArbiterService(self.db)
        self.stable_edges = (
            {"source": "EDM-3", "target": "POCO-EDM-3", "weight": 0.96, "relation": "EQUIV_GRADE"},
        )
        self.canary_edges = (
            {"source": "EDM-3", "target": "POCO-EDM-3", "weight": 0.96, "relation": "EQUIV_GRADE"},
        )

    def tearDown(self) -> None:
        self.db.close()

    def _open_release(self, release_id: str = "rel-1"):
        scope, created = self.arbiter.create_or_get_release(
            release_id=release_id,
            stable_edition_id=STABLE_ED,
            canary_edition_id=CANARY_ED,
        )
        self.assertTrue(created)
        self.assertEqual(scope.status, "OPEN")
        return scope

    # ------------------------------------------------------------- idempotent release

    def test_retry_same_release_reuses_original_receipt_and_does_not_duplicate(self) -> None:
        scope1, created1 = self.arbiter.create_or_get_release(
            release_id="rel-idem",
            stable_edition_id=STABLE_ED,
            canary_edition_id=CANARY_ED,
        )
        self.assertTrue(created1)
        receipt1 = self.arbiter.get_release_receipt("rel-idem")
        self.assertIsNotNone(receipt1)
        self.assertEqual(self.arbiter.count_release_receipts("rel-idem"), 1)

        # Retry the exact same publish: same release_id must reuse the original receipt.
        scope2, created2 = self.arbiter.create_or_get_release(
            release_id="rel-idem",
            stable_edition_id=STABLE_ED,
            canary_edition_id=CANARY_ED,
        )
        self.assertFalse(created2)
        self.assertEqual(scope1.receipt_id, scope2.receipt_id)
        receipt2 = self.arbiter.get_release_receipt("rel-idem")
        self.assertEqual(receipt1["receipt_id"], receipt2["receipt_id"])
        # Ledger must not record a duplicate.
        self.assertEqual(self.arbiter.count_release_receipts("rel-idem"), 1)

    def test_empty_release_id_and_same_edition_rejected(self) -> None:
        with self.assertRaises(CanaryArbitrationError) as ctx:
            self.arbiter.create_or_get_release(
                release_id="  ",
                stable_edition_id=STABLE_ED,
                canary_edition_id=CANARY_ED,
            )
        self.assertEqual(ctx.exception.code, "ERR_EMPTY_RELEASE_ID")
        with self.assertRaises(CanaryArbitrationError):
            self.arbiter.create_or_get_release(
                release_id="rel-x",
                stable_edition_id="ed-same",
                canary_edition_id="ed-same",
            )

    # ------------------------------------------------------------- dual-edition arbitration

    def test_matching_recommendations_are_eligible_to_switch(self) -> None:
        self._open_release()
        runner = FakeRunner(
            {
                (STABLE_ED, "q-match"): _reco(STABLE_ED, "POCO-EDM-3"),
                (CANARY_ED, "q-match"): _reco(CANARY_ED, "POCO-EDM-3"),
            }
        )
        report = self.arbiter.arbitrate_batch(
            release_id="rel-1",
            probes=[_probe("q-match")],
            runner=runner,
            stable_edges=self.stable_edges,
            canary_edges=self.canary_edges,
        )
        self.assertEqual(report.eligible_query_ids, ("q-match",))
        self.assertEqual(report.held_query_ids, ())
        decision = report.decisions[0]
        self.assertEqual(decision.decision, ELIGIBLE)
        self.assertEqual(decision.reason_code, REASON_RECOMMENDATION_MATCH)
        # Same batch must have evaluated the query on BOTH editions.
        self.assertIn((STABLE_ED, "q-match"), runner.calls)
        self.assertIn((CANARY_ED, "q-match"), runner.calls)

    def test_diverging_recommendations_stay_on_stable_edition(self) -> None:
        self._open_release()
        runner = FakeRunner(
            {
                (STABLE_ED, "q-diverge"): _reco(STABLE_ED, "POCO-EDM-3"),
                (CANARY_ED, "q-diverge"): _reco(CANARY_ED, "ISO-63"),
            }
        )
        report = self.arbiter.arbitrate_batch(
            release_id="rel-1",
            probes=[_probe("q-diverge")],
            runner=runner,
            stable_edges=self.stable_edges,
            canary_edges=self.canary_edges,
        )
        self.assertEqual(report.held_query_ids, ("q-diverge",))
        decision = report.decisions[0]
        self.assertEqual(decision.decision, HELD_ON_STABLE)
        self.assertEqual(decision.reason_code, REASON_RECOMMENDATION_DIVERGENCE)

    def test_none_top_grade_on_one_side_is_held_not_eligible(self) -> None:
        self._open_release()
        runner = FakeRunner(
            {
                (STABLE_ED, "q-ood"): _reco(STABLE_ED, None, action="REJECT_OOD"),
                (CANARY_ED, "q-ood"): _reco(CANARY_ED, None, action="REJECT_OOD"),
            }
        )
        report = self.arbiter.arbitrate_batch(
            release_id="rel-1",
            probes=[_probe("q-ood")],
            runner=runner,
            stable_edges=self.stable_edges,
            canary_edges=self.canary_edges,
        )
        self.assertEqual(report.held_query_ids, ("q-ood",))
        self.assertEqual(report.decisions[0].reason_code, REASON_RECOMMENDATION_DIVERGENCE)

    def test_shared_alias_change_on_untested_process_pins_query_to_stable(self) -> None:
        # The canary edition rewrites a shared alias (weight change). Even though both editions
        # currently surface the same top grade, the query's process mode was never tested against
        # the new alias, so the untested workshop process could silently swap material.
        self._open_release()
        canary_edges = (
            {"source": "EDM-3", "target": "POCO-EDM-3", "weight": 0.50, "relation": "EQUIV_GRADE"},
        )
        runner = FakeRunner(
            {
                (STABLE_ED, "q-alias"): _reco(STABLE_ED, "POCO-EDM-3"),
                (CANARY_ED, "q-alias"): _reco(CANARY_ED, "POCO-EDM-3"),
            }
        )
        probe = _probe(
            "q-alias",
            raw_query="EDM-3 镜面料",
            process_mode="ROUGHING",
            tested_modes=("MIRROR_EDM",),  # ROUGHING not covered
        )
        report = self.arbiter.arbitrate_batch(
            release_id="rel-1",
            probes=[probe],
            runner=runner,
            stable_edges=self.stable_edges,
            canary_edges=canary_edges,
        )
        decision = report.decisions[0]
        self.assertEqual(decision.decision, HELD_ON_STABLE)
        self.assertEqual(decision.reason_code, REASON_SHARED_ALIAS_UNTESTED)
        self.assertTrue(
            any("EDM-3->POCO-EDM-3" in s for s in decision.changed_alias_signals)
        )

    def test_shared_alias_change_is_ignored_when_process_mode_was_tested(self) -> None:
        self._open_release()
        canary_edges = (
            {"source": "EDM-3", "target": "POCO-EDM-3", "weight": 0.50, "relation": "EQUIV_GRADE"},
        )
        runner = FakeRunner(
            {
                (STABLE_ED, "q-tested"): _reco(STABLE_ED, "POCO-EDM-3"),
                (CANARY_ED, "q-tested"): _reco(CANARY_ED, "POCO-EDM-3"),
            }
        )
        probe = _probe(
            "q-tested",
            raw_query="EDM-3 镜面料",
            process_mode="MIRROR_EDM",
            tested_modes=("MIRROR_EDM", "FINE_FINISHING"),
        )
        report = self.arbiter.arbitrate_batch(
            release_id="rel-1",
            probes=[probe],
            runner=runner,
            stable_edges=self.stable_edges,
            canary_edges=canary_edges,
        )
        # Tested mode + matching recommendation => eligible despite the alias change.
        self.assertEqual(report.eligible_query_ids, ("q-tested",))

    def test_unrelated_alias_change_does_not_pin_query(self) -> None:
        self._open_release()
        canary_edges = (
            {"source": "EDM-3", "target": "POCO-EDM-3", "weight": 0.96, "relation": "EQUIV_GRADE"},
            {"source": "TTK4", "target": "TTK-4", "weight": 0.95, "relation": "SHORT_CODE"},
        )
        runner = FakeRunner(
            {
                (STABLE_ED, "q-other"): _reco(STABLE_ED, "POCO-EDM-3"),
                (CANARY_ED, "q-other"): _reco(CANARY_ED, "POCO-EDM-3"),
            }
        )
        report = self.arbiter.arbitrate_batch(
            release_id="rel-1",
            probes=[_probe("q-other", raw_query="EDM-3 镜面料", tested_modes=())],
            runner=runner,
            stable_edges=self.stable_edges,
            canary_edges=canary_edges,
        )
        # The added TTK4 edge does not touch this query, so no untested-alias hold.
        self.assertEqual(report.eligible_query_ids, ("q-other",))

    # ------------------------------------------------------------- late annotation

    def test_late_fail_annotation_overturns_eligible_and_falls_back_to_stable(self) -> None:
        self._open_release()
        runner = FakeRunner(
            {
                (STABLE_ED, "q-late"): _reco(STABLE_ED, "POCO-EDM-3"),
                (CANARY_ED, "q-late"): _reco(CANARY_ED, "POCO-EDM-3"),
            }
        )
        self.arbiter.arbitrate_batch(
            release_id="rel-1",
            probes=[_probe("q-late")],
            runner=runner,
            stable_edges=self.stable_edges,
            canary_edges=self.canary_edges,
        )
        self.assertEqual(
            self.arbiter.get_decision("rel-1", "q-late").decision, ELIGIBLE
        )

        sample = AnnotationSample(
            annotation_id="ann-1",
            query_id="q-late",
            expected_grade="ISO-63",
            verdict="FAIL",
            arrived_at_utc="2026-12-12T00:00:00Z",
        )
        updated = self.arbiter.apply_annotation_for_release("rel-1", sample)
        self.assertEqual(updated.decision, REVOKED)
        self.assertEqual(updated.reason_code, REASON_LATE_ANNOTATION_OVERTURN)
        self.assertEqual(updated.annotation_seq, 1)

        report = self.arbiter.build_report("rel-1")
        self.assertEqual(report.revoked_query_ids, ("q-late",))
        # Routing override forces the affected query back onto the stable (old) edition.
        overrides = self.arbiter.routing_overrides("rel-1")
        self.assertEqual(len(overrides), 1)
        self.assertEqual(overrides[0].forced_edition_id, STABLE_ED)
        self.assertEqual(overrides[0].query_id, "q-late")

    def test_duplicate_annotation_is_idempotent(self) -> None:
        self._open_release()
        runner = FakeRunner(
            {
                (STABLE_ED, "q-dup"): _reco(STABLE_ED, "POCO-EDM-3"),
                (CANARY_ED, "q-dup"): _reco(CANARY_ED, "POCO-EDM-3"),
            }
        )
        self.arbiter.arbitrate_batch(
            release_id="rel-1",
            probes=[_probe("q-dup")],
            runner=runner,
            stable_edges=self.stable_edges,
            canary_edges=self.canary_edges,
        )
        sample = AnnotationSample(
            annotation_id="ann-dup",
            query_id="q-dup",
            expected_grade="ISO-63",
            verdict="FAIL",
            arrived_at_utc="2026-12-12T00:00:00Z",
        )
        first = self.arbiter.apply_annotation_for_release("rel-1", sample)
        second = self.arbiter.apply_annotation_for_release("rel-1", sample)
        self.assertEqual(first.annotation_seq, second.annotation_seq)
        self.assertEqual(len(self.arbiter.list_annotations("rel-1")), 1)

    def test_annotation_for_unknown_query_rejected(self) -> None:
        self._open_release()
        with self.assertRaises(CanaryArbitrationError) as ctx:
            self.arbiter.apply_annotation_for_release(
                "rel-1",
                AnnotationSample("ann-x", "q-missing", None, "FAIL", "2026-12-12T00:00:00Z"),
            )
        self.assertEqual(ctx.exception.code, "ERR_QUERY_NOT_IN_SCOPE")

    # ------------------------------------------------------------- rollback ordering

    def test_late_pass_after_rollback_cannot_reopen_withdrawn_edition(self) -> None:
        self._open_release()
        runner = FakeRunner(
            {
                (STABLE_ED, "q-rb"): _reco(STABLE_ED, "POCO-EDM-3"),
                (CANARY_ED, "q-rb"): _reco(CANARY_ED, "POCO-EDM-3"),
            }
        )
        self.arbiter.arbitrate_batch(
            release_id="rel-1",
            probes=[_probe("q-rb")],
            runner=runner,
            stable_edges=self.stable_edges,
            canary_edges=self.canary_edges,
        )
        # Rollback withdraws the canary: eligible query is revoked.
        scope = self.arbiter.mark_release_rolled_back("rel-1")
        self.assertEqual(scope.status, ROLLED_BACK)
        decision_after_rb = self.arbiter.get_decision("rel-1", "q-rb")
        self.assertEqual(decision_after_rb.decision, REVOKED)
        self.assertEqual(decision_after_rb.reason_code, REASON_ROLLBACK_PREVENTS_REOPEN)

        # A review PASS and a rollback are submitted together; the late approval must not reopen.
        late_pass = AnnotationSample(
            annotation_id="ann-pass",
            query_id="q-rb",
            expected_grade="POCO-EDM-3",
            verdict="PASS",
            arrived_at_utc="2026-12-13T00:00:00Z",
        )
        updated = self.arbiter.apply_annotation_for_release("rel-1", late_pass)
        self.assertEqual(updated.decision, REVOKED)
        self.assertEqual(updated.reason_code, REASON_ROLLBACK_PREVENTS_REOPEN)
        # Still forced onto the stable edition.
        overrides = self.arbiter.routing_overrides("rel-1")
        self.assertEqual(overrides[0].forced_edition_id, STABLE_ED)

    def test_fail_then_pass_keeps_revoked_even_while_open(self) -> None:
        self._open_release()
        runner = FakeRunner(
            {
                (STABLE_ED, "q-seq"): _reco(STABLE_ED, "POCO-EDM-3"),
                (CANARY_ED, "q-seq"): _reco(CANARY_ED, "POCO-EDM-3"),
            }
        )
        self.arbiter.arbitrate_batch(
            release_id="rel-1",
            probes=[_probe("q-seq")],
            runner=runner,
            stable_edges=self.stable_edges,
            canary_edges=self.canary_edges,
        )
        self.arbiter.apply_annotation_for_release(
            "rel-1",
            AnnotationSample("ann-f", "q-seq", "ISO-63", "FAIL", "2026-12-12T00:00:00Z"),
        )
        # Later PASS cannot un-revoke within the same open release.
        after_pass = self.arbiter.apply_annotation_for_release(
            "rel-1",
            AnnotationSample("ann-p", "q-seq", "POCO-EDM-3", "PASS", "2026-12-13T00:00:00Z"),
        )
        self.assertEqual(after_pass.decision, REVOKED)
        self.assertEqual(after_pass.annotation_seq, 2)

    def test_arbitration_batch_rejected_after_rollback(self) -> None:
        self._open_release()
        self.arbiter.mark_release_rolled_back("rel-1")
        runner = FakeRunner({})
        with self.assertRaises(CanaryArbitrationError) as ctx:
            self.arbiter.arbitrate_batch(
                release_id="rel-1",
                probes=[_probe("q-x")],
                runner=runner,
                stable_edges=self.stable_edges,
                canary_edges=self.canary_edges,
            )
        self.assertEqual(ctx.exception.code, "ERR_RELEASE_NOT_OPEN")

    def test_finalize_seals_release(self) -> None:
        self._open_release()
        scope = self.arbiter.finalize_release("rel-1")
        self.assertEqual(scope.status, FINALIZED)

    def test_re_arbitration_does_not_reopen_a_revoked_decision(self) -> None:
        self._open_release()
        runner = FakeRunner(
            {
                (STABLE_ED, "q-mon"): _reco(STABLE_ED, "POCO-EDM-3"),
                (CANARY_ED, "q-mon"): _reco(CANARY_ED, "POCO-EDM-3"),
            }
        )
        common = dict(
            release_id="rel-1",
            probes=[_probe("q-mon")],
            stable_edges=self.stable_edges,
            canary_edges=self.canary_edges,
        )
        self.arbiter.arbitrate_batch(runner=runner, **common)
        self.assertEqual(self.arbiter.get_decision("rel-1", "q-mon").decision, ELIGIBLE)  # type: ignore[union-attr]

        # Late annotation revokes the query.
        self.arbiter.apply_annotation_for_release(
            "rel-1",
            AnnotationSample("ann-m", "q-mon", "ISO-63", "FAIL", "2026-12-12T00:00:00Z"),
        )
        self.assertEqual(self.arbiter.get_decision("rel-1", "q-mon").decision, REVOKED)  # type: ignore[union-attr]

        # Re-running the same matching batch must not reset the revoked decision.
        report = self.arbiter.arbitrate_batch(runner=runner, **common)
        decision = report.decisions[0]
        self.assertEqual(decision.decision, REVOKED)
        self.assertEqual(decision.reason_code, REASON_LATE_ANNOTATION_OVERTURN)
        # The annotation sequence counter is preserved.
        self.assertEqual(decision.annotation_seq, 1)

    # ------------------------------------------------------------- mixed batch report

    def test_mixed_batch_report_and_overrides_only_for_non_eligible(self) -> None:
        self._open_release()
        runner = FakeRunner(
            {
                (STABLE_ED, "q-ok"): _reco(STABLE_ED, "POCO-EDM-3"),
                (CANARY_ED, "q-ok"): _reco(CANARY_ED, "POCO-EDM-3"),
                (STABLE_ED, "q-bad"): _reco(STABLE_ED, "POCO-EDM-3"),
                (CANARY_ED, "q-bad"): _reco(CANARY_ED, "ISO-63"),
            }
        )
        report = self.arbiter.arbitrate_batch(
            release_id="rel-1",
            probes=[_probe("q-ok"), _probe("q-bad")],
            runner=runner,
            stable_edges=self.stable_edges,
            canary_edges=self.canary_edges,
        )
        self.assertEqual(report.to_dict()["counts"], {
            "total": 2,
            "eligible": 1,
            "held_on_stable": 1,
            "revoked": 0,
        })
        overrides = self.arbiter.routing_overrides("rel-1")
        self.assertEqual([o.query_id for o in overrides], ["q-bad"])
        self.assertEqual(overrides[0].forced_edition_id, STABLE_ED)


if __name__ == "__main__":
    unittest.main()
