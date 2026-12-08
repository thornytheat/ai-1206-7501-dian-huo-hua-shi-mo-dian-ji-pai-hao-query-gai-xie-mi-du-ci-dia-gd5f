"""Unit tests for discharge_compat_gate module."""

import unittest
from decimal import Decimal

from graphite_elec_query.discharge_compat_gate import (
    DischargeCompatGateService,
    EdmProcessMode,
    HalfOpenUtcWindow,
    WindowOverlapError,
    check_window_overlaps,
    parse_utc_timestamp,
)
from graphite_elec_query.grain_spec_norm import GrainTier, NormalizedGraphiteSpec


def _make_spec(grain: str, density: str, res: str, shore: str, tier: GrainTier) -> NormalizedGraphiteSpec:
    return NormalizedGraphiteSpec(
        grain_size_um=Decimal(grain),
        bulk_density_g_cm3=Decimal(density),
        resistivity_uohm_m=Decimal(res),
        shore_hsd=Decimal(shore),
        grain_tier=tier,
    )


class TestDischargeCompatGate(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = DischargeCompatGateService()
        self.specs = {
            "POCO-EDM-3": _make_spec("3.0", "1.81", "14.5", "73.0", GrainTier.ULTRAFINE),
            "IG-11": _make_spec("10.0", "1.77", "11.0", "55.0", GrainTier.MEDIUM),
            "G347": _make_spec("18.0", "1.80", "9.8", "49.0", GrainTier.COARSE),
        }

    def test_coarse_grade_blocked_in_mirror_and_fine_edm(self) -> None:
        res_mirror = self.gate.gate_candidates(
            ["POCO-EDM-3", "IG-11", "G347"],
            self.specs,
            EdmProcessMode.MIRROR_EDM,
            config_hash="cfg-1",
        )
        self.assertEqual(res_mirror.allowed_grades, ("POCO-EDM-3",))
        blocked = {t.candidate_grade: t for t in res_mirror.block_tickets if not t.allowed}
        self.assertIn("ERR_COARSE_FORBIDDEN_IN_MIRROR", blocked["G347"].reason_codes)
        self.assertIn("ERR_COARSE_FORBIDDEN_IN_MIRROR", blocked["IG-11"].reason_codes)

        res_fine = self.gate.gate_candidates(
            ["G347"],
            self.specs,
            EdmProcessMode.FINE_FINISHING,
            config_hash="cfg-1",
        )
        self.assertEqual(res_fine.allowed_grades, ())
        self.assertIn("ERR_COARSE_FORBIDDEN_IN_FINE", res_fine.block_tickets[0].reason_codes)

    def test_coarse_grade_allowed_in_roughing(self) -> None:
        res = self.gate.gate_candidates(
            ["G347"],
            self.specs,
            EdmProcessMode.ROUGHING,
            config_hash="cfg-rough",
        )
        self.assertEqual(res.allowed_grades, ("G347",))
        self.assertTrue(res.block_tickets[0].allowed)

    def test_half_open_window_boundary_and_overlap_detection(self) -> None:
        w1 = HalfOpenUtcWindow(
            window_id="w1",
            start_utc=parse_utc_timestamp("2026-12-10T00:00:00Z"),
            end_utc=parse_utc_timestamp("2026-12-15T00:00:00Z"),
        )
        w2_adj = HalfOpenUtcWindow(
            window_id="w2",
            start_utc=parse_utc_timestamp("2026-12-15T00:00:00Z"),
            end_utc=parse_utc_timestamp("2026-12-20T00:00:00Z"),
        )
        w3_overlap = HalfOpenUtcWindow(
            window_id="w3",
            start_utc=parse_utc_timestamp("2026-12-14T23:00:00Z"),
            end_utc=parse_utc_timestamp("2026-12-16T00:00:00Z"),
        )
        self.assertTrue(w1.contains(parse_utc_timestamp("2026-12-10T00:00:00Z")))
        self.assertFalse(w1.contains(parse_utc_timestamp("2026-12-15T00:00:00Z")))
        self.assertEqual(check_window_overlaps([w1, w2_adj]), [])
        conflicts = check_window_overlaps([w1, w3_overlap])
        self.assertEqual(conflicts, ["OVERLAP_WINDOW_CONFLICT:w1<->w3"])

    def test_timezone_offset_equivalence_and_outside_window_blocked(self) -> None:
        w = HalfOpenUtcWindow(
            window_id="shift-a",
            start_utc=parse_utc_timestamp("2026-12-10T08:00:00+08:00"),
            end_utc=parse_utc_timestamp("2026-12-10T16:00:00+08:00"),
        )
        res_out = self.gate.gate_candidates(
            ["POCO-EDM-3"],
            self.specs,
            EdmProcessMode.MIRROR_EDM,
            config_hash="cfg-tz",
            timestamp_utc="2026-12-10T08:00:00Z",  # exactly end_utc (16:00+08:00), excluded!
            windows=[w],
        )
        self.assertEqual(res_out.allowed_grades, ())
        self.assertIn("ERR_OUTSIDE_EFFECTIVE_WINDOW", res_out.block_tickets[0].reason_codes)

    def test_config_hash_cache_and_invalidation(self) -> None:
        r1 = self.gate.gate_candidates(["POCO-EDM-3"], self.specs, "MIRROR_EDM", config_hash="h-a")
        r2 = self.gate.gate_candidates(["POCO-EDM-3"], self.specs, "MIRROR_EDM", config_hash="h-a")
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)
        self.assertEqual(self.gate.invalidate_cache("h-a"), 1)
        r3 = self.gate.gate_candidates(["POCO-EDM-3"], self.specs, "MIRROR_EDM", config_hash="h-a")
        self.assertFalse(r3.cache_hit)

    def test_unknown_mode_and_missing_spec_errors(self) -> None:
        with self.assertRaises(WindowOverlapError):
            self.gate.gate_candidates(["POCO-EDM-3"], self.specs, "PLASMA_CUT", config_hash="h-bad")
        res = self.gate.gate_candidates(["UNKNOWN-X"], self.specs, "MIRROR_EDM", config_hash="h-miss")
        self.assertIn("ERR_GRADE_SPEC_MISSING", res.block_tickets[0].reason_codes)


if __name__ == "__main__":
    unittest.main()
