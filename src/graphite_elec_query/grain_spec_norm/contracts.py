"""Contracts for isostatic graphite particle size, bulk density, resistivity, and Shore hardness."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum


class GrainTier(str, Enum):
    """Particle-size tier governing EDM discharge surface finish capability."""

    ULTRAFINE = "ULTRAFINE"  # <= 4.0 um
    FINE = "FINE"            # (4.0, 8.0] um
    MEDIUM = "MEDIUM"        # (8.0, 15.0] um
    COARSE = "COARSE"        # > 15.0 um
    UNKNOWN = "UNKNOWN"


class SpecNormalizationError(ValueError):
    """Raised when physical graphite specification parsing fails hard constraints."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class NormalizedGraphiteSpec:
    """Canonical physical metrics for an EDM graphite electrode grade or query constraint."""

    grain_size_um: Decimal | None
    bulk_density_g_cm3: Decimal | None
    resistivity_uohm_m: Decimal | None
    shore_hsd: Decimal | None
    grain_tier: GrainTier
    diagnostic_codes: tuple[str, ...] = field(default_factory=tuple)
    raw_fields: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "grain_size_um": float(self.grain_size_um) if self.grain_size_um is not None else None,
            "bulk_density_g_cm3": (
                float(self.bulk_density_g_cm3) if self.bulk_density_g_cm3 is not None else None
            ),
            "resistivity_uohm_m": (
                float(self.resistivity_uohm_m) if self.resistivity_uohm_m is not None else None
            ),
            "shore_hsd": float(self.shore_hsd) if self.shore_hsd is not None else None,
            "grain_tier": self.grain_tier.value,
            "diagnostic_codes": list(self.diagnostic_codes),
            "raw_fields": dict(self.raw_fields),
        }
