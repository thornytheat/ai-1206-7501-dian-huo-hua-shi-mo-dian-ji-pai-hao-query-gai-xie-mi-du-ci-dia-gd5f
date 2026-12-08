"""Contracts for numerically stable electrode logit calibration and OOD rejection."""

from __future__ import annotations

from dataclasses import dataclass, field


class CalibrationError(ValueError):
    """Raised on malformed logit tensors, non-finite inputs, or invalid temperature."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ScoredElectrodeCandidate:
    """Calibrated probability and raw logit for a candidate graphite grade."""

    grade_code: str
    raw_logit: float
    calibrated_prob: float
    rank: int

    def to_dict(self) -> dict[str, object]:
        return {
            "grade_code": self.grade_code,
            "raw_logit": self.raw_logit,
            "calibrated_prob": self.calibrated_prob,
            "rank": self.rank,
        }


@dataclass(frozen=True)
class CalibrationOutcome:
    """Complete calibration output including Helmholtz free energy and OOD decision."""

    temperature: float
    logsumexp_value: float
    helmholtz_free_energy: float
    ood_energy_threshold: float
    is_ood: bool
    action: str
    top_grade: str | None
    top_confidence: float
    candidates: tuple[ScoredElectrodeCandidate, ...] = field(default_factory=tuple)
    reason_codes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "temperature": self.temperature,
            "logsumexp_value": self.logsumexp_value,
            "helmholtz_free_energy": self.helmholtz_free_energy,
            "ood_energy_threshold": self.ood_energy_threshold,
            "is_ood": self.is_ood,
            "action": self.action,
            "top_grade": self.top_grade,
            "top_confidence": self.top_confidence,
            "candidates": [c.to_dict() for c in self.candidates],
            "reason_codes": list(self.reason_codes),
        }
