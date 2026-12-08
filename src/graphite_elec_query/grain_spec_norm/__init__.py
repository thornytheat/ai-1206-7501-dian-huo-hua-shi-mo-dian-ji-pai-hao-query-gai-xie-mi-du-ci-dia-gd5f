"""Physical grain and resistivity normalization facade for isostatic EDM graphite."""

from .contracts import (
    GrainTier,
    NormalizedGraphiteSpec,
    SpecNormalizationError,
)
from .service import GrainSpecNormService, classify_grain_tier, normalize_spec_text

__all__ = [
    "GrainSpecNormService",
    "GrainTier",
    "NormalizedGraphiteSpec",
    "SpecNormalizationError",
    "classify_grain_tier",
    "normalize_spec_text",
]
