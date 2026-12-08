"""Unit tests for electrode_logit_cal module."""

import math
import unittest

from graphite_elec_query.electrode_logit_cal import (
    CalibrationError,
    ElectrodeLogitCalService,
    compute_ece,
    decimal_logsumexp_oracle,
    decimal_softmax_oracle,
    helmholtz_free_energy,
    stable_logsumexp,
    stable_softmax,
)


class TestElectrodeLogitCal(unittest.TestCase):
    def setUp(self) -> None:
        self.service = ElectrodeLogitCalService(
            temperature=1.35,
            ood_energy_threshold=-1.25,
            min_confidence=0.35,
        )

    def test_extreme_logits_match_decimal_oracle(self) -> None:
        extreme = [500.0, 498.5, 494.0, -500.0]
        lse = stable_logsumexp(extreme, temperature=1.0)
        oracle_lse = decimal_logsumexp_oracle(extreme, temperature=1.0)
        self.assertTrue(math.isfinite(lse))
        self.assertLess(abs(lse - oracle_lse), 1e-6)

        probs = stable_softmax(extreme, temperature=1.0)
        oracle_probs = decimal_softmax_oracle(extreme, temperature=1.0)
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        for p, op in zip(probs, oracle_probs):
            self.assertTrue(math.isfinite(p))
            self.assertLess(abs(p - op), 1e-6)

    def test_extreme_negative_logits_do_not_underflow_to_nan(self) -> None:
        neg = [-499.0, -500.0, -501.5]
        probs = stable_softmax(neg, temperature=1.0)
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        self.assertGreater(probs[0], probs[1])

    def test_temperature_scaling_reduces_ece(self) -> None:
        # Strongly overconfident logits (99%+ raw confidence on mixed-accuracy queries)
        logits_batch = [
            [8.0, 2.0, -2.0],
            [7.5, 2.5, -2.0],
            [6.5, 3.0, -2.0],
            [7.0, 3.5, -2.0],
            [2.0, 7.5, -2.0],
            [3.0, 6.0, -2.0],
        ]
        labels = [0, 0, 1, 0, 1, 0]
        raw_ece = compute_ece(logits_batch, labels, temperature=1.0)
        cal = ElectrodeLogitCalService(temperature=1.0)
        fitted_t = cal.fit_temperature(logits_batch, labels, t_min=0.8, t_max=6.0, steps=104)
        cal_ece = compute_ece(logits_batch, labels, temperature=fitted_t)
        self.assertGreater(fitted_t, 1.0)
        self.assertLess(cal_ece, raw_ece)

    def test_helmholtz_free_energy_rejects_ood(self) -> None:
        ood_logits = {"POCO-EDM-3": 0.15, "ISO-63": 0.12, "TTK-4": 0.10, "G347": 0.08}
        energy = helmholtz_free_energy(list(ood_logits.values()), temperature=1.35)
        self.assertGreater(energy, -2.5)
        outcome = self.service.calibrate(ood_logits, ood_energy_threshold=-2.0)
        self.assertTrue(outcome.is_ood)
        self.assertEqual(outcome.action, "REJECT_OOD")
        self.assertIsNone(outcome.top_grade)
        self.assertIn("OOD_REJECTED", outcome.reason_codes)

    def test_in_distribution_logits_accepted_with_top_grade(self) -> None:
        id_logits = {"POCO-EDM-3": 6.4, "ISO-63": 5.1, "TTK-4": 4.2}
        outcome = self.service.calibrate(id_logits)
        self.assertFalse(outcome.is_ood)
        self.assertEqual(outcome.action, "ACCEPT_CALIBRATED")
        self.assertEqual(outcome.top_grade, "POCO-EDM-3")
        self.assertGreater(outcome.top_confidence, 0.5)

    def test_invalid_logits_and_temperature_raise(self) -> None:
        with self.assertRaises(CalibrationError):
            stable_softmax([1.0, float("nan")], temperature=1.0)
        with self.assertRaises(CalibrationError):
            stable_logsumexp([1.0, 2.0], temperature=0.0)


if __name__ == "__main__":
    unittest.main()
