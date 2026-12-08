"""Contracts for EDM process compatibility gate, coarse-grain blocking, and UTC half-open windows."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class EdmProcessMode(str, Enum):
    """Mold EDM machining stage."""

    MIRROR_EDM = "MIRROR_EDM"
    FINE_FINISHING = "FINE_FINISHING"
    SEMI_FINISH = "SEMI_FINISH"
    ROUGHING = "ROUGHING"


class WindowOverlapError(ValueError):
    """Raised when half-open [start, end) effective windows are malformed or overlap."""

    def __init__(self, code: str, message: str, conflicts: list[str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.conflicts = conflicts or []


@dataclass(frozen=True)
class HalfOpenUtcWindow:
    """UTC half-open effective time window [start_utc, end_utc)."""

    window_id: str
    start_utc: datetime
    end_utc: datetime

    def contains(self, instant_utc: datetime) -> bool:
        """Check half-open membership: start_utc <= instant_utc < end_utc."""
        return self.start_utc <= instant_utc < self.end_utc

    def overlaps(self, other: HalfOpenUtcWindow) -> bool:
        """Two half-open intervals [a, b) and [c, d) overlap iff a < d and c < b."""
        return self.start_utc < other.end_utc and other.start_utc < self.end_utc

    def to_dict(self) -> dict[str, str]:
        return {
            "window_id": self.window_id,
            "start_utc": self.start_utc.isoformat().replace("+00:00", "Z"),
            "end_utc": self.end_utc.isoformat().replace("+00:00", "Z"),
        }


@dataclass(frozen=True)
class ProcessThreshold:
    """Physical graphite ceilings and floors for a given EDM process mode."""

    mode: EdmProcessMode
    max_grain_um: float
    min_density_g_cm3: float
    max_resistivity_uohm_m: float
    min_shore_hsd: float
    forbidden_tiers: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class CompatBlockTicket:
    """Coarse-grain or physical-property EDM mis-substitution block ticket."""

    candidate_grade: str
    process_mode: str
    allowed: bool
    reason_codes: tuple[str, ...]
    grain_size_um: float | None
    grain_tier: str
    bulk_density_g_cm3: float | None
    resistivity_uohm_m: float | None
    shore_hsd: float | None
    summary: str

    def to_dict(self) -> dict[str, object]:
        return {
            "candidate_grade": self.candidate_grade,
            "process_mode": self.process_mode,
            "allowed": self.allowed,
            "reason_codes": list(self.reason_codes),
            "grain_size_um": self.grain_size_um,
            "grain_tier": self.grain_tier,
            "bulk_density_g_cm3": self.bulk_density_g_cm3,
            "resistivity_uohm_m": self.resistivity_uohm_m,
            "shore_hsd": self.shore_hsd,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class CompatGateResult:
    """Aggregated compatibility check result for candidate electrode grades."""

    process_mode: str
    config_hash: str
    cache_hit: bool
    checked_at_utc: str
    window_conflicts: tuple[str, ...]
    allowed_grades: tuple[str, ...]
    block_tickets: tuple[CompatBlockTicket, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "process_mode": self.process_mode,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "checked_at_utc": self.checked_at_utc,
            "window_conflicts": list(self.window_conflicts),
            "allowed_grades": list(self.allowed_grades),
            "block_tickets": [t.to_dict() for t in self.block_tickets],
        }
