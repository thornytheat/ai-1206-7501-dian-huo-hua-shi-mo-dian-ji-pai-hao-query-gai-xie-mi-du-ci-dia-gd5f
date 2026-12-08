"""Offline retrieval/rewrite evaluation probe with safe empty-bucket handling."""

from .contracts import (
    EvalProbeError,
    EvalQueryRecord,
    EvalReport,
    QueryEvalSlice,
)
from .service import ElectrodeEvalProbeService, evaluate_batch

__all__ = [
    "ElectrodeEvalProbeService",
    "EvalProbeError",
    "EvalQueryRecord",
    "EvalReport",
    "QueryEvalSlice",
    "evaluate_batch",
]
