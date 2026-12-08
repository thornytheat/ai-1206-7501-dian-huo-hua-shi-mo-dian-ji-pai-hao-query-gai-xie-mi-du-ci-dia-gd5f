"""Contracts for alias graph SCC cycle folding and beam-search rewrite trees."""

from __future__ import annotations

from dataclasses import dataclass, field


class AliasCycleError(RuntimeError):
    """Raised when strict acyclic validation rejects an unfolded cycle."""

    def __init__(self, code: str, cycle_path: list[str]) -> None:
        self.code = code
        self.cycle_path = list(cycle_path)
        super().__init__(f"{code}: {' -> '.join(cycle_path)}")


@dataclass(frozen=True)
class AliasEdge:
    """Directed synonym or cross-brand grade equivalence edge."""

    source: str
    target: str
    weight: float
    relation: str = "EQUIV_GRADE"

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "target": self.target,
            "weight": self.weight,
            "relation": self.relation,
        }


@dataclass(frozen=True)
class FoldedCycle:
    """Audit record describing a strongly connected component folded into a super-node."""

    canonical_node: str
    members: tuple[str, ...]
    is_self_loop: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "canonical_node": self.canonical_node,
            "members": list(self.members),
            "is_self_loop": self.is_self_loop,
        }


@dataclass(frozen=True)
class RewriteBranch:
    """Single path in the isostatic graphite grade rewrite tree."""

    path: tuple[str, ...]
    target_grade: str
    raw_log_score: float
    length_norm_score: float
    relations: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "path": list(self.path),
            "target_grade": self.target_grade,
            "raw_log_score": round(self.raw_log_score, 6),
            "length_norm_score": round(self.length_norm_score, 6),
            "relations": list(self.relations),
        }


@dataclass(frozen=True)
class RewriteTreeResult:
    """Complete rewrite tree output with folded cycle audit and config-hash provenance."""

    seed_terms: tuple[str, ...]
    config_hash: str
    cache_hit: bool
    folded_cycles: tuple[FoldedCycle, ...]
    branches: tuple[RewriteBranch, ...]
    canonical_grades: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "seed_terms": list(self.seed_terms),
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "folded_cycles": [c.to_dict() for c in self.folded_cycles],
            "branches": [b.to_dict() for b in self.branches],
            "canonical_grades": list(self.canonical_grades),
        }
