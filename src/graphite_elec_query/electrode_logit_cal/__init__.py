"""Electrode logit calibration, shifted LogSumExp/Softmax, and Helmholtz free-energy OOD guard."""

from .contracts import (
    CalibrationError,
    CalibrationOutcome,
    ScoredElectrodeCandidate,
)
from .service import (
    ElectrodeLogitCalService,
    compute_ece,
    decimal_logsumexp_oracle,
    decimal_softmax_oracle,
    helmholtz_free_energy,
    stable_logsumexp,
    stable_softmax,
)

__all__ = [
    "CalibrationError",
    "CalibrationOutcome",
    "ElectrodeLogitCalService",
    "ScoredElectrodeCandidate",
    "compute_ece",
    "decimal_logsumexp_oracle",
    "decimal_softmax_oracle",
    "helmholtz_free_energy",
    "stable_logsumexp",
    "stable_softmax",
]
