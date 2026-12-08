"""Contracts for canary release arbitration: dual-edition comparison, late annotation rollback, and idempotent releases."""

from __future__ import annotations

from dataclasses import dataclass, field


class CanaryArbitrationError(RuntimeError):
    """Raised when a canary arbitration request is structurally invalid."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# Decision lifecycle:
#   ELIGIBLE      -> dual-edition recommendations agree, query may use the canary edition
#   HELD_ON_STABLE-> recommendations diverge or a shared alias changed without test coverage
#   REVOKED       -> an ELIGIBLE decision was overturned by a late annotation sample
ELIGIBLE = "ELIGIBLE"
HELD_ON_STABLE = "HELD_ON_STABLE"
REVOKED = "REVOKED"

# Release lifecycle:
#   OPEN      -> arbitration scope may still receive late annotations / reviews
#   ROLLED_BACK -> the canary edition was withdrawn; late approvals can no longer reopen it
#   FINALIZED -> scope sealed after all annotations settled
OPEN = "OPEN"
ROLLED_BACK = "ROLLED_BACK"
FINALIZED = "FINALIZED"

# Reason codes recorded on per-query decisions.
REASON_RECOMMENDATION_MATCH = "RECOMMENDATION_MATCH"
REASON_RECOMMENDATION_DIVERGENCE = "RECOMMENDATION_DIVERGENCE"
REASON_SHARED_ALIAS_UNTESTED = "SHARED_ALIAS_UNTESTED"
REASON_LATE_ANNOTATION_OVERTURN = "LATE_ANNOTATION_OVERTURN"
REASON_ROLLBACK_PREVENTS_REOPEN = "ROLLBACK_PREVENTS_REOPEN"
REASON_EDITION_NOT_CANARY = "EDITION_NOT_CANARY"


@dataclass(frozen=True)
class QueryProbe:
    """One workshop query evaluated identically against both dictionary editions."""

    query_id: str
    routing_key: str
    process_mode: str
    raw_query: str
    spec_text: str
    raw_logits: dict[str, float] | None
    tested_process_modes: tuple[str, ...]
    timestamp_utc: str

    def to_dict(self) -> dict[str, object]:
        return {
            "query_id": self.query_id,
            "routing_key": self.routing_key,
            "process_mode": self.process_mode,
            "raw_query": self.raw_query,
            "spec_text": self.spec_text,
            "raw_logits": dict(self.raw_logits) if self.raw_logits else None,
            "tested_process_modes": list(self.tested_process_modes),
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass(frozen=True)
class EditionRecommendation:
    """Actual top-grade recommendation produced by one edition for one probe."""

    edition_id: str
    config_hash: str
    top_grade: str | None
    canonical_grades: tuple[str, ...]
    allowed_grades: tuple[str, ...]
    blocked_grades: tuple[str, ...]
    calibration_action: str

    def to_dict(self) -> dict[str, object]:
        return {
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "top_grade": self.top_grade,
            "canonical_grades": list(self.canonical_grades),
            "allowed_grades": list(self.allowed_grades),
            "blocked_grades": list(self.blocked_grades),
            "calibration_action": self.calibration_action,
        }


@dataclass(frozen=True)
class QueryDecision:
    """Arbitration verdict for a single query, with both editions' evidence attached."""

    query_id: str
    routing_key: str
    decision: str
    reason_code: str
    stable_edition_id: str
    canary_edition_id: str
    stable_recommendation: EditionRecommendation
    canary_recommendation: EditionRecommendation
    changed_alias_signals: tuple[str, ...]
    annotation_seq: int
    updated_at_utc: str

    def to_dict(self) -> dict[str, object]:
        return {
            "query_id": self.query_id,
            "routing_key": self.routing_key,
            "decision": self.decision,
            "reason_code": self.reason_code,
            "stable_edition_id": self.stable_edition_id,
            "canary_edition_id": self.canary_edition_id,
            "stable_recommendation": self.stable_recommendation.to_dict(),
            "canary_recommendation": self.canary_recommendation.to_dict(),
            "changed_alias_signals": list(self.changed_alias_signals),
            "annotation_seq": self.annotation_seq,
            "updated_at_utc": self.updated_at_utc,
        }


@dataclass(frozen=True)
class AnnotationSample:
    """Late-arriving reviewed annotation that may confirm or overturn an earlier decision."""

    annotation_id: str
    query_id: str
    expected_grade: str | None
    verdict: str  # "PASS" confirms the canary recommendation; "FAIL" overturns it
    arrived_at_utc: str

    def to_dict(self) -> dict[str, object]:
        return {
            "annotation_id": self.annotation_id,
            "query_id": self.query_id,
            "expected_grade": self.expected_grade,
            "verdict": self.verdict,
            "arrived_at_utc": self.arrived_at_utc,
        }


@dataclass(frozen=True)
class ReleaseScope:
    """Persisted grayscale scope for one canary release against one stable edition."""

    release_id: str
    stable_edition_id: str
    canary_edition_id: str
    status: str
    annotation_seq: int
    created_at_utc: str
    updated_at_utc: str
    receipt_id: str

    def to_dict(self) -> dict[str, object]:
        return {
            "release_id": self.release_id,
            "stable_edition_id": self.stable_edition_id,
            "canary_edition_id": self.canary_edition_id,
            "status": self.status,
            "annotation_seq": self.annotation_seq,
            "created_at_utc": self.created_at_utc,
            "updated_at_utc": self.updated_at_utc,
            "receipt_id": self.receipt_id,
        }


@dataclass(frozen=True)
class ArbitrationReport:
    """Full result of an arbitration batch: scope, per-query decisions, and aggregate counts."""

    scope: ReleaseScope
    decisions: tuple[QueryDecision, ...]
    eligible_query_ids: tuple[str, ...]
    held_query_ids: tuple[str, ...]
    revoked_query_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "scope": self.scope.to_dict(),
            "decisions": [d.to_dict() for d in self.decisions],
            "eligible_query_ids": list(self.eligible_query_ids),
            "held_query_ids": list(self.held_query_ids),
            "revoked_query_ids": list(self.revoked_query_ids),
            "counts": {
                "total": len(self.decisions),
                "eligible": len(self.eligible_query_ids),
                "held_on_stable": len(self.held_query_ids),
                "revoked": len(self.revoked_query_ids),
            },
        }


@dataclass(frozen=True)
class RoutingOverride:
    """Per-query routing override consumed by the vault when selecting an edition."""

    routing_key: str
    query_id: str
    forced_edition_id: str
    reason_code: str

    def to_dict(self) -> dict[str, object]:
        return {
            "routing_key": self.routing_key,
            "query_id": self.query_id,
            "forced_edition_id": self.forced_edition_id,
            "reason_code": self.reason_code,
        }
