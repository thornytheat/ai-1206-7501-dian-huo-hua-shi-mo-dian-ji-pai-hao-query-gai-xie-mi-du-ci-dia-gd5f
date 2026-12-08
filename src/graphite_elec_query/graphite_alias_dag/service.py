"""Tarjan SCC cycle folding, length-normalized beam search, and config_hash cache."""

from __future__ import annotations

import math
from collections import defaultdict

from .contracts import (
    AliasCycleError,
    AliasEdge,
    FoldedCycle,
    RewriteBranch,
    RewriteTreeResult,
)


def tarjan_scc(nodes: set[str], adjacency: dict[str, list[str]]) -> list[list[str]]:
    """Compute strongly connected components in deterministic topological reverse order."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(node: str) -> None:
        nonlocal index_counter
        indices[node] = index_counter
        lowlink[node] = index_counter
        index_counter += 1
        stack.append(node)
        on_stack.add(node)

        for nxt in sorted(set(adjacency.get(node, []))):
            if nxt not in indices:
                strongconnect(nxt)
                lowlink[node] = min(lowlink[node], lowlink[nxt])
            elif nxt in on_stack:
                lowlink[node] = min(lowlink[node], indices[nxt])

        if lowlink[node] == indices[node]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == node:
                    break
            sccs.append(sorted(comp))

    for n in sorted(nodes):
        if n not in indices:
            strongconnect(n)
    return sccs


class GraphiteAliasDagService:
    """Folds cyclic alias graphs via Tarjan SCC and runs beam search with config_hash caching."""

    def __init__(
        self,
        *,
        beam_width: int = 6,
        max_depth: int = 4,
        length_norm_alpha: float = 0.65,
        repeat_ngram_size: int = 2,
    ) -> None:
        self.beam_width = max(1, beam_width)
        self.max_depth = max(1, max_depth)
        self.length_norm_alpha = length_norm_alpha
        self.repeat_ngram_size = max(1, repeat_ngram_size)
        self._cache: dict[tuple[str, tuple[str, ...]], RewriteTreeResult] = {}
        self.cache_hits = 0
        self.cache_misses = 0

    def invalidate_cache(self, old_config_hash: str | None = None) -> int:
        """Purge cached rewrite trees on dictionary edition change."""
        if old_config_hash is None:
            removed = len(self._cache)
            self._cache.clear()
            return removed
        stale_keys = [k for k in self._cache if k[0] == old_config_hash]
        for k in stale_keys:
            del self._cache[k]
        return len(stale_keys)

    def cache_size(self) -> int:
        return len(self._cache)

    def _pick_representative(
        self,
        members: list[str],
        grade_priorities: dict[str, int],
    ) -> str:
        """Pick canonical representative deterministically by grade priority then code name."""
        return sorted(
            members,
            key=lambda m: (-grade_priorities.get(m, -1), len(m), m),
        )[0]

    def detect_cycles_strict(self, edges: list[AliasEdge]) -> None:
        """Raise AliasCycleError if raw graph contains any self-loop or multi-node cycle."""
        nodes: set[str] = set()
        adj: dict[str, list[str]] = defaultdict(list)
        for e in edges:
            nodes.add(e.source)
            nodes.add(e.target)
            adj[e.source].append(e.target)
            if e.source == e.target:
                raise AliasCycleError("ERR_SELF_CYCLE_DETECTED", [e.source, e.target])
        for comp in tarjan_scc(nodes, adj):
            if len(comp) > 1:
                raise AliasCycleError("ERR_ALIAS_CYCLE_DETECTED", comp + [comp[0]])

    def fold_condensation_dag(
        self,
        edges: list[AliasEdge],
        grade_priorities: dict[str, int],
    ) -> tuple[dict[str, str], dict[str, list[tuple[str, float, str]]], list[FoldedCycle]]:
        """Collapse SCC cycles into canonical nodes and return an acyclic DAG adjacency map."""
        nodes: set[str] = set(grade_priorities.keys())
        adj: dict[str, list[str]] = defaultdict(list)
        self_loops: set[str] = set()

        for edge in edges:
            src = edge.source.strip()
            dst = edge.target.strip()
            nodes.add(src)
            nodes.add(dst)
            adj[src].append(dst)
            if src == dst:
                self_loops.add(src)

        sccs = tarjan_scc(nodes, adj)
        node_to_canon: dict[str, str] = {}
        folded: list[FoldedCycle] = []

        for comp in sccs:
            canon = self._pick_representative(comp, grade_priorities)
            for m in comp:
                node_to_canon[m] = canon
            if len(comp) > 1 or (len(comp) == 1 and comp[0] in self_loops):
                folded.append(
                    FoldedCycle(
                        canonical_node=canon,
                        members=tuple(comp),
                        is_self_loop=(len(comp) == 1),
                    )
                )

        # Build condensed DAG retaining highest weight per canonical edge pair
        best_edge: dict[tuple[str, str], tuple[float, str]] = {}
        for edge in edges:
            c_src = node_to_canon[edge.source.strip()]
            c_dst = node_to_canon[edge.target.strip()]
            if c_src == c_dst:
                continue
            w = max(1e-6, min(1.0, float(edge.weight)))
            prev = best_edge.get((c_src, c_dst))
            if prev is None or w > prev[0]:
                best_edge[(c_src, c_dst)] = (w, edge.relation)

        dag_adj: dict[str, list[tuple[str, float, str]]] = defaultdict(list)
        for (c_src, c_dst), (w, rel) in sorted(best_edge.items()):
            dag_adj[c_src].append((c_dst, w, rel))
        for k in dag_adj:
            dag_adj[k].sort(key=lambda item: (-item[1], item[0]))

        folded.sort(key=lambda fc: fc.canonical_node)
        return node_to_canon, dag_adj, folded

    def _has_repeated_ngram(self, path: tuple[str, ...]) -> bool:
        n = self.repeat_ngram_size
        if len(path) < n * 2:
            return False
        seen: set[tuple[str, ...]] = set()
        for i in range(len(path) - n + 1):
            gram = path[i : i + n]
            if gram in seen:
                return True
            seen.add(gram)
        return False

    def build_rewrite_tree(
        self,
        seed_terms: list[str],
        edges: list[AliasEdge],
        grade_priorities: dict[str, int],
        *,
        config_hash: str,
    ) -> RewriteTreeResult:
        """Build length-normalized beam search rewrite tree cached by config_hash."""
        clean_seeds = tuple(dict.fromkeys(t.strip() for t in seed_terms if t.strip()))
        cache_key = (config_hash, clean_seeds)
        cached = self._cache.get(cache_key)
        if cached is not None:
            self.cache_hits += 1
            return RewriteTreeResult(
                seed_terms=cached.seed_terms,
                config_hash=cached.config_hash,
                cache_hit=True,
                folded_cycles=cached.folded_cycles,
                branches=cached.branches,
                canonical_grades=cached.canonical_grades,
            )

        self.cache_misses += 1
        node_to_canon, dag_adj, folded = self.fold_condensation_dag(edges, grade_priorities)

        # Initialize beam with canonical representatives of seed terms
        beam: list[tuple[tuple[str, ...], float, tuple[str, ...]]] = []
        completed: list[RewriteBranch] = []

        for seed in clean_seeds:
            canon = node_to_canon.get(seed, seed)
            if seed in node_to_canon or seed in grade_priorities:
                init_path = (seed,) if seed == canon else (seed, canon)
                init_rels = () if seed == canon else ("CANONICAL_FOLD",)
                init_score = 0.0 if seed == canon else math.log(0.98)
                beam.append((init_path, init_score, init_rels))

        # Deduplicate initial beam
        seen_paths: set[tuple[str, ...]] = set()
        dedup_beam: list[tuple[tuple[str, ...], float, tuple[str, ...]]] = []
        for path, score, rels in beam:
            if path not in seen_paths:
                seen_paths.add(path)
                dedup_beam.append((path, score, rels))
                if path[-1] in grade_priorities:
                    completed.append(self._make_branch(path, score, rels))
        beam = dedup_beam[: self.beam_width]

        for _step in range(self.max_depth):
            next_candidates: list[tuple[tuple[str, ...], float, tuple[str, ...]]] = []
            for path, raw_score, rels in beam:
                tail = node_to_canon.get(path[-1], path[-1])
                for nxt, weight, rel in dag_adj.get(tail, []):
                    if nxt in path:
                        continue
                    new_path = path + (nxt,)
                    if self._has_repeated_ngram(new_path):
                        continue
                    new_score = raw_score + math.log(max(weight, 1e-6))
                    new_rels = rels + (rel,)
                    next_candidates.append((new_path, new_score, new_rels))
            if not next_candidates:
                break
            next_candidates.sort(
                key=lambda item: (-self._length_normalize(item[1], len(item[0])), item[0])
            )
            beam = next_candidates[: self.beam_width]
            for path, raw_score, rels in beam:
                if path[-1] in grade_priorities or len(path) > 1:
                    completed.append(self._make_branch(path, raw_score, rels))

        # Keep best branch per target grade
        best_by_target: dict[str, RewriteBranch] = {}
        for br in completed:
            prev = best_by_target.get(br.target_grade)
            if prev is None or br.length_norm_score > prev.length_norm_score:
                best_by_target[br.target_grade] = br

        branches = tuple(
            sorted(
                best_by_target.values(),
                key=lambda b: (-b.length_norm_score, b.target_grade),
            )
        )
        canonical_grades = tuple(
            b.target_grade for b in branches if b.target_grade in grade_priorities
        )

        result = RewriteTreeResult(
            seed_terms=clean_seeds,
            config_hash=config_hash,
            cache_hit=False,
            folded_cycles=tuple(folded),
            branches=branches,
            canonical_grades=canonical_grades,
        )
        self._cache[cache_key] = result
        return result

    def _length_normalize(self, raw_log_score: float, path_len: int) -> float:
        penalty = (max(1, path_len)) ** self.length_norm_alpha
        # Add mild positive offset so single-step canonical match ranks cleanly above multi-hop drift
        return (raw_log_score + 1.0) / penalty

    def _make_branch(
        self,
        path: tuple[str, ...],
        raw_score: float,
        rels: tuple[str, ...],
    ) -> RewriteBranch:
        return RewriteBranch(
            path=path,
            target_grade=path[-1],
            raw_log_score=raw_score,
            length_norm_score=self._length_normalize(raw_score, len(path)),
            relations=rels,
        )
