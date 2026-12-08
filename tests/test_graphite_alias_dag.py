"""Unit tests for graphite_alias_dag module."""

import unittest

from graphite_elec_query.graphite_alias_dag import (
    AliasCycleError,
    AliasEdge,
    GraphiteAliasDagService,
    tarjan_scc,
)


class TestGraphiteAliasDag(unittest.TestCase):
    def setUp(self) -> None:
        self.service = GraphiteAliasDagService(beam_width=5, max_depth=4)
        self.priorities = {
            "ISO-63": 98,
            "TTK-4": 95,
            "S180": 96,
            "POCO-EDM-3": 100,
            "HK-6": 88,
        }

    def test_tarjan_scc_folds_mutual_and_self_cycles(self) -> None:
        edges = [
            AliasEdge("ISO-63", "TOKAI-HK3", 0.84),
            AliasEdge("TOKAI-HK3", "ISO-63", 0.88),
            AliasEdge("TTK-4", "TTK-4", 1.0),
            AliasEdge("S180", "R8710", 0.90),
            AliasEdge("R8710", "S180", 0.93),
            AliasEdge("TTK-4", "ISO-63", 0.85),
        ]
        tree = self.service.build_rewrite_tree(
            ["TOKAI-HK3", "TTK-4"],
            edges,
            self.priorities,
            config_hash="cfg-v1",
        )
        folded_canons = {fc.canonical_node for fc in tree.folded_cycles}
        self.assertEqual(folded_canons, {"ISO-63", "S180", "TTK-4"})
        self.assertIn("ISO-63", tree.canonical_grades)
        self.assertIn("TTK-4", tree.canonical_grades)

    def test_strict_cycle_detection_reports_cycle_path(self) -> None:
        edges = [
            AliasEdge("A", "B", 0.9),
            AliasEdge("B", "C", 0.9),
            AliasEdge("C", "A", 0.9),
        ]
        with self.assertRaises(AliasCycleError) as ctx:
            self.service.detect_cycles_strict(edges)
        self.assertEqual(ctx.exception.code, "ERR_ALIAS_CYCLE_DETECTED")
        self.assertEqual(ctx.exception.cycle_path[0], ctx.exception.cycle_path[-1])

    def test_length_normalized_beam_prefers_direct_canonical(self) -> None:
        edges = [
            AliasEdge("波科3号", "POCO-EDM-3", 0.94),
            AliasEdge("POCO-EDM-3", "ISO-63", 0.85),
            AliasEdge("ISO-63", "HK-6", 0.80),
        ]
        tree = self.service.build_rewrite_tree(
            ["波科3号"],
            edges,
            self.priorities,
            config_hash="cfg-beam",
        )
        self.assertEqual(tree.branches[0].target_grade, "POCO-EDM-3")
        scores = [b.length_norm_score for b in tree.branches]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        edges = [AliasEdge("东洋TTK4", "TTK-4", 0.96)]
        t1 = self.service.build_rewrite_tree(["东洋TTK4"], edges, self.priorities, config_hash="h1")
        t2 = self.service.build_rewrite_tree(["东洋TTK4"], edges, self.priorities, config_hash="h1")
        self.assertFalse(t1.cache_hit)
        self.assertTrue(t2.cache_hit)
        self.assertEqual(self.service.cache_size(), 1)

        removed = self.service.invalidate_cache("h1")
        self.assertEqual(removed, 1)
        t3 = self.service.build_rewrite_tree(["东洋TTK4"], edges, self.priorities, config_hash="h1")
        self.assertFalse(t3.cache_hit)

    def test_tarjan_scc_deterministic_ordering(self) -> None:
        nodes = {"N1", "N2", "N3"}
        adj = {"N1": ["N2"], "N2": ["N1"], "N3": []}
        sccs = tarjan_scc(nodes, adj)
        self.assertEqual(sccs, [["N1", "N2"], ["N3"]])

    def test_empty_seed_terms_returns_empty_tree(self) -> None:
        tree = self.service.build_rewrite_tree(
            ["   ", ""],
            [],
            self.priorities,
            config_hash="h-empty",
        )
        self.assertEqual(tree.branches, ())
        self.assertEqual(tree.canonical_grades, ())


if __name__ == "__main__":
    unittest.main()
