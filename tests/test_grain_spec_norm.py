"""Unit tests for grain_spec_norm module."""

import unittest
from decimal import Decimal

from graphite_elec_query.grain_spec_norm import (
    GrainSpecNormService,
    GrainTier,
    SpecNormalizationError,
    classify_grain_tier,
    normalize_spec_text,
)


class TestGrainSpecNorm(unittest.TestCase):
    def setUp(self) -> None:
        self.service = GrainSpecNormService()

    def test_fullwidth_mixed_units_normalized(self) -> None:
        spec = normalize_spec_text("３．５μｍ 1820kg/m³ 1.50 mΩ·cm 78 HSD")
        self.assertEqual(spec.grain_size_um, Decimal("3.500"))
        self.assertEqual(spec.bulk_density_g_cm3, Decimal("1.8200"))
        self.assertEqual(spec.resistivity_uohm_m, Decimal("15.000"))
        self.assertEqual(spec.shore_hsd, Decimal("78.00"))
        self.assertEqual(spec.grain_tier, GrainTier.ULTRAFINE)

    def test_millimeter_and_mesh_grain_conversions(self) -> None:
        mm_spec = normalize_spec_text("0.004mm 1.78g/cc 13.5uΩ·m 肖氏硬度65")
        self.assertEqual(mm_spec.grain_size_um, Decimal("4.000"))
        self.assertEqual(mm_spec.grain_tier, GrainTier.ULTRAFINE)
        self.assertEqual(mm_spec.shore_hsd, Decimal("65.00"))

        mesh_spec = normalize_spec_text("800目 1.74g/cm3")
        self.assertEqual(mesh_spec.grain_size_um, Decimal("18.540"))
        self.assertEqual(mesh_spec.grain_tier, GrainTier.COARSE)

    def test_classify_grain_tier_boundaries(self) -> None:
        self.assertEqual(classify_grain_tier(Decimal("4.0")), GrainTier.ULTRAFINE)
        self.assertEqual(classify_grain_tier(Decimal("6.0")), GrainTier.FINE)
        self.assertEqual(classify_grain_tier(Decimal("12.0")), GrainTier.MEDIUM)
        self.assertEqual(classify_grain_tier(Decimal("18.0")), GrainTier.COARSE)
        self.assertEqual(classify_grain_tier(None), GrainTier.UNKNOWN)

    def test_non_positive_and_out_of_bounds_diagnostics(self) -> None:
        spec = normalize_spec_text("-3um 0.50g/cm3 0uΩ·m 150 HSD")
        self.assertIsNone(spec.grain_size_um)
        self.assertIn("INVALID_NON_POSITIVE_GRAIN", spec.diagnostic_codes)
        self.assertIn("DENSITY_OUT_OF_GRAPHITE_BOUNDS", spec.diagnostic_codes)
        self.assertIn("INVALID_NON_POSITIVE_RESISTIVITY", spec.diagnostic_codes)
        self.assertIn("INVALID_SHORE_HARDNESS", spec.diagnostic_codes)

    def test_normalize_record_dict(self) -> None:
        rec = self.service.normalize_record(
            {
                "grain_size_um": 7.0,
                "bulk_density_g_cm3": 1.85,
                "resistivity_uohm_m": 10.5,
                "shore_hsd": 60.0,
            }
        )
        self.assertEqual(rec.grain_tier, GrainTier.FINE)
        self.assertEqual(rec.bulk_density_g_cm3, Decimal("1.8500"))

    def test_invalid_inputs_raise_spec_error(self) -> None:
        with self.assertRaises(SpecNormalizationError):
            normalize_spec_text(999)  # type: ignore[arg-type]
        with self.assertRaises(SpecNormalizationError):
            self.service.normalize_record(["not-a-dict"])  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
