"""Contracts for graphite dictionary edition publishing, canary routing, and invalidation."""

from __future__ import annotations

from dataclasses import dataclass, field


class EditionValidationError(ValueError):
    """Raised when edition window, payload schema, or rollback target is invalid."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class DictionaryEdition:
    """Immutable snapshot of a resistivity/grain graphite dictionary edition."""

    edition_id: str
    version_seq: int
    config_hash: str
    effective_start_utc: str
    effective_end_utc: str
    grades: tuple[dict[str, object], ...]
    alias_edges: tuple[dict[str, object], ...]
    status: str
    created_at_utc: str

    def to_dict(self) -> dict[str, object]:
        return {
            "edition_id": self.edition_id,
            "version_seq": self.version_seq,
            "config_hash": self.config_hash,
            "effective_start_utc": self.effective_start_utc,
            "effective_end_utc": self.effective_end_utc,
            "grades": [dict(g) for g in self.grades],
            "alias_edges": [dict(e) for e in self.alias_edges],
            "status": self.status,
            "created_at_utc": self.created_at_utc,
        }


@dataclass(frozen=True)
class ActiveEditionState:
    """Currently active and optional canary edition state stored in SQLite."""

    active_edition_id: str
    version_seq: int
    config_hash: str
    canary_edition_id: str | None
    canary_percent: int
    updated_at_utc: str

    def to_dict(self) -> dict[str, object]:
        return {
            "active_edition_id": self.active_edition_id,
            "version_seq": self.version_seq,
            "config_hash": self.config_hash,
            "canary_edition_id": self.canary_edition_id,
            "canary_percent": self.canary_percent,
            "updated_at_utc": self.updated_at_utc,
        }


@dataclass(frozen=True)
class RouteDecision:
    """Deterministic SHA-256 routing result assigning a request to active or canary edition."""

    routing_key: str
    bucket_0_to_99: int
    selected_edition_id: str
    selected_config_hash: str
    route_lane: str

    def to_dict(self) -> dict[str, object]:
        return {
            "routing_key": self.routing_key,
            "bucket_0_to_99": self.bucket_0_to_99,
            "selected_edition_id": self.selected_edition_id,
            "selected_config_hash": self.selected_config_hash,
            "route_lane": self.route_lane,
        }


@dataclass(frozen=True)
class InvalidationBroadcast:
    """Summary of cache invalidation broadcast to downstream modules."""

    old_config_hash: str | None
    new_config_hash: str
    purged_counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "old_config_hash": self.old_config_hash,
            "new_config_hash": self.new_config_hash,
            "purged_counts": dict(self.purged_counts),
        }
