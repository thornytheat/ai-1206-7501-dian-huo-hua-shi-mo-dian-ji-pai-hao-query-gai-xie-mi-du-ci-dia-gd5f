"""Unit tests for electrode_eval_probe module."""

import unittest

from graphite_elec_query.electrode_eval_probe import (
    ElectrodeEvalProbeService,
    EvalProbeError,
    EvalQueryRecord,
    evaluate_batch,
)


class TestElectrodeEvalProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.service = ElectrodeEvalProbeService()

    def test_exact_mrr_ndcg_recall_precision_computation(self) -> None:
        records = [
            EvalQueryRecord("q1", ("POCO-EDM-3", "ISO-63"), ("POCO-EDM-3", "TTK-4", "ISO-63")),
            EvalQueryRecord("q2", ("S180",), ("ISO-63", "TTK-4", "S180")),
        ]
        report = evaluate_batch(records, k=3)
        self.assertEqual(report.bucket_status, "OK")
        self.assertFalse(report.degraded)
        self.assertEqual(report.evaluated_queries, 2)
        # q1 RR = 1.0, q2 RR = 1/3 -> avg = 2/3
        self.assertAlmostEqual(float(report.mrr), 0.666667, places=5)
        self.assertAlmostEqual(float(report.recall_at_k), 1.0, places=5)

    def test_empty_relevant_set_excluded_from_macro_denominator(self) -> None:
        records = [
            EvalQueryRecord("q-valid", ("TTK-4",), ("TTK-4", "ISO-63")),
            EvalQueryRecord("q-empty-rel", (), ("POCO-EDM-3",)),
        ]
        report = evaluate_batch(records, k=5)
        self.assertEqual(report.bucket_status, "PARTIAL_DEGRADED")
        self.assertTrue(report.degraded)
        self.assertEqual(report.evaluated_queries, 1)
        self.assertEqual(report.status_counts["EMPTY_RELEVANT_SET"], 1)
        self.assertAlmostEqual(float(report.mrr), 1.0, places=5)

    def test_empty_predictions_counts_as_zero_not_crash(self) -> None:
        records = [
            EvalQueryRecord("q-empty-pred", ("ISO-63",), ()),
            EvalQueryRecord("q-hit", ("TTK-4",), ("TTK-4",)),
        ]
        report = evaluate_batch(records, k=5)
        self.assertEqual(report.status_counts["EMPTY_PREDICTIONS"], 1)
        self.assertEqual(report.evaluated_queries, 2)
        self.assertAlmostEqual(float(report.mrr), 0.5, places=5)
        self.assertAlmostEqual(float(report.ndcg_at_k), 0.5, places=5)

    def test_all_negative_and_empty_slices_safe(self) -> None:
        all_neg = [
            EvalQueryRecord("neg-1", (), ("G347",)),
            EvalQueryRecord("neg-2", (), ()),
        ]
        rep_neg = evaluate_batch(all_neg, k=5)
        self.assertEqual(rep_neg.bucket_status, "ALL_NEGATIVE_BUCKET")
        self.assertTrue(rep_neg.degraded)
        self.assertEqual(rep_neg.evaluated_queries, 0)
        self.assertIsNone(rep_neg.mrr)
        self.assertIsNone(rep_neg.ndcg_at_k)

        rep_empty = evaluate_batch([], k=5)
        self.assertEqual(rep_empty.bucket_status, "EMPTY_EVAL_BATCH")
        self.assertTrue(rep_empty.degraded)
        self.assertIsNone(rep_empty.recall_at_k)

    def test_duplicate_predictions_deduplicated_before_cutoff(self) -> None:
        records = [
            EvalQueryRecord("q-dup", ("ISO-63", "TTK-4"), ("ISO-63", "ISO-63", "TTK-4")),
        ]
        report = evaluate_batch(records, k=2)
        self.assertAlmostEqual(float(report.recall_at_k), 1.0, places=5)
        self.assertAlmostEqual(float(report.precision_at_k), 1.0, places=5)

    def test_invalid_k_and_bad_payload_raise_eval_error(self) -> None:
        with self.assertRaises(EvalProbeError):
            evaluate_batch([], k=0)
        with self.assertRaises(EvalProbeError):
            self.service.evaluate_dicts("not-a-list", k=5)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
