"""Normalization of isostatic graphite grain size, bulk density, resistivity, and Shore hardness."""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from .contracts import (
    GrainTier,
    NormalizedGraphiteSpec,
    SpecNormalizationError,
)


_GRAIN_RE = re.compile(
    r"(?P<val>-?\d+(?:\.\d+)?)\s*(?P<unit>um|μm|微米|mm|mesh|目)",
    re.IGNORECASE,
)
_DENSITY_RE = re.compile(
    r"(?P<val>-?\d+(?:\.\d+)?)\s*(?P<unit>g/cm3|g/cm³|g/cc|kg/m3|kg/m³)",
    re.IGNORECASE,
)
_RESIST_RE = re.compile(
    r"(?P<val>-?\d+(?:\.\d+)?)\s*(?P<unit>uω·m|μω·m|uohm·m|uohm|μωm|mω·cm|mohm·cm|ω·cm|ohm·cm)",
    re.IGNORECASE,
)
_SHORE_RE = re.compile(
    r"(?:肖氏硬度\s*)?(?P<val>-?\d+(?:\.\d+)?)\s*(?:hsd|hs\b)",
    re.IGNORECASE,
)
_SHORE_PREFIX_RE = re.compile(r"肖氏硬度\s*(?P<val>-?\d+(?:\.\d+)?)", re.IGNORECASE)

_Q4 = Decimal("0.0001")
_Q3 = Decimal("0.001")
_Q2 = Decimal("0.01")


def _to_decimal(raw: str) -> Decimal:
    try:
        return Decimal(raw)
    except InvalidOperation as exc:
        raise SpecNormalizationError("ERR_INVALID_DECIMAL", f"Invalid numeric literal: {raw}") from exc


def classify_grain_tier(grain_um: Decimal | None) -> GrainTier:
    """Classify particle diameter into EDM surface-finish tiers."""
    if grain_um is None:
        return GrainTier.UNKNOWN
    if grain_um <= Decimal("4.0"):
        return GrainTier.ULTRAFINE
    if grain_um <= Decimal("8.0"):
        return GrainTier.FINE
    if grain_um <= Decimal("15.0"):
        return GrainTier.MEDIUM
    return GrainTier.COARSE


def _normalize_grain(val: Decimal, unit: str, codes: list[str]) -> Decimal | None:
    u = unit.lower()
    if val <= Decimal("0"):
        codes.append("INVALID_NON_POSITIVE_GRAIN")
        return None
    if u in {"um", "μm", "微米"}:
        result = val.quantize(_Q3, rounding=ROUND_HALF_UP)
    elif u == "mm":
        result = (val * Decimal("1000")).quantize(_Q3, rounding=ROUND_HALF_UP)
    elif u in {"mesh", "目"}:
        # Standard Taylor/ASTM sieve approximation: um ~ 14832 / mesh
        result = (Decimal("14832") / val).quantize(_Q3, rounding=ROUND_HALF_UP)
    else:
        codes.append("UNSUPPORTED_GRAIN_UNIT")
        return None
    if result > Decimal("200"):
        codes.append("GRAIN_OUT_OF_ISOSTATIC_RANGE")
    return result


def _normalize_density(val: Decimal, unit: str, codes: list[str]) -> Decimal | None:
    u = unit.lower()
    if val <= Decimal("0"):
        codes.append("INVALID_NON_POSITIVE_DENSITY")
        return None
    if u in {"g/cm3", "g/cm³", "g/cc"}:
        result = val.quantize(_Q4, rounding=ROUND_HALF_UP)
    elif u in {"kg/m3", "kg/m³"}:
        result = (val / Decimal("1000")).quantize(_Q4, rounding=ROUND_HALF_UP)
    else:
        codes.append("UNSUPPORTED_DENSITY_UNIT")
        return None
    if result < Decimal("1.40") or result > Decimal("2.26"):
        codes.append("DENSITY_OUT_OF_GRAPHITE_BOUNDS")
    return result


def _normalize_resistivity(val: Decimal, unit: str, codes: list[str]) -> Decimal | None:
    u = unit.lower()
    if val <= Decimal("0"):
        codes.append("INVALID_NON_POSITIVE_RESISTIVITY")
        return None
    if u in {"uω·m", "μω·m", "uohm·m", "uohm", "μωm"}:
        result = val.quantize(_Q3, rounding=ROUND_HALF_UP)
    elif u in {"mω·cm", "mohm·cm"}:
        # 1 mOhm*cm = 10 uOhm*m
        result = (val * Decimal("10")).quantize(_Q3, rounding=ROUND_HALF_UP)
    elif u in {"ω·cm", "ohm·cm"}:
        # 1 Ohm*cm = 10000 uOhm*m
        result = (val * Decimal("10000")).quantize(_Q3, rounding=ROUND_HALF_UP)
    else:
        codes.append("UNSUPPORTED_RESISTIVITY_UNIT")
        return None
    if result > Decimal("100"):
        codes.append("RESISTIVITY_OUT_OF_EDM_RANGE")
    return result


def normalize_spec_text(spec_text: str) -> NormalizedGraphiteSpec:
    """Parse noisy fullwidth/mixed-unit graphite specification strings into canonical SI units."""
    if not isinstance(spec_text, str):
        raise SpecNormalizationError("ERR_INVALID_SPEC_TYPE", "Spec text must be a string")

    cleaned = unicodedata.normalize("NFKC", spec_text).replace("\ufeff", "")
    codes: list[str] = []
    raw_fields: dict[str, str] = {}

    grain_um: Decimal | None = None
    m_grain = _GRAIN_RE.search(cleaned)
    if m_grain:
        raw_fields["grain"] = m_grain.group(0)
        grain_um = _normalize_grain(_to_decimal(m_grain.group("val")), m_grain.group("unit"), codes)

    density: Decimal | None = None
    m_density = _DENSITY_RE.search(cleaned)
    if m_density:
        raw_fields["density"] = m_density.group(0)
        density = _normalize_density(_to_decimal(m_density.group("val")), m_density.group("unit"), codes)

    resistivity: Decimal | None = None
    m_res = _RESIST_RE.search(cleaned)
    if m_res:
        raw_fields["resistivity"] = m_res.group(0)
        resistivity = _normalize_resistivity(_to_decimal(m_res.group("val")), m_res.group("unit"), codes)

    shore: Decimal | None = None
    m_shore = _SHORE_RE.search(cleaned) or _SHORE_PREFIX_RE.search(cleaned)
    if m_shore:
        raw_fields["shore"] = m_shore.group(0)
        val = _to_decimal(m_shore.group("val"))
        if val <= Decimal("0") or val > Decimal("120"):
            codes.append("INVALID_SHORE_HARDNESS")
        else:
            shore = val.quantize(_Q2, rounding=ROUND_HALF_UP)

    if not raw_fields:
        codes.append("NO_PHYSICAL_SPEC_DETECTED")

    return NormalizedGraphiteSpec(
        grain_size_um=grain_um,
        bulk_density_g_cm3=density,
        resistivity_uohm_m=resistivity,
        shore_hsd=shore,
        grain_tier=classify_grain_tier(grain_um),
        diagnostic_codes=tuple(codes),
        raw_fields=raw_fields,
    )


class GrainSpecNormService:
    """Service normalizing textual and structured graphite electrode specifications."""

    def normalize_text(self, spec_text: str) -> NormalizedGraphiteSpec:
        return normalize_spec_text(spec_text)

    def normalize_record(self, payload: dict[str, object]) -> NormalizedGraphiteSpec:
        if not isinstance(payload, dict):
            raise SpecNormalizationError("ERR_INVALID_SPEC_RECORD", "Grade spec payload must be a dict")
        codes: list[str] = []
        raw_fields: dict[str, str] = {}

        grain_val = payload.get("grain_size_um")
        grain_um: Decimal | None = None
        if grain_val is not None:
            raw_fields["grain_size_um"] = str(grain_val)
            grain_um = _normalize_grain(_to_decimal(str(grain_val)), "um", codes)

        dens_val = payload.get("bulk_density_g_cm3")
        density: Decimal | None = None
        if dens_val is not None:
            raw_fields["bulk_density_g_cm3"] = str(dens_val)
            density = _normalize_density(_to_decimal(str(dens_val)), "g/cm3", codes)

        res_val = payload.get("resistivity_uohm_m")
        resistivity: Decimal | None = None
        if res_val is not None:
            raw_fields["resistivity_uohm_m"] = str(res_val)
            resistivity = _normalize_resistivity(_to_decimal(str(res_val)), "uohm·m", codes)

        shore_val = payload.get("shore_hsd")
        shore: Decimal | None = None
        if shore_val is not None:
            raw_fields["shore_hsd"] = str(shore_val)
            val = _to_decimal(str(shore_val))
            if val <= Decimal("0") or val > Decimal("120"):
                codes.append("INVALID_SHORE_HARDNESS")
            else:
                shore = val.quantize(_Q2, rounding=ROUND_HALF_UP)

        return NormalizedGraphiteSpec(
            grain_size_um=grain_um,
            bulk_density_g_cm3=density,
            resistivity_uohm_m=resistivity,
            shore_hsd=shore,
            grain_tier=classify_grain_tier(grain_um),
            diagnostic_codes=tuple(codes),
            raw_fields=raw_fields,
        )
