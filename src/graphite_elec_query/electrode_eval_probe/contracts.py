"""Contracts for offline MRR, NDCG@k, Recall@k, and empty-slice diagnostics."""

from __future__ import annotations

from dataclasses import dataclass, field


class EvalProbeError(ValueError):
    """Raised when evaluation input schema or cutoff k is invalid."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class EvalQueryRecord:
    """Single offline benchmark query with ground-truth relevant grades and ranked predictions."""

    query_id: str
    relevant_grades: tuple[str, ...]
    predicted_grades: tuple[str, ...]


@dataclass(frozen=True)
class QueryEvalSlice:
    """Per-query metric outcome with explicit degenerate-bucket status."""

    query_id: str
    status: str
    reciprocal_rank: float | None
    ndcg_at_k: float | None
    recall_at_k: float | None
    precision_at_k: float | None

    def to_dict(self) -> dict[str, object]:
        return {
            "query_id": self.query_id,
            "status": self.status,
            "reciprocal_rank": self.reciprocal_rank,
            "ndcg_at_k": self.ndcg_at_k,
            "recall_at_k": self.recall_at_k,
            "precision_at_k": self.precision_at_k,
        }


@dataclass(frozen=True)
class EvalReport:
    """Aggregated offline evaluation metrics across normal and degenerate slices."""

    k: int
    total_queries: int
    evaluated_queries: int
    bucket_status: str
    degraded: bool
    mrr: float | None
    ndcg_at_k: float | None
    recall_at_k: float | None
    precision_at_k: float | None
    status_counts: dict[str, int] = field(default_factory=dict)
    per_query: tuple[QueryEvalSlice, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "k": self.k,
            "total_queries": self.total_queries,
            "evaluated_queries": self.evaluated_queries,
            "bucket_status": self.bucket_status,
            "degraded": self.degraded,
            "mrr": self.mrr,
            "ndcg_at_k": self.ndcg_at_k,
            "recall_at_k": self.recall_at_k,
            "precision_at_k": self.precision_at_k,
            "status_counts": dict(self.status_counts),
            "per_query": [q.to_dict() for q in self.per_query],
        }
